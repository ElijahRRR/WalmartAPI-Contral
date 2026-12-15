"""eBay 类目映射(设计 §一 D7、§八):官方类目结构、候选检索、机器闸、读方、放行、两条工作流。

纯逻辑用假件不连库;检索用 eBay 官方的美站类目结构原件
(refdata/ebay_categories/,出处见同目录 SOURCES.tsv)当真实类目文本;
落库行为在沙箱 PG 上验(127.0.0.1:55432 没起就跳过)。
"""

import contextlib
import csv
import hashlib
import json
import os
import socket
import uuid

import pytest

from _ebay_fakes import ctx
from api.ebay import _client, taxonomy
from registry import ebay
from services import ebay_accounts, ebay_catmap as cm, ebay_taxonomy, llm_cache
from workflows import ebay_catmap_promote as promote_wf
from workflows import ebay_catmap_suggest as suggest_wf


# ── 官方类目结构原件 ─────────────────────────────────────────────────

@pytest.fixture(scope="module")
def official():
    return cm.parse_structure_csv(ebay.official_categories_csv())


@pytest.fixture(scope="module")
def index(official):
    return cm.LeafIndex(official)


def test_the_official_file_matches_its_recorded_checksum():
    """原件不手改:SOURCES.tsv 记的 sha256 与文件对得上。"""
    sources = ebay.OFFICIAL_CATEGORIES_DIR / "SOURCES.tsv"
    rows = [r for r in csv.reader((l for l in sources.read_text(encoding="utf-8").splitlines()
                                   if l and not l.startswith("#")), delimiter="\t")]
    header, *entries = rows
    files = {r[header.index("file")]: r for r in entries}
    name = ebay.official_categories_csv().name
    assert name in files
    digest = hashlib.sha256(ebay.official_categories_csv().read_bytes()).hexdigest()
    assert files[name][header.index("sha256")] == digest
    assert files[name][header.index("url")].startswith("https://ir.ebaystatic.com/")


def test_the_official_structure_is_a_whole_tree(official):
    """2026-06 版实测:20,418 个节点、18,095 个叶子、36 个顶级类目,id 不重复。"""
    assert len(official) == 20418
    assert sum(n["is_leaf"] for n in official) == 18095
    assert sum(1 for n in official if n["level"] == 1) == 36
    by_id = {n["category_id"]: n for n in official}
    for n in official:                                  # 每个非顶级节点的父都在文件里
        assert n["parent_id"] is None or n["parent_id"] in by_id


def test_leaves_are_inferred_from_the_order(official):
    by_id = {n["category_id"]: n for n in official}
    frames = by_id["79654"]
    assert frames["path"] == "Home & Garden > Home Décor > Frames" and frames["is_leaf"]
    assert by_id["10033"]["name"] == "Home Décor" and not by_id["10033"]["is_leaf"]
    assert by_id[frames["parent_id"]]["category_id"] == "10033"


def _write_csv(tmp_path, lines):
    p = tmp_path / "s.csv"
    p.write_text("\n".join(["Title,,,", ",,,", "L1,L2,L3,Cat ID", *lines]), encoding="utf-8")
    return p


def test_a_skipped_level_means_the_file_is_broken(tmp_path):
    with pytest.raises(ValueError, match="跳级"):
        cm.parse_structure_csv(_write_csv(tmp_path, ["A,,,1", ",,C,3"]))


def test_a_row_without_an_id_or_with_two_names_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="不是「一个层级名"):
        cm.parse_structure_csv(_write_csv(tmp_path, ["A,,,"]))
    with pytest.raises(ValueError, match="不是「一个层级名"):
        cm.parse_structure_csv(_write_csv(tmp_path, ["A,B,,1"]))


