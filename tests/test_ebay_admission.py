"""services/ebay_admission + ebay_source:点名上架的准入与货源读取(设计 §6.1、§3.2)。

上什么由「eBay 上架表」点名;这里验「点名的产品能不能上」的每道闸(上游都是可控的假
数据)。货源读取那条 SQL 在沙箱 PG 上对真表跑(列名写错、口径写错只有真库能发现)。
"""

import inspect
import os
import socket
import uuid
from decimal import Decimal

import pytest

from registry import ebay
from services import amz_source, ebay_admission as adm, ebay_source, product_pool

ACCT = {"name": "acct_a", "app": "app1", "env": "sandbox", "marketplace": "EBAY_US"}
BANDS = [(Decimal("0"), None, Decimal("2"))]


def aspect(name, *, required=False, mode="FREE_TEXT", values=()):
    return {"localizedAspectName": name,
            "aspectConstraint": {"aspectRequired": required, "aspectMode": mode,
                                 "itemToAspectCardinality": "SINGLE"},
            "aspectValues": [{"localizedValue": v} for v in values]}


META = [aspect("Brand", required=True), aspect("Type", required=True, mode="SELECTION_ONLY",
                                               values=["Towel", "Apron"])]


def obs(asin, **over):
    base = dict(asin=asin, audit_status="approved", browse_node_id="n1", scraped_at="2026-12-10",
                fresh=True, outcome="ok", price=10.0, shipping=0.0, stock_count=20,
                stock_state="in_stock", stock_status="In Stock", offer_condition="N/A")
    base.update(over)
    return ebay_source.Observation(**base)


def product(asin, **over):
    p = {"asin": asin, "title": f"Cotton Kitchen Towels {asin}", "brand": "Acme",
         "manufacturer": None, "price": 10.0, "shipping": 0.0, "is_custom": False,
         "images": ["https://img.example/1.jpg"],
         "attrs": {"bullet_points": ["Soft cotton"], "description": "Nice."}}
    p.update(over)
    return p


class World:
    """可控的上游。缺省:点名的三个产品全部能上。"""

    def __init__(self, monkeypatch, asins=("B0A", "B0B", "B0C")):
        self.asins = list(asins)
        self.obs = {a: obs(a) for a in asins}
        self.products = {a: product(a) for a in asins}
        self.verdicts = {"n1": (ebay.CATMAP_OK, "63861")}
        self.owners, self.sigs = {}, {}
        self.meta = {"63861": META}
        self.llm = {"Brand": "Unbranded", "Type": "Towel"}
        self.llm_calls: list = []
        self.fetched: list = []
        m = monkeypatch.setattr
        m(adm.ebay_source, "observations", lambda asins: {a: self.obs[a] for a in asins
                                                          if a in self.obs})
        m(adm.ebay_catmap, "category_verdicts",
          lambda env, mkt, nodes: {n: self.verdicts.get(n, (ebay.CATMAP_NONE, None))
                                   for n in nodes})
        m(adm.ebay_listings, "brand_owners", lambda conn, env, keys: dict(self.owners))
        m(adm.ebay_listings, "signature_holders",
          lambda conn, env, name, sigs: {s: self.sigs[s] for s in sigs if s in self.sigs})
        m(adm.amz_source, "fetch_products", self._fetch)
        m(adm.ebay_taxonomy, "aspects_of", lambda env, mkt, cid: self.meta.get(cid))
        m(adm.ebay_conform, "ask_aspects", self._ask)

    def _fetch(self, asins):
        self.fetched.extend(asins)
        return {a: self.products[a] for a in asins if a in self.products}

    def _ask(self, conn, product, rules, *, cache_only=False):
        self.llm_calls.append((product["asin"], cache_only))
        if isinstance(self.llm, Exception):
            raise self.llm
        return self.llm

    def admit(self, want=10, bands=BANDS, asins=None, **kw):
        return adm.admit(None, ACCT, bands, self.asins if asins is None else asins, want=want, **kw)


def only_reason(out):
    assert len(out["reasons"]) == 1, out["reasons"]
    return next(iter(out["reasons"].values()))


# ── 都能上 ───────────────────────────────────────────────────────────

