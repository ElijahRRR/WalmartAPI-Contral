"""PFAS 类「不含」宣称的判据与三个接点(2026-12-22)。

生产实证(2026-11 两个被删的品):标题干净,五点写 PFAS-free、描述写
"NO PFAS or BPA",上架时 LLM 自己又往 state_chemical_disclosure 里编了一句
"It is BPA-free and PFAS-free."。所以三处都要钉:审核 L0、LLM 出参、整份载荷。
"""

import time
from types import SimpleNamespace

import pytest

from registry import resources
from services import audit_phase0, audit_reason, audit_rules, mp_mapper, pfas_claims
from services.audit_models import ProductInfo
from tests.test_listing_rejects import needs_pg, pg  # noqa: F401  (pg 是夹具)
from workflows import list_new as ln, product_audit


@pytest.fixture(autouse=True)
def _freshness_without_db(monkeypatch):
    """同 tests/test_list_new:本文件不连库,缺省当"从没采过"。"""
    monkeypatch.setattr(ln.amz_source, "latest_seen", lambda asins: {
        a: ln.amz_source.Seen(None, None, False) for a in asins})


CLAIMS = [
    # 生产原句
    "plastic-free, and PFAS-free food storage set",
    "NO PFAS or BPA,Just peace of mind!",
    "It is BPA-free and PFAS-free.",
    # 政策逐字
    "PFAS-Free", "PFOA-Free", "PFOS-Free", "PTFE-Free",
    "Free of Intentionally Added PFAS (PFOA, PFOS, PTFE)",
    # 字形
    "PFAS\u2011Free", "PFAS&#8209;Free", "PFAS-Free\u2122 technology", "PFASFree",
    "<b>PFAS</b> Free", "P.F.A.S-free", "PFAS\u200bFree",
    # 清单
    "BPA, PFAS, and lead free", "PFOA/PFOS/PTFE/Lead/Cadmium-Free",
    "Free from:<ul><li>PFAS</li><li>BPA</li></ul>",
    "free of harmful chemicals like, PTFE, PFOA, lead, cadmium",
    "Thick Teflon (BPA & PFOA free)", "without any PFOA, PFOS",
    # 其他说法
    "zero PFAS", "0% PFAS", "non-PFAS", "contains no PFAS", "doesn\u2019t contain any PFAS",
    "not made with PFOA or PFOS", "never uses PFAS", "PFAS: None", "PFAS not added",
    "no forever chemicals", "Teflon-free", "PFC-free waterproof membrane",
    "Not only PFAS-free but also dishwasher safe",
    # 清单左边的 containers / tested / coffee filters 是名词,不是「去除、含有」
    # (首版用词干匹配,保鲜盒这个出事品类的常见写法整个漏过)
    "Our glass food storage containers are BPA, PFAS, and lead free",
    "Glass Food Storage Containers with Lids PFAS & BPA Free",
    "Set contains 3 glass containers, PFAS and BPA free",
    "Third-party tested to be PFAS, BPA, and phthalate free",
    "Unbleached coffee filters PFAS and chlorine free",
    "Reusable filter: BPA, PFOA, PTFE free",
    # 冠词 / 限定词 / e.g. / 换行不该改变结论
    "Our fabric is not treated with PFAS", "without a PTFE coating",
    "free of any harmful PTFE coating", "No toxic Teflon coating, just ceramic",
    "Free of harmful chemicals (e.g. PFAS, PFOA, lead)", "Made w/o PFAS",
    "Free from\n- PFAS\n- BPA", "\u2716 PFAS \u2716 PFOA", "Never uses PTFE",
    # 同一句里 PTFE 是材料、PFOA 是宣称
    "Made with PTFE, PFOA free",
    "free of the toxic chemicals found in nonstick pans, including PTFE and PFOA",
    # 说水不含也照拦(政策按"文案里出现这句话"判)
    "Enjoy drinking water free of PFAS, lead and chlorine",
]
NOT_CLAIMS = [
    # 材料正面写
    "PTFE Thread Seal Tape", "PTFE-coated baking mat", "This cookware contains PTFE coating",
    "Made with PTFE and BPA-free plastic", "BPA-free, PTFE coated",
    "free of BPA, PTFE coating ensures easy release", "No sticking with PTFE coating",
    "PTFE Free Shipping", "Teflon coating\nFree of charge returns", "Size 0 PTFE gasket",
    "Item No PTFE-12", "Won't scratch your Teflon pans", "Free of BPA - PTFE nonstick surface",
    # 部件 / 去除 / 检测
    "No Teflon tape needed", "Do not use PTFE products with bleach",
    "Removes PFAS from water", "Reduces PFAS, lead, BPA-free housing", "PFAS test kit",
    # 反声明 / 披露
    "This product is not PFAS-free", "WARNING: contains PTFE, a PFAS chemical",
    # 别的 free / 同形缩写
    "BPA-free", "Fluoride-free toothpaste", "LED driver without PFC", "",
    "learn about PFAS and stay free",
    # PTFE 当材料卖的正经商品:否定词说的是别的事
    "No drips, durable PTFE seats, brass ball valve", "Zero leakage PTFE seat",
    "No-drip formula with PTFE for bike chains", "No residue, PTFE release sheet",
    "No more scrubbing with this PTFE grill mat", "Zero friction PTFE mouse skates",
    "flips eggs without damaging Teflon, ceramic or cast iron pans",
    "Without a Teflon-coated blade it sticks", "PTFE (asbestos-free) gasket sheet",
    "PTFE/Silicone septa, contamination free", "Teflon (BPA-free) baking liner",
    "Don\u2019t use metal utensils on Teflon pans", "Don't use on Teflon",
    "Never use Teflon pans near birds",
    # 电源的 PFC
    "Active PFC, fan-less, noise free, 80 Plus",
    "LED driver with PFC, dimmable & flicker free",
    # 去除 / 检测的宾语清单;五点被空格拼成一段
    "Removes up to 99% of chlorine, PFAS, lead & BPA-free",
    "Reduces chlorine taste and odor, PFAS, lead, BPA-free housing",
    "Filter reduces PFOA and PFAS Free gift box included",
    "Say no to PFAS in your water", "no worries about PFAS in water",
]


