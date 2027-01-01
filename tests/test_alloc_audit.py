"""A0.5 存量审计回归:富化/冲突/画像/渠道对拍四个纯函数 + 品牌占用键口径。

含 2026-08-15 对抗式审查后补的护栏:SQL 列名字面量、排序可复现、
白名单判渠道、未归类不参与类目计数。
"""

import os
import socket
from collections import Counter
from pathlib import Path

import pytest

from services import brand_key as bk
from services import report_csv
from services import store_targets
from services import alloc_survey as sv
from workflows import alloc_audit as wf

# (store, sku, product_type, published_status)
ITEMS = [
    ("A085", "B0AAAA0001", "Socks", "PUBLISHED"),
    ("A107", "B0AAAA0001", "Socks", "PUBLISHED"),        # 同 ASIN 跨店
    ("A085", "A109-B0BBBB0002-02", "Hats", "PUBLISHED"),  # 三段式 sku
    ("A107", "B0CCCC0003", "Knives", "UNPUBLISHED"),      # 同品牌(Acme)跨店
    ("A085", "998877665544", None, "PUBLISHED"),          # numeric:提不出 asin
    ("DEAD1", "B0DDDD0004", "Socks", "PUBLISHED"),        # 已不在凭证表的店
]

META = {
    "B0AAAA0001": {"brand": "Acme", "manufacturer": None,
                   "walmart_pt": "Socks", "pt_source": "walmart_confirmed",
                   "fulfillment": "FBA"},
    "B0BBBB0002": {"brand": "Generic", "manufacturer": "Beta Works",
                   "walmart_pt": "Hats", "pt_source": "audit_llm",
                   "fulfillment": "FBA"},
    "B0CCCC0003": {"brand": "acme  ", "manufacturer": None,
                   "walmart_pt": "Knives", "pt_source": "audit_llm",
                   "fulfillment": "FBM"},
    "B0DDDD0004": {"brand": "N/A", "manufacturer": "none",
                   "walmart_pt": "Socks", "pt_source": None,
                   "fulfillment": None},
}

PT2CAT = {"Socks": "Fashion", "Hats": "Fashion", "Knives": "Home"}


@pytest.fixture
def enriched():
    return sv.enrich(ITEMS, META, PT2CAT)


# ── 品牌占用键(services/brand_key)──────────────────────────────────────

def test_brand_key_normalizes_and_falls_back_to_manufacturer():
    assert bk.brand_key("Acme") == bk.brand_key("acme  ") == "acme"
    assert bk.brand_key("  L'Oréal  Paris ") == "l'oréal paris"
    # brand 是占位符 → 用 manufacturer(真品牌常在这)
    assert bk.brand_key("Generic", "Beta Works") == "beta works"


def test_brand_key_none_when_all_placeholders():
    """两者皆占位符 = 真·无品牌:不占品牌,逐 ASIN 分配。

    这条是排他性的安全边:把 'OEM' 当品牌会把成千上万无关产品锁进一家店,
    而占用没有自动释放。
    """
    for b, m in (("N/A", "none"), ("unbranded", None), ("无品牌", "-"),
                 (None, None), ("", "  ")):
        assert bk.brand_key(b, m) is None


def test_placeholder_list_is_superset_of_both_upstreams():
    """占用键的噪声表必须 ⊇ 两个上游表(任一新增词都要先红)。

    漏一个词 = 一次大面积误锁(该词名下所有产品被锁进一家店,且占用无自动
    释放);多一个词只是少占一个品牌。方向明确,取并集。

    ⚠ 断言是**单向子集**,不是相等:2026-08-23 所有者把 generic/oem/various
    从 phase0 白名单撤下(交还品牌黑名单裁决),本表**不跟着撤** —— 两张表
    自此分家,phase0 ⊆ 本表仍成立,反向不成立。
    """
    from services.audit_phase0 import _NON_BRAND_PLACEHOLDERS as P0
    from services.mp_mapper import _BRAND_NOISE
    assert P0 <= bk.PLACEHOLDERS
    assert {w for w in _BRAND_NOISE if w} <= bk.PLACEHOLDERS
    # 分家的那三个词:本表留、phase0 不留(任一侧被顺手改回都会红)
    assert {"generic", "oem", "various"} <= bk.PLACEHOLDERS - P0


# ── enrich ─────────────────────────────────────────────────────────────

def test_enrich_maps_asin_brand_and_category(enriched):
    rows, st = enriched
    by_sku = {r["sku"]: r for r in rows}
    assert by_sku["B0AAAA0001"]["asin"] == "B0AAAA0001"
    # 三段式 sku 取中段源头码(services/sku_asin 唯一规则)
    assert by_sku["A109-B0BBBB0002-02"]["asin"] == "B0BBBB0002"
    assert by_sku["A109-B0BBBB0002-02"]["brand_key"] == "beta works"
    assert by_sku["B0AAAA0001"]["category"] == "Fashion"
    assert by_sku["B0CCCC0003"]["channel"] == "FBM"


def test_enrich_counts_unresolvable_sku(enriched):
    rows, st = enriched
    assert st["no_asin"] == 1 and st["form_numeric"] == 1
    assert next(r for r in rows if r["sku"] == "998877665544")["asin"] is None
    assert st["online"] == len(ITEMS)


def test_enrich_falls_back_to_product_pt_for_category():
    """在线 PT 缺失时用产品审核 PT 兜底(主路/兜底两跳,设计稿 §十二.10)。

    两条来源必须分开计数:兜底那部分可能是 LLM 推断的 PT,开新类目时
    不能当实证用(§十二.14⑥)。
    """
    rows, st = sv.enrich([("A085", "B0AAAA0001", None, "PUBLISHED")],
                         META, PT2CAT)
    assert rows[0]["category"] == "Fashion"
    assert rows[0]["cat_source"] == "product"
    assert st["cat_from_product"] == 1 and st["cat_from_item"] == 0


def test_enrich_marks_published(enriched):
    rows, _ = enriched
    by_sku = {r["sku"]: r for r in rows}
    assert by_sku["B0AAAA0001"]["published"] is True
    assert by_sku["B0CCCC0003"]["published"] is False


def test_enrich_counts_unrecognized_channel():
    """FBA/FBM 之外的渠道值单列计数——它是采集侧解析坏了的信号,不是货不对。"""
    meta = {"B0AAAA0001": {"brand": "X", "manufacturer": None,
                           "walmart_pt": "Socks", "pt_source": None,
                           "fulfillment": "海外仓"}}
    rows, st = sv.enrich([("A085", "B0AAAA0001", "Socks", "PUBLISHED")],
                         meta, PT2CAT)
    assert st["channel_weird"] == 1 and rows[0]["channel"] == "海外仓"


def test_enrich_counts_products_without_brand(enriched):
    _, st = enriched
    assert st["no_brand"] == 1          # B0DDDD0004 两字段皆占位符


# ── 冲突与画像 ─────────────────────────────────────────────────────────

def test_cross_store_asin_and_brand(enriched):
    rows, _ = enriched
    a1 = sv.cross_store(rows, "asin")
    assert [k for k, _ in a1] == ["B0AAAA0001"]
    assert a1[0][1] == {"A085": 1, "A107": 1}
    # acme 在 A085(B0AAAA0001)与 A107(两条)——归一化后同键才看得出来
    brands = dict(sv.cross_store(rows, "brand_key"))
    assert set(brands["acme"]) == {"A085", "A107"}


def test_cross_store_ignores_none_keys():
    rows = [{"store": "A", "asin": None, "brand_key": None},
            {"store": "B", "asin": None, "brand_key": None}]
    assert sv.cross_store(rows, "asin") == []
    assert sv.cross_store(rows, "brand_key") == []


def test_cross_store_ordering_is_reproducible():
    """三级排序(店铺数→件数→键名)决定所有者看到哪 sample 条,必须可复现。"""
    rows = (
        [{"store": s, "asin": "B0THREE", "brand_key": None} for s in "ABC"]
        + [{"store": "A", "asin": "B0BIG", "brand_key": None}] * 5
        + [{"store": "B", "asin": "B0BIG", "brand_key": None}] * 4
        + [{"store": "A", "asin": "B0SMALL", "brand_key": None},
           {"store": "B", "asin": "B0SMALL", "brand_key": None}]
        # 与 B0SMALL 店铺数、件数全同 → 只能按键名定序
        + [{"store": "A", "asin": "B0ALPHA", "brand_key": None},
           {"store": "B", "asin": "B0ALPHA", "brand_key": None}]
    )
    assert [k for k, _ in sv.cross_store(rows, "asin")] == [
        "B0THREE",      # 3 店
        "B0BIG",        # 2 店 9 件
        "B0ALPHA",      # 2 店 2 件,键名靠前
        "B0SMALL",
    ]