def test_named_products_come_out_in_the_order_given_with_content_and_price(monkeypatch):
    w = World(monkeypatch)
    out = w.admit(asins=["B0C", "B0A", "B0B", "B0A", ""])       # 表上的先后;重复与空的不算
    assert [r["asin"] for r in out["ready"]] == ["B0C", "B0A", "B0B"]
    first = out["ready"][0]
    assert first["price"] == "20.00" and first["category_id"] == "63861"
    assert first["brand_key"] == "acme"
    assert first["content"]["aspects"] == {"Brand": ["Unbranded"], "Type": ["Towel"]}
    assert out["reasons"] == {} and out["untouched"] == []


def test_it_stops_at_the_number_asked_for_and_the_rest_are_left_untouched(monkeypatch):
    """没轮到不是不能上:不给原因,也不为它花钱调 LLM。"""
    w = World(monkeypatch)
    out = w.admit(want=1)
    assert [r["asin"] for r in out["ready"]] == ["B0A"]
    assert out["untouched"] == ["B0B", "B0C"] and out["reasons"] == {}
    assert [c[0] for c in w.llm_calls] == ["B0A"]


def test_refused_rows_do_not_use_up_the_number_asked_for(monkeypatch):
    w = World(monkeypatch)
    w.products["B0A"]["is_custom"] = True
    out = w.admit(want=1)
    assert [r["asin"] for r in out["ready"]] == ["B0B"]
    assert out["reasons"] == {"B0A": "定制品"} and out["untouched"] == ["B0C"]


def test_asking_for_none_touches_nothing(monkeypatch):
    w = World(monkeypatch)
    monkeypatch.setattr(adm.ebay_source, "observations", lambda a: pytest.fail("不该读货源"))
    out = w.admit(want=0)
    assert out["ready"] == [] and out["untouched"] == ["B0A", "B0B", "B0C"]


def test_more_names_than_one_batch_are_all_judged(monkeypatch):
    asins = [f"B{i:03d}" for i in range(120)]
    w = World(monkeypatch, asins=asins)
    out = w.admit(want=500)
    assert len(out["ready"]) == 120 and out["untouched"] == []


# ── 只查库的闸 ───────────────────────────────────────────────────────

def test_a_name_that_is_not_in_the_product_library_is_refused(monkeypatch):
    """清单只定范围,不免任何闸:表上点了名,库里没有照样不上。"""
    w = World(monkeypatch, asins=("B0A",))
    w.products = {}
    assert only_reason(w.admit()) == "产品库里没有这个产品的可用数据(没采集过或没有标题)"
    assert w.llm_calls == []


@pytest.mark.parametrize("status,shown", [("rejected", "rejected"), ("pending", "pending"),
                                          (None, "还没审核")])
def test_a_product_that_did_not_pass_audit_is_refused(monkeypatch, status, shown):
    w = World(monkeypatch, asins=("B0A",))
    w.obs["B0A"] = obs("B0A", audit_status=status)
    assert only_reason(w.admit()) == f"审核没通过(审核状态:{shown})"


def test_the_approved_literal_is_the_one_the_walmart_pool_uses():
    """沃尔玛侧没有可引用的常量,各处 SQL 直接写字面量;那边改了写法这里会红。"""
    assert f"audit_status = '{ebay.AUDIT_APPROVED}'" in inspect.getsource(product_pool)


def test_a_product_without_an_amazon_node_is_named(monkeypatch):
    w = World(monkeypatch, asins=("B0A",))
    w.obs["B0A"] = obs("B0A", browse_node_id=None)
    assert only_reason(w.admit()) == "产品没有亚马逊类目节点"


@pytest.mark.parametrize("verdict", [ebay.CATMAP_NONE, ebay.CATMAP_NOT_HIGH, ebay.CATMAP_NOT_LEAF,
                                     ebay.CATMAP_EXCLUDED])
def test_each_category_mapping_problem_is_named_with_the_amazon_node(monkeypatch, verdict):
    w = World(monkeypatch, asins=("B0A",))
    w.verdicts = {"n1": (verdict, "63861")}
    assert only_reason(w.admit()) == f"类目{verdict}(亚马逊节点 n1)"


def test_a_failed_mapping_read_fails_the_run_instead_of_reading_as_no_mapping(monkeypatch):
    """读不到 ≠ 没有映射:把读失败当成「没有映射」会让整张表静默地一条不上。"""
    w = World(monkeypatch)

    def boom(*a):
        raise RuntimeError("库里没有 sandbox EBAY_US 的 eBay 类目树")
    monkeypatch.setattr(adm.ebay_catmap, "category_verdicts", boom)
    with pytest.raises(RuntimeError, match="类目树"):
        w.admit()