@pytest.mark.parametrize("text", CLAIMS)
def test_宣称句式都要认出来(text):
    assert pfas_claims.find(text), text


@pytest.mark.parametrize("text", NOT_CLAIMS)
def test_只是提到材料或反声明的不许命中(text):
    assert pfas_claims.find(text) == [], text


def test_超长脏文案不许卡死():
    """首版把清单写成一条嵌套重复的正则,9,200 字符要跑 16 秒 —— 审核一轮几十万个
    品,一条就能卡死一个 worker。"""
    t0 = time.monotonic()
    for bad in ("PFAS and a and b and c " * 400, "PFAS-a b c-" * 500,
                "no " * 3000 + "PFAS", "free of " + "x, " * 3000,
                "no drip PTFE " * 1500, "PTFE, " * 3000 + "free",
                "no " + "chemical nonstick " * 300 + "zzz PFAS"):
        pfas_claims.find(bad)
    assert time.monotonic() - t0 < 3


# ── 审核 L0 ────────────────────────────────────────────────────────────────────

def _ctx(**kw):
    from tests.test_audit_phase0 import _ctx as mk
    return mk(**kw)


def test_审核硬拒_标题五点描述任一处():
    late = ["a", "b", "c", "d", "e", "It is PFAS-free"]        # 第 6 条也要扫到
    for p in (ProductInfo(asin="B0T", title="PFAS-Free Pan"),
              ProductInfo(asin="B0T", title="Glass Box", bullet_points=late),
              ProductInfo(asin="B0T", title="Glass Box",
                          long_description="x" * 1500 + " NO PFAS or BPA")):
        r = audit_phase0.check(p, _ctx())
        assert r.blocked, p
        (h,) = r.hits
        assert (h.rule_code, h.penalty) == ("phase0_pfas_claim", -100)
        assert h.detail["category"] == resources.AUDIT_PFAS_POLICY == "PFAS Chemicals"
        assert "PFAS" in audit_reason.explain_hit(h.rule_code, h.detail)
    assert not audit_phase0.check(
        ProductInfo(asin="B0T", title="PTFE Thread Seal Tape"), _ctx()).blocked


