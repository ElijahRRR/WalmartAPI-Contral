"""eBay 类目树与类目属性(设计 §八):接口层、展平、同步、拒绝残缺。"""

import os
import socket
import uuid

import pytest

from _ebay_fakes import Wire, ctx
from api.ebay import _client, oauth, taxonomy
from registry import ebay
from services import ebay_accounts, ebay_taxonomy as tx
from workflows import ebay_taxonomy_sync as wf

APP = ctx("", app="app1")


def node(cid, name, children=(), leaf=None, level=None):
    n = {"category": {"categoryId": cid, "categoryName": name},
         "childCategoryTreeNodes": list(children)}
    if leaf is not None:
        n["leafCategoryTreeNode"] = leaf
    if level is not None:
        n["categoryTreeNodeLevel"] = level
    return n


def tree(version="120", tree_id="0", root=None, **extra):
    root = root or node("0", "Root", [
        node("11450", "Clothing", [
            node("15724", "Women", [node("63861", "Dresses", leaf=True, level=3)], level=2),
            node("1059", "Men", leaf=True, level=2)], level=1),
        node("26395", "Health & Beauty", leaf=True, level=1)], level=0)
    return {"categoryTreeId": tree_id, "categoryTreeVersion": version,
            "applicableMarketplaceIds": ["EBAY_US"], "rootCategoryNode": root, **extra}


@pytest.fixture
def token(monkeypatch):
    kinds = []
    monkeypatch.setattr(oauth, "access_token",
                        lambda c, kind=ebay.TOKEN_USER, force=False: kinds.append(kind) or "tok")
    return kinds


# ── 接口层 ───────────────────────────────────────────────────────────

def test_taxonomy_calls_use_the_app_token_and_the_taxonomy_quota(monkeypatch, token):
    wire = Wire(monkeypatch, [(200, {"categoryTreeId": "0", "categoryTreeVersion": "120"})])
    assert taxonomy.get_default_tree(APP, "EBAY_US")["categoryTreeVersion"] == "120"
    req = wire.requests[0]
    assert req.url.path == "/commerce/taxonomy/v1/get_default_category_tree_id"
    assert dict(req.url.params) == {"marketplace_id": "EBAY_US"}
    assert token == [ebay.TOKEN_APP] and wire.bumps[0][2] == ebay.TAXONOMY


@pytest.mark.parametrize("step", [(204, ""), (200, {}), (200, {"categoryTreeId": "0"})])
def test_a_missing_tree_sentinel_is_unreadable_not_no_tree(monkeypatch, token, step):
    Wire(monkeypatch, [step])
    with pytest.raises(_client.EbayUnreadableError):
        taxonomy.get_default_tree(APP, "EBAY_US")


def test_a_tree_without_a_root_is_unreadable(monkeypatch, token):
    Wire(monkeypatch, [(200, {"categoryTreeId": "0", "categoryTreeVersion": "1"})])
    with pytest.raises(_client.EbayUnreadableError):
        taxonomy.get_category_tree(APP, "0")


def test_aspects_204_means_ebay_says_none_while_garbage_means_unreadable(monkeypatch, token):
    Wire(monkeypatch, [(204, "")])
    assert taxonomy.get_item_aspects(APP, "0", "63861") == []
    Wire(monkeypatch, [(200, {"unexpected": 1})])
    with pytest.raises(_client.EbayUnreadableError):
        taxonomy.get_item_aspects(APP, "0", "63861")


def test_aspects_are_returned_untouched(monkeypatch, token):
    aspects = [{"localizedAspectName": "Brand",
                "aspectConstraint": {"aspectRequired": True, "aspectMode": "FREE_TEXT"}}]
    wire = Wire(monkeypatch, [(200, {"aspects": aspects})])
    assert taxonomy.get_item_aspects(APP, "0", "63861") == aspects
    assert wire.requests[0].url.path.endswith("/category_tree/0/get_item_aspects_for_category")
    assert dict(wire.requests[0].url.params) == {"category_id": "63861"}


def test_no_suggestions_is_an_empty_list_not_an_error(monkeypatch, token):
    Wire(monkeypatch, [(204, "")])
    assert taxonomy.get_category_suggestions(APP, "0", "kitchen towel")["categorySuggestions"] == []


# ── 展平 ─────────────────────────────────────────────────────────────

def test_flatten_gives_every_node_its_parent_level_leaf_flag_and_path():
    rows = {r["category_id"]: r for r in tx.flatten(tree())}
    assert set(rows) == {"0", "11450", "15724", "63861", "1059", "26395"}
    assert rows["0"]["parent_id"] is None and rows["0"]["is_leaf"] is False
    dresses = rows["63861"]
    assert dresses == {"category_id": "63861", "name": "Dresses", "parent_id": "15724",
                       "level": 3, "is_leaf": True, "path": "Clothing > Women > Dresses"}
    assert rows["11450"]["path"] == "Clothing" and rows["11450"]["is_leaf"] is False