def test_store_profiles_counts_categories_and_channels(enriched):
    rows, _ = enriched
    prof = sv.store_profiles(rows)
    assert prof["A085"]["n"] == 3
    assert prof["A085"]["published"] == 3
    assert prof["A107"]["published"] == 1                  # 一条 UNPUBLISHED
    assert prof["A085"]["categories"]["Fashion"] == 2
    assert prof["A085"]["categories"][sv.UNCLASSIFIED] == 1  # numeric sku 那行
    assert prof["A107"]["channels"] == Counter({"FBA": 1, "FBM": 1})


def test_real_cats_excludes_unclassified(enriched):
    """未归类不是一个大类:它进了计数,"超 2 类"的判定与排序就都偏了。"""
    rows, _ = enriched
    prof = sv.store_profiles(rows)
    assert sv.real_cats(prof["A085"]) == ["Fashion"]
    assert len(prof["A085"]["categories"]) == 2            # 含未归类占位


def test_channel_mismatch_only_for_configured_stores(enriched):
    rows, _ = enriched
    prof = sv.store_profiles(rows)
    cfg = {"A107": {"channel": "FBA"}, "A085": {"channel": None}}
    mism = sv.channel_mismatch(prof, cfg)
    assert [m[0] for m in mism] == ["A107"]        # A085 未填限制,不对拍
    assert mism[0][1] == "FBA" and mism[0][2] == 1  # 一件 FBM 不符


def test_channel_mismatch_does_not_blame_unknown_channel():
    """渠道没采到 ≠ 货不对:不能把无辜商品混进下架清单。"""
    prof = {"S": {"n": 2, "categories": Counter(),
                  "channels": Counter({"FBA": 1, sv.UNKNOWN_CHANNEL: 1})}}
    assert sv.channel_mismatch(prof, {"S": {"channel": "FBA"}}) == []


def test_channel_mismatch_is_whitelist_not_blacklist():
    """认不出的第三种值同样不算不符——那是采集解析坏了,不是货不对。"""
    prof = {"S": {"n": 3, "categories": Counter(),
                  "channels": Counter({"FBA": 1, "海外仓": 5, "FBM": 2})}}
    out = sv.channel_mismatch(prof, {"S": {"channel": "FBA"}})
    assert out[0][2] == 2                  # 只有 FBM 那 2 件算不符,海外仓不算


def test_channel_mismatch_sort_has_tiebreak():
    """件数相同的店按店名定序,否则两次跑的样例清单不同。"""
    prof = {s: {"n": 1, "categories": Counter(), "channels": Counter({"FBM": 1})}
            for s in ("S2", "S1", "S3")}
    cfg = {s: {"channel": "FBA"} for s in prof}
    assert [m[0] for m in sv.channel_mismatch(prof, cfg)] == ["S1", "S2", "S3"]


# ── 店铺配置 ───────────────────────────────────────────────────────────

def test_missing_config_lists_unfilled_columns():
    cfg = {"A085": {"gmv": 100.0, "orders": 3.0, "max_online": 500.0,
                    "channel": "FBA", "channel_raw": "fba"},
           "A107": {"gmv": None, "orders": None, "max_online": None,
                    "channel": None, "channel_raw": ""}}
    miss = store_targets.missing_config(cfg, ["A085", "A107", "NEW1"])
    assert "A085" not in miss
    assert miss["A107"] == ["配送限制", "单店最大在线数", "目标销售额", "目标订单"]
    assert miss["NEW1"] == ["未在限额表登记"]


def test_missing_config_flags_unrecognized_channel_value():
    cfg = {"S": {"gmv": 1.0, "orders": 1.0, "max_online": 1.0,
                 "channel": None, "channel_raw": "海外仓"}}
    assert store_targets.missing_config(cfg, ["S"])["S"] == [
        "配送限制(填了「海外仓」认不出)"]


def test_targets_blank_is_none_not_zero():
    """未填 ≠ 目标为零:退化成 0 会让该店缺口恒为 0 而永远分不到货。"""
    assert store_targets._num("") is None
    assert store_targets._num("  ") is None
    assert store_targets._num("abc") is None
    assert store_targets._num("1,200.50") == 1200.5
    assert store_targets._num(0) == 0.0        # 真填了 0 要保留


def test_targets_formula_numeric_result_preserves_capacity_and_zero():
    assert store_targets._num({"type": 2, "value": [7000]}) == 7000
    assert store_targets._num({"type": 2, "value": [500]}) == 500
    assert store_targets._num({"type": 2, "value": [0]}) == 0
    assert store_targets._num({"type": 2, "value": []}) is None
    assert store_targets._num({"type": 2, "value": [1, 2]}) is None
    assert store_targets._num({"type": 2, "value": [None]}) is None


def test_channel_value_normalization():
    assert store_targets._channel("fba") == ("FBA", "fba")
    assert store_targets._channel(" FBM ") == ("FBM", "FBM")
    assert store_targets._channel("海外仓") == (None, "海外仓")
    assert store_targets._channel("") == (None, "")


# ── SQL 字面量护栏(反推表的列名错误单测抓不到,只有生产跑才炸)────────────

def test_pt_meta_column_name_in_sql():
    """audit.walmart_pt_meta 的主键列是 walmart_product_type。

    2026-08-15 实测教训:写成 m.product_type 会 UndefinedColumn,而它是
    run() 的第三条 SQL —— 整份报告一行都出不来(P1/P2 已查的结果一并丢)。
    """
    assert "m.walmart_product_type" in sv._SQL_PT_DICT
    assert "m.product_type" not in sv._SQL_PT_DICT


def test_online_query_is_ordered_and_carries_published():
    """固定 ORDER BY:样例截断要可复现;带 published_status:下架判定只看已发布。

    JOIN 登记簿之后 store / sku 两列有歧义,ORDER BY 必须限定(0a-20)。
    """
    assert "ORDER BY w.store, w.sku" in sv._SQL_ONLINE
    assert "published_status" in sv._SQL_ONLINE


def test_online_query_carries_the_registry_key():
    """身份键那一列在 SQL 里 LEFT JOIN 拿(全表级取数不许回头 unnest 反查)。

    少了它,enrich 只能拿裸 SKU 去做模式提取 —— 切码后全落 no_asin,冲突判定、
    品牌占用、类目建议整片失明,而且一个字的报错都没有。
    """
    assert "ls.source_key" in sv._SQL_ONLINE
    assert "ls.source_type = 'amz'" in sv._SQL_ONLINE
    assert "LEFT JOIN catalog.listing_sources" in sv._SQL_ONLINE


def test_enrich_prefers_the_registry_key_over_the_pattern():
    """5 元组带 source_key 时,身份键**以登记簿为准**;模式提取只兜存量。

    防的是切码后的静默失明:不透明码经 extract_asin 必返 None,而登记簿里
    明明记着它的来源 ASIN。
    """
    items = [("A085", "AZZZZ234567", "Socks", "PUBLISHED", "B0AAAA0001")]
    rows, st = sv.enrich(items, META, {"Socks": "Fashion"})
    assert rows[0]["asin"] == "B0AAAA0001"
    assert rows[0]["sku"] == "AZZZZ234567"          # 输出的仍是真 SKU
    assert st["no_asin"] == 0


def test_enrich_still_accepts_four_tuples_without_a_registry_key():
    """4 元组(无 source_key)必须补位成 None 并回落模式提取 —— 逐字等于收口前。

    补位写法是这条锁:删了它,老调用方喂 4 元组会当场 ValueError。
    """
    rows, _ = sv.enrich([("A085", "A109-B0BBBB0002-02", "Hats", "PUBLISHED")],
                        META, {})
    assert rows[0]["asin"] == "B0BBBB0002"


def test_pool_query_gates_on_category_lookup():
    """P1 末层必须过大类关——查不到大类的产品过不了「一店两大类」硬闸。"""
    assert "risk_product_types" in sv._SQL_POOL and "with_cat" in sv._SQL_POOL


# ── run() 端到端冒烟(报告拼装路径此前零覆盖:未定义变量只有生产跑才炸)──

