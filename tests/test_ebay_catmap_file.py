"""把所有者认可的全量类目映射文件装进放行表:services/ebay_catmap 的读文件与计划,
workflows/ebay_catmap_promote_file(设计 §一 D7 / D20、§八)。

读文件与守门是纯检查(任何环境都跑);计划、写入、工作流在沙箱 PG 上对真表跑 —— 冲突怎么
判、事务里再核一遍什么,只有真库能验。用的是一份几行的小文件夹具(自带哈希),真文件
只核对内容哈希与行数。
"""

import csv
import inspect
import os
import pathlib
import re
import socket
import uuid

import pytest

from registry import ebay
from services import ebay_catmap as cm
from workflows import ebay_catmap_promote, ebay_catmap_promote_file as wf

_ROOT = pathlib.Path(__file__).resolve().parent.parent
HEAD = "# 说明文字,不算数据\n# 第二行说明\n"


def tsv(rows, head=HEAD) -> str:
    """一份小映射文件的全文。rows:(节点, 亚马逊路径, eBay 类目 id, eBay 路径, 档)。"""
    lines = ["\t".join(ebay.CATMAP_FILE_COLUMNS)]
    for node, amazon_path, cid, cpath, label in rows:
        lines.append("\t".join([node, amazon_path, "Page Name", "中文名", "3", cid, cpath,
                                "中文类目" if cid else "", label, "", "理由"]))
    return head + "\n".join(lines) + "\n"


def approved_from(tmp_path, rows, head=HEAD) -> dict:
    path = tmp_path / "map.tsv"
    text = tsv(rows, head)
    path.write_text(text, encoding="utf-8")
    return cm.read_approved_file(path, sha256=cm.content_sha256(text))


# ── 真文件:内容钉住 ─────────────────────────────────────────────────

def test_the_committed_file_is_exactly_the_content_the_owner_approved():
    """认可的是内容。文件的数据段被改过一个字节,这里先红(而不是到所有者机器上才拒跑)。"""
    text = ebay.approved_catmap_file().read_text(encoding="utf-8")
    assert cm.content_sha256(text) == ebay.APPROVED_CATMAP_SHA256
    approved = cm.read_approved_file()
    assert len(approved["rows"]) == ebay.APPROVED_CATMAP_ROWS == 15776
    assert sum(1 for r in approved["rows"] if r["category_id"]) == ebay.APPROVED_CATMAP_MAPPED == 15765
    labels = {r["label"] for r in approved["rows"]}
    assert labels == {*ebay.CONFIDENCES, ebay.CATMAP_FILE_NO_PICK}
    assert ebay.APPROVED_CATMAP_WORDS == ("我已查看你给我的类目映射,我认可这份映射", "中和低也算数")
    assert ebay.CATMAP_FILE_MAX_MISS_SHARE == 0.2


def test_the_pin_covers_the_data_and_not_the_comments(tmp_path):
    rows = [("n1", "Home & Kitchen > Frames", "F", "Home > Frames", "高")]
    a, b = tsv(rows), tsv(rows, head="# 说明改了,数据没动\n")
    assert cm.content_sha256(a) == cm.content_sha256(b)
    changed = tsv([("n1", "Home & Kitchen > Frames", "B", "Home > Frames", "高")])
    assert cm.content_sha256(changed) != cm.content_sha256(a)


def test_a_file_whose_data_differs_from_the_pin_is_refused_whole(tmp_path):
    path = tmp_path / "map.tsv"
    text = ebay.approved_catmap_file().read_text(encoding="utf-8")
    path.write_text(text.replace("\t高\t", "\t低\t", 1), encoding="utf-8")     # 只动一个格子
    with pytest.raises(RuntimeError, match="与所有者认可的那一版对不上"):
        cm.read_approved_file(path)
    path.write_text("# 只改说明\n" + text, encoding="utf-8")
    assert len(cm.read_approved_file(path)["rows"]) == ebay.APPROVED_CATMAP_ROWS