def test_排在硬规则最后_类别进装配期对表():
    r = audit_phase0.check(ProductInfo(asin="B0T", title="PFAS-Free Pan Made in USA"),
                           _ctx())
    assert r.hits[0].rule_code == "phase0_made_in_usa"
    assert (resources.AUDIT_PFAS_POLICY, "AUDIT_PFAS_POLICY") in audit_rules.RULE_POLICIES


class _Listed:
    """假连接:`_report_only` 问「在不在架」时给固定答案,并记下问了几次。"""

    def __init__(self, listed):
        self.listed, self.asked = listed, 0

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params):
        self.asked += 1

    def fetchone(self):
        return (self.listed,)


def test_在架的品命中新规则只报数():
    """在架品一判拒,次日就会被建删除建议并真删;这一步由所有者定。判据是「在不在架」
    而不是「哪个 mode」:在架品也会从 audit_sheet / mode=stale 那边被重判。"""
    def oc(title):
        r = audit_phase0.check(ProductInfo(asin="B0T", title=title), _ctx())
        return SimpleNamespace(all_hits=r.hits)
    assert product_audit._report_only(_Listed(True), "B0T",
                                      oc("PFAS-Free Pan")) == "phase0_pfas_claim"
    assert product_audit._report_only(_Listed(False), "B0T", oc("PFAS-Free Pan")) is None
    conn = _Listed(True)                    # 别的硬拒照旧落结论,而且不该多查一次库
    assert product_audit._report_only(conn, "B0T", oc("Pan Made in USA")) is None
    assert conn.asked == 0


@needs_pg
@pytest.mark.parametrize("sku,missing,want", [
    ("B0PFASPG01", None, "phase0_pfas_claim"),          # 老码:sku = ASIN
    ("A7PFASPG0001", None, "phase0_pfas_claim"),        # 新码:经登记簿反查
    ("B0PFASPG01", "now()", None)])                     # 已从目录消失 = 不在架
def test_在不在架_两种编码都认(pg, sku, missing, want):
    asin = "B0PFASPG01"
    with pg.cursor() as cur:
        cur.execute("INSERT INTO catalog.listing_sources (store, sku, source_type,"
                    " source_key, workflow) VALUES ('PFAS_T1',%s,'amz',%s,'test')",
                    (sku, asin))
        cur.execute("INSERT INTO catalog.walmart_items"
                    " (store, sku, last_seen_at, missing_since)"
                    f" VALUES ('PFAS_T1', %s, now(), {missing or 'NULL'})", (sku,))
    hit = audit_phase0.check(ProductInfo(asin=asin, title="PFAS-Free Pan"), _ctx())
    assert product_audit._report_only(
        pg, asin, SimpleNamespace(all_hits=hit.hits)) == want