class _FakeCur:
    """按 SQL 特征串返回预设结果;description 供 dict(zip(...)) 用。"""

    def __init__(self, fail_pt_dict=False):
        self.fail_pt_dict = fail_pt_dict
        self._no_sales = False
        self.extra_items: list = []
        self.status = [("A085", "ACTIVE"), ("A107", ""), ("DEAD1", "ACTIVE")]
        self.description = []
        self._rows: list = []

    def execute(self, sql, args=None):
        def desc(*names):
            self.description = [(n,) for n in names]

        if "AS total" in sql:
            desc("total", "approved", "with_title", "with_pt", "pt_evid",
                 "with_cat", "with_brand")
            self._rows = [(1_280_000, 178_000, 170_000, 168_000, 90_000,
                           160_000, 120_000)]
        elif "n_rating" in sql:
            desc("n", "n_rating", "n_review", "n_fba")
            self._rows = [(50_000, 0, 0, 49_000)]
        elif "n_risk" in sql:
            if self.fail_pt_dict:
                raise RuntimeError("column m.product_type does not exist")
            desc("n_risk", "n_risk_cat", "n_meta", "only_risk", "only_meta",
                 "cat_diff")
            self._rows = [(7008, 7000, 7033, 12, 37, 5)]
        elif "GROUP BY 1 ORDER BY 2 DESC" in sql:
            self._rows = [("Fashion", 900), ("Home", 800)]
        elif "product_type, btrim" in sql:
            self._rows = [("Socks", "Fashion"), ("Hats", "Fashion"),
                          ("Knives", "Home")]
        elif "FROM catalog.walmart_items" in sql:
            self._rows = list(ITEMS) + list(self.extra_items)
        elif "store_kpi_daily" in sql:
            self._rows = list(self.status)
        elif "GROUP BY store ORDER BY n DESC" in sql:      # A8 订单店名对账
            self._rows = [("A085", 30, 30), ("旧名店", 5, 5)]
        elif "FROM orders.order_lines" in sql:
            # A085 的那件卖过,A107 的同款没卖过 → 冲突留 A085
            self._rows = [] if self._no_sales else [("A085", "B0AAAA0001", 3, 120.0)]
        elif "FROM catalog.products p" in sql:
            self._rows = [(a, m["brand"], m["manufacturer"], m["walmart_pt"],
                           m["pt_source"], m["fulfillment"])
                          for a, m in META.items()]
        else:
            self._rows = []

    def fetchone(self):
        return self._rows[0]

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeConn:
    def __init__(self, cur):
        self._cur = cur
        self.rolled_back = False

    def cursor(self):
        return self._cur

    def rollback(self):
        self.rolled_back = True

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _wire(monkeypatch, cur, *, registered=None, stores=None, cfg=None,
          reports=None):
    import contextlib
    conn = _FakeConn(cur)
    monkeypatch.setattr(wf.db, "pg_conn",
                        contextlib.contextmanager(lambda: iter([conn])))
    if reports is not None:
        monkeypatch.setattr(wf.paths, "reports_dir", lambda: reports)
    monkeypatch.setattr(wf.stores_svc, "enabled_names",
                        lambda: registered if registered is not None else {"A085", "A107"})
    monkeypatch.setattr(wf.stores_svc, "load_stores",
                        lambda: [{"name": n} for n in (stores if stores is not None
                                                       else ["A085", "A107"])])
    monkeypatch.setattr(wf.store_targets, "load_targets",
                        lambda: cfg if cfg is not None else {
                            "A085": {"gmv": 100.0, "orders": 3.0,
                                     "max_online": 500.0, "channel": "FBA",
                                     "channel_raw": "fba",
                                     "categories": ["Fashion"]},
                            "A107": {"gmv": None, "orders": None,
                                     "max_online": None, "channel": None,
                                     "channel_raw": "", "categories": []}})
    return conn


def test_run_end_to_end_report(monkeypatch):
    cur = _FakeCur()
    _wire(monkeypatch, cur)
    out = wf.run({})
    # 六节都在(报告以"要你做的事"开头——它是给人动手用的,不是给人读的)
    for tag in ("▍要你做的事", "▍数据体检", "▍在线商品", "▍冲突",
                "▍店铺", "▍明细"):
        assert tag in out, tag
    assert out.index("▍要你做的事") < out.index("▍数据体检")
    # 评分/评论探针为 0 → 必须点名删权重(禁止 or 0)
    assert "评分 ✗" in out and "v1 权重要删掉这两项" in out
    # DEAD1 不在册:其行被排除出冲突,且被点名
    assert "不在营店冻结 1 家(DEAD1)" in out
    # A107 状态为空串 → fail-open 视同 ACTIVE,不进非 ACTIVE 清单
    assert "非 ACTIVE" not in out
    # 订单里的"旧名店"不在凭证表 → 点名(它的销量进不了店×类目维度)
    assert "订单店名对不上 1 家 5 行" in out and "旧名店 5" in out


def test_report_columns_align_by_display_width():
    """列宽按**显示宽度**补,不按字符数——中文占 2 格,按字符补列就是歪的。

    这正是所有者说"看不明白"的那一半原因:数字列对不齐,一屏数字糊成一片。
    对齐工具沉在 services/textfmt(两个报告 workflow 共用,铁律 1 不许
    workflow 互相 import)。
    """
    from services import textfmt
    assert textfmt.width("同品牌") == 6 and textfmt.width("同 ASIN") == 7
    lines = textfmt.grid([("同品牌", "1 组", "依据:x"),
                          ("同 ASIN", "12 组", "依据:y")])
    # 判据:两行"依据"之前的**显示宽度**相等(字符数则不等——正是老写法的错)
    assert len({textfmt.width(ln.split("依据")[0]) for ln in lines}) == 1
    assert len({len(ln.split("依据")[0]) for ln in lines}) == 2
    assert textfmt.grid([]) == []                  # 空表不产出空行


def test_run_degrades_when_pt_dict_fails(monkeypatch):
    """PT 字典是对拍探针,炸了要降级成一行提示,不能拖垮整份存量审计。"""
    cur = _FakeCur(fail_pt_dict=True)
    conn = _wire(monkeypatch, cur)
    out = wf.run({})
    assert "PT 字典" in out and "对拍跳过" in out
    assert conn.rolled_back is True          # 事务 aborted 必须先回滚
    assert "▍冲突" in out and "▍店铺" in out


def test_run_marks_channel_skip_instead_of_reporting_zero(monkeypatch, tmp_path):
    """-p channel=0 时必须明说跳过——打印"不符 0 件"读起来像全店合规。

    而且这一轮**不能写**下架清单 csv:offenders 必空,照写会把上一轮跑出来的
    清单覆盖成空表,所有者照着空表下架 = 什么都不下,还看不出是被本轮清掉的。
    """
    cur = _FakeCur()
    _wire(monkeypatch, cur, reports=tmp_path)
    stale = tmp_path / "alloc_渠道不符下架清单.csv"
    stale.write_text("上一轮的清单", encoding="utf-8-sig")
    out = wf.run({"channel": "0"})
    assert "下架渠道不符  本轮没查" in out and "**跳过**" in out
    ch_line = next(ln for ln in out.splitlines() if "下架渠道不符" in ln)
    assert "件" not in ch_line          # 渠道那行不许出现任何件数
    assert stale.read_text(encoding="utf-8-sig") == "上一轮的清单"
    assert "alloc_渠道不符下架清单.csv" not in out.split("▍明细")[-1]


def test_run_marks_channel_skip_when_limits_table_unreadable(monkeypatch):
    """限额表读不到时同理:没有配送限制可对拍,不能拿 0 冒充"全合规"。"""
    cur = _FakeCur()
    _wire(monkeypatch, cur)

    def _boom():
        raise RuntimeError("飞书 500")
    monkeypatch.setattr(wf.store_targets, "load_targets", _boom)
    out = wf.run({})
    assert "填类目三列    本轮没查" in out and "下架渠道不符  本轮没查" in out
    assert "限额表读不到" in out