@pytest.mark.parametrize("rows,match", [
    ([("n1", "A > B", "F", "Home > Frames", "高"), ("n1", "A > C", "B", "Baby", "中")], "重复"),
    ([("n1", "A > B", "", "", "高")], "读不懂"),
    ([("n1", "A > B", "F", "Home > Frames", "很高")], "读不懂"),
    ([("n1", "A > B", "F", "Home > Frames", ebay.CATMAP_FILE_NO_PICK)], "却带着类目"),
    ([("", "A > B", "F", "Home > Frames", "高")], "空的或重复"),
])
def test_a_malformed_row_refuses_the_whole_file(tmp_path, rows, match):
    with pytest.raises(RuntimeError, match=match):
        approved_from(tmp_path, rows)


def test_the_workflow_cannot_be_pointed_at_another_file_or_hash():
    """认可绑定在那一份内容上:工作流不提供「换个文件」「换个哈希」的口子。"""
    src = inspect.getsource(wf)
    assert "read_approved_file()" in src and "sha" not in inspect.signature(wf.run).parameters
    assert not re.search(r'_named\(params, "(file|path|sha\w*)"\)', src)
    assert wf.WORKFLOW == pathlib.Path(wf.__file__).stem       # 放行行的 approved_run 靠这个名字查
    assert wf.DANGEROUS is True and wf.NAME != ebay_catmap_promote.NAME


def test_there_is_one_write_path_into_the_approval_table():
    """两个入口、一条写路径:放行表的 INSERT / UPDATE 只在 services/ebay_catmap.promote 里。"""
    writes = re.compile(r"(INSERT\s+INTO|UPDATE)\s+\{ebay\.CATEGORY_MAP_TABLE\}")
    hits = {}
    for path in [*(_ROOT / "services").glob("ebay_*.py"), *(_ROOT / "workflows").glob("ebay_*.py"),
                 *(_ROOT / "api" / "ebay").glob("*.py")]:
        found = writes.findall(path.read_text(encoding="utf-8"))
        if found:
            hits[path.name] = len(found)
    assert hits == {"ebay_catmap.py": 2}                       # _SQL_RETIRE 与 _SQL_APPROVE
    src = inspect.getsource(cm)
    assert src.count("cur.execute(_SQL_APPROVE,") == 1 and src.count("cur.execute(_SQL_RETIRE,") == 1
    assert "_SQL_APPROVE" in inspect.getsource(cm.promote)
    assert "SUGGESTIONS" not in inspect.getsource(cm.plan_file_promotion)   # 不读也不写建议表


@pytest.mark.parametrize("params,match", [
    ({"nodes": " "}, "参数 nodes 是空的"),
    ({"nodes": "a,,b"}, "nodes 里有空项"),
    ({"overwrite": "1"}, "overwrite 只能和 -p nodes= 一起用"),
    ({"nodes": "a", "overwrite": ""}, "参数 overwrite 是空的"),
    ({"nodes": "a", "overwrite": "yes"}, "overwrite 只认 overwrite=1"),
    ({"nodes": "a", "overwrite": "0"}, "overwrite 只认 overwrite=1"),
    ({"path_changed": "true"}, "path_changed 只认 path_changed=1"),
])
def test_bad_parameters_refuse_before_anything_is_read(monkeypatch, params, match):
    monkeypatch.setattr(wf.ebay_catmap, "read_approved_file",
                        lambda *a, **k: pytest.fail("参数不对就不该读文件"))
    with pytest.raises(RuntimeError, match=match):
        wf.run({**params, "execute": True})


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

# 一棵小树:F、B、X 是叶子,H、N 不是。
_TREE = [("H", "Home", None, False, "Home"), ("F", "Frames", "H", True, "Home > Frames"),
         ("B", "Baby Frames", None, True, "Baby Frames"), ("N", "Nursery", None, False, "Nursery"),
         ("X", "Wall", "N", True, "Nursery > Wall")]


def _db(sql, *params):
    import psycopg
    with psycopg.connect(_DSN) as c:
        cur = c.execute(sql, params)
        return cur.fetchall() if cur.description else None