def test_a_brand_owned_by_another_ebay_account_is_refused_by_name(monkeypatch):
    w = World(monkeypatch, asins=("B0A",))
    w.owners = {"acme": "acct_b"}
    assert only_reason(w.admit()) == "品牌「acme」已归 eBay 账号 acct_b"


def test_a_brand_this_account_already_owns_is_fine_and_no_brand_is_not_exclusive(monkeypatch):
    w = World(monkeypatch, asins=("B0A", "B0B"))
    w.owners = {"acme": "acct_a"}
    w.products["B0B"]["brand"] = "Generic"                      # 没标品牌:不参与品牌排他
    out = w.admit()
    assert [(r["asin"], r["brand_key"]) for r in out["ready"]] == [("B0A", "acme"), ("B0B", None)]


# ── 读货源数据的闸 ───────────────────────────────────────────────────

@pytest.mark.parametrize("over", [{"fresh": False}, {"scraped_at": None, "fresh": False}])
def test_stale_or_missing_amazon_data_is_not_listed(monkeypatch, over):
    w = World(monkeypatch, asins=("B0A",))
    w.obs["B0A"] = obs("B0A", **over)
    assert only_reason(w.admit()) == \
        f"亚马逊数据超过 {ebay.OBSERVATION_MAX_AGE_HOURS} 小时没更新或没采过"


@pytest.mark.parametrize("over,needle", [
    ({"offer_condition": "Used - Good"}, "二手/翻新"),
    ({"outcome": "not_found"}, "亚马逊已下架"),
    ({"stock_state": "out_of_stock", "stock_count": 0}, "缺货"),
    ({"stock_status": "Currently unavailable"}, "亚马逊货源现在不能卖:Currently unavailable"),
    ({"stock_count": 3}, f"亚马逊库存不足 {amz_source.MIN_INVENTORY}"),
    ({"stock_count": None, "stock_state": None}, "亚马逊库存未知"),
])
def test_a_source_that_cannot_be_sold_right_now_is_not_listed(monkeypatch, over, needle):
    w = World(monkeypatch, asins=("B0A", "B0B"))
    w.obs["B0A"] = obs("B0A", **over)
    out = w.admit()
    assert [r["asin"] for r in out["ready"]] == ["B0B"]
    assert needle in only_reason(out)


def test_in_stock_without_a_count_is_treated_as_in_stock(monkeypatch):
    """有货但没采到具体数量:按沃尔玛侧同一个保守量算,不当成库存未知。"""
    w = World(monkeypatch, asins=("B0A",))
    w.obs["B0A"] = obs("B0A", stock_count=None, stock_state="in_stock")
    assert len(w.admit()["ready"]) == 1
    assert amz_source.IN_STOCK_QTY >= amz_source.MIN_INVENTORY


@pytest.mark.parametrize("over,verdict,why", [
    ({}, True, ""),
    ({"stock_count": 4}, False, "亚马逊库存不足"),
    ({"stock_count": 0, "stock_state": "out_of_stock"}, False, "亚马逊货源现在不能卖"),
    ({"outcome": "not_found", "stock_count": None, "stock_state": None}, False, "亚马逊已下架"),
    ({"stock_count": None, "stock_state": None}, None, "亚马逊库存未知"),
    ({"outcome": "blocked", "stock_count": None, "stock_state": None}, None, "采集没成功(结局 blocked)"),
    ({"outcome": "parse_failed", "stock_count": 20}, None, "采集没成功(结局 parse_failed)"),
    ({"outcome": None}, True, ""),                                  # 补列之前的历史行:成功采集
    ({"outcome": "OK"}, True, ""),
])
def test_the_stock_verdict_has_three_answers_and_unreadable_is_not_out_of_stock(over, verdict, why):
    """能卖 / 不能卖 / 这次没读出来。清零要有正面证据;采集失败的快照、看不出库存的页面
    都只是「没读出来」(同步遇到它不动,上架遇到它不上)。"""
    got, text = ebay_source.stock_verdict(obs("B0A", **over))
    assert got is verdict and why in text
    assert ebay_source.sellable(obs("B0A", **over)) == (verdict is True, text)