def test_run_exports_six_lists(monkeypatch, tmp_path):
    """六份明细要真落盘,且内容是"照着能做"的逐行明细。

    控制台只留计数,所以 csv 是唯一能照着动手的东西——少一份就等于那件事
    没法做。
    """
    cur = _FakeCur()
    _wire(monkeypatch, cur, reports=tmp_path)
    out = wf.run({})

    names = sorted(p.name for p in tmp_path.glob("*.csv"))
    assert set(names) == {"alloc_类目建议.csv", "alloc_渠道不符下架清单.csv",
                          "alloc_类目不符下架清单.csv", "alloc_店铺总览.csv",
                          "alloc_同ASIN冲突处置.csv", "alloc_同品牌冲突处置.csv"}
    for name in names:                       # 每份都在控制台列了名
        assert name in out

    # 类目建议:A085 在线 Fashion×2 → 建议 Fashion;表格已填 Fashion → 一致
    c1 = (tmp_path / "alloc_类目建议.csv").read_text(encoding="utf-8-sig")
    assert "A085" in c1 and "一致" in c1
    assert "A107" in c1 and "未填" in c1

    # 同 ASIN:A085 卖过 120 元、A107 零销量 → 留 A085,A107 那行判下架
    c3 = (tmp_path / "alloc_同ASIN冲突处置.csv").read_text(encoding="utf-8-sig")
    head, *body = c3.splitlines()
    col = {name: i for i, name in enumerate(head.split(","))}
    lines = [ln.split(",") for ln in body if "B0AAAA0001" in ln]
    assert any(c[col["店铺"]] == "A085" and c[col["处置"]] == "保留" for c in lines)
    assert any(c[col["店铺"]] == "A107" and c[col["处置"]] == "下架" for c in lines)
    # 组内店铺数/组内行数摊在每一行上:保留数与下架数为什么不等,看这两列即知
    assert all(c[col["组内店铺数"]] == "2" for c in lines)


def test_store_overview_csv_carries_the_per_store_detail(monkeypatch, tmp_path):
    """控制台只报计数,逐店明细全在这份 csv——包括规划外/不在册的点名。"""
    cur = _FakeCur()
    cur.extra_items = [("谭总4", "B0CCCC0003", "Knives", "PUBLISHED")]
    _wire(monkeypatch, cur, registered={"A085", "A107", "谭总4"},
          reports=tmp_path)          # DEAD1 故意不在册
    wf.run({})
    text = (tmp_path / "alloc_店铺总览.csv").read_text(encoding="utf-8-sig")
    rows = {ln.split(",")[0]: ln for ln in text.splitlines()[1:]}
    assert rows["谭总4"].split(",")[1] == "否(规划外)"
    assert rows["DEAD1"].split(",")[1] == "否(不在营)"
    assert rows["A085"].split(",")[1] == "是"
    assert "Fashion" in rows["A085"]          # 准入类目/大类分布都在行里


def test_run_export_off(monkeypatch, tmp_path):
    cur = _FakeCur()
    _wire(monkeypatch, cur, reports=tmp_path)
    out = wf.run({"export": "0"})
    assert "未落明细 csv" in out
    assert list(tmp_path.glob("*.csv")) == []


def test_run_flags_missing_order_history(monkeypatch, tmp_path):
    """订单没导入时销量全零,冲突清单只能打平——必须明说,不能装作判过了。

    csv 每行都写着"判定依据",不说破的话看起来就像真按销量判过了。
    """
    cur = _FakeCur()
    cur._no_sales = True
    _wire(monkeypatch, cur, reports=tmp_path)
    out = wf.run({})
    assert "订单历史还没导入" in out and "打平" in out
    assert "✓ 全部有销量/类目依据" not in out   # 不能同时说"判得了"


def test_run_warns_when_credential_table_unreadable(monkeypatch):
    """凭证表读不到时不能静默不排除冻结行——那正是冲突数被灌水的场景。"""
    cur = _FakeCur()
    _wire(monkeypatch, cur)

    def _boom():
        raise RuntimeError("飞书 500")
    monkeypatch.setattr(wf.stores_svc, "enabled_names", _boom)
    out = wf.run({})
    assert "凭证表读不到" in out and "幻影店一个没排" in out
    assert "只可参考" in out


def test_sales_sql_excludes_cancelled_not_missing_raw_key():
    """销量口径按 #35 的落库事实校准:历史行没有 raw,按 raw 过滤等于没写。

    历史导入行 sale_status 一律 'Delivered',API 行才有真实状态 ——
    所以排除条件只能落在 sale_status 上。
    """
    assert "sale_status" in sv._SQL_SALES and "Cancelled" in sv._SQL_SALES
    assert "统计状态" not in sv._SQL_SALES      # 该列根本没被导入


# ── 规划范围外的店(所有者定稿 2026-08-15:店名含「谭总」)────────────────

def test_excluded_stores_are_matched_by_substring(monkeypatch):
    assert sv.is_excluded("谭总4") and sv.is_excluded("X谭总Y")
    assert not sv.is_excluded("A085朱丽霖")
    monkeypatch.setenv("ALLOC_EXCLUDE_STORES", "测试店,foo")
    assert sv.is_excluded("测试店1") and sv.is_excluded("FOObar") is False
    assert sv.is_excluded("foo仓")
    monkeypatch.setenv("ALLOC_EXCLUDE_STORES", "")
    assert not sv.is_excluded("谭总4")        # 显式置空 = 谁都不排除


def test_run_drops_out_of_scope_stores_from_conflicts(monkeypatch, tmp_path):
    """范围外店的在线行不进冲突:别的店可以与它们重复上同一品牌/产品。"""
    cur = _FakeCur()
    cur.extra_items = [("谭总4", "B0AAAA0001", "Socks", "PUBLISHED")]
    _wire(monkeypatch, cur, registered={"A085", "A107", "谭总4"}, reports=tmp_path)
    out = wf.run({})
    assert "规划外 1 家 1 行(谭总4)" in out
    assert "销量仍计入" in out          # 排除的是归属不是数据
    # 同 ASIN 仍只算 A085/A107 两家,谭总4 那条不参与
    c3 = (tmp_path / "alloc_同ASIN冲突处置.csv").read_text(encoding="utf-8-sig")
    assert "谭总4" not in c3


def test_category_admission_is_a_hard_gate_before_the_ladder():
    """类目先定、冲突后判:店不准入该大类,货就必须离开它,与销量无关。"""
    rows = [
        {"store": "A085", "sku": "S1", "asin": "B0A", "brand_key": "acme",
         "category": "Home", "published": True, "pt": "Socks", "pt_source": None},
        {"store": "A107", "sku": "S2", "asin": "B0A", "brand_key": "acme",
         "category": "Home", "published": True, "pt": "Socks", "pt_source": None},
    ]
    # A107 卖得更好,但它的准入类目里没有 Home → 仍然判给 A085
    sales = {("A107", "S2"): (9, 999.0)}
    cfg = {"A085": {"categories": ["Home"]}, "A107": {"categories": ["Office"]}}
    key, keep, _st, detail, level = sv.resolve_conflicts(
        rows, sales, "asin", sv.store_metrics(rows, sales), cfg)[0]
    assert keep == "A085" and level == sv.BY_CATEGORY
    assert [d.verdict for d in detail] == ["保留", "下架"]


def test_category_gate_skipped_when_nobody_admits():
    """两家都不准入时不作数——那说明这批货哪家都不该有,交给人看,
    不能因为"都不合规"就随便留一家。"""
    rows = [
        {"store": "A", "sku": "S1", "asin": "B0A", "brand_key": None,
         "category": "Home", "published": True, "pt": None, "pt_source": None},
        {"store": "B", "sku": "S2", "asin": "B0A", "brand_key": None,
         "category": "Home", "published": True, "pt": None, "pt_source": None},
    ]
    cfg = {"A": {"categories": ["Office"]}, "B": {"categories": ["Office"]}}
    (key, keep, _st, _d, level) = sv.resolve_conflicts(
        rows, {}, "asin", ({}, {}), cfg)[0]
    assert level != sv.BY_CATEGORY          # 退回阶梯,不是类目说了算


# ── 非 ACTIVE = 当全新店;参不参与分配另有开关(所有者定稿 2026-08-15 晚)──

def test_accepts_allocation_keeps_zero_and_unfilled_apart():
    """0 = 所有者按下"不接货";None = 还没填。压成两态会让没填的店永远分不到货。"""
    assert store_targets.accepts_allocation({"max_online": 0}) is False
    assert store_targets.accepts_allocation({"max_online": 0.0}) is False
    assert store_targets.accepts_allocation({"max_online": 500}) is True
    assert store_targets.accepts_allocation({"max_online": None}) is None
    assert store_targets.accepts_allocation(None) is None
    assert store_targets.accepts_allocation({}) is None


def test_opted_out_store_is_not_nagged_for_the_other_columns():
    """填了 0 的店不接货,配送限制/目标三列填不填都无所谓,别再点名它。"""
    cfg = {"关店": {"max_online": 0.0, "channel": None, "gmv": None,
                    "orders": None, "categories": []},
           "在营": {"max_online": None, "channel": None, "gmv": None,
                    "orders": None, "categories": []}}
    miss = store_targets.missing_config(cfg, ["关店", "在营"])
    assert "关店" not in miss
    assert set(miss["在营"]) == {"配送限制", "单店最大在线数", "目标销售额", "目标订单"}