@pytest.fixture
def pg(monkeypatch, tmp_path):
    """独立环境名里的一棵小树 + 一份八行的小映射文件;用完删掉。"""
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    env, tag = f"t_{uuid.uuid4().hex[:10]}", uuid.uuid4().hex[:8]
    nid = lambda s: f"{tag}{s}"                      # noqa: E731
    _db(f"INSERT INTO {ebay.CATEGORY_TREES_TABLE} (env, marketplace_id, tree_id, tree_version, "
        "node_count, leaf_count) VALUES (%s, 'EBAY_US', '0', '120', 5, 3)", env)
    for cid, name, parent, leaf, path in _TREE:
        _db(f"INSERT INTO {ebay.CATEGORIES_TABLE} (env, marketplace_id, category_id, name, "
            "parent_id, level, is_leaf, path, tree_version) VALUES (%s, 'EBAY_US', %s, %s, %s, 1, "
            "%s, %s, '120')", env, cid, name, parent, leaf, path)
    rows = [
        (nid("1"), "Home & Kitchen > Frames", "F", "Home > Frames", "高"),
        (nid("2"), "Baby Products > Wall Decor", "X", "Nursery > Wall", "中"),
        (nid("3"), "Baby Products > Frames", "B", "Baby Frames", "低"),
        (nid("4"), "Home & Kitchen > Everything", "H", "Home", "高"),             # 不是叶子
        (nid("5"), "Tools > Odd", "Z9", "Gone > Category", "中"),                 # 不在树里
        (nid("6"), "Home & Kitchen > Photo Frames", "F", "Home > Picture Frames", "高"),   # 路径变了
        (nid("7"), "Home & Kitchen > Warranties", "", "", ebay.CATMAP_FILE_NO_PICK),
        (nid("8"), "Books > Frames In Books", "F", "Home > Frames", "高"),        # 根类目不上 eBay
    ]
    approved = approved_from(tmp_path, rows)
    report = tmp_path / "report.csv"
    monkeypatch.setattr(ebay, "catmap_file_report", lambda env_name: report)
    # 夹具只有七行带类目的,其中两行故意对不上树;「对不上太多就整轮不写」另有一条专门的用例
    monkeypatch.setattr(ebay, "CATMAP_FILE_MAX_MISS_SHARE", 0.5)
    monkeypatch.setattr(wf.ebay, "env", lambda: env)
    monkeypatch.setattr(wf.ebay_catmap, "read_approved_file", lambda: approved)
    yield {"env": env, "nid": nid, "tag": tag, "approved": approved, "report": report,
           "tmp": tmp_path}
    for table in (ebay.CATEGORY_TREES_TABLE, ebay.CATEGORIES_TABLE, ebay.CATEGORY_MAP_TABLE,
                  ebay.CATEGORY_MAP_SUGGESTIONS_TABLE):
        _db(f"DELETE FROM {table} WHERE env = %s", env)
    _db("DELETE FROM audit.amazon_taxonomy WHERE node_id LIKE %s", f"{tag}%")
    _db("DELETE FROM ops.runs WHERE workflow = %s AND operator = %s", wf.WORKFLOW, f"t-{tag}")


def _plan(pg, **kw):
    return cm.plan_file_promotion(pg["env"], "EBAY_US", pg["approved"], **kw)


def _nodes(p, bucket):
    return [r["node"] for r in p["buckets"][bucket]]


def _rows(pg, where="status = 'approved'"):
    return _db(f"SELECT browse_node_id, category_id, confidence, status, source, suggested_confidence "
               f"FROM {ebay.CATEGORY_MAP_TABLE} WHERE env = %s AND {where} ORDER BY browse_node_id",
               pg["env"])


def _load(pg, **kw):
    p = _plan(pg, **kw)
    return cm.promote(pg["env"], "EBAY_US", p["plan"], p["tree"]["tree_version"], wf.WORKFLOW)


def _hand(pg, node, cid, conf):
    """有人逐条点名放行过这个节点(逐条点名那边要求节点在类目主档里,先登记上)。"""
    _db("INSERT INTO audit.amazon_taxonomy (node_id, name, path) VALUES (%s, 'x', 'Home & Kitchen > x') "
        "ON CONFLICT DO NOTHING", node)
    plan, refused, ver = cm.plan_promotion(pg["env"], "EBAY_US", [node], conf, cid)
    assert refused == {}
    cm.promote(pg["env"], "EBAY_US", plan, ver, "ebay_catmap_promote")