@needs_pg
def test_在架扫描整轮跑_PFAS_只点名别的照判(pg):
    """接线用例:主循环漏掉只报数那一支,下一轮 13:00 就会删掉全部在架命中。"""
    items = {"B0PFASRUN1": "PFAS-Free Glass Box", "B0USARUN01": "Pan Made in USA"}
    with pg.cursor() as cur:
        for asin, title in items.items():
            cur.execute("INSERT INTO catalog.products (marketplace, asin, title, brand,"
                        " audit_status) VALUES ('US',%s,%s,'Acme','approved')",
                        (asin, title))
            cur.execute("INSERT INTO catalog.walmart_items (store, sku, last_seen_at)"
                        " VALUES ('PFAS_T1',%s, now())", (asin,))
    for params in ({"mode": "online"}, {"mode": "pass"}):
        out = product_audit.run({**params, "stages": "L0", "execute": True})
        assert "只报数、未判拒、不会删除" in out and "B0PFASRUN1" in out, out
        with pg.cursor() as cur:
            cur.execute("SELECT asin, audit_status FROM catalog.products"
                        " WHERE asin = ANY(%s)", (list(items),))
            assert dict(cur.fetchall()) == {"B0PFASRUN1": "approved",
                                            "B0USARUN01": "rejected"}


# ── LLM 出参与载荷 ─────────────────────────────────────────────────────────────

_SPEC = {"properties": {"state_chemical_disclosure": {"type": "string"},
                        "material": {"type": "string"},
                        "additional_features": {"type": "array"}}}


def test_LLM_自己编的宣称在出参侧清掉():
    got = mp_mapper.finalize_visible("Food Storage", {
        "state_chemical_disclosure": "Glass. It is BPA-free and PFAS-free.",
        "material": "PFAS-free glass",
        "additional_features": ["Stackable", "PFAS-Free"]}, _SPEC)
    assert got["state_chemical_disclosure"] == "None"     # 官方:没有要披露的填 None
    assert "material" not in got
    assert got["additional_features"] == ["Stackable"]
    # 真披露一个字不动
    keep = "WARNING: contains PTFE"
    assert mp_mapper.finalize_visible("Cookware", {"state_chemical_disclosure": keep},
                                      _SPEC)["state_chemical_disclosure"] == keep


def test_披露字段是数组型时删掉而不是塞字符串():
    spec = {"properties": {"state_chemical_disclosure": {"type": "array"}}}
    assert "state_chemical_disclosure" not in mp_mapper.finalize_visible(
        "P", {"state_chemical_disclosure": ["PFAS-free"]}, spec)


def test_源文案四处都扫():
    base = {"asin": "B0T", "title": "Glass Box", "attrs": {}}
    assert mp_mapper.source_claims(base) == []
    for p in ({**base, "title": "PFAS-Free Box"},
              {**base, "attrs": {"bullet_points": ["x", "PFAS-free set"]}},
              {**base, "attrs": {"description": "NO PFAS or BPA"}},
              {**base, "variant_attributes": "color=PFAS-Free Black"}):
        assert mp_mapper.source_claims(p), p


def test_整份载荷兜底扫描点名字段():
    assert ln._payload_claims({"productName": "Box"}, {"sku": "A1"}) is None
    why = ln._payload_claims({"color": "PFAS-Free Black"}, {})
    assert "color" in why and "PFAS-Free" in why


def test_LLM_填的_Orderable_字段也清宣称(monkeypatch):
    raw = {"visible": {}, "orderable": {"stateRestrictions": "PFAS-Free", "q": 1}}
    monkeypatch.setattr(ln.pt_spec, "orderable_spec", lambda: {})
    monkeypatch.setattr(ln.mp_mapper, "build_llm_messages", lambda *a, **k: [])
    monkeypatch.setattr(ln.mp_mapper, "reuse_sig", lambda *a, **k: "S")
    monkeypatch.setattr(ln.mp_mapper, "split_llm_output",
                        lambda r: (r["visible"], r["orderable"]))
    monkeypatch.setattr(ln.mp_mapper, "finalize_visible", lambda pt, rv, spec, **k: rv)
    monkeypatch.setattr(ln.llm_cache, "get", lambda c, k: raw)
    assert ln._map_llm(object(), "Cups", {}, {"asin": "B0X"})[1] == {"q": 1}