def test_run_still_counts_a_suspended_store_in_conflicts(monkeypatch, tmp_path):
    """SUSPENDED 店的在线行**照常进冲突** —— 「暂停不释放、占用保持」(§六.2)。

    2026-08-15 晚一度被实现成"当作全新店、不进冲突",所有者当即纠正。
    放它出冲突等于宣布它手上的货没人占:别店可以照同一个品牌上架,而占用
    没有自动释放,店恢复之后拿不回来。停用只是暂时不给它分新货,那件事的
    开关是「单店最大在线数」填 0(与占用归属无关)。
    """
    cur = _FakeCur()
    cur.extra_items = [("停用店", "B0AAAA0001", "Socks", "PUBLISHED")]
    cur.status = [("A085", "ACTIVE"), ("A107", ""), ("DEAD1", "ACTIVE"),
                  ("停用店", "SUSPENDED")]
    _wire(monkeypatch, cur, registered={"A085", "A107", "停用店"},
          reports=tmp_path)
    out = wf.run({})
    c3 = (tmp_path / "alloc_同ASIN冲突处置.csv").read_text(encoding="utf-8-sig")
    assert "停用店" in c3                       # 它参与争 B0AAAA0001 的归属
    assert "占用按设计保持不动" in out
    # 「占用内」= 是:停用不改变占用归属
    ov = (tmp_path / "alloc_店铺总览.csv").read_text(encoding="utf-8-sig")
    row = next(ln for ln in ov.splitlines() if ln.startswith("停用店,"))
    assert row.split(",")[1] == "是"


def test_run_reports_which_stores_opted_out_of_allocation(monkeypatch, tmp_path):
    """「单店最大在线数」填 0 的店要点名回读——所有者才能核对表格改对了没。"""
    cur = _FakeCur()
    _wire(monkeypatch, cur, reports=tmp_path, cfg={
        "A085": {"gmv": 100.0, "orders": 3.0, "max_online": 0.0,
                 "channel": "FBA", "channel_raw": "fba",
                 "categories": ["Fashion"]},
        "A107": {"gmv": None, "orders": None, "max_online": 500.0,
                 "channel": None, "channel_raw": "", "categories": []}})
    out = wf.run({})
    assert "不参与分配  1 家" in out and "A085" in out
    ov = (tmp_path / "alloc_店铺总览.csv").read_text(encoding="utf-8-sig")
    rows = {ln.split(",")[0]: ln.split(",") for ln in ov.splitlines()[1:]}
    assert rows["A085"][2] == "否(填了0)" and rows["A085"][3] == "0"
    assert rows["A107"][2] == "是" and rows["A107"][3] == "500"
    assert rows["DEAD1"][2] == "(未填)" and rows["DEAD1"][3] == ""


# ── 报告与回填必须同一套判定(2026-08-15 实证的分叉)────────────────────

def test_claimable_is_the_single_row_gate_for_conflicts():
    """在册 ∧ 已发布 ∧ 规划内 —— 三条缺一不可,且只此一处。"""
    rows = [{"store": "在营", "published": True},
            {"store": "在营", "published": False},    # 未发布:不占货位
            {"store": "死店", "published": True},     # 不在册:冻结快照
            {"store": "谭总9", "published": True}]    # 规划外:不占任何东西
    got = sv.claimable(rows, {"在营", "谭总9"})
    assert got == [{"store": "在营", "published": True}]


def test_report_and_backfill_pick_the_same_store(monkeypatch):
    """同一批数据,alloc_audit 的保留店必须与 alloc_backfill 落库的一致。

    实证过的分叉:报告吃全部在线行、回填只吃已发布行 ⇒ 未发布行进了
    「在线件数」那一级,真打平组的冠亚军换位,两边给出**不同的保留店**。
    那份给人照着做的清单于是是假的。
    """
    from workflows import alloc_backfill as bf
    rows = [
        {"store": "A", "sku": "S1", "asin": "B0A", "brand_key": "acme",
         "category": "Home", "published": True, "pt": "X", "pt_source": None},
        {"store": "B", "sku": "S2", "asin": "B0B", "brand_key": "acme",
         "category": "Home", "published": True, "pt": "X", "pt_source": None},
        # B 店两条未发布:只要它们进了判定,B 就靠件数赢
        {"store": "B", "sku": "S3", "asin": "B0C", "brand_key": "acme",
         "category": "Home", "published": False, "pt": "X", "pt_source": None},
        {"store": "B", "sku": "S4", "asin": "B0D", "brand_key": "acme",
         "category": "Home", "published": False, "pt": "X", "pt_source": None},
    ]
    reg = {"A", "B"}
    live = sv.claimable(rows, reg)
    report = sv.resolve_conflicts(live, {}, "brand_key",
                                  sv.store_metrics(live, {}))
    owner, _ = bf._pick(live, {}, "brand_key", include_ties=True,
                        metrics=sv.store_metrics(live, {}))
    assert report[0][1] == owner["acme"]
    # 未发布行不参与:件数打平 → 落到店名,而不是 B 靠 3:1 赢
    assert report[0][4] == sv.LADDER[4] and owner["acme"] == "A"


# ── 可复现性:同一份数据两次跑必须同一个结果(所有者 2026-08-15 晚追问)──

def test_needs_human_is_only_the_store_name_tier():
    """「按在线件数」算机器判得出——在线数是库里查得到的客观数据。

    所有者定稿 2026-08-15 晚:只有落到**店名**才是真打平(拿字典序当经营
    决策),那一级才需要人眼。
    """
    assert sv.LADDER[4] in sv.NEEDS_HUMAN
    assert sv.LADDER[3] == "按在线件数" and sv.LADDER[3] not in sv.NEEDS_HUMAN
    # 阶梯里只有「按店名」那一级需要人;另一条(2026-08-22 加的)不是阶梯,
    # 是"判出来的结论与已落的占用矛盾" —— 占用只能人来撤
    assert set(sv.NEEDS_HUMAN) - {sv.CLAIM_STUCK} == {"按店名"}


def test_store_gmv_comes_from_orders_not_from_what_is_still_online():
    """整体销量按订单表算,**不随货架变** —— 否则有反馈回路:

    照报告建议下架一批商品 → 那批的历史销量退出统计 → 这家店"整体销量"下降
    → 下一轮别的冲突组判定跟着翻。照建议做事反而惩罚自己,且第二天重跑结果
    对不上,没人看得出为什么。
    """
    rows = [{"store": "A", "sku": "还在线", "category": "Home"}]
    sales = {("A", "还在线"): (1, 10.0), ("A", "已下架"): (9, 900.0)}
    per_store, _ = sv.store_metrics(rows, sales)
    assert per_store["A"]["gmv"] == 910.0        # 下架那件的销量照算
    assert per_store["A"]["orders"] == 10
    assert per_store["A"]["online"] == 1         # 但件数只数还在线的


def test_verdict_does_not_depend_on_row_order():
    """行序不许影响判定:同一批数据换个顺序喂进来,保留店必须一模一样。"""
    import random
    rows = [
        {"store": s, "sku": f"S{i}", "asin": f"B0{i:08d}", "brand_key": "acme",
         "category": "Home", "published": True, "pt": "X", "pt_source": None}
        for i, s in enumerate(["A", "B", "C", "A", "B", "C", "A"])
    ]
    sales = {("B", "S1"): (2, 20.0)}
    base = sv.resolve_conflicts(rows, sales, "brand_key",
                                sv.store_metrics(rows, sales))
    for seed in range(5):
        shuffled = rows[:]
        random.Random(seed).shuffle(shuffled)
        got = sv.resolve_conflicts(shuffled, sales, "brand_key",
                                   sv.store_metrics(shuffled, sales))
        assert [(k, keep, lv) for k, keep, _s, _d, lv in got] == \
               [(k, keep, lv) for k, keep, _s, _d, lv in base]


def test_sales_window_is_pinned_to_a_day_not_to_now():
    """窗口右端取「某日 UTC 零点」,同一天跑多少次都是同一个窗口。

    用 now() 时 alloc_audit 与随后的 alloc_backfill 差几秒就可能差几张单,
    而阶梯前三级全看销量 —— 两边都没错,只是各自看了不同的世界。
    """
    from datetime import datetime, timezone
    w = sv.sales_window("2026-08-15", 365)
    assert w == {"as_of": "2026-08-15 00:00:00+00", "days": 365,
                 "day": "2026-08-15"}
    assert sv.sales_window("2026-8-5", 365)["day"] == "2026-08-05"      # 没补零的,下游按前 10 个字符取日期会错
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert sv.sales_window("", 30)["day"] == today
    assert sv.sales_window(None or "", 30)["days"] == 30
    with pytest.raises(ValueError):          # 格式不对当场炸,不悄悄退回 now()
        sv.sales_window("08/15/2026", 365)