@needs_pg
def test_pg_every_row_lands_in_exactly_one_bucket(pg):
    n = pg["nid"]
    p = _plan(pg)
    assert _nodes(p, cm.FILE_APPROVE) == [n("1"), n("2"), n("3")]
    assert _nodes(p, cm.FILE_NOT_LEAF) == [n("4")] and _nodes(p, cm.FILE_NOT_IN_TREE) == [n("5")]
    assert _nodes(p, cm.FILE_MOVED) == [n("6")] and _nodes(p, cm.FILE_NO_PICK) == [n("7")]
    assert _nodes(p, cm.FILE_EXCLUDED) == [n("8")]
    assert sum(len(v) for v in p["buckets"].values()) == len(pg["approved"]["rows"])
    assert [x["node"] for x in p["plan"]] == [n("1"), n("2"), n("3")]
    assert p["miss_share"] == pytest.approx(2 / 7)
    assert p["tree"]["tree_version"] == "120"


@needs_pg
def test_pg_rows_labelled_mid_and_low_are_loaded_as_listable_and_keep_their_label(pg):
    """所有者 2026-12-15:「中和低也算数」—— 靠写成「高」实现,读方的判据一个字不动。"""
    n = pg["nid"]
    assert _load(pg) == {"approved": 3, "retired": 0, "unchanged": 0}
    assert _rows(pg) == [
        (n("1"), "F", "高", "approved", ebay.MAP_SRC_OWNER_FILE, "高"),
        (n("2"), "X", "高", "approved", ebay.MAP_SRC_OWNER_FILE, "中"),
        (n("3"), "B", "高", "approved", ebay.MAP_SRC_OWNER_FILE, "低")]
    assert cm.category_for(pg["env"], "EBAY_US", [n(str(i)) for i in range(1, 9)]) == {
        n("1"): "F", n("2"): "X", n("3"): "B"}
    note, path, ver, sugg = _db(
        f"SELECT notes, category_path, tree_version, suggested_category_id "
        f"FROM {ebay.CATEGORY_MAP_TABLE} WHERE env = %s AND browse_node_id = %s", pg["env"], n("2"))[0]
    assert "所有者认可的映射文件 ebay_catmap_full.tsv" in note and "文件原标「中」" in note
    assert pg["approved"]["sha256"][:16] in note and "LLM" not in note and "按建议" not in note
    assert (path, ver, sugg) == ("Nursery > Wall", "120", "X")


@needs_pg
def test_pg_running_it_again_writes_nothing(pg):
    n = pg["nid"]
    _load(pg)
    before = _db(f"SELECT id, status FROM {ebay.CATEGORY_MAP_TABLE} WHERE env = %s ORDER BY id", pg["env"])
    p = _plan(pg)
    assert p["plan"] == [] and _nodes(p, cm.FILE_IN_PLACE) == [n("1"), n("2"), n("3")]
    assert cm.promote(pg["env"], "EBAY_US", p["plan"], "120", wf.WORKFLOW) == \
        {"approved": 0, "retired": 0, "unchanged": 0}
    assert _db(f"SELECT id, status FROM {ebay.CATEGORY_MAP_TABLE} WHERE env = %s ORDER BY id",
               pg["env"]) == before


@needs_pg
def test_pg_a_category_that_was_renamed_or_moved_waits_for_an_explicit_yes(pg):
    """所有者认可的是当时看到的那个路径:id 还在、还是叶子但路径不同的,缺省不装。"""
    n = pg["nid"]
    p = _plan(pg)
    moved, = p["buckets"][cm.FILE_MOVED]
    assert (moved["category_path"], moved["current_path"]) == ("Home > Picture Frames", "Home > Frames")
    p = _plan(pg, accept_moved=True)
    assert n("6") in _nodes(p, cm.FILE_APPROVE) and not p["buckets"][cm.FILE_MOVED]
    cm.promote(pg["env"], "EBAY_US", p["plan"], "120", wf.WORKFLOW)
    note, path = _db(f"SELECT notes, category_path FROM {ebay.CATEGORY_MAP_TABLE} "
                     "WHERE env = %s AND browse_node_id = %s", pg["env"], n("6"))[0]
    assert path == "Home > Frames" and "认可时:Home > Picture Frames" in note


