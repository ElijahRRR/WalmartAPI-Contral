"""services/ebay_admission + ebay_source:选品准入与货源读取(设计 §6.1、§3.2)。

准入的每道闸用假的上游验(候选池、类目映射、占用、货源、属性都可控);货源读取那条
SQL 在沙箱 PG 上对真表跑(列名写错、口径写错只有真库能发现)。
"""

import os
import socket
import uuid
from decimal import Decimal

import pytest

from registry import ebay
from services import ebay_admission as adm, ebay_source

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
    base = dict(asin=asin, audit_status="pass", browse_node_id="n1", scraped_at="2026-12-10",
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
    """可控的上游。缺省:三个候选全部能上。"""

    def __init__(self, monkeypatch, asins=("B0A", "B0B", "B0C")):
        self.scored = [{"asin": a, "brand": "Acme", "manufacturer": None,
                        "score": 100 - i} for i, a in enumerate(asins)]
        self.gated = {"库存不足": 4}
        self.obs = {a: obs(a) for a in asins}
        self.products = {a: product(a) for a in asins}
        self.verdicts = {"n1": (ebay.CATMAP_OK, "63861")}
        self.held, self.owners, self.sigs = {}, {}, {}
        self.meta = {"63861": META}
        self.llm = {"Brand": "Unbranded", "Type": "Towel"}
        self.llm_calls: list = []
        self.fetched: list = []
        m = monkeypatch.setattr
        m(adm.product_pool, "load", lambda conn, win: {"pool": []})
        m(adm.product_pool, "score_all", lambda data: (list(self.scored), dict(self.gated)))
        m(adm.ebay_source, "observations", lambda asins: {a: self.obs[a] for a in asins
                                                          if a in self.obs})
        m(adm.ebay_catmap, "category_verdicts",
          lambda env, mkt, nodes: {n: self.verdicts.get(n, (ebay.CATMAP_NONE, None))
                                   for n in nodes})
        m(adm.ebay_listings, "holders", lambda conn, env, asins: dict(self.held))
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

    def select(self, want=10, bands=BANDS, **kw):
        return adm.select(None, ACCT, bands, want=want, **kw)


def only_reason(out):
    assert len(out["skipped"]) == 1, dict(out["skipped"])
    return next(iter(out["skipped"]))


# ── 都能上 ───────────────────────────────────────────────────────────

def test_candidates_come_out_in_score_order_with_content_and_price(monkeypatch):
    w = World(monkeypatch)
    out = w.select()
    assert [r["asin"] for r in out["ready"]] == ["B0A", "B0B", "B0C"]
    first = out["ready"][0]
    assert first["price"] == "20.00" and first["category_id"] == "63861"
    assert first["brand_key"] == "acme"
    assert first["content"]["aspects"] == {"Brand": ["Unbranded"], "Type": ["Towel"]}
    assert out["pool"] == 3 and out["gated"] == {"库存不足": 4} and not out["skipped"]


def test_it_stops_at_the_number_asked_for_and_does_not_pay_for_more(monkeypatch):
    w = World(monkeypatch)
    out = w.select(want=1)
    assert [r["asin"] for r in out["ready"]] == ["B0A"]
    assert [c[0] for c in w.llm_calls] == ["B0A"]               # 没为用不上的候选调 LLM


def test_asking_for_none_touches_nothing(monkeypatch):
    w = World(monkeypatch)
    monkeypatch.setattr(adm.product_pool, "load", lambda *a: pytest.fail("不该读候选池"))
    assert w.select(want=0)["ready"] == []


def test_score_only_orders_and_never_eliminates(monkeypatch):
    w = World(monkeypatch)
    for row in w.scored:
        row["score"] = 0                                        # eBay 上都没销量:分数再低也不淘汰
    assert len(w.select()["ready"]) == 3


# ── 只查库的闸 ───────────────────────────────────────────────────────

@pytest.mark.parametrize("holder,reason", [
    (("acct_a", "published"), "本账号已占位或已上架"),
    (("acct_b", "reserved"), "已被别的 eBay 账号占着"),
    (("acct_b", "rejected"), "被 eBay 拒过(不再自动上)"),
    (("acct_a", "rejected"), "被 eBay 拒过(不再自动上)"),
])
def test_a_product_already_held_on_ebay_is_skipped_with_who_holds_it(monkeypatch, holder, reason):
    w = World(monkeypatch, asins=("B0A",))
    w.held = {"B0A": holder}
    out = w.select()
    assert out["ready"] == [] and only_reason(out) == reason
    assert out["examples"][reason] == ["B0A"] and w.fetched == []


def test_a_product_without_an_amazon_node_is_named(monkeypatch):
    w = World(monkeypatch, asins=("B0A",))
    w.obs["B0A"] = obs("B0A", browse_node_id=None)
    assert only_reason(w.select()) == "产品没有亚马逊类目节点"


@pytest.mark.parametrize("verdict", [ebay.CATMAP_NONE, ebay.CATMAP_NOT_HIGH, ebay.CATMAP_NOT_LEAF])
def test_each_category_mapping_problem_is_counted_under_its_own_name(monkeypatch, verdict):
    w = World(monkeypatch, asins=("B0A",))
    w.verdicts = {"n1": (verdict, "63861")}
    assert only_reason(w.select()) == "类目" + verdict


def test_a_failed_mapping_read_fails_the_run_instead_of_reading_as_no_mapping(monkeypatch):
    """读不到 ≠ 没有映射:把读失败当成「没有映射」会让整池静默地一条不上。"""
    w = World(monkeypatch)

    def boom(*a):
        raise RuntimeError("库里没有 sandbox EBAY_US 的 eBay 类目树")
    monkeypatch.setattr(adm.ebay_catmap, "category_verdicts", boom)
    with pytest.raises(RuntimeError, match="类目树"):
        w.select()


def test_a_brand_owned_by_another_ebay_account_is_skipped(monkeypatch):
    w = World(monkeypatch, asins=("B0A",))
    w.owners = {"acme": "acct_b"}
    assert only_reason(w.select()) == "品牌已归别的 eBay 账号"


def test_a_brand_this_account_already_owns_is_fine_and_no_brand_is_not_exclusive(monkeypatch):
    w = World(monkeypatch, asins=("B0A", "B0B"))
    w.owners = {"acme": "acct_a"}
    w.scored[1]["brand"] = "Generic"                            # 没标品牌:不参与品牌排他
    out = w.select()
    assert [(r["asin"], r["brand_key"]) for r in out["ready"]] == [("B0A", "acme"), ("B0B", None)]


# ── 读货源数据的闸 ───────────────────────────────────────────────────

def test_missing_product_data_is_named(monkeypatch):
    w = World(monkeypatch, asins=("B0A",))
    w.products = {}
    assert only_reason(w.select()) == "产品中心没有可用的产品数据"


@pytest.mark.parametrize("over", [{"fresh": False}, {"scraped_at": None, "fresh": False}])
def test_a_stale_or_missing_observation_is_not_listed(monkeypatch, over):
    w = World(monkeypatch, asins=("B0A",))
    w.obs["B0A"] = obs("B0A", **over)
    assert only_reason(w.select()) == f"亚马逊观测超过 {ebay.OBSERVATION_MAX_AGE_HOURS} 小时或没有"


def test_a_used_or_renewed_source_offer_is_not_listed_as_new(monkeypatch):
    w = World(monkeypatch, asins=("B0A", "B0B"))
    w.obs["B0A"] = obs("B0A", offer_condition="Used - Good")
    out = w.select()
    assert [r["asin"] for r in out["ready"]] == ["B0B"]
    assert only_reason(out) == "货源是二手/翻新(上架一律按全新发)"


def test_custom_products_are_skipped(monkeypatch):
    w = World(monkeypatch, asins=("B0A",))
    w.products["B0A"]["is_custom"] = True
    assert only_reason(w.select()) == "定制品"


@pytest.mark.parametrize("bands,over,reason", [
    (None, {}, "这个账号没有可用的定价配置"),
    (BANDS, {"shipping": None}, "落地价算不出来(亚马逊单价或运费没采到)"),
    ([(Decimal("0"), Decimal("5"), Decimal("2"))], {}, "定价表有缺口:落地价 10.0 不在任何区间里"),
])
def test_a_price_that_cannot_be_computed_is_never_defaulted(monkeypatch, bands, over, reason):
    w = World(monkeypatch, asins=("B0A",))
    w.products["B0A"].update(over)
    out = w.select(bands=bands)
    assert out["ready"] == [] and only_reason(out) == reason
    assert w.llm_calls == []                                    # 价都算不出,不花钱找属性


def test_a_category_whose_aspects_are_not_synced_is_named_once(monkeypatch):
    w = World(monkeypatch)
    w.meta = {}
    out = w.select()
    assert out["ready"] == [] and out["unsynced_categories"] == ["63861"]
    assert out["skipped"]["类目属性没同步(先跑 ebay_taxonomy_sync -p categories=)"] == 3


def test_dry_run_uses_only_the_llm_cache_and_says_what_is_pending(monkeypatch):
    w = World(monkeypatch, asins=("B0A",))
    w.llm = None                                                # 缓存里没有
    out = w.select(cache_only=True)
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
    out = w.select()
    assert [r["asin"] for r in out["ready"]] == ["B0B"]
    assert only_reason(out) == "LLM 调用失败:TimeoutError"


def test_a_missing_required_aspect_refuses_the_listing(monkeypatch):
    w = World(monkeypatch, asins=("B0A",))
    w.llm = {"Brand": "Unbranded", "Type": "Blanket"}           # 不在 eBay 给的取值里
    assert only_reason(w.select()) == "缺必填属性:Type"


def test_non_https_images_refuse_the_listing(monkeypatch):
    w = World(monkeypatch, asins=("B0A",))
    w.products["B0A"]["images"] = ["http://img.example/1.jpg"]
    out = w.select()
    assert out["ready"] == [] and "图" in only_reason(out)


def test_identical_content_is_listed_once_per_account(monkeypatch):
    """同账号两条内容一样的刊登是 eBay 的重复刊登:本轮内、与已有的,都只留一条。"""
    w = World(monkeypatch, asins=("B0A", "B0B"))
    w.products["B0B"]["title"] = w.products["B0A"]["title"]
    out = w.select()
    assert [r["asin"] for r in out["ready"]] == ["B0A"]
    assert only_reason(out) == "发出去的内容与本账号已有的刊登相同"

    w2 = World(monkeypatch, asins=("B0A",))
    sig = out["ready"][0]["content"]["signature"]
    w2.sigs = {sig: "EOLDSKU00001"}
    assert w2.select()["ready"] == []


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
                      "browse_node_id) VALUES ('US', %s, 't', 'pass', ' 3741271 ')", (asins[key],))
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
        (12.5, True, "3741271", "pass")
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