def test_sales_sql_uses_named_params_matching_the_window_dict():
    """SQL 的占位符名必须与 sales_window 的键对上——对不上是运行时才炸。"""
    import re
    keys = set(sv.sales_window("2026-08-15", 365))
    for sql in (sv._SQL_SALES, sv._SQL_ORDER_STORES):
        used = set(re.findall(r"%\((\w+)\)s", sql))
        assert used and used <= keys, (used, keys)
        assert "now()" not in sql            # 滑动窗口 = 每天换一个答案


# ── 类目不符处置清单(所有者 2026-08-15 晚:填完类目后缺这一份)──────────

def test_category_offenders_lists_only_real_violations():
    rows = [
        {"store": "限", "sku": "S1", "category": "Home", "published": True},
        {"store": "限", "sku": "S2", "category": "Toys", "published": True},   # 不准入
        {"store": "限", "sku": "S3", "category": "Toys", "published": False},  # 未发布
        {"store": "限", "sku": "S4", "category": None, "published": True},     # 未归类
        {"store": "不限", "sku": "S5", "category": "Toys", "published": True},
    ]
    cfg = {"限": {"categories": ["Home"]}, "不限": {"categories": []}}
    bad, unknown = sv.category_offenders(rows, cfg)
    assert [r["sku"] for r in bad] == ["S2"]
    assert unknown == 1          # 未归类单列计数,不进下架清单


def test_category_offenders_never_blames_unclassified_products():
    """归不到大类 ≠ 违规:那是"不知道属于哪类",不是"属于不该有的类"。

    与渠道那条「未知不算不符」同一条纪律——把不知道算成违规,
    会让无辜商品进下架清单。
    """
    rows = [{"store": "限", "sku": f"S{i}", "category": None, "published": True}
            for i in range(5)]
    bad, unknown = sv.category_offenders(rows, {"限": {"categories": ["Home"]}})
    assert bad == [] and unknown == 5


def test_online_sql_excludes_retired_rows():
    """RETIRED 退市行的 missing_since 也是 NULL —— 它没缺席,只是退市了。

    catalog_sync 的全量扫描显式含一轮 ("RETIRED", None)(api/items._SWEEP_MODES),
    所以只按 missing_since 判"在线"会把历史上架过、早已退市的 SKU 当成活货位。
    coalesce 到 ACTIVE 是 fail-open:这一列没采到不算退市。
    """
    assert "lifecycle_status" in sv._SQL_ONLINE
    assert "coalesce(upper(lifecycle_status), 'ACTIVE') = 'ACTIVE'" in sv._SQL_ONLINE
    from api import items as api_items
    assert ("RETIRED", None) in api_items._SWEEP_MODES["full"]   # 确实会扫进来


def test_run_exports_the_category_disposal_list(monkeypatch, tmp_path):
    """A085 准入 Fashion,它有一件 Knives(Home)→ 该进类目不符清单。"""
    cur = _FakeCur()
    cur.extra_items = [("A085", "B0CCCC0003", "Knives", "PUBLISHED")]
    _wire(monkeypatch, cur, reports=tmp_path)
    out = wf.run({})
    txt = (tmp_path / "alloc_类目不符下架清单.csv").read_text(encoding="utf-8-sig")
    assert "A085" in txt and "Home" in txt and "B0CCCC0003" in txt
    assert "下架类目不符" in out and "alloc_类目不符下架清单.csv" in out


def test_category_violating_rows_never_produce_a_claim():
    """类目不符的行**不产生占用** —— 它们已经在下架清单上了。

    2026-08-15 晚实证的洞:`alloc_backfill._pick` 对**只有一家店有**的键
    直接归属,不过任何类目闸(硬闸只在 resolve_conflicts 的多店组里跑)。
    于是"某店独有 + 类目不符"的品牌照样被占走,而**占用没有自动释放**:
    货下架了,品牌却永远锁在这家不该做这个大类的店上,再也分不给对的店。
    """
    from workflows import alloc_backfill as bf
    rows = [
        {"store": "A", "sku": "S1", "asin": "B0AAAA0001", "brand_key": "acme",
         "category": "Fashion", "published": True, "pt": "x", "pt_source": None},
        {"store": "A", "sku": "S2", "asin": "B0BBBB0002", "brand_key": "违规牌",
         "category": "Home", "published": True, "pt": "y", "pt_source": None},
    ]
    cfg = {"A": {"categories": ["Fashion"]}}
    live = sv.claimable(rows, {"A"}, cfg)
    assert [r["sku"] for r in live] == ["S1"]
    owner, _ = bf._pick(live, {}, "brand_key", include_ties=False,
                        metrics=sv.store_metrics(live, {}), cfg=cfg)
    assert owner == {"acme": "A"}          # 违规牌不被占,留给能做 Home 的店


def test_channel_violating_rows_never_produce_a_claim():
    """渠道不符的行**也**不产生占用 —— 与类目那条是同一个洞的另一半。

    2026-08-16 所有者追问「分配的时候 FBA/FBM 限制了吗」时才发现:08-15 晚
    只补了类目,渠道漏了。后果一模一样且不可逆 —— 「某店独有 + 渠道不符」的
    品牌正躺在 `alloc_渠道不符下架清单.csv` 上等着被下架,却照样被占走,
    而占用没有自动释放,永远锁在这家不做这个渠道的店上。
    """
    from workflows import alloc_backfill as bf
    rows = [
        {"store": "A", "sku": "S1", "asin": "B0AAAA0001", "brand_key": "acme",
         "category": "Fashion", "channel": "FBA", "published": True,
         "pt": "x", "pt_source": None},
        {"store": "A", "sku": "S2", "asin": "B0BBBB0002", "brand_key": "错渠道牌",
         "category": "Fashion", "channel": "FBM", "published": True,
         "pt": "y", "pt_source": None},
    ]
    cfg = {"A": {"categories": ["Fashion"], "channel": "FBA"}}
    live = sv.claimable(rows, {"A"}, cfg)
    assert [r["sku"] for r in live] == ["S1"]
    owner, _ = bf._pick(live, {}, "brand_key", include_ties=False,
                        metrics=sv.store_metrics(live, {}), cfg=cfg)
    assert owner == {"acme": "A"}          # 错渠道牌不被占,留给做 FBM 的店


def test_claim_filter_and_channel_disposal_list_are_exactly_complementary():
    """占用闸丢的必须**恰好**是下架清单会列的那些行,一行不多一行不少。

    两边各写一遍判定就会漂:多丢 = 货在架上卖着品牌却成了无主(别的店一回填
    就抢走);少丢 = 该下架的品牌被永久锁死。所以两边都走 `offends_channel`。
    """
    cfg = {"A": {"channel": "FBA"}, "B": {}}    # B 没填配送限制 = 不对拍
    rows = [
        {"store": "A", "sku": "ok", "asin": "B0AAAA0001", "brand_key": "b1",
         "channel": "FBA", "category": None, "published": True},
        {"store": "A", "sku": "bad", "asin": "B0AAAA0002", "brand_key": "b2",
         "channel": "FBM", "category": None, "published": True},
        # ⚠ 采集没采到 / 采出第三种值,**都不算不符**(白名单口径):
        #   把"没采到"算成"货不对"会让无辜商品进下架清单
        {"store": "A", "sku": "none", "asin": "B0AAAA0003", "brand_key": "b3",
         "channel": None, "category": None, "published": True},
        {"store": "A", "sku": "weird", "asin": "B0AAAA0004", "brand_key": "b4",
         "channel": "N/A", "category": None, "published": True},
        {"store": "B", "sku": "unset", "asin": "B0AAAA0005", "brand_key": "b5",
         "channel": "FBM", "category": None, "published": True},
    ]
    dropped = {r["sku"] for r in rows} - {r["sku"] for r in
                                          sv.claimable(rows, {"A", "B"}, cfg)}
    listed = {r["sku"] for r in sv.channel_offenders(rows, cfg)}
    assert dropped == listed == {"bad"}