@needs_pg
def test_pg_hand_made_decisions_are_kept_unless_named_and_told_to_overwrite(pg):
    """整份文件重跑不许把人工点名的结果翻回去:可能正是故意降到「中」好先不上架。"""
    n = pg["nid"]
    _hand(pg, n("1"), "F", "中")                 # 同一个类目,标的是中
    _hand(pg, n("2"), "B", "高")                 # 另一个类目
    p = _plan(pg)
    assert _nodes(p, cm.FILE_KEPT_LOWER) == [n("1")] and _nodes(p, cm.FILE_KEPT_OTHER) == [n("2")]
    assert [x["node"] for x in p["plan"]] == [n("3")]
    kept = p["buckets"][cm.FILE_KEPT_OTHER][0]
    assert kept["old"]["source"] == ebay.MAP_SRC_MANUAL and "另一个类目 B" in kept["why"]
    _load(pg)
    assert [(r[0], r[1], r[2]) for r in _rows(pg)] == [
        (n("1"), "F", "中"), (n("2"), "B", "高"), (n("3"), "B", "高")]
    assert cm.category_verdicts(pg["env"], "EBAY_US", [n("1")])[n("1")][0] == ebay.CATMAP_NOT_HIGH

    with pytest.raises(ValueError, match="overwrite 只能配点名的节点"):
        _plan(pg, overwrite=True)
    p = _plan(pg, nodes=[n("1"), n("2")], overwrite=True)
    assert _nodes(p, cm.FILE_REPLACE) == [n("1"), n("2")]
    assert cm.promote(pg["env"], "EBAY_US", p["plan"], "120", wf.WORKFLOW) == \
        {"approved": 2, "retired": 2, "unchanged": 0}
    assert [(r[0], r[1], r[2], r[4]) for r in _rows(pg)] == [
        (n("1"), "F", "高", ebay.MAP_SRC_OWNER_FILE), (n("2"), "X", "高", ebay.MAP_SRC_OWNER_FILE),
        (n("3"), "B", "高", ebay.MAP_SRC_OWNER_FILE)]
    assert len(_rows(pg, "status = 'retired'")) == 2             # 旧行置 retired,不删


@needs_pg
def test_pg_naming_a_node_the_file_cannot_serve_fails_the_whole_run(pg):
    n = pg["nid"]
    with pytest.raises(RuntimeError) as e:
        _plan(pg, nodes=[n("1"), "no-such-node", n("7")])
    assert "no-such-node:文件里没有这个节点" in str(e.value) and "无合适候选" in str(e.value)
    assert _rows(pg) == []
    p = _plan(pg, nodes=[n("3")])
    assert [x["node"] for x in p["plan"]] == [n("3")]
    assert sum(len(v) for v in p["buckets"].values()) == 1


@needs_pg
def test_pg_a_loaded_row_whose_category_later_stops_being_a_leaf_is_named_as_such(pg):
    n = pg["nid"]
    _load(pg)
    _db(f"UPDATE {ebay.CATEGORIES_TABLE} SET is_leaf = false WHERE env = %s AND category_id = 'X'",
        pg["env"])
    p = _plan(pg)
    assert _nodes(p, cm.FILE_IN_PLACE_DEAD) == [n("2")] and p["plan"] == []
    assert "现在不是叶子" in p["buckets"][cm.FILE_IN_PLACE_DEAD][0]["why"]
    assert _nodes(p, cm.FILE_IN_PLACE) == [n("1"), n("3")]


@needs_pg
def test_pg_an_excluded_root_is_read_from_the_db_first_and_from_the_file_otherwise(pg):
    """「不上 eBay 的根类目」只有一个判据;库里没有这个节点的类目信息时,看文件里那一行的根。"""
    n = pg["nid"]
    assert cm.excluded_roots([n("8")]) == {}                                # 库里不认识它
    assert cm.excluded_roots([n("8")], fallback={n("8"): "Books"}) == {n("8"): "Books"}
    _db("INSERT INTO audit.amazon_taxonomy (node_id, name, path, root_name) VALUES (%s, 'x', "
        "'Kindle Store > x', 'Kindle Store')", n("1"))
    _db("INSERT INTO audit.amazon_taxonomy (node_id, name, path, root_name) VALUES (%s, 'y', "
        "'Home & Kitchen > y', 'Home & Kitchen')", n("8"))
    p = _plan(pg)
    assert _nodes(p, cm.FILE_EXCLUDED) == [n("1")]              # 库里说它在 Kindle Store 下
    assert n("8") in _nodes(p, cm.FILE_APPROVE)                 # 库里说它不在 Books 下:库优先
    assert "Kindle Store" in p["buckets"][cm.FILE_EXCLUDED][0]["why"]