def test_a_node_without_the_leaf_flag_is_a_leaf_only_if_it_has_no_children():
    rows = {r["category_id"]: r for r in tx.flatten(
        {"rootCategoryNode": node("0", "Root", [node("1", "A", [node("2", "B")])])})}
    assert (rows["1"]["is_leaf"], rows["2"]["is_leaf"]) == (False, True)


def test_a_category_appearing_twice_means_the_response_is_broken():
    bad = node("0", "Root", [node("1", "A", leaf=True), node("1", "A again", leaf=True)])
    with pytest.raises(ValueError, match="出现了两次"):
        tx.flatten({"rootCategoryNode": bad})


def test_a_node_without_an_id_is_rejected():
    with pytest.raises(ValueError, match="缺 id 或名字"):
        tx.flatten({"rootCategoryNode": node("0", "Root", [node("", "nameless")])})


# ── 同步:什么时候拉、什么时候拒绝(不需要库)────────────────────────

@pytest.fixture
def remote(monkeypatch):
    """假的 eBay 类目接口 + 假的「库里那棵树」。"""
    r = {"sentinel": {"categoryTreeId": "0", "categoryTreeVersion": "120"},
         "tree": tree(), "stored": None, "tree_calls": 0}

    def get_tree(app, tree_id):
        r["tree_calls"] += 1
        return r["tree"]

    monkeypatch.setattr(taxonomy, "get_default_tree", lambda app, m: r["sentinel"])
    monkeypatch.setattr(taxonomy, "get_category_tree", get_tree)
    monkeypatch.setattr(tx, "current_tree", lambda env, m: r["stored"])
    monkeypatch.setattr(tx.db, "pg_conn", lambda *a, **k: pytest.fail("这条用例不该写库"))
    return r


def _stored(version="120", nodes=6):
    return {"tree_id": "0", "tree_version": version, "node_count": nodes, "leaf_count": 3,
            "fetched_at": None}


def test_an_unchanged_version_fetches_nothing(remote):
    remote["stored"] = _stored("120")
    out = tx.sync_tree(APP)
    assert out["changed"] is False and out["written"] is False and remote["tree_calls"] == 0


def test_dry_run_reports_a_new_version_without_pulling_the_tree(remote):
    remote["stored"] = _stored("119")
    out = tx.sync_tree(APP, write=False)
    assert (out["changed"], out["old_version"], out["new_version"]) == (True, "119", "120")
    assert out["written"] is False and remote["tree_calls"] == 0


def test_a_tree_that_reports_another_identity_is_refused(remote):
    """不同站点、不同版本的树长得一模一样;按「请求时用的键」写进去不会报错。"""
    remote["tree"] = tree(tree_id="3")
    with pytest.raises(RuntimeError, match="响应自报是树 '3'"):
        tx.sync_tree(APP)


def test_a_tree_for_another_marketplace_is_refused(remote):
    remote["tree"] = tree(applicableMarketplaceIds=["EBAY_GB"])
    with pytest.raises(RuntimeError, match="不含 EBAY_US"):
        tx.sync_tree(APP)


def test_a_tree_without_leaves_is_refused(remote):
    remote["tree"] = tree(root=node("0", "Root", [node("1", "A", [node("2", "B", leaf=False)])],
                                    leaf=False))
    with pytest.raises(RuntimeError, match="没有一个叶子"):
        tx.sync_tree(APP)


def test_a_tree_that_shrank_by_half_is_refused_until_forced(remote):
    """读不全不是零:宁可继续用旧树,也不拿残缺的树把类目映射变成「类目不存在」。"""
    remote["stored"] = _stored("119", nodes=20000)
    with pytest.raises(RuntimeError, match="多半是没读全"):
        tx.sync_tree(APP)


# ── 同步:真的落库(沙箱 PG)─────────────────────────────────────────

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


@pytest.fixture
def pg(monkeypatch):
    """用一个只属于本用例的「环境名」隔离数据(三张表都按 env 分),用完删掉。"""
    import psycopg
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    env = f"t_{uuid.uuid4().hex[:10]}"
    state = {"app": {**APP, "env": env}, "env": env, "aspect_calls": [],
             "sentinel": {"categoryTreeId": "0", "categoryTreeVersion": "120"},
             "tree": tree("120"), "aspects": {}}
    monkeypatch.setattr(taxonomy, "get_default_tree", lambda app, m: state["sentinel"])
    monkeypatch.setattr(taxonomy, "get_category_tree", lambda app, tid: state["tree"])

    def get_aspects(app, tree_id, cid):
        state["aspect_calls"].append(cid)
        result = state["aspects"].get(cid, [{"localizedAspectName": "Brand"}])
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(taxonomy, "get_item_aspects", get_aspects)
    yield state
    with psycopg.connect(_DSN) as conn:
        for table in (ebay.CATEGORY_TREES_TABLE, ebay.CATEGORIES_TABLE,
                      ebay.CATEGORY_ASPECTS_TABLE):
            conn.execute(f"DELETE FROM {table} WHERE env = %s", (env,))