def test_backfill_loads_channel_or_the_gate_is_silently_dead():
    """回填必须**带渠道取数**,否则第五条筛法恒为假而且不报错。

    `load_rows(..., with_channel=False)` 时 rows 的 channel 全是 None,
    `offends_channel` 一行都判不出来 —— 于是 alloc_audit 判一套、回填落另一套,
    正是 alloc_survey 这个模块存在要防的事。
    """
    import inspect
    from workflows import alloc_backfill as bf
    src = inspect.getsource(bf.run)
    assert "with_channel=True" in src, \
        "回填取数不能省掉渠道:省掉后渠道闸恒为假,与 alloc_audit 口径分叉"


def test_claim_filter_and_disposal_list_agree_on_unclassified():
    """两边口径必须**恰好**一致:归不到大类的行既不进下架清单,也照常占用。

    不一致会出现"没进下架清单、却也不给它占用"的行 —— 货还在架上卖着,
    品牌却成了无主,别的店一回填就把它抢走。
    """
    rows = [{"store": "A", "sku": "S1", "asin": "B0AAAA0001", "brand_key": "x",
             "category": None, "published": True}]
    cfg = {"A": {"categories": ["Fashion"]}}
    bad, unknown = sv.category_offenders(rows, cfg)
    assert bad == [] and unknown == 1                    # 不进下架清单
    assert sv.claimable(rows, {"A"}, cfg) == rows        # 也照常占用


def test_disposal_lists_come_from_slot_rows_not_claim_rows(monkeypatch, tmp_path):
    """处置清单出自"占着货位的行",不是"该占用的行"——否则清单永远是空的。

    货此刻确实在架上卖着,必须列出来让人下架;而它同时又不该产生占用。
    两个集合各司其职,拿错一个这份清单就自己把自己过滤没了。
    """
    cur = _FakeCur()
    cur.extra_items = [("A085", "B0CCCC0003", "Knives", "PUBLISHED")]
    _wire(monkeypatch, cur, reports=tmp_path)
    wf.run({})
    txt = (tmp_path / "alloc_类目不符下架清单.csv").read_text(encoding="utf-8-sig")
    assert "B0CCCC0003" in txt and "Home" in txt


def test_keep_and_drop_counts_are_not_expected_to_match():
    """保留数与下架数**本来就不相等** —— 一个品牌组里赢家保留它全部的行、
    输家下架它全部的行,各店 SKU 数不一样(所有者 2026-08-15 晚按 1:1
    对不上而质疑,查证是分组语义不是 bug)。

    而且阶梯第④级正是「按在线件数」——SKU 多的那家更容易赢,
    所以**保留 > 下架 是系统性的**,不是数据错了。
    """
    rows = ([{"store": "A", "sku": f"SA{i}", "asin": f"B0A{i:07d}",
              "brand_key": "acme", "category": "Home", "published": True}
             for i in range(4)]
            + [{"store": "B", "sku": "SB1", "asin": "B0B0000001",
                "brand_key": "acme", "category": "Home", "published": True}])
    (key, keep, _s, detail, level) = sv.resolve_conflicts(
        rows, {}, "brand_key", sv.store_metrics(rows, {}))[0]
    verdicts = Counter(d.verdict for d in detail)
    assert keep == "A" and level == "按在线件数"
    assert verdicts == {"保留": 4, "下架": 1}      # 4:1,不是 1:1
    # 不变量:每组恰好一个保留店,且两边都非空
    assert {d[0] for d in detail if d.verdict == "保留"} == {keep}
    assert verdicts["保留"] >= 1 and verdicts["下架"] >= 1


def test_report_leads_with_the_actionable_row_count(monkeypatch, tmp_path):
    """摘要报的是"要下架几件",不是"清单几行" —— 清单里过半是保留方,
    那是上下文不是待办;只报总行数会让人以为要处置那么多。"""
    cur = _FakeCur()
    _wire(monkeypatch, cur, reports=tmp_path)
    out = wf.run({})
    assert "要下架" in out
    c = (tmp_path / "alloc_同ASIN冲突处置.csv").read_text(encoding="utf-8-sig")
    head, *body = c.splitlines()
    col = head.split(",").index("处置")
    drop = sum(1 for ln in body if ln.split(",")[col] == "下架")
    assert f"要下架 {drop} 件" in out or f"要下架 {drop + 1} 件" in out


# ── 装载积木 alloc_survey.load_rows(四条分配链的唯一装载口)──────────────

class _RecCur(_FakeCur):
    """_FakeCur + 记下每条真正跑过的 SQL(need 开关要能验"没点名就没查")。"""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.sqls: list = []

    def execute(self, sql, args=None):
        self.sqls.append(sql)
        super().execute(sql, args)


def test_load_rows_core_is_the_four_chains_shared_skeleton():
    """公共骨架:PT→大类字典 → 在线行 → 抽 asins → _fetch_meta → enrich。

    这五步四条链逐字相同(alloc_plan / claim_audit 只要这一段)。
    """
    conn = _FakeConn(_RecCur())
    got = sv.load_rows(conn)
    assert [r["store"] for r in got.rows] == [i[0] for i in ITEMS]
    assert got.pt2cat == PT2CAT
    assert got.st["online"] == len(ITEMS)
    # 富化确实跑过:三段式 sku 提出了 asin、DEAD1 的行也在(筛店是调用方的事)
    assert got.rows[2]["asin"] == "B0BBBB0002"
    assert got.rows[2]["category"] == "Fashion"


def test_load_rows_need_gates_every_extra_query():
    """没点名的一律**不查**,而且字段是 None ——「本轮没查」与「查了没有」
    分得开(只要一半数据的链不该被多压几条全表 SQL)。"""
    cur = _RecCur()
    got = sv.load_rows(_FakeConn(cur))
    for f in ("pool", "signal", "pt_dict", "pt_dict_err", "categories",
              "status", "sales", "order_stores"):
        assert getattr(got, f) is None, f
    for feature in ("AS total", "n_rating", "n_risk", "store_kpi_daily",
                    "orders.order_lines", "GROUP BY 1 ORDER BY 2 DESC"):
        assert not any(feature in s for s in cur.sqls), feature

    # 反向:点名了就查得到,取值与 alloc_audit 现行口径逐字一致
    cur2 = _RecCur()
    got2 = sv.load_rows(_FakeConn(cur2), win=sv.sales_window("2026-08-01"),
                        need=sv.NEED_ALL)
    assert got2.pool["total"] == 1_280_000
    assert got2.signal["n_rating"] == 0
    assert got2.pt_dict["n_risk"] == 7008 and got2.pt_dict_err is None
    assert got2.categories == [("Fashion", 900), ("Home", 800)]
    assert got2.status == {"A085": "ACTIVE", "A107": "", "DEAD1": "ACTIVE"}
    assert got2.sales == {("A085", "B0AAAA0001"): (3, 120.0)}
    assert got2.order_stores == [("A085", 30, 30), ("旧名店", 5, 5)]


def test_load_rows_pt_dict_probe_degrades_but_the_load_goes_on():
    """P3 是对拍探针不是主线:字典表出问题不该拖垮整份存量审计,
    但必须先 rollback(事务已 aborted,后续查询否则全炸)。"""
    cur = _RecCur(fail_pt_dict=True)
    conn = _FakeConn(cur)
    got = sv.load_rows(conn, need=("pt_dict",))
    assert got.pt_dict is None
    assert "product_type does not exist" in got.pt_dict_err
    assert conn.rolled_back is True
    assert got.rows and got.st["online"] == len(ITEMS)


def test_load_rows_refuses_a_typo_need_and_a_missing_window():
    """开关拼错就静默少查一整块,窗口忘传就是两条 SQL 拿不到参数:宁炸不吞。"""
    conn = _FakeConn(_RecCur())
    with pytest.raises(ValueError) as ei:
        sv.load_rows(conn, need=("statuses",))
    assert "statuses" in str(ei.value)
    with pytest.raises(ValueError) as ei2:
        sv.load_rows(conn, need=("sales",))
    assert "win" in str(ei2.value)


# ── 报告 csv 落盘积木(六个工作流共用的那一份)────────────────────────────

def test_report_csv_keeps_bom_and_writes_no_blank_lines(monkeypatch, tmp_path):
    """两个参数都是给所有者用 Excel 直接打开服务的,不许"顺手简化":
    utf-8-sig 少了中文全乱码,newline='' 少了 Windows 上每行之间多空行。"""
    monkeypatch.setattr(report_csv.paths, "reports_dir", lambda: tmp_path / "r")
    p = report_csv.write("t.csv", ["店铺", "SKU"], [["A085", "B0AAAA0001"]])
    raw = Path(p).read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")          # BOM
    assert b"\r\n" in raw and b"\r\r\n" not in raw  # newline='' 不加倍 \r
    assert raw.decode("utf-8-sig").splitlines() == ["店铺,SKU", "A085,B0AAAA0001"]
    assert Path(p).parent == tmp_path / "r"         # 目录不存在也会先建