@needs_pg
def test_pg_no_tree_is_an_error_not_an_empty_plan(pg):
    with pytest.raises(RuntimeError, match="库里没有 no_such_env EBAY_US 的 eBay 类目树"):
        cm.plan_file_promotion("no_such_env", "EBAY_US", pg["approved"])


@needs_pg
def test_pg_nothing_is_written_if_the_tree_changed_after_planning(pg):
    p = _plan(pg)
    _db(f"UPDATE {ebay.CATEGORY_TREES_TABLE} SET tree_version = '121' WHERE env = %s", pg["env"])
    with pytest.raises(RuntimeError, match="类目树在计划之后被改过,整批不写"):
        cm.promote(pg["env"], "EBAY_US", p["plan"], p["tree"]["tree_version"], wf.WORKFLOW)
    assert _rows(pg) == []


@needs_pg
@pytest.mark.parametrize("change", [
    "UPDATE audit.ebay_categories SET is_leaf = false WHERE env = %s AND category_id = 'B'",
    "UPDATE audit.ebay_categories SET path = 'Elsewhere > Baby Frames' WHERE env = %s AND category_id = 'B'",
    "DELETE FROM audit.ebay_categories WHERE env = %s AND category_id = 'B'",
])
def test_pg_nothing_is_written_if_a_target_category_changed_after_planning(pg, change):
    p = _plan(pg)
    _db(change, pg["env"])
    with pytest.raises(RuntimeError, match="类目 B.*在计划之后被改过,整批不写"):
        cm.promote(pg["env"], "EBAY_US", p["plan"], "120", wf.WORKFLOW)
    assert _rows(pg) == []                                       # 另外两条也没写:整批回滚


@needs_pg
def test_pg_nothing_is_written_if_someone_approved_a_node_after_planning(pg):
    n = pg["nid"]
    p = _plan(pg)
    _hand(pg, n("3"), "F", "高")
    with pytest.raises(RuntimeError, match="在计划之后被改过,整批不写"):
        cm.promote(pg["env"], "EBAY_US", p["plan"], "120", wf.WORKFLOW)
    assert [(r[0], r[1], r[4]) for r in _rows(pg)] == [(n("3"), "F", ebay.MAP_SRC_MANUAL)]


@needs_pg
def test_pg_the_point_by_point_entry_still_works_and_gets_the_same_checks(pg):
    """加固的是唯一的写入函数,两个入口一起受益。"""
    n = pg["nid"]
    _db("INSERT INTO audit.amazon_taxonomy (node_id, name, path) VALUES (%s, 'x', 'Home & Kitchen > x')",
        n("1"))
    plan, refused, ver = cm.plan_promotion(pg["env"], "EBAY_US", [n("1")], "高", "F")
    assert refused == {}
    _db(f"UPDATE {ebay.CATEGORIES_TABLE} SET is_leaf = false WHERE env = %s AND category_id = 'F'",
        pg["env"])
    with pytest.raises(RuntimeError, match="在计划之后被改过"):
        cm.promote(pg["env"], "EBAY_US", plan, ver, "ebay_catmap_promote")
    assert _rows(pg) == []


# ── 工作流(真表)────────────────────────────────────────────────────

def _report_rows(pg):
    with pg["report"].open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