def _categories(env):
    import psycopg
    with psycopg.connect(_DSN) as conn:
        return {cid: (name, leaf, path, ver) for cid, name, leaf, path, ver in conn.execute(
            f"SELECT category_id, name, is_leaf, path, tree_version FROM {ebay.CATEGORIES_TABLE} "
            "WHERE env = %s", (env,)).fetchall()}


@needs_pg
def test_pg_first_sync_stores_the_whole_tree(pg):
    out = tx.sync_tree(pg["app"])
    assert (out["written"], out["nodes"], out["leaves"]) == (True, 6, 3)
    cats = _categories(pg["env"])
    assert cats["63861"] == ("Dresses", True, "Clothing > Women > Dresses", "120")
    stored = tx.current_tree(pg["env"], "EBAY_US")
    assert (stored["tree_version"], stored["node_count"], stored["leaf_count"]) == ("120", 6, 3)
    assert tx.sync_tree(pg["app"])["written"] is False          # 再跑:版本没变,不动


@needs_pg
def test_pg_a_new_version_replaces_the_tree_in_one_go(pg):
    tx.sync_tree(pg["app"])
    pg["sentinel"] = {"categoryTreeId": "0", "categoryTreeVersion": "121"}
    pg["tree"] = tree("121", root=node("0", "Root", [
        node("11450", "Clothing & Shoes", [node("63861", "Dresses", leaf=True, level=2),
                                           node("999", "New Leaf", leaf=True, level=2)], level=1),
        node("26395", "Health & Beauty", leaf=True, level=1)], level=0))
    out = tx.sync_tree(pg["app"])
    assert (out["old_version"], out["new_version"], out["nodes"]) == ("120", "121", 5)
    cats = _categories(pg["env"])
    assert "1059" not in cats and "999" in cats                 # 旧节点走了,新节点来了
    assert cats["63861"][2] == "Clothing & Shoes > Dresses"
    assert {v[3] for v in cats.values()} == {"121"}


@needs_pg
def test_pg_a_refused_tree_leaves_the_old_one_untouched(pg):
    tx.sync_tree(pg["app"])
    pg["sentinel"] = {"categoryTreeId": "0", "categoryTreeVersion": "121"}
    pg["tree"] = tree("121", tree_id="3")                       # 身份对不上
    with pytest.raises(RuntimeError):
        tx.sync_tree(pg["app"])
    assert len(_categories(pg["env"])) == 6
    assert tx.current_tree(pg["env"], "EBAY_US")["tree_version"] == "120"


@needs_pg
def test_pg_aspects_are_fetched_once_per_tree_version_and_only_for_leaves(pg):
    tx.sync_tree(pg["app"])
    out = tx.sync_aspects(pg["app"], ["63861", "11450", "424242", "63861"])
    assert out["fetched"] == ["63861"]
    assert out["refused"] == {"11450": "不是叶子类目", "424242": "不在当前类目树里"}
    assert pg["aspect_calls"] == ["63861"]                      # 被拒的没调 eBay
    assert tx.aspects_of(pg["env"], "EBAY_US", "63861") == [{"localizedAspectName": "Brand"}]

    again = tx.sync_aspects(pg["app"], ["63861"])
    assert again["fresh"] == ["63861"] and pg["aspect_calls"] == ["63861"]


@needs_pg
def test_pg_aspects_go_stale_when_the_tree_version_moves(pg):
    """None(没有当前版本的缓存)与空列表(eBay 说没有属性)是两回事。"""
    tx.sync_tree(pg["app"])
    pg["aspects"]["1059"] = []
    tx.sync_aspects(pg["app"], ["63861", "1059"])
    assert tx.aspects_of(pg["env"], "EBAY_US", "1059") == []
    assert tx.aspects_of(pg["env"], "EBAY_US", "26395") is None  # 从没拉过

    pg["sentinel"] = {"categoryTreeId": "0", "categoryTreeVersion": "121"}
    pg["tree"] = tree("121")
    tx.sync_tree(pg["app"])
    assert tx.aspects_of(pg["env"], "EBAY_US", "63861") is None  # 旧版本的缓存不算数
    assert tx.sync_aspects(pg["app"], ["63861"])["fetched"] == ["63861"]
    assert tx.aspects_of(pg["env"], "EBAY_US", "63861") is not None