def test_空跑的_spec_预检也扫整份载荷(monkeypatch):
    """空跑说"能过"、真跑才拦下,等于空跑白看。"""
    import contextlib
    from tests.test_list_new import _sheet_row, _wire_dry_env
    _wire_dry_env(monkeypatch, [_sheet_row(2, store="T1", asin="B0AAAAAOK1")])
    monkeypatch.setattr(ln.db, "pg_conn",
                        lambda **kw: contextlib.nullcontext(object()))
    monkeypatch.setattr(ln, "_map_llm", lambda *a, **k: ({"color": "PFAS-Free Black"}, {}))
    monkeypatch.setattr(ln, "_variant_plan", lambda *a, **k: None)
    monkeypatch.setattr(ln.mp_mapper, "build_orderable", lambda *a, **k: {})
    monkeypatch.setattr(ln.mp_conform, "conform",
                        lambda *a, **k: (a[2], a[3], [], []))
    out = ln.run({"execute": False, "check_spec": "1"})
    assert "✗ B0AAAAAOK1 载荷含 PFAS 类宣称" in out


def test_上架行闸_写清理由且不进预备期(monkeypatch):
    from tests.test_list_new import _sheet_row, fake_verdicts
    rows = [_sheet_row(2, asin="B0PFASBAD1"), _sheet_row(3, asin="B0GOODONE1")]
    base = {"title": "Steel Widget Pro", "price": 20.0, "stock": 50,
            "stock_state": "in_stock", "lead_days": 2, "channel": "FBM",
            "shipping": 3.0, "images": [f"i{i}" for i in range(6)]}
    bullets = [f"Bullet {i} describing the widget in detail" for i in range(5)]
    products = {
        "B0PFASBAD1": {**base, "asin": "B0PFASBAD1",
                       "attrs": {"bullet_points": bullets + ["NO PFAS or BPA"]}},
        "B0GOODONE1": {**base, "asin": "B0GOODONE1",
                       "attrs": {"bullet_points": bullets}}}
    monkeypatch.setattr(ln.listing_sheet, "read_rows", lambda: rows)
    monkeypatch.setattr(ln, "load_verdicts", lambda a: fake_verdicts(rows))
    monkeypatch.setattr(ln, "_load_gate_state", lambda asins: ln._GateState(
        set(), {}, set(), {}, set(), {"banned_pts": set(), "brands": set()}, {}))
    monkeypatch.setattr(ln, "_load_quota", lambda: {})
    monkeypatch.setattr(ln.store_limits, "price_multipliers",
                        lambda: {"T1": {"fbm_range1": "200%"}})
    monkeypatch.setattr(ln.stores_svc, "load_stores", lambda names=None: [{"name": "T1"}])
    monkeypatch.setattr(ln.pt_spec, "load_pt", lambda pt: {"required": [], "properties": {}})
    monkeypatch.setattr(ln.amz_source, "fetch_products", lambda a: products)
    out = ln.run({"execute": False})
    assert "PFAS 宣称 1" in out and "NO PFAS" in out
    assert "共 1 行将进入" in out


def test_预备期载荷命中不领号也不炸整轮(monkeypatch):
    from tests.test_list_new import _PRODUCT_OK, _sheet_row, _wire_execute_env
    rows = [_sheet_row(2, asin="B0AAAAAOK1"), _sheet_row(3, asin="B0AAAAAOK2")]
    seen = _wire_execute_env(monkeypatch, rows, {
        r["asin"]: {**_PRODUCT_OK, "asin": r["asin"]} for r in rows})
    n = iter(["载荷含 PFAS 类宣称", None])
    import threading
    lock = threading.Lock()

    def first_only(v, o):
        with lock:
            return next(n)
    monkeypatch.setattr(ln, "_payload_claims", first_only)
    out = ln.run({"execute": True})
    assert "载荷含 PFAS 宣称 1" in out and len(seen["claim_wants"]) == 1