@needs_pg
def test_pg_dry_run_writes_no_rows_and_tells_the_owner_what_would_happen(pg):
    text = wf.run({"execute": False, "dry_run": True})
    assert _rows(pg) == []
    first = text.splitlines()[0]
    assert first.startswith(f"{wf.NAME} | [空跑] {pg['env']} EBAY_US:将放行 3 条为可上架;⚠ 没放 4 条")
    assert "不写库,只写了一个本地明细文件" in first
    for want in ("· 环境 / 站点 " + pg["env"] + " EBAY_US", "类目树 版本 120,3 个叶子",
                 "内容与所有者认可的那一版一致(sha256 前 16 位 " + pg["approved"]["sha256"][:16],
                 "文件原标「高」1 条、「中」1 条、「低」1 条 —— **全部按可上架(高)写入**"
                 "(所有者 2026-12-15:「中和低也算数」)",
                 "目标类目改了名或挪了位置(1 条)", "认可时「Home > Picture Frames」→ 现在「Home > Frames」",
                 "目标类目不在当前类目树里(1 条)", "目标类目不是叶子(1 条)",
                 "亚马逊根类目不上 eBay(1 条)", "文件里没给类目(无合适候选) 1",
                 "加 -p path_changed=1 再跑", str(pg["report"])):
        assert want in text, want
    assert text.splitlines()[-1] == "去掉 --dry-run 才落库"
    listed = _report_rows(pg)
    assert {r["去向"] for r in listed} == {
        "目标类目改了名或挪了位置", "目标类目不在当前类目树里", "目标类目不是叶子",
        "亚马逊根类目不上 eBay", "文件里没给类目(无合适候选)"}
    moved = next(r for r in listed if r["去向"] == "目标类目改了名或挪了位置")
    assert (moved["文件里的eBay类目路径"], moved["当前类目树里的路径"], moved["文件原标"]) == \
        ("Home > Picture Frames", "Home > Frames", "高")


@needs_pg
def test_pg_called_without_the_cli_it_stays_dry(pg):
    """缺省即真跑是 cli 的事(它会传 execute);脱开 cli 直接调,不写。"""
    assert "[空跑]" in wf.run({}).splitlines()[0] and _rows(pg) == []


@needs_pg
def test_pg_the_real_run_loads_the_file_and_a_second_run_changes_nothing(pg):
    n = pg["nid"]
    _db("INSERT INTO ops.runs (workflow, started_at, status, operator) VALUES (%s, now(), 'running', %s)",
        wf.WORKFLOW, f"t-{pg['tag']}")
    text = wf.run({"execute": True, "dry_run": False})
    assert text.splitlines()[0].startswith(
        f"{wf.NAME} | {pg['env']} EBAY_US:放行 3 条为可上架;⚠ 没放 4 条")
    assert text.splitlines()[-1].startswith("下一步:python cli.py ebay_list_new --dry-run")
    assert [r[0] for r in _rows(pg)] == [n("1"), n("2"), n("3")]
    run_id, who = _db(f"SELECT approved_run, approved_by FROM {ebay.CATEGORY_MAP_TABLE} "
                      "WHERE env = %s LIMIT 1", pg["env"])[0]
    assert run_id is not None and who == f"t-{pg['tag']}"      # 查得到是哪次运行、谁放行的

    again = wf.run({"execute": True, "dry_run": False})
    assert "放行 0 条为可上架" in again.splitlines()[0] and "· 已在位,不动 3" in again
    assert len(_rows(pg, "true")) == 3


@needs_pg
def test_pg_path_changed_and_named_overwrite_reach_the_planner(pg):
    n = pg["nid"]
    _hand(pg, n("2"), "B", "高")
    text = wf.run({"execute": True, "path_changed": "1"})
    assert "放行 3 条为可上架" in text.splitlines()[0]         # 1、3、6;2 保留人工的
    assert "库里已放行的是另一个类目,保留库里的(1 条)" in text
    assert "-p nodes=<节点> -p overwrite=1" in text
    assert dict((r[0], r[1]) for r in _rows(pg))[n("2")] == "B"
    text = wf.run({"execute": True, "nodes": n("2"), "overwrite": "1"})
    assert "放行 1 条为可上架(其中覆盖库里原有的 1 条)" in text.splitlines()[0]
    assert dict((r[0], r[1]) for r in _rows(pg))[n("2")] == "X"


@needs_pg
def test_pg_a_tree_that_misses_too_much_of_the_file_stops_the_whole_run(pg, monkeypatch):
    """文件里两成以上的目标类目在树上找不到:多半是树不对,不许装进去一小半然后报成功。"""
    monkeypatch.setattr(ebay, "CATMAP_FILE_MAX_MISS_SHARE", 0.2)         # 用回登记的上限
    for params in ({"execute": True}, {"execute": False, "dry_run": True}):
        with pytest.raises(RuntimeError) as e:                          # 七行里两行对不上:29%
            wf.run(params)
        assert "⛔ 整轮不写" in str(e.value).splitlines()[0]
        assert "29% 的目标类目" in str(e.value) and "上限 20%" in str(e.value)
    assert _rows(pg) == []
    # 点名的小批量不受这个比例管(它本来就是几条)
    assert "放行 1 条" in wf.run({"execute": True, "nodes": pg["nid"]("1")}).splitlines()[0]