@needs_pg
def test_pg_one_failing_category_does_not_stop_the_rest_but_quota_does(pg):
    tx.sync_tree(pg["app"])
    pg["aspects"]["63861"] = _client.EbayApiError(500, [], "", "x")
    out = tx.sync_aspects(pg["app"], ["63861", "1059"])
    assert out["fetched"] == ["1059"] and "63861" in out["failed"]

    pg["aspects"] = {"63861": _client.EbayQuotaError("今天到上限")}
    pg["aspect_calls"].clear()
    out = tx.sync_aspects(pg["app"], ["63861", "26395"])
    assert set(out["failed"]) == {"63861", "26395"}
    assert pg["aspect_calls"] == ["63861"]                      # 配额用尽后不再打


@needs_pg
def test_pg_aspects_need_a_tree_first(pg):
    with pytest.raises(RuntimeError, match="先同步类目树"):
        tx.sync_aspects(pg["app"], ["63861"])


# ── 工作流 ───────────────────────────────────────────────────────────

@pytest.fixture
def flow(monkeypatch):
    f = {"apps": [ctx("", app="app1"), ctx("", app="app2")], "skipped": {}, "note": "",
         "tree": {"tree_id": "0", "old_version": "119", "new_version": "120", "changed": True,
                  "written": True, "nodes": 6, "leaves": 3},
         "aspects": {"fetched": ["63861"], "fresh": [], "refused": {}, "failed": {}},
         "tree_args": [], "aspect_args": []}
    monkeypatch.setenv("EBAY_ENV", "sandbox")
    monkeypatch.setattr(ebay_accounts, "configured_apps",
                        lambda: (f["apps"], f["skipped"], f["note"]))
    monkeypatch.setattr(tx, "sync_tree", lambda app, m, **kw: f["tree_args"].append(
        (app["app"], kw)) or f["tree"])
    monkeypatch.setattr(tx, "sync_aspects", lambda app, cats, m, **kw: f["aspect_args"].append(
        (cats, kw)) or f["aspects"])
    return f


def test_workflow_uses_the_first_app_and_reports_the_tree(flow):
    out = wf.run({})
    assert flow["tree_args"] == [("app1", {"write": True, "force": False})]
    assert "类目树 119 → 120,已重拉 6 个节点(3 个叶子)" in out.splitlines()[0]
    assert flow["aspect_args"] == []


def test_workflow_can_name_the_app_and_force(flow):
    wf.run({"app": "app2", "force": "1"})
    assert flow["tree_args"] == [("app2", {"write": True, "force": True})]


def test_workflow_refuses_an_unknown_or_unusable_app(flow):
    flow["skipped"] = {"app3": "代理只填了一半"}
    with pytest.raises(RuntimeError, match="app3 不能用:代理只填了一半"):
        wf.run({"app": "app3"})
    with pytest.raises(RuntimeError, match="应用表里没有"):
        wf.run({"app": "ghost"})


def test_workflow_without_any_usable_app_says_why(flow):
    flow["apps"], flow["skipped"] = [], {"app1": "缺 AppID 或 CertID"}
    with pytest.raises(RuntimeError) as e:
        wf.run({})
    assert "没有可用的 eBay 应用(app1:缺 AppID 或 CertID)" in str(e.value)


@pytest.mark.parametrize("params", [{"categories": ""}, {"app": " "}, {"categories": "1,,2"}])
def test_workflow_empty_named_parameters_are_errors(flow, params):
    with pytest.raises(RuntimeError):
        wf.run(params)
    assert flow["tree_args"] == []


def test_workflow_dry_run_writes_nothing_and_says_what_it_would_do(flow):
    flow["tree"] = {**flow["tree"], "written": False, "nodes": None, "leaves": None}
    out = wf.run({"dry_run": True, "categories": "63861"})
    assert flow["tree_args"] == [("app1", {"write": False, "force": False})]
    assert "[空跑]" in out and "将重拉整棵树" in out
    assert flow["aspect_args"] == []                # 树要先重拉,属性等真跑


def test_workflow_named_categories_are_fetched_and_refusals_are_shown(flow):
    flow["aspects"] = {"fetched": ["63861"], "fresh": ["1059"],
                       "refused": {"11450": "不是叶子类目"}, "failed": {}}
    out = wf.run({"categories": "63861, 1059,11450"})
    assert flow["aspect_args"] == [(["63861", "1059", "11450"], {"write": True})]
    assert "已拉取 1 个:63861" in out and "已是当前版本 1 个" in out
    assert "11450:不是叶子类目(没调 eBay)" in out


def test_workflow_fails_loudly_when_aspects_could_not_be_fetched(flow):
    flow["aspects"] = {"fetched": [], "fresh": [], "refused": {}, "failed": {"63861": "eBay返回 500"}}
    with pytest.raises(RuntimeError, match="1 个类目的属性没拉到"):
        wf.run({"categories": "63861"})