# ── run() 三段拆解:_collect / _sections / _export(2026-08-27)────────────

def test_run_is_three_stages_over_one_ctx():
    """run() 只剩三步:`_collect` → `_sections` → `_export`。

    拆之前 run() 451 行、装载与六节报告与六份 csv 同体,中段二十多个局部量
    被后两段交叉引用。⚠ **不许把这些量摊成参数** —— 那是把臃肿换成穿透,
    所以判据是"三段各自只收一个对象"。
    """
    import inspect
    from dataclasses import fields
    assert list(inspect.signature(wf._collect).parameters) == ["params"]
    for fn in (wf._sections, wf._export):
        assert len(inspect.signature(fn).parameters) == 1
    src = inspect.getsource(wf.run)
    assert "_collect" in src and "_sections" in src and "_export" in src
    assert len(src.splitlines()) <= 6           # run 里不该再有拼装
    assert {"conflicts", "held", "rows", "cfg", "prof_all"} <= {
        f.name for f in fields(wf.Ctx)}


def test_conflicts_and_claims_are_computed_exactly_once():
    """报告段与 csv 段读**同一份** conflicts/held,不许各算一遍(口径纪律 2)。

    各算一遍就会漂:控制台说"留 A085"、csv 里写着另一家,而所有者是照 csv
    动手的;占用读两遍还会出现"报告说没看占用、清单却按占用写"的自相矛盾。
    判据落在源码上——两个调用点各自只出现一次。
    """
    import inspect
    src = inspect.getsource(wf)
    assert src.count("sv.resolve_conflicts(") == 1
    assert src.count("sv.store_metrics(") == 1
    assert src.count("claims.load_active(") == 2      # BRAND / PRODUCT 各一次


def test_loading_and_csv_both_go_through_the_shared_blocks():
    """装载走 `sv.load_rows`、落盘走 `report_csv.write`,本件不留第二条路。

    两个积木的**原件都出自这个文件**(2026-08-27 上移):`_write_csv` 是六处
    抄写的母本,私有 `sv._SQL_*` 则是四条分配链各自伸手进服务内部的那一段
    ——下划线前缀本来就说明服务侧不认为它们是对外接口。
    """
    import inspect
    src = inspect.getsource(wf)
    assert "sv.load_rows(" in src and "sv._SQL_" not in src
    assert "report_csv.write(" in src
    assert "csv.writer" not in src and "def _write_csv" not in src


# ══════════════════════════════════════════════════════════════════════════════
#  改码后的历史销量归属(SKU 改造批次 3,O12,决策 H)
#
#  定案之后 catalog.walmart_items.sku 是新码,而 orders.order_lines 的历史行仍是
#  旧码 —— 不映射的话迁过码的品销量/GMV **恒 0**,而且不报错:店铺产出、
#  resolve_conflicts 按销量选冲突赢家、alloc_audit 明细三处一起对这些品失真。
#  (工作包把这两条放在 tests/test_alloc_engine.py,但 _SQL_SALES 的既有用例都在
#   本文件 —— 判据的测试跟着判据走,不跟着工作包的文件名走。)
# ══════════════════════════════════════════════════════════════════════════════

def test_sales_sql_maps_the_old_code_through_sku_aliases():
    """别名只准经 catalog.sku_aliases 取(代际继承的唯一出处,与 problem_scan
    四段判据同源),且必须是 LEFT JOIN:INNER 会把**没改过码**的行全丢掉。"""
    q = sv._SQL_SALES
    assert "LEFT JOIN catalog.sku_aliases a" in q
    assert "a.alias_sku = o.sku" in q
    assert "coalesce(a.sku, o.sku) AS sku" in q
    assert "listing_sources" not in q          # 不许现写第二份指针 JOIN
    # 既有两条口径一字未动
    assert "sale_status" in q and "Cancelled" in q
    assert "统计状态" not in q


def test_sales_key_shape_is_unchanged():
    """**返回键的形状不变**((store, sku)):三个消费点(:店铺产出 / 冲突裁决 /
    审计明细)与 :790-791 的 `sales = {(s, k): …}` 一字不改。

    改成按 order_lines.asin 聚合口径更根本(services/product_pool.py 已是那个
    写法),但要连带改三个消费点的键形状 —— 那是行为变化,另立批次(决策 H)。
    """
    import re
    head = sv._SQL_SALES.strip().splitlines()[0]
    assert head.startswith("SELECT o.store AS store, coalesce(a.sku, o.sku) AS sku")
    src = Path("services/alloc_survey.py").read_text(encoding="utf-8")
    assert "sales = {(s, k): (int(o), float(g)) for s, k, o, g in cur.fetchall()}" \
        in src
    assert len(re.findall(r"%\((\w+)\)s", sv._SQL_SALES)) == 3   # 窗口参数没多没少


# ── 沙箱 PG 集成 ─────────────────────────────────────────────────────────────
#
# ⚠ 地址是**测试夹具**,不是生产资源(生产走 registry/db.pg_dsn());固定在非
# 标准端口 55432 上正是为了不可能连到生产库,造的数据全在最后回滚的事务里。
# 文本断言证明不了"LEFT JOIN 空视图 ⇒ 结果集逐行不变",只有真库能。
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


needs_pg = pytest.mark.skipif(not _pg_up(),
                              reason=f"沙箱 PG {_PG_HOST}:{_PG_PORT} 未启动")

_SSTORE, _SOLD, _SNEW = "ALLOC_T1", "B0ALLOCOLD1", "AALLOC234567"


@pytest.fixture
def pg(monkeypatch):
    """输入:无 → 输出:沙箱 PG 连接(整场事务**最后一律回滚**)。"""
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    from registry import db
    with db.pg_conn() as conn:
        try:
            yield conn
        finally:
            conn.rollback()


def _seed_sales(conn, *, replaced: bool):
    """输入:连接 + 是否已建立改码指针 → 输出:无。历史订单全挂在旧码名下。"""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO catalog.listing_sources (store, sku, source_type,"
            " source_key, workflow, replaces) VALUES (%s, %s, 'amz', %s,"
            " 'test', %s)",
            (_SSTORE, _SNEW, _SOLD, _SOLD if replaced else None))
        cur.execute(
            "INSERT INTO orders.order_lines (order_line_id, store, po_id,"
            " line_number, sku, order_date, sale_status, product_amount) VALUES "
            "('OL_A1', %s, 'PO1', 1, %s, now() - interval '3 days', 'Delivered', 10),"
            "('OL_A2', %s, 'PO2', 1, %s, now() - interval '4 days', 'Delivered', 15),"
            "('OL_A3', %s, 'PO3', 1, %s, now() - interval '5 days', 'Cancelled', 99)",
            (_SSTORE, _SOLD, _SSTORE, _SOLD, _SSTORE, _SOLD))


def _sales(conn):
    """输入:连接 → 输出:{(店, sku): (单数, GMV)}(与执行点一字相同的解包)。"""
    with conn.cursor() as cur:
        cur.execute(sv._SQL_SALES, sv.sales_window("", 30))
        return {(s, k): (int(o), float(g)) for s, k, o, g in cur.fetchall()
                if s == _SSTORE}


@needs_pg
def test_sales_of_a_migrated_sku_follow_the_replacement_chain(pg):
    """旧码名下的历史销量归到新码 —— 不归的话迁过码的品销量恒 0 且不报错。"""
    _seed_sales(pg, replaced=True)
    got = _sales(pg)
    assert got == {(_SSTORE, _SNEW): (2, 25.0)}    # Cancelled 那单照旧不算
    assert (_SSTORE, _SOLD) not in got             # 不双算:旧码键不再出现


@needs_pg
def test_sales_sql_is_unchanged_when_sku_aliases_is_empty(pg):
    """**零行为变化的正面证据**:视图空集时 LEFT JOIN 全落 NULL,
    coalesce 取回 o.sku,结果集与改码前逐行相同。"""
    _seed_sales(pg, replaced=False)
    with pg.cursor() as cur:
        cur.execute("SELECT count(*) FROM catalog.sku_aliases")
        assert cur.fetchone()[0] == 0
    assert _sales(pg) == {(_SSTORE, _SOLD): (2, 25.0)}