@needs_pg
def test_pg_the_broken_tree_check_still_fires_after_the_file_has_been_loaded(pg, monkeypatch):
    """比例按文件里每一行的目标类目算,不看库里已经装了什么:只数走到叶子闸的那几行的话,
    文件装过一遍之后这个比例永远是 0,树坏了也拦不住。"""
    n = pg["nid"]
    wf.run({"execute": True})                                    # 1、2、3 装好了
    _db(f"DELETE FROM {ebay.CATEGORIES_TABLE} WHERE env = %s AND category_id IN ('F', 'X')", pg["env"])
    p = _plan(pg, accept_moved=True)
    assert _nodes(p, cm.FILE_IN_PLACE_DEAD) == [n("1"), n("2")]
    assert p["miss_share"] == pytest.approx(6 / 7)               # 只剩 B 还能用
    with pytest.raises(RuntimeError, match="⛔ 整轮不写 —— 文件里 86% 的目标类目"):
        wf.run({"execute": True, "path_changed": "1"})
    assert [r[0] for r in _rows(pg)] == [n("1"), n("2"), n("3")]  # 没有新写任何一行


@needs_pg
def test_pg_a_refused_run_does_not_claim_it_approved_anything(pg, monkeypatch):
    monkeypatch.setattr(ebay, "CATMAP_FILE_MAX_MISS_SHARE", 0.2)
    with pytest.raises(RuntimeError) as e:
        wf.run({"execute": True})
    text = str(e.value)
    assert "· 过了闸、但这一轮没写的 3" in text
    assert "· 放行 " not in text and "· 将放行 " not in text
    assert "全部按可上架" not in text and "这次放行的构成" not in text
    assert _rows(pg) == []


@needs_pg
def test_pg_the_tree_time_is_labelled_for_what_it_is(pg):
    """类目同步发现版本没变就不重拉、时间不动:摘要不能让人以为那是「刚才同步的时间」。"""
    assert "上次整棵重拉于 " in wf.run({}) and "(北京时间)" in wf.run({})


@needs_pg
def test_pg_a_node_loaded_from_the_file_can_then_be_changed_point_by_point(pg):
    """文件里的节点库里的亚马逊类目主档未必有。装进来之后想逐条换类目、降到「中」先不上,
    逐条点名那边不能说「不认识这个节点」。"""
    n = pg["nid"]
    _load(pg)
    plan, refused, ver = cm.plan_promotion(pg["env"], "EBAY_US", [n("2")], "中", None)
    assert refused == {n("2"): "还没有建议,也没用 category= 指定"}      # 认识它了;只是没说放哪
    plan, refused, ver = cm.plan_promotion(pg["env"], "EBAY_US", [n("2")], "中", "X")
    assert refused == {}
    cm.promote(pg["env"], "EBAY_US", plan, ver, "ebay_catmap_promote")
    assert cm.category_verdicts(pg["env"], "EBAY_US", [n("2")])[n("2")][0] == ebay.CATMAP_NOT_HIGH
    # 整份文件再跑一遍,不会把这次人工降档翻回去
    assert _nodes(_plan(pg), cm.FILE_KEPT_LOWER) == [n("2")]
    # 从没见过的节点照旧拦下(防点名时敲错)
    _, refused, _ = cm.plan_promotion(pg["env"], "EBAY_US", ["typo-node"], "高", "X")
    assert "不认识的亚马逊节点" in refused["typo-node"]


@needs_pg
def test_pg_a_run_that_can_load_nothing_is_a_failure_not_a_success(pg):
    n = pg["nid"]
    with pytest.raises(RuntimeError, match="⛔ 一条都装不进去"):
        wf.run({"execute": True, "nodes": n("5")})              # 点名的那条不在树里
    assert _rows(pg) == []