def test_the_readable_scrape_outcomes_are_the_walmart_side_literals():
    """沃尔玛侧没有可引用的常量(不在允许调用清单里);那边改了写法这里会红。"""
    from services import maintenance_intents, product_ingest
    assert product_ingest.OUTCOME_OK == ebay.SCRAPE_OK
    assert f'== "{ebay.SCRAPE_GONE}"' in inspect.getsource(maintenance_intents.classify)
    assert f"COALESCE(sn.outcome, '{ebay.SCRAPE_OK}') = '{ebay.SCRAPE_OK}'" in \
        inspect.getsource(maintenance_intents)                      # 空 outcome 按成功采集算


def test_sellable_is_the_one_answer_for_listing_and_sync():
    assert ebay_source.sellable(obs("B0A")) == (True, "")
    ok, why = ebay_source.sellable(obs("B0A", stock_count=4))
    assert ok is False and why == f"亚马逊库存不足 {amz_source.MIN_INVENTORY}"
    assert ebay_source.sellable(obs("B0A", stock_count=amz_source.MIN_INVENTORY))[0] is True
    assert ebay_source.sellable(obs("B0A", stock_count=0, stock_state="in_stock"))[0] is False


def test_custom_products_are_skipped(monkeypatch):
    w = World(monkeypatch, asins=("B0A",))
    w.products["B0A"]["is_custom"] = True
    assert only_reason(w.admit()) == "定制品"


@pytest.mark.parametrize("bands,over,reason", [
    (None, {}, "这个账号没有可用的定价配置"),
    (BANDS, {"shipping": None}, "落地价算不出来(亚马逊单价或运费没采到)"),
    ([(Decimal("0"), Decimal("5"), Decimal("2"))], {}, "定价表有缺口:落地价 10.0 不在任何区间里"),
])
def test_a_price_that_cannot_be_computed_is_never_defaulted(monkeypatch, bands, over, reason):
    w = World(monkeypatch, asins=("B0A",))
    w.products["B0A"].update(over)
    out = w.admit(bands=bands)
    assert out["ready"] == [] and only_reason(out) == reason
    assert w.llm_calls == []                                    # 价都算不出,不花钱找属性


def test_a_category_whose_aspects_are_not_synced_is_named_once(monkeypatch):
    w = World(monkeypatch)
    w.meta = {}
    out = w.admit()
    assert out["ready"] == [] and out["unsynced_categories"] == ["63861"]
    assert set(out["reasons"].values()) == \
        {"类目 63861 的属性没同步(先跑 ebay_taxonomy_sync -p categories=)"}


def test_dry_run_uses_only_the_llm_cache_and_says_what_is_pending(monkeypatch):
    w = World(monkeypatch, asins=("B0A",))
    w.llm = None                                                # 缓存里没有
    out = w.admit(cache_only=True)
    assert w.llm_calls == [("B0A", True)]
    assert only_reason(out) == adm.PENDING_LLM


def test_one_failed_llm_call_does_not_take_the_rest_down(monkeypatch):
    w = World(monkeypatch, asins=("B0A", "B0B"))
    answers = iter([TimeoutError("慢"), {"Brand": "Unbranded", "Type": "Towel"}])

    def ask(conn, product, rules, *, cache_only=False):
        value = next(answers)
        if isinstance(value, Exception):
            raise value
        return value
    monkeypatch.setattr(adm.ebay_conform, "ask_aspects", ask)
    out = w.admit()
    assert [r["asin"] for r in out["ready"]] == ["B0B"]
    assert only_reason(out) == "LLM 调用失败:TimeoutError"


def test_a_missing_required_aspect_refuses_the_listing(monkeypatch):
    w = World(monkeypatch, asins=("B0A",))
    w.llm = {"Brand": "Unbranded", "Type": "Blanket"}           # 不在 eBay 给的取值里
    assert only_reason(w.admit()) == "缺必填属性:Type"


def test_non_https_images_refuse_the_listing(monkeypatch):
    w = World(monkeypatch, asins=("B0A",))
    w.products["B0A"]["images"] = ["http://img.example/1.jpg"]
    out = w.admit()
    assert out["ready"] == [] and "图" in only_reason(out)


def test_identical_content_is_listed_once_per_account(monkeypatch):
    """同账号两条内容一样的刊登是 eBay 的重复刊登:本轮内、与已有的,都只留一条。"""
    w = World(monkeypatch, asins=("B0A", "B0B"))
    w.products["B0B"]["title"] = w.products["B0A"]["title"]
    out = w.admit()
    assert [r["asin"] for r in out["ready"]] == ["B0A"]
    assert only_reason(out) == "发出去的内容与本账号已有的刊登相同"

    w2 = World(monkeypatch, asins=("B0A",))
    sig = out["ready"][0]["content"]["signature"]
    w2.sigs = {sig: "EOLDSKU00001"}
    assert w2.admit()["ready"] == []