def test_an_unknown_header_is_rejected(tmp_path):
    p = tmp_path / "s.csv"
    p.write_text("L1,L2,Category\nA,,1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="表头不认识"):
        cm.parse_structure_csv(p)


# ── 检索(用官方类目文本)───────────────────────────────────────────

def test_tokens_fold_accents_plurals_and_filler():
    assert cm.tokens("Home Décor & Other Accessories") == ["home", "decor", "accessory"]
    assert cm.tokens("Picture Frames, Boxes 8 pcs") == ["picture", "frame", "box", "pcs"]


def _ids(cands):
    return [c["category_id"] for c in cands]


def test_picture_frames_find_the_home_decor_frames_leaf(index):
    cands = cm.local_candidates(
        index, "Wall & Tabletop Frames",
        ["Home & Kitchen > Home Décor > Photo Albums, Frames & Accessories > Picture Frames"
         " > Wall & Tabletop Frames"],
        ["Americanflat 8x10 Picture Frame in Black", "Gold Picture Frames Set of 3"])
    assert "79654" in _ids(cands)                       # Home & Garden > Home Décor > Frames
    assert "33235" in _ids(cands)                       # Baby > Nursery Décor > Picture Frames
    assert "10033" not in _ids(cands)                   # 「Home Décor」本身不是叶子
    assert all(c["source"] == ebay.CATMAP_SRC_LOCAL for c in cands)
    assert [c["rank"] for c in cands] == list(range(1, len(cands) + 1))


def test_handsaws_find_hand_tool_saws(index):
    cands = cm.local_candidates(
        index, "Handsaws", ["Tools & Home Improvement > Power & Hand Tools > Hand Tools > Saws > Handsaws"], [])
    # Home & Garden > … > Hand Tools > Saws 与 Business & Industrial > … > Saws > Hand Saws 都对
    assert _ids(cands)[0] == "258319" and "122853" in _ids(cands)[:5]


def test_a_dag_node_with_two_paths_gets_candidates_from_both(index):
    """亚马逊的 Belts 同时挂在男装配件与汽车皮带下(category_mapping.md 的例子)。"""
    cands = cm.local_candidates(
        index, "Belts", ["Clothing, Shoes & Jewelry > Men > Accessories > Belts",
                         "Automotive > Replacement Parts > Belts, Hoses & Pulleys > Belts"],
        ["Men's Leather Ratchet Belt"])
    paths = [c["path"] for c in cands]
    assert cands[0]["path"] == "Clothing, Shoes & Accessories > Men > Men's Accessories > Belts"
    assert any(p.startswith("eBay Motors") for p in paths)


def test_nothing_in_common_means_no_candidates(index):
    assert cm.local_candidates(index, "Zzqx", ["Qqzz > Zzqx"], []) == []


def test_the_root_category_weighs_least():
    q = cm.node_query("Handsaws", ["Tools & Home Improvement > Power & Hand Tools > Hand Tools > Saws"
                                   " > Handsaws"], [])
    assert q["handsaw"] == 3.0
    assert q["saw"] > q["power"] > q["improvement"]


def test_title_words_weigh_by_how_many_titles_share_them():
    q = cm.node_query("X", [], ["Acme towel blue", "Bolt towel red"])
    assert q["towel"] > q["acme"]


# ── 建议接口的候选 ───────────────────────────────────────────────────

def _suggestion(cid, name, ancestors, version="120"):
    return {"category": {"categoryId": cid, "categoryName": name},
            "categoryTreeNodeAncestors": [
                {"categoryId": a, "categoryName": n, "categoryTreeNodeLevel": lvl}
                for a, n, lvl in ancestors],
            "categoryTreeNodeLevel": len(ancestors), "relevancy": "HIGH"}


def test_api_candidates_keep_ebays_order_and_drop_non_leaves():
    resp = {"categoryTreeId": "0", "categoryTreeVersion": "120", "categorySuggestions": [
        _suggestion("79654", "Frames", [("10033", "Home Décor", 2), ("11700", "Home & Garden", 1),
                                         ("0", "Root", 0)]),
        _suggestion("10033", "Home Décor", [("11700", "Home & Garden", 1)]),
        _suggestion("33235", "Picture Frames", [("1", "Nursery Décor", 2), ("2", "Baby", 1)])]}
    cands, note = cm.api_candidates(resp, {"79654", "33235"}, "120")
    assert [(c["category_id"], c["rank"]) for c in cands] == [("79654", 1), ("33235", 3)]
    assert cands[0]["path"] == "Home & Garden > Home Décor > Frames"
    assert all(c["score"] is None and c["source"] == ebay.CATMAP_SRC_API for c in cands)
    assert "10033" in note


def test_api_candidates_from_another_tree_version_are_not_used():
    resp = {"categoryTreeVersion": "119", "categorySuggestions": [
        _suggestion("79654", "Frames", [])]}
    cands, note = cm.api_candidates(resp, {"79654"}, "120")
    assert cands == [] and "119" in note


def test_merging_puts_categories_both_sources_agree_on_first(index):
    local = [{"category_id": "33235", "name": "x", "path": "x", "score": 9.0, "source": "local", "rank": 1},
             {"category_id": "79654", "name": "y", "path": "y", "score": 8.0, "source": "local", "rank": 2}]
    api = [{"category_id": "79654", "name": "Frames", "path": "p", "score": None, "source": "api", "rank": 1},
           {"category_id": "103925", "name": "z", "path": "z", "score": None, "source": "api", "rank": 2}]
    merged = cm.merge_candidates(local, api, index)
    assert [c["category_id"] for c in merged] == ["79654", "33235", "103925"]
    assert merged[0]["source"] == ebay.CATMAP_SRC_BOTH
    assert merged[0]["path"] == "Home & Garden > Home Décor > Frames"    # 路径取本地树的
    assert merged[0]["local_rank"] == 2 and merged[0]["api_rank"] == 1
    assert len(cm.merge_candidates(local, api, index, cap=2)) == 2


# ── 机器闸 ───────────────────────────────────────────────────────────

_CANDS = [{"category_id": "79654", "path": "Home & Garden > Home Décor > Frames"},
          {"category_id": "33235", "path": "Baby > Nursery Décor > Picture Frames"}]
_LEAVES = {"79654", "33235"}


def test_a_pick_inside_the_candidates_that_is_a_leaf_passes():
    v = cm.judge({"category_id": 79654, "confidence": "高", "reason": "相框"}, _CANDS, _LEAVES)
    assert (v["status"], v["category_id"], v["confidence"]) == (ebay.SUGGEST_PICKED, "79654", "高")


@pytest.mark.parametrize("answer,needle", [
    ({"category_id": "11450", "confidence": "高"}, "候选集以外"),
    ({"category_id": "33235", "confidence": "非常高"}, "置信度"),
])
def test_a_pick_the_gates_refuse_is_not_forced_in(answer, needle):
    v = cm.judge(answer, _CANDS, _LEAVES)
    assert v["status"] == ebay.SUGGEST_GATED and v["category_id"] is None and needle in v["gate_note"]


def test_a_candidate_that_is_no_longer_a_leaf_is_refused():
    v = cm.judge({"category_id": "33235", "confidence": "高"}, _CANDS, {"79654"})
    assert v["status"] == ebay.SUGGEST_GATED and "不是当前树的叶子" in v["gate_note"]


@pytest.mark.parametrize("answer", [{"category_id": None, "confidence": "低"},
                                    {"category_id": "null"}, {}, "not a dict"])
def test_no_pick_is_recorded_as_no_pick(answer):
    assert cm.judge(answer, _CANDS, _LEAVES)["status"] == ebay.SUGGEST_NO_PICK


def test_no_candidates_means_no_llm_call(monkeypatch):
    monkeypatch.setattr(cm, "ask_llm", lambda *a: pytest.fail("没有候选不该调 LLM"))
    verdict, model = cm.suggest_one(None, {"browse_node_id": "1"}, [], _LEAVES)
    assert verdict["status"] == ebay.SUGGEST_NO_CANDIDATE and model is None


def test_the_prompt_shows_only_ids_and_paths_and_is_stable():
    node = {"browse_node_id": "3736081", "name": "Wall & Tabletop Frames",
            "paths": ["Home & Kitchen > Home Décor"], "titles": ["A frame"]}
    a, b = cm.build_messages(node, _CANDS), cm.build_messages(node, _CANDS)
    assert a == b
    body = json.loads(a[1]["content"])
    assert body["candidates"] == [{"category_id": c["category_id"], "path": c["path"]} for c in _CANDS]
    assert body["amazon_category"]["browse_node_id"] == "3736081"


def test_the_llm_answer_is_cached_by_its_input(monkeypatch):
    store, calls = {}, []
    monkeypatch.setattr(llm_cache, "get", lambda conn, key: store.get(key))
    monkeypatch.setattr(llm_cache, "put", lambda conn, key, resp, purpose: store.__setitem__(key, resp))
    monkeypatch.setattr(cm.llm, "chat_json", lambda messages, **kw: calls.append(kw) or
                        {"category_id": "79654", "confidence": "中", "reason": "r"})
    node = {"browse_node_id": "1", "name": "n", "paths": [], "titles": []}
    first, _ = cm.ask_llm(None, node, _CANDS)
    second, _ = cm.ask_llm(None, node, _CANDS)
    assert first == second and len(calls) == 1
    assert calls[0]["purpose"] == ebay.CATMAP_LLM_PURPOSE


# ── 读方:不连库的部分 ───────────────────────────────────────────────

def test_a_database_failure_propagates_and_is_not_no_mapping(monkeypatch):
    def broken(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr(cm.db, "pg_conn", broken)
    with pytest.raises(OSError):
        cm.category_for("production", "EBAY_US", ["1"])


def test_no_nodes_reads_nothing(monkeypatch):
    monkeypatch.setattr(cm.db, "pg_conn", lambda *a, **k: pytest.fail("不该连库"))
    assert cm.category_for("production", "EBAY_US", []) == {}


# ── 工作流:出建议(假件)──────────────────────────────────────────

class FakeConn:
    def __init__(self):
        self.commits = 0

    def commit(self):
        self.commits += 1


@pytest.fixture
def sug(monkeypatch, official):
    leaves = [n for n in official if n["is_leaf"]]
    f = {"conn": FakeConn(), "saved": [], "llm": [], "api": [], "answer": {},
         "todo": [{"browse_node_id": "3736081", "products": 50, "listable": 3},
                  {"browse_node_id": "553220", "products": 12, "listable": 9}],
         "info": {"3736081": {"browse_node_id": "3736081", "name": "Wall & Tabletop Frames",
                              "paths": ["Home & Kitchen > Home Décor > Photo Albums, Frames & "
                                        "Accessories > Picture Frames > Wall & Tabletop Frames"],
                              "titles": ["Black Picture Frame 8x10"]},
                  "553220": {"browse_node_id": "553220", "name": "Handsaws",
                             "paths": ["Tools & Home Improvement > Power & Hand Tools > Hand Tools"
                                       " > Saws > Handsaws"], "titles": []}},
         "pending_args": [], "apps": [ctx("", app="app1", env=ebay.PRODUCTION)],
         "barred": {}}
    monkeypatch.setenv("EBAY_ENV", "sandbox")
    monkeypatch.setattr(ebay_taxonomy, "current_tree",
                        lambda env, m: {"tree_id": "0", "tree_version": "120"})
    monkeypatch.setattr(cm, "load_leaves", lambda env, m: leaves)

    def pending(env, m, ver, **kw):
        f["pending_args"].append(kw)
        todo = [t for t in f["todo"] if kw["nodes"] is None or t["browse_node_id"] in kw["nodes"]]
        kw["excluded"].update({t["browse_node_id"]: f["barred"][t["browse_node_id"]]
                               for t in todo if t["browse_node_id"] in f["barred"]})
        return [t for t in todo if t["browse_node_id"] not in f["barred"]]

    monkeypatch.setattr(cm, "pending_nodes", pending)
    monkeypatch.setattr(cm, "excluded_roots",
                        lambda ids: {i: f["barred"][i] for i in ids if i in f["barred"]})
    monkeypatch.setattr(cm, "describe_nodes", lambda ids: {i: f["info"][i] for i in ids if i in f["info"]})

    @contextlib.contextmanager
    def conn(*a, **k):
        yield f["conn"]

    monkeypatch.setattr(suggest_wf.db, "pg_conn", conn)

    def ask(c, node, cands):
        f["llm"].append(node["browse_node_id"])
        answer = f["answer"].get(node["browse_node_id"], {"category_id": cands[0]["category_id"],
                                                          "confidence": "中", "reason": "ok"})
        if isinstance(answer, Exception):
            raise answer
        return answer, "model-x"

    monkeypatch.setattr(cm, "ask_llm", ask)
    monkeypatch.setattr(cm, "save_suggestion", lambda conn, env, m, ver, node, stats, verdict, cands,
                        model: f["saved"].append((node["browse_node_id"], verdict, cands)))
    monkeypatch.setattr(ebay_accounts, "configured_apps", lambda: (f["apps"], {}, ""))

    def api(app, tree_id, q):
        f["api"].append(q)
        if isinstance(f.get("api_error"), Exception):
            raise f["api_error"]
        return {"categoryTreeVersion": "120", "categorySuggestions": []}

    monkeypatch.setattr(taxonomy, "get_category_suggestions", api)
    return f


def test_suggest_calls_the_llm_once_per_node_and_saves_each(sug):
    out = suggest_wf.run({})
    assert sorted(sug["llm"]) == ["3736081", "553220"]
    assert [s[0] for s in sug["saved"]] == ["553220", "3736081"]     # 可上架数多的在前
    assert sug["conn"].commits == 2
    assert sug["pending_args"] == [{"limit": ebay.CATMAP_SUGGEST_LIMIT, "nodes": None,
                                    "refresh": False, "excluded": {}}]
    first = out.splitlines()[0]
    assert "2 个节点 → 选出 2" in first
    body = out.split("按可上架商品数排序")[1]
    assert body.index("553220") < body.index("3736081")


def test_suggest_saves_the_candidates_the_llm_saw(sug):
    suggest_wf.run({"nodes": "3736081"})
    node, verdict, cands = sug["saved"][0]
    assert node == "3736081" and verdict["status"] == ebay.SUGGEST_PICKED
    assert "79654" in [c["category_id"] for c in cands]


def test_suggest_never_calls_the_suggestion_api_in_the_sandbox(sug):
    suggest_wf.run({})
    assert sug["api"] == []


def test_suggest_uses_the_suggestion_api_once_per_node_in_production(sug, monkeypatch):
    monkeypatch.setenv("EBAY_ENV", "production")
    suggest_wf.run({})
    assert sorted(sug["api"]) == ["Handsaws", "Wall & Tabletop Frames"]
    sug["api"].clear()
    suggest_wf.run({"api": "0"})
    assert sug["api"] == []


def test_suggest_keeps_going_without_the_api_when_its_quota_runs_out(sug, monkeypatch):
    monkeypatch.setenv("EBAY_ENV", "production")
    sug["api_error"] = _client.EbayQuotaError("今天到上限")
    out = suggest_wf.run({})
    assert len(sug["api"]) == 1 and len(sug["saved"]) == 2          # 第一次撞配额后不再打
    assert "配额用尽" in out


def test_suggest_without_a_usable_app_falls_back_to_local_and_says_so(sug, monkeypatch):
    monkeypatch.setenv("EBAY_ENV", "production")
    sug["apps"] = []
    out = suggest_wf.run({})
    assert sug["api"] == [] and len(sug["saved"]) == 2 and "没有可用应用" in out


def test_suggest_dry_run_calls_nothing_and_writes_nothing(sug, monkeypatch):
    monkeypatch.setenv("EBAY_ENV", "production")
    out = suggest_wf.run({"dry_run": True})
    assert sug["llm"] == [] and sug["saved"] == [] and sug["api"] == []
    assert "[空跑]" in out and "将处理 2 个节点" in out and "将调 LLM 2 次" in out
    assert "将写 2 行建议" in out and "33235 Baby > Nursery Décor > Picture Frames" in out  # 报出本地候选前几名


def test_a_failed_llm_call_leaves_the_old_suggestion_alone(sug):
    sug["answer"]["3736081"] = RuntimeError("LLM 调用连续 3 次失败")
    out = suggest_wf.run({})
    assert [s[0] for s in sug["saved"]] == ["553220"]
    assert out.splitlines()[0].startswith("eBay 类目映射建议 | ⚠ 1 个节点 LLM 失败")


def test_all_llm_calls_failing_fails_the_run(sug):
    sug["answer"] = {n: RuntimeError("down") for n in ("3736081", "553220")}
    with pytest.raises(RuntimeError, match="2 个节点 LLM 失败"):
        suggest_wf.run({})


def test_a_gated_pick_is_saved_as_gated(sug):
    sug["answer"]["553220"] = {"category_id": "11450", "confidence": "高"}
    out = suggest_wf.run({"nodes": "553220"})
    assert sug["saved"][0][1]["status"] == ebay.SUGGEST_GATED and "机器闸拦下" in out


@pytest.mark.parametrize("params,needle", [
    ({"nodes": ""}, "是空的"), ({"limit": " "}, "是空的"), ({"nodes": "1,,2"}, "空项"),
    ({"nodes": "1", "limit": "5"}, "不混用"), ({"limit": "0"}, "正整数"),
])
def test_suggest_rejects_empty_or_mixed_scope_parameters(sug, params, needle):
    with pytest.raises(RuntimeError, match=needle):
        suggest_wf.run(params)
    assert sug["llm"] == []


def test_named_nodes_we_do_not_know_are_called_out(sug):
    out = suggest_wf.run({"nodes": "553220,999"})
    assert sug["llm"] == ["553220"] and "1 个点名节点不认识" in out.splitlines()[0]


def test_nodes_under_an_excluded_amazon_root_get_no_suggestion_and_no_llm_call(sug):
    """所有者 2026-12-11:Books 等九个根类目不上 eBay —— 不为它们花钱出建议,摘要里点名。"""
    sug["barred"] = {"553220": "Books", "9999": "Kindle Store"}
    text = suggest_wf.run({"nodes": "3736081,553220,9999"})
    assert sug["llm"] == ["3736081"] and [s[0] for s in sug["saved"]] == ["3736081"]
    assert "跳过 2 个根类目不上 eBay 的节点" in text.splitlines()[0]
    assert "553220:Books" in text and "9999:Kindle Store" in text
    assert "不认识" not in text                                 # 被排除的不再报成「不认识」


def test_suggest_needs_a_tree_first(sug, monkeypatch):
    monkeypatch.setattr(ebay_taxonomy, "current_tree", lambda env, m: None)
    with pytest.raises(RuntimeError, match="先跑 ebay_taxonomy_sync"):
        suggest_wf.run({})


# ── 工作流:放行(假件)────────────────────────────────────────────

@pytest.fixture
def pro(monkeypatch):
    f = {"plan_args": [], "promoted": [], "refused": {},
         "plan": [{"node": "3736081", "category_id": "79654", "category_path": "H > D > Frames",
                   "confidence": "中", "old": None, "source": ebay.MAP_SRC_SUGGESTION,
                   "suggested_category_id": "79654", "suggested_confidence": "高",
                   "model": "m", "unchanged": False}]}
    monkeypatch.setenv("EBAY_ENV", "sandbox")
    monkeypatch.setattr(cm, "plan_promotion", lambda env, m, nodes, conf, category: f["plan_args"].append(
        (nodes, conf, category)) or (f["plan"], f["refused"], "120"))
    monkeypatch.setattr(cm, "promote", lambda env, m, plan, ver, wf: f["promoted"].append(
        (plan, ver, wf)) or {"approved": len(plan), "retired": 0, "unchanged": 0})
    return f


@pytest.mark.parametrize("params,needle", [
    ({}, "逐条点名"), ({"nodes": " "}, "是空的"), ({"nodes": "1,"}, "空项"),
    ({"nodes": "1", "as": ""}, "是空的"), ({"nodes": "1", "as": "很高"}, "只能是"),
    ({"nodes": "1,2", "category": "79654"}, "恰好一个节点"), ({"nodes": "1", "category": ""}, "是空的"),
])
def test_promote_rejects_bad_parameters_before_reading_anything(pro, params, needle):
    with pytest.raises(RuntimeError, match=needle):
        promote_wf.run({**params, "execute": True})
    assert pro["plan_args"] == [] and pro["promoted"] == []


def test_promote_defaults_to_medium(pro):
    out = promote_wf.run({"nodes": "3736081", "execute": True})
    assert pro["plan_args"] == [(["3736081"], "中", None)]
    assert pro["promoted"][0][2] == "ebay_catmap_promote"
    assert "放行 1 个节点为「中」" in out and "不会被上架" in out


def test_promote_dry_run_writes_nothing_but_says_what_it_would_write(pro):
    out = promote_wf.run({"nodes": "3736081", "as": "高", "execute": False, "dry_run": True})
    assert pro["promoted"] == []
    assert "[空跑]" in out and "将放行 1 个节点为「高」" in out and "3736081:原无 → 79654" in out


def test_promote_without_execute_is_a_dry_run(pro):
    promote_wf.run({"nodes": "3736081"})
    assert pro["promoted"] == []


def test_one_refused_node_stops_the_whole_batch(pro):
    pro["refused"] = {"553220": "类目 1 不是叶子(A > B)"}
    with pytest.raises(RuntimeError) as e:
        promote_wf.run({"nodes": "3736081,553220", "as": "高", "execute": True})
    assert pro["promoted"] == [] and "整批不写" in str(e.value) and "553220:类目 1 不是叶子" in str(e.value)


def test_promote_passes_a_manual_category_through(pro):
    promote_wf.run({"nodes": "3736081", "category": "33235", "as": "高", "execute": True})
    assert pro["plan_args"] == [(["3736081"], "高", "33235")]


# ── 沙箱 PG ──────────────────────────────────────────────────────────

_PG_HOST, _PG_PORT = "127.0.0.1", 55432
_DSN = os.environ.get(
    "WALMART_TEST_PG_DSN",
    f"host={_PG_HOST} port={_PG_PORT} user=postgres dbname=walmart_data")


def _pg_up() -> bool:
    try:
        with socket.create_connection((_PG_HOST, _PG_PORT), timeout=1):
            return True
    except OSError:
        return False


needs_pg = pytest.mark.skipif(not _pg_up(), reason=f"沙箱 PG {_PG_HOST}:{_PG_PORT} 未启动")

# 一小棵树:H(非叶)> F 是叶子;B 是叶子;N(非叶)> X 是叶子。
_TREE = [("H", "Home", None, False, "Home"), ("F", "Frames", "H", True, "Home > Frames"),
         ("B", "Baby Frames", None, True, "Baby Frames"), ("N", "Nursery", None, False, "Nursery"),
         ("X", "Wall", "N", True, "Nursery > Wall")]


@pytest.fixture
def pg(monkeypatch):
    """用一个只属于本用例的环境名与节点前缀隔离数据,用完删掉。"""
    import psycopg
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    env, tag = f"t_{uuid.uuid4().hex[:10]}", uuid.uuid4().hex[:8]
    nid = lambda s: f"{tag}{s}"                      # noqa: E731
    with psycopg.connect(_DSN) as conn:
        conn.execute(f"INSERT INTO {ebay.CATEGORY_TREES_TABLE} (env, marketplace_id, tree_id, "
                     "tree_version, node_count, leaf_count) VALUES (%s, 'EBAY_US', '0', '120', 5, 3)",
                     (env,))
        for cid, name, parent, leaf, path in _TREE:
            conn.execute(f"INSERT INTO {ebay.CATEGORIES_TABLE} (env, marketplace_id, category_id, "
                         "name, parent_id, level, is_leaf, path, tree_version) "
                         "VALUES (%s, 'EBAY_US', %s, %s, %s, 1, %s, %s, '120')",
                         (env, cid, name, parent, leaf, path))
        conn.execute("INSERT INTO audit.amazon_taxonomy (node_id, name, path) VALUES (%s, %s, %s)",
                     (nid("1"), "Wall & Tabletop Frames", "Home & Kitchen > Picture Frames > "
                                                          "Wall & Tabletop Frames"))
        for i, (node, status) in enumerate([("1", "approved"), ("1", "approved"), ("1", "pending"),
                                            ("2", "approved")]):
            conn.execute("INSERT INTO catalog.products (marketplace, asin, title, browse_node_id, "
                         "audit_status, amazon_category) VALUES ('US', %s, %s, %s, %s, %s)",
                         (f"Z{tag}{i}", f"Frame {i}", nid(node), status, "Home & Kitchen > Baby > Frames 2"))
    yield {"env": env, "nid": nid, "tag": tag}
    with psycopg.connect(_DSN) as conn:
        for table in (ebay.CATEGORY_TREES_TABLE, ebay.CATEGORIES_TABLE,
                      ebay.CATEGORY_MAP_TABLE, ebay.CATEGORY_MAP_SUGGESTIONS_TABLE):
            conn.execute(f"DELETE FROM {table} WHERE env = %s", (env,))
        conn.execute("DELETE FROM catalog.products WHERE asin LIKE %s", (f"Z{tag}%",))
        conn.execute("DELETE FROM audit.amazon_taxonomy WHERE node_id LIKE %s", (f"{tag}%",))


def _suggest(pg, node, cid, conf="高", status=ebay.SUGGEST_PICKED):
    import psycopg
    verdict = {"status": status, "category_id": cid, "confidence": conf if cid else None,
               "reason": "r", "gate_note": None}
    with psycopg.connect(_DSN) as conn:
        cm.save_suggestion(conn, pg["env"], "EBAY_US", "120",
                           {"browse_node_id": node, "name": "n", "paths": ["a > b"], "titles": ["t"]},
                           {"products": 3, "listable": 2}, verdict,
                           [{"category_id": cid or "F", "path": "Home > Frames", "source": "local"}],
                           "model-x")


def _map_rows(pg):
    import psycopg
    with psycopg.connect(_DSN) as conn:
        return conn.execute(
            f"SELECT browse_node_id, category_id, confidence, status, source FROM {ebay.CATEGORY_MAP_TABLE} "
            "WHERE env = %s ORDER BY id", (pg["env"],)).fetchall()


def _promote(pg, nodes, conf, category=None):
    plan, refused, ver = cm.plan_promotion(pg["env"], "EBAY_US", nodes, conf, category)
    assert refused == {}
    return cm.promote(pg["env"], "EBAY_US", plan, ver, "ebay_catmap_promote")


@needs_pg
def test_pg_only_approved_high_leaf_mappings_reach_the_listing_chain(pg):
    n1, n2 = pg["nid"]("1"), pg["nid"]("2")
    _suggest(pg, n1, "F")
    _suggest(pg, n2, "X")
    assert cm.category_for(pg["env"], "EBAY_US", [n1, n2]) == {}            # 只有建议,没放行
    _promote(pg, [n1, n2], "中")
    assert cm.category_for(pg["env"], "EBAY_US", [n1, n2]) == {}            # 中不上架
    assert cm.category_verdicts(pg["env"], "EBAY_US", [n1, n2, "none"]) == {
        n1: (ebay.CATMAP_NOT_HIGH, "F"), n2: (ebay.CATMAP_NOT_HIGH, "X"),
        "none": (ebay.CATMAP_NONE, None)}
    _promote(pg, [n1], "高")
    assert cm.category_for(pg["env"], "EBAY_US", [n1, n2, "none"]) == {n1: "F"}


@needs_pg
def test_pg_re_promoting_retires_the_old_row_in_the_same_go(pg):
    n1 = pg["nid"]("1")
    _suggest(pg, n1, "F")
    _promote(pg, [n1], "中")
    out = _promote(pg, [n1], "高", category="B")
    assert out == {"approved": 1, "retired": 1, "unchanged": 0}
    assert _map_rows(pg) == [(n1, "F", "中", "retired", "suggestion"), (n1, "B", "高", "approved", "manual")]
    again = _promote(pg, [n1], "高", category="B")                         # 完全相同:不动
    assert again == {"approved": 0, "retired": 0, "unchanged": 1} and len(_map_rows(pg)) == 2


@needs_pg
def test_pg_a_target_that_stopped_being_a_leaf_is_not_used(pg):
    import psycopg
    n1 = pg["nid"]("1")
    _suggest(pg, n1, "F")
    _promote(pg, [n1], "高")
    with psycopg.connect(_DSN) as conn:
        conn.execute(f"UPDATE {ebay.CATEGORIES_TABLE} SET is_leaf = false WHERE env = %s AND "
                     "category_id = 'F'", (pg["env"],))
    assert cm.category_verdicts(pg["env"], "EBAY_US", [n1]) == {n1: (ebay.CATMAP_NOT_LEAF, "F")}
    with psycopg.connect(_DSN) as conn:                                    # 换版后整个没了
        conn.execute(f"DELETE FROM {ebay.CATEGORIES_TABLE} WHERE env = %s AND category_id = 'F'",
                     (pg["env"],))
    assert cm.category_verdicts(pg["env"], "EBAY_US", [n1]) == {n1: (ebay.CATMAP_NOT_LEAF, "F")}
    assert cm.category_for(pg["env"], "EBAY_US", [n1]) == {}


@needs_pg
def test_pg_reading_without_a_tree_is_an_error_not_no_mapping(pg):
    with pytest.raises(RuntimeError, match="没有"):
        cm.category_for(f"{pg['env']}_none", "EBAY_US", ["1"])


@needs_pg
def test_pg_promotion_gates(pg):
    n1, n2 = pg["nid"]("1"), pg["nid"]("2")
    _suggest(pg, n2, None, status=ebay.SUGGEST_NO_PICK)
    _plan, refused, _v = cm.plan_promotion(pg["env"], "EBAY_US", [n1, n2, "ghost"], "高")
    assert "还没有建议" in refused[n1]
    assert "建议没选出类目(状态 no_pick)" in refused[n2]
    assert "不认识的亚马逊节点" in refused["ghost"]
    _plan, refused, _v = cm.plan_promotion(pg["env"], "EBAY_US", [n1], "高", category="H")
    assert "不是叶子" in refused[n1]
    _plan, refused, _v = cm.plan_promotion(pg["env"], "EBAY_US", [n1], "高", category="999")
    assert "不在当前类目树" in refused[n1]
    with pytest.raises(ValueError, match="恰好一个节点"):
        cm.plan_promotion(pg["env"], "EBAY_US", [n1, n2], "高", category="F")


@needs_pg
def test_pg_a_mapping_changed_after_planning_is_not_overwritten(pg):
    n1 = pg["nid"]("1")
    _suggest(pg, n1, "F")
    plan, _r, ver = cm.plan_promotion(pg["env"], "EBAY_US", [n1], "高")
    _promote(pg, [n1], "中")                                               # 计划之后别人先放行了
    with pytest.raises(RuntimeError, match="被改过"):
        cm.promote(pg["env"], "EBAY_US", plan, ver, "ebay_catmap_promote")
    assert [r[2] for r in _map_rows(pg)] == ["中"]


@needs_pg
def test_pg_two_approved_rows_for_one_node_cannot_exist(pg):
    import psycopg
    ins = (f"INSERT INTO {ebay.CATEGORY_MAP_TABLE} (env, marketplace_id, browse_node_id, category_id, "
           "confidence, tree_version, source) VALUES (%s, 'EBAY_US', 'n', %s, '高', '120', 'manual')")
    with psycopg.connect(_DSN) as conn:
        conn.execute(ins, (pg["env"], "F"))
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(ins, (pg["env"], "B"))


@needs_pg
def test_pg_pending_nodes_are_ours_unmapped_and_not_yet_suggested(pg):
    n1, n2 = pg["nid"]("1"), pg["nid"]("2")
    got = cm.pending_nodes(pg["env"], "EBAY_US", "120", limit=1000, nodes=[n1, n2, "ghost"])
    assert {g["browse_node_id"]: (g["products"], g["listable"]) for g in got} == {n1: (3, 2), n2: (1, 1)}
    _suggest(pg, n1, "F")
    fresh = {g["browse_node_id"] for g in cm.pending_nodes(pg["env"], "EBAY_US", "120", limit=100000)}
    assert n2 in fresh and n1 not in fresh                                 # 当前版本出过建议的跳过
    again = {g["browse_node_id"] for g in cm.pending_nodes(pg["env"], "EBAY_US", "120", limit=100000,
                                                           refresh=True)}
    assert n1 in again
    _promote(pg, [n1], "低")
    after = {g["browse_node_id"] for g in cm.pending_nodes(pg["env"], "EBAY_US", "121", limit=100000)}
    assert n1 not in after and n2 in after                                 # 已放行的不再出


@needs_pg
def test_pg_describe_nodes_prefers_the_taxonomy_then_the_breadcrumb(pg):
    n1, n2 = pg["nid"]("1"), pg["nid"]("2")
    info = cm.describe_nodes([n1, n2, "ghost"], titles=2)
    assert info[n1]["name"] == "Wall & Tabletop Frames"
    assert info[n1]["paths"] == ["Home & Kitchen > Picture Frames > Wall & Tabletop Frames"]
    assert info[n1]["titles"] == ["Frame 0", "Frame 1"]                   # 审核通过的在前
    assert info[n2]["name"] == "Frames 2" and info[n2]["paths"] == ["Home & Kitchen > Baby > Frames 2"]
    assert "ghost" not in info


@needs_pg
def test_pg_a_suggestion_row_is_overwritten_by_the_latest(pg):
    import psycopg
    n1 = pg["nid"]("1")
    _suggest(pg, n1, "F")
    _suggest(pg, n1, None, status=ebay.SUGGEST_NO_PICK)
    with psycopg.connect(_DSN) as conn:
        rows = conn.execute(f"SELECT status, category_id, candidates FROM "
                            f"{ebay.CATEGORY_MAP_SUGGESTIONS_TABLE} WHERE env = %s", (pg["env"],)).fetchall()
    assert len(rows) == 1 and rows[0][0] == ebay.SUGGEST_NO_PICK and rows[0][1] is None
    assert rows[0][2][0]["source"] == "local"                             # 候选原样留存


# ── 用所有者给的亚马逊全量类目实测(夹具是抽样,原件 41MB 不进仓库)────────

_FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def _eval_rows():
    with open(os.path.join(_FIXTURES, "ebay_catmap_eval.tsv"), encoding="utf-8") as f:
        lines = [l.rstrip("\n") for l in f if not l.startswith("#")]
    header, *rows = [l.split("\t") for l in lines if l]
    assert header == ["browse_node_id", "amazon_path", "acceptable"]
    return [(nid, path, {x for x in ok.split(",") if x}) for nid, path, ok in rows]


def test_the_amazon_sample_covers_every_root_and_names_its_source():
    with open(os.path.join(_FIXTURES, "amazon_leaves_sample.json"), encoding="utf-8") as f:
        sample = json.load(f)
    meta = sample["meta"]
    assert meta["source_file"] == "amazon_taxonomy_reconciled_20260814.json"
    assert meta["source_sha256_16"] == "856e1070d5d04b47"
    roots = {r["L1 根类目"] for r in sample["leaves"]}
    assert len(roots) == 34 and meta["rows"] == len(sample["leaves"]) >= 250
    ids = {r["browse_node_id"] for r in sample["leaves"]}
    assert {nid for nid, _p, _ok in _eval_rows()} <= ids


def test_every_excluded_root_is_spelled_as_the_amazon_taxonomy_spells_it():
    """名单写错一个字,那个根就静默地没被排除:拿所有者给的亚马逊类目文件的抽样对表。"""
    with open(os.path.join(_FIXTURES, "amazon_leaves_sample.json"), encoding="utf-8") as f:
        roots = {r["L1 根类目"] for r in json.load(f)["leaves"]}
    assert ebay.CATMAP_EXCLUDED_ROOTS <= roots, ebay.CATMAP_EXCLUDED_ROOTS - roots
    assert len(ebay.CATMAP_EXCLUDED_ROOTS) == 9
    assert {"Books", "Software", "Movies & TV", "CDs & Vinyl"} <= ebay.CATMAP_EXCLUDED_ROOTS


def test_retrieval_hit_rate_on_the_hand_judged_sample(index):
    """2026-12-10 人工判定的 114 个分层抽样节点:候选里有合理 eBay 叶子的个数。

    调优前(只取主检索前 10,无兜底候选、无打折、无合成词)102/114;下限按调优后的
    实测值设,掉下来说明检索改坏了,不是放宽下限的理由。
    """
    rows = _eval_rows()
    hit_all = hit_10 = 0
    for _nid, path, ok in rows:
        ids = [c["category_id"] for c in cm.local_candidates(index, path.split(" > ")[-1], [path], [])]
        hit_all += bool(ok & set(ids))
        hit_10 += bool(ok & set(ids[:10]))
    assert len(rows) == 114
    assert hit_all >= 109 and hit_10 >= 105, (hit_all, hit_10)


@pytest.mark.parametrize("name,path,want", [
    ("Showerheads", "Home & Kitchen > Bath > Bathroom Accessories > Showerheads", "71282"),
    ("Doormats", "Patio, Lawn & Garden > Outdoor Décor > Doormats", "20573"),
    ("Flagpole Hardware", "Patio, Lawn & Garden > Outdoor Décor > Flagpole Hardware", "43536"),
])
def test_compound_words_meet_their_split_spelling(index, name, path, want):
    assert want in [c["category_id"] for c in cm.local_candidates(index, name, [path], [])]


def test_the_kids_mirror_subtree_does_not_win_adult_home_goods(index):
    """eBay 的「Kids & Teens at Home」镜像子树不打折时会抢走成人家居商品。"""
    cands = cm.local_candidates(index, "Throw Pillow Covers",
                                ["Home & Kitchen > Bedding > Decorative Pillows, Inserts & Covers"
                                 " > Throw Pillow Covers"], [])
    assert not cands[0]["path"].startswith("Home & Garden > Kids & Teens at Home")
    kids = cm.local_candidates(index, "Kids' Throw Pillows",
                               ["Home & Kitchen > Kids' Home Store > Kids' Throw Pillows"], [])
    assert any("Kids & Teens at Home" in c["path"] for c in kids[:5])


def test_a_named_root_is_not_demoted(index):
    """亚马逊「Collectible Coins」点到 eBay「Coins & Paper Money」时不打折。"""
    cands = cm.local_candidates(index, "Coin Sets", ["Collectible Coins > Coin Sets"], [])
    assert any(c["path"].startswith("Coins & Paper Money") for c in cands[:5])


def test_the_full_offline_mapping_is_owner_approved_and_points_at_leaves(official):
    """docs/ebay_catmap_full.tsv:所有者认可过的全量映射(文件头要说清谁认可的、怎么装进放行表、
    钉的是什么);每个 eBay id 在官方结构里是叶子,路径一致;一个亚马逊叶子一行。
    数据内容与钉住的哈希是否一致,由 tests/test_ebay_catmap_file.py 核。"""
    path = os.path.join(os.path.dirname(__file__), "..", "docs", "ebay_catmap_full.tsv")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    head = [l for l in text.splitlines() if l.startswith("#")]
    assert any("所有者 2026-12-15 已人工核对并认可" in l and "ebay_catmap_promote_file" in l
               for l in head)
    assert any("中和低也算数" in l for l in head) and any("APPROVED_CATMAP_SHA256" in l for l in head)
    assert any("US_New_Structure_Jun2026.csv" in l for l in head)
    assert any("装没装是各环境数据库里的事实" in l for l in head)     # 文件自己不声称装没装
    header, *rows = [l.split("\t") for l in text.splitlines() if l and not l.startswith("#")]
    assert header == ["browse_node_id", "亚马逊完整路径", "亚马逊页面全称", "亚马逊全称中文", "产品样本数",
                      "eBay类目id", "eBay类目完整路径", "eBay类目中文", "置信度", "提示", "理由"]
    by_id = {n["category_id"]: n for n in official}
    assert len(rows) == 15776                                   # 排除九个根类目后的全部亚马逊叶子
    assert len({r[0] for r in rows}) == len(rows)               # 一个叶子只出现一次
    seen = set()
    for r in rows:
        assert len(r) == 11, r[:2]
        assert r[1].split(" > ")[0] not in ebay.CATMAP_EXCLUDED_ROOTS, r[:2]   # 不含被排除的根
        assert r[2] and r[3] and r[4].isdigit(), r[:2]          # 全称、中文、样本数都在
        if r[8] == "无合适候选":
            assert r[5] == "" and r[6] == "" and r[7] == "" and r[10], r[:2]
        else:
            assert r[8] in ("高", "中", "低") and r[10], r[:2]
            assert by_id[r[5]]["is_leaf"] and by_id[r[5]]["path"] == r[6], r[:2]
            assert r[7], r[:2]
        seen.add(r[8])
    assert seen == {"高", "中", "低", "无合适候选"}


# ── 不上 eBay 的亚马逊根类目(所有者 2026-12-11)────────────────────────

@pytest.fixture
def roots(pg):
    """在 pg 夹具上再放几个节点:各挂在不同的根下。用完随 pg 的清理一起删(同一个前缀)。"""
    import psycopg
    nid = pg["nid"]
    with psycopg.connect(_DSN) as conn:
        for key, name, root in (("B1", "Mystery Novels", "Books"), ("K1", "Kindle eBooks", "Kindle Store"),
                                ("MIX", "Calendars", "Books"), ("H1", "Vases", "Home & Kitchen")):
            conn.execute("INSERT INTO audit.amazon_taxonomy (node_id, name, path, root_name) "
                         "VALUES (%s, %s, %s, %s)", (nid(key), name, f"{root} > {name}", root))
        # MIX 这个节点还挂在一个没被排除的根下(亚马逊类目是 DAG)
        conn.execute("INSERT INTO audit.amazon_node_paths (node_id, parent_node_id, full_path, "
                     "root_name) VALUES (%s, '', %s, %s)",
                     (nid("MIX"), "Office Products > Calendars", "Office Products"))
        for i, (key, crumb) in enumerate((("B1", "Books > Mystery"), ("B1", "Books > Mystery"),
                                          ("B1", "Books > Mystery"), ("B1", "Books > Mystery"),
                                          ("BC", " cds & vinyl > Pop"), ("H1", "Home & Kitchen > Vases"),
                                          ("MIX", "Office Products > Calendars"))):
            conn.execute("INSERT INTO catalog.products (marketplace, asin, title, browse_node_id, "
                         "audit_status, amazon_category) VALUES ('US', %s, 't', %s, 'approved', %s)",
                         (f"Z{pg['tag']}R{i}", nid(key), crumb))
    yield pg
    with psycopg.connect(_DSN) as conn:
        conn.execute("DELETE FROM audit.amazon_node_paths WHERE node_id LIKE %s", (f"{pg['tag']}%",))


@needs_pg
def test_pg_a_node_is_excluded_only_when_every_root_it_hangs_under_is_excluded(roots):
    nid = roots["nid"]
    got = cm.excluded_roots([nid("B1"), nid("K1"), nid("MIX"), nid("H1"), nid("BC"), nid("1"),
                             "ghost", "", None])
    assert got == {nid("B1"): "Books", nid("K1"): "Kindle Store",
                   nid("BC"): "CDs & Vinyl"}                    # 主档里没有的:看产品面包屑的第一段
    assert nid("MIX") not in got                                # 还挂在 Office Products 下:不一刀切
    assert cm.excluded_roots([]) == {}


@needs_pg
def test_pg_excluded_nodes_are_skipped_without_using_up_the_limit(roots):
    """Books 节点产品最多、排在最前;不跳过的话 limit=1 永远只看到它,而它永远不会有映射。"""
    nid = roots["nid"]
    ours = [nid(k) for k in ("B1", "BC", "H1", "MIX", "1", "2")]
    skipped: dict = {}
    got = cm.pending_nodes(roots["env"], "EBAY_US", "120", limit=1000, nodes=ours, excluded=skipped)
    assert [g["browse_node_id"] for g in got][0] != nid("B1")
    assert {g["browse_node_id"] for g in got} == {nid("H1"), nid("MIX"), nid("1"), nid("2")}
    assert skipped == {nid("B1"): "Books", nid("BC"): "CDs & Vinyl"}
    top = cm.pending_nodes(roots["env"], "EBAY_US", "120", limit=1, nodes=ours)
    assert [g["browse_node_id"] for g in top] == [nid("1")]     # 产品数最多的、没被排除的那个


@needs_pg
def test_pg_an_excluded_node_cannot_be_promoted_or_listed_even_with_an_old_mapping(roots):
    import psycopg
    nid, env = roots["nid"], roots["env"]
    plan, refused, _ver = cm.plan_promotion(env, "EBAY_US", [nid("B1"), nid("H1")], "高", None)
    assert refused == {nid("B1"): "亚马逊根类目「Books」不上 eBay(所有者 2026-12-11)",
                       nid("H1"): "还没有建议,也没用 category= 指定"}
    assert plan == []
    # 名单生效之前留下的已放行映射:照样不可用
    with psycopg.connect(_DSN) as conn:
        for key in ("B1", "H1"):
            conn.execute(f"INSERT INTO {ebay.CATEGORY_MAP_TABLE} (env, marketplace_id, "
                         "browse_node_id, category_id, confidence, status, source, tree_version) "
                         "VALUES (%s, 'EBAY_US', %s, 'F', '高', %s, %s, '120')",
                         (env, nid(key), ebay.MAP_APPROVED, ebay.MAP_SRC_MANUAL))
    verdicts = cm.category_verdicts(env, "EBAY_US", [nid("B1"), nid("H1"), nid("K1")])
    assert verdicts[nid("B1")] == (ebay.CATMAP_EXCLUDED, None)
    assert verdicts[nid("K1")] == (ebay.CATMAP_EXCLUDED, None)
    assert verdicts[nid("H1")] == (ebay.CATMAP_OK, "F")
    assert cm.category_for(env, "EBAY_US", [nid("B1"), nid("H1")]) == {nid("H1"): "F"}