def test_resuming_a_reserved_row_runs_the_same_gates_with_its_own_category(monkeypatch):
    w = World(monkeypatch, asins=("B0A",))
    listing = {"asin": "B0A", "category_id": 63861}
    content, price, why = adm.prepare_listed(None, ACCT, BANDS, listing)
    assert why == "" and price == "20.00" and content["title"].startswith("Cotton")
    w.obs["B0A"] = obs("B0A", stock_count=0, stock_state="out_of_stock")
    assert "缺货" in adm.prepare_listed(None, ACCT, BANDS, listing)[2]
    assert adm.prepare_listed(None, ACCT, BANDS, {"asin": "B0A", "category_id": None})[2] == \
        "登记行没有类目"


# ── 货源读取(沙箱 PG)───────────────────────────────────────────────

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
def source_rows(monkeypatch):
    import psycopg
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    tag = uuid.uuid4().hex[:6].upper()
    asins = {k: f"T{tag}{k}" for k in ("NEW", "OLD", "ZIP", "NONE")}

    def snap(c, asin, age, **cols):
        cols = {"price": 10, "shipping": 0, "stock_count": 20, "stock_state": "in_stock",
                "outcome": "ok", "scrape_params": "{}", "raw": "{}", **cols}
        c.execute(
            "INSERT INTO catalog.snapshots (marketplace, asin, scraped_at, price, shipping, "
            "stock_count, stock_state, outcome, scrape_params, raw) VALUES "
            "('US', %s, now() - %s::interval, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)",
            (asin, age, cols["price"], cols["shipping"], cols["stock_count"],
             cols["stock_state"], cols["outcome"], cols["scrape_params"], cols["raw"]))

    with psycopg.connect(_DSN) as c:
        for key in ("NEW", "OLD", "ZIP"):
            c.execute("INSERT INTO catalog.products (marketplace, asin, title, audit_status, "
                      "browse_node_id) VALUES ('US', %s, 't', 'approved', ' 3741271 ')", (asins[key],))
        # NEW:两次观测,取新的那次;旧的那次价格不同,读错了会看出来
        snap(c, asins["NEW"], "30 hours", price=99)
        snap(c, asins["NEW"], "1 hour", price=12.5, shipping=None, stock_count=None,
             raw='{"stock_status": "In Stock", "offer_condition": "Used - Good"}')
        snap(c, asins["OLD"], "49 hours")
        # ZIP:最新一次邮编校验没对上,不算;退回上一次
        snap(c, asins["ZIP"], "1 hour", price=77, scrape_params='{"zip_verify": "mismatch"}')
        snap(c, asins["ZIP"], "5 hours", price=8)
    yield asins
    with psycopg.connect(_DSN) as c:
        c.execute("DELETE FROM catalog.snapshots WHERE asin = ANY(%s)", (list(asins.values()),))
        c.execute("DELETE FROM catalog.products WHERE asin = ANY(%s)", (list(asins.values()),))


@needs_pg
def test_pg_observations_read_the_latest_valid_snapshot(source_rows):
    got = ebay_source.observations(list(source_rows.values()) + [None, ""])
    new, old, zipped, none = (got[source_rows[k]] for k in ("NEW", "OLD", "ZIP", "NONE"))

    assert (new.price, new.fresh, new.browse_node_id, new.audit_status) == \
        (12.5, True, "3741271", "approved")
    assert new.shipping is None and new.stock_count is None     # 没采到就是 None,不是 0
    assert (new.stock_status, new.offer_condition) == ("In Stock", "Used - Good")

    assert old.fresh is False and old.scraped_at is not None    # 超过 48 小时
    assert zipped.price == 8.0                                  # 邮编没对上的那次不算
    assert (none.scraped_at, none.fresh, none.browse_node_id, none.audit_status) == \
        (None, False, None, None)                               # 库里没有也有一行,字段全空
    assert len(got) == 4


def test_observations_of_nothing_do_not_touch_the_database(monkeypatch):
    monkeypatch.setattr(ebay_source.db, "pg_conn", lambda *a, **k: pytest.fail("不该连库"))
    assert ebay_source.observations([]) == {}
