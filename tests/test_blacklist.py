"""黑名单收集(自产回路落库端):入选口径 + 品牌去重 + 尾段隔离。

入选集合 {B,C,E,F,G,K} 是钱和商机的判定(错收 = 商品永久不能重上架,
漏收 = 违规商品反复上架),这里的断言就是它的回归护栏。
"""

import pytest

from services import blacklist as bl


class _Cur:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args=None):
        self.conn.executed.append((sql, args))
        self._rows = []
        self.rowcount = 1
        if "FROM ops.dedupe" in sql:
            self._rows = [(k,) for k in self.conn.processed]
        elif "FROM catalog.products" in sql:
            self._rows = list(self.conn.brands.items())
        elif "INSERT INTO catalog.asin_blacklist" in sql:
            # 忠实模拟 DO NOTHING:已存在的行**不覆盖**(第一版夹具无条件
            # 覆盖,把"不覆盖镜像行"的用例测成了假红)
            asin = args[0]
            self.rowcount = 0 if asin in self.conn.asin_rows else 1
            if self.rowcount:
                self.conn.asin_rows[asin] = args
        elif "INSERT INTO catalog.brand_err_hits" in sql:
            key = args[0]
            self.rowcount = 0 if key in self.conn.channel_rows else 1
            if self.rowcount:
                self.conn.channel_rows[key] = args
        elif "INSERT INTO catalog.brand_blacklist" in sql:
            key = args[0]
            self.rowcount = 0 if key in self.conn.brand_rows else 1
            if self.rowcount:
                self.conn.brand_rows[key] = args
        elif "INSERT INTO ops.dedupe" in sql:
            self.conn.marked.append(args[1])

    def fetchall(self):
        return self._rows


class _Conn:
    def __init__(self, processed=(), brands=None, brand_rows=None,
                 channel_rows=None):
        self.processed = set(processed)
        self.brands = brands or {}
        self.asin_rows: dict = {}
        self.brand_rows: dict = dict(brand_rows or {})     # 总清单镜像/闸门表
        self.channel_rows: dict = dict(channel_rows or {})  # 后台报错渠道表
        self.marked: list = []
        self.executed: list = []

    def cursor(self):
        return _Cur(self)


def _it(sku, cat, store="店A", reasons="some reason"):
    return {"sku": sku, "store": store, "category": cat, "reasons": reasons}


# ── ASIN 入选口径 ─────────────────────────────────────────────────────────────

def test_permanent_set_is_exactly_bcefgk():
    """入选集合逐字钉死(旧 blacklist_sync.py:18-21 + 所有者 2026-08-11 拍板:
    只收永久禁止类,13 类词表只是来源列格式)。改集合必须红给人看。"""
    # 换轨后:所有者 2026-09-03 逐码裁决的七个(裁决表 §十二),
    # 口径唯一出处 services/error_taxonomy.PERMANENT_CODES
    assert bl.PERMANENT == {"PROHIBITED_FINAL", "POLICY", "IP", "BRAND",
                            "RECALL", "FLAGGED", "GATED"}
    # ⚠ PT_WRONG 绝不许回来:那是"把 product type 选对",修法不是禁令
    assert "PT_WRONG" not in bl.PERMANENT


def test_record_asins_only_permanent_classes():
    """A(过期)/D(价格)这类可修复的绝不入选——进了会误杀重上架拦截。"""
    conn = _Conn()
    added = bl.record_asins(conn, [
        _it("B0PERM", "POLICY"), _it("B0EXPIRE", "EXPIRED"), _it("B0PRICE", "PRICE"),
        _it("B0IP", "IP"), _it("B0SYS", "SYSTEM"), _it("B0OTHER", "OTHER"),
    ])
    assert added == 2
    assert set(conn.asin_rows) == {"B0PERM", "B0IP"}


def test_record_asins_first_entry_wins():
    """永久禁止 = 一次入选;重复撞见不刷新(DO NOTHING),计数也不虚报。"""
    conn = _Conn()
    conn.asin_rows["B0PERM"] = ("已存在",)
    assert bl.record_asins(conn, [_it("B0PERM", "POLICY")]) == 0


def test_asin_source_label_format():
    """来源列格式 = 「沃尔玛-〈类名〉」(所有者定的表格约定)。"""
    conn = _Conn()
    bl.record_asins(conn, [_it("B0A", "FLAGGED")])
    assert conn.asin_rows["B0A"][2] == "沃尔玛-审查"


def test_biz_cn_is_flagged_independently():
    """BIZ-CN 是独立维度(legacy_survey:2077),不能淹没在 C 品牌类里。"""
    conn = _Conn()
    bl.record_asins(conn, [
        _it("B0CN", "POLICY", reasons="Prohibited, reference code BIZ-CN"),
        _it("B0X", "POLICY", reasons="prohibited product policy")])
    assert conn.asin_rows["B0CN"][5] is True
    assert conn.asin_rows["B0X"][5] is False


def test_record_asins_key_is_cleaned_asin():
    """黑名单键 = 清洗后的标准 asin,订货号原文进 src_sku 溯源——
    2026-08-11 实证 sku≠asin(三段式订货号),原文当键 = 同一产品在
    不同店入选多行、重上架拦截按 asin 查全部落空。"""
    conn = _Conn()
    bl.record_asins(conn, [_it("XKJ-B0GXX75JN5-39.98", "POLICY")])
    assert "B0GXX75JN5" in conn.asin_rows
    assert conn.asin_rows["B0GXX75JN5"][6] == "XKJ-B0GXX75JN5-39.98"


def test_record_asins_key_comes_from_the_registry_first(monkeypatch):
    """切码后形态提取对 12 位随机码恒返 None ⇒ 黑名单键被灌随机码 ⇒
    list_new 的黑名单闸拦不住违禁品(钱和合规双输)。登记簿是主路。"""
    conn = _Conn()
    monkeypatch.setattr(bl.sku_asin, "resolve_many",
                        lambda c, pairs: {("店A", "AK7QM2X9RT4W"): "B0REGISTER"})
    bl.record_asins(conn, [_it("AK7QM2X9RT4W", "POLICY")])
    assert "B0REGISTER" in conn.asin_rows
    assert conn.asin_rows["B0REGISTER"][6] == "AK7QM2X9RT4W"   # 原文进 src_sku


def test_record_asins_raw_fallback_is_counted_and_logged(caplog):
    """`or sku` 原文兜底保持现状(D-0b-1),但**不许再静默**:
    2026-08-11「2,702 个 C/E 品牌 0 命中」正是这种静默的产物,
    加一条计数告警让下次不用等三个月才发现。"""
    conn = _Conn()
    with caplog.at_level("WARNING"):
        bl.record_asins(conn, [_it("MANUAL-001", "POLICY"), _it("MANUAL-002", "POLICY")])
    assert "MANUAL-001" in conn.asin_rows           # 宁可键不标准也不丢行
    msg = [r.getMessage() for r in caplog.records if "黑名单" in r.getMessage()]
    assert msg and "2 个 sku" in msg[0]


# ── 品牌收集 ──────────────────────────────────────────────────────────────────

def test_collect_brands_only_c_and_e():
    """品牌收集只看 C(品牌)/E(知产)——B 禁售是产品级问题,不牵连品牌。
    落两张表:渠道表(beyKyi 投影源)+ 否决闸(立刻挡重上架)。"""
    conn = _Conn(brands={"B0C": "Nike", "B0B": "Sony"})
    st = bl.collect_brands(conn, [_it("B0C", "BRAND"), _it("B0B", "POLICY")])
    assert st["brand_new"] == 1
    assert list(conn.channel_rows) == ["nike"]
    assert list(conn.brand_rows) == ["nike"]


def test_collect_brands_dedupes_by_brand_not_sku():
    """去重按品牌(所有者澄清 2026-08-11):同品牌第二个 SKU 不重复入选,
    但 ASIN 照样标已处理——它的品牌已经在名单里了。"""
    conn = _Conn(brands={"B0A": "Nike", "B0B": "NIKE"})
    st = bl.collect_brands(conn, [_it("B0A", "BRAND"), _it("B0B", "BRAND")])
    assert st["brand_new"] == 1 and st["brand_known"] == 1
    assert sorted(conn.marked) == ["B0A", "B0B"]
    assert conn.channel_rows["nike"][1] in ("Nike", "NIKE")  # casefold 键去重


def test_collect_brands_skips_processed_asins():
    """已处理 ASIN 跳过(历史 2,609 个已导入 ops.dedupe)——否则重复采。"""
    conn = _Conn(processed={"B0OLD"}, brands={"B0OLD": "Nike"})
    st = bl.collect_brands(conn, [_it("B0OLD", "BRAND")])
    assert st == {"brand_new": 0, "brand_known": 0, "no_brand": 0, "skipped": 1,
                  "gate_new": []}
    assert conn.channel_rows == {} and conn.brand_rows == {} and conn.marked == []


def test_collect_brands_missing_brand_stays_unmarked():
    """产品中心缺 brand 的 ASIN **不标已处理**——标了就永远漏了,
    等 product_ingest 补上品牌后下一轮自然重试。"""
    conn = _Conn(brands={})            # 产品中心查无此 ASIN
    st = bl.collect_brands(conn, [_it("B0NEW", "IP")])
    assert st["no_brand"] == 1
    assert conn.marked == [] and conn.channel_rows == {}


def test_master_mirror_neither_blocks_channel_nor_gets_overwritten():
    """品牌已在总清单(镜像行)≠ 渠道不记账(所有者厘清 2026-08-11:
    渠道表完整记录沃尔玛渠道的发现,不与总清单去重——第一版挤在一张表里
    按品牌冲突,总表已有的品牌永远进不了渠道)。同时总清单真值不覆盖。"""
    conn = _Conn(brands={"B0A": "Nike"}, brand_rows={"nike": ("镜像行",)})
    st = bl.collect_brands(conn, [_it("B0A", "BRAND")])
    assert st["brand_new"] == 1        # 渠道照记
    assert "nike" in conn.channel_rows
    assert conn.brand_rows["nike"] == ("镜像行",)   # 总清单镜像分毫不动
    assert conn.marked == ["B0A"]


def test_collect_brands_looks_up_products_by_cleaned_asin():
    """采集库按清洗后的标准 asin 查品牌——订货号原文直查必然全空
    (2026-08-11 生产实证:2,702 个 C/E 候选 0 命中)。溯源列也存
    标准 asin(beyKyi D 列表头就叫 ASIN,所有者 2026-08-11)。"""
    conn = _Conn(brands={"B0GXX75JN5": "Nike"})
    st = bl.collect_brands(conn, [_it("XKJ-B0GXX75JN5-39.98", "BRAND")])
    assert st["brand_new"] == 1
    assert conn.channel_rows["nike"][3] == "B0GXX75JN5"


def test_collect_brands_uses_registry_source_key(monkeypatch):
    """品牌收集按 catalog.products.asin 查,键错 ⇒ 0 命中 ⇒ 每轮空转、
    品牌黑名单永远长不出来,而摘要里只显示 no_brand 这个看着很正常的数字。"""
    conn = _Conn(brands={"B0REGISTER": "Nike"})
    monkeypatch.setattr(bl.sku_asin, "resolve_many",
                        lambda c, pairs: {("店A", "AK7QM2X9RT4W"): "B0REGISTER"})
    st = bl.collect_brands(conn, [_it("AK7QM2X9RT4W", "BRAND")])
    assert st["brand_new"] == 1
    assert conn.channel_rows["nike"][3] == "B0REGISTER"


def test_collect_brands_dedupe_key_is_still_the_sku():
    """去重键保持 sku 原文(D-0b-3):改成 asin 会改变存量三段式行的去重
    粒度,那是行为变化,不该混进零行为变化批次。"""
    conn = _Conn(brands={"B0GXX75JN5": "Nike"})
    bl.collect_brands(conn, [_it("XKJ-B0GXX75JN5-39.98", "BRAND")])
    assert conn.marked == ["XKJ-B0GXX75JN5-39.98"]


def test_collect_brands_resolution_does_not_depend_on_which_store_survived_the_collapse(
        monkeypatch):
    """cands 把同 sku 多店折叠成**任意一家**(后写覆盖先写)—— 拿"谁活下来"
    那个 store 去查登记簿,结果就取决于 items 的顺序。按该 sku 出现过的
    全部店排序后逐个试,两种顺序必须得到同一个品牌键。"""
    monkeypatch.setattr(bl.sku_asin, "resolve_many",
                        lambda c, pairs: {("T1", "SKU-X"): "B0REGISTER"})
    got = []
    for items in ([_it("SKU-X", "BRAND", store="T1"), _it("SKU-X", "BRAND", store="T2")],
                  [_it("SKU-X", "BRAND", store="T2"), _it("SKU-X", "BRAND", store="T1")]):
        conn = _Conn(brands={"B0REGISTER": "Nike"})
        bl.collect_brands(conn, items)
        got.append(conn.channel_rows["nike"][3])
    assert got == ["B0REGISTER", "B0REGISTER"]


def test_channel_known_brand_counts_known():
    """渠道里已有的品牌,第二个 SKU 撞见 → brand_known,不重复入渠道。"""
    conn = _Conn(brands={"B0B": "Nike"}, channel_rows={"nike": ("已在渠道",)})
    st = bl.collect_brands(conn, [_it("B0B", "BRAND")])
    assert st["brand_new"] == 0 and st["brand_known"] == 1
    assert conn.channel_rows["nike"] == ("已在渠道",)
    assert conn.marked == ["B0B"]


# ── 尾段隔离(扫描件主链不受收集失败影响)────────────────────────────────────
# 批次 E 拆分后黑名单收集跟着"归类"走,住到了 problem_scan(执行件不再归类,
# 也就不再有可收集的 category)。

def test_scan_tail_never_breaks_the_main_chain(monkeypatch):
    from workflows import problem_scan as wf
    monkeypatch.setattr(wf.blacklist, "record_asins",
                        lambda conn, cand: (_ for _ in ()).throw(
                            RuntimeError("库炸了")))
    note = wf._collect_blacklists(object(), [_it("B0A", "POLICY")])
    assert "黑名单收集失败" in note      # 返回摘要而不是抛异常


def test_scan_tail_skips_uncategorized_items(monkeypatch):
    """stage-pending/在途行没有 category,不参与收集(和归类事件同口径)。"""
    from workflows import problem_scan as wf
    monkeypatch.setattr(wf.blacklist, "record_asins",
                        lambda conn, cand: pytest.fail("没归类的行不该收集"))
    assert wf._collect_blacklists(object(), [{"sku": "B0A", "store": "S",
                                              "reasons": "x"}]) == ""


# ── DELETE 防重口径(所有者拍板 2026-08-11:滚动 48h,仅限无终态)────────────

def test_inflight_sql_means_the_feed_is_not_closed_yet():
    """三个半条,只能断言 SQL 文本(时间条件在 PG 侧求值,夹具盖不住):

    ① submitted **且 feed 还没收口**才拦(feed_track.IN_FLIGHT_SQL,唯一口径)。
       2026-09-25 起不再设「48 小时封顶」:feed 按落定期限收口(所有者定稿,删除
       最长 72 小时),在途的上限由期限给;原来封顶防的"feed 丢了、永久漏删",现在
       由期限收口 + 「feed_log 已收口的孤儿行不算在途」两条接住;
    ② success 待观测拦到重扫为止(条件里**不许**出现对 success 的时间限制);
    ③ failed 不拦(WHERE 里根本不出现)。

    ⚠ 批次 3(O6)之后这段 SQL 是**两支 UNION ALL**(本码 + 经 catalog.sku_aliases
    继承的别名码),三个半条对**每一支**都必须成立 —— 逐支查而不是查整段。
    """
    from services import feed_track
    from workflows import problem_scan as wf     # 批次 E:防重预筛随决策搬到扫描件
    sql = wf._SQL_INFLIGHT
    legs = sql.split("UNION ALL")
    assert len(legs) == 2                        # 本码一支 + 别名码一支
    for leg in legs:
        assert feed_track.IN_FLIGHT_SQL.format(t="f") in leg
        assert "interval" not in leg             # 不再有第二个时钟
        success_leg = leg[leg.index("'success'"):]
        assert "resolved_at > w.last_seen_at" in success_leg
    assert "'failed'" not in sql
    # 口径本身:台账 submitted 且 feed_log 仍 pending / submitted
    assert feed_track.IN_FLIGHT_SQL.format(t="f") == (
        "f.status = 'submitted' AND EXISTS (SELECT 1 FROM ops.feed_log l"
        " WHERE l.feed_id = f.feed_id AND l.status IN ('pending', 'submitted'))")


def test_日常进口也盖新码章():
    """⚠ 2026-09-07:`record_asins` 写行时随手盖 `taxonomy_*` 章。不盖的话
    `blacklist_route` 每天把前一天新进的行报成「N 条还没回填」(实见 348 条),
    `error_reclass` 增量也会白重判一遍。这里的码是当轮全文判的,与回填同等可信。
    """
    import inspect
    from registry import resources
    from services import feed_track
    conn = _Conn()
    bl.record_asins(conn, [_it("B0A", "FLAGGED")])
    row = conn.asin_rows["B0A"]
    assert row[7] == "FLAGGED"                                # taxonomy_code = category
    assert row[9] == resources.ERROR_TAXONOMY_VERSION          # 盖当前版本章
    assert row[10] == "scan"                                   # 缺省进口 = problem_scan
    # 上架回执那条进口要自报身份
    assert 'record_asins(conn, items, src="feed")' in inspect.getsource(feed_track)
    # SQL 列名与参数个数对齐(错位会把版本号写进 src_sku 之类,静默)
    cols = bl._ASIN_SQL.split("(", 1)[1].split(")", 1)[0].replace("\n", " ").split(",")
    assert len(cols) == bl._ASIN_SQL.count("%s") == 11


# ── 回填/重建那条腿(2026-09-02 补:_LATEST_CTE 此前漏在收口清单外)───────────

def test_latest_cte_takes_the_key_from_the_registry_first():
    """切码后凡是 product_events.asin 为空的行,coalesce 会回落成 12 位随机码
    ⇒ **随机码被写成黑名单键**,而 rebuild_asin_blacklist 是一次性把好键换成
    坏键。实时那条腿(record_asins)收了口,这条不收等于白改。"""
    assert "LEFT JOIN catalog.listing_sources" in bl._LATEST_CTE
    assert "source_type = 'amz'" in bl._LATEST_CTE
    assert "coalesce(ls.source_key, e.asin, e.sku)" in bl._LATEST_CTE


def test_latest_cte_consumers_are_unchanged():
    """消费方拼在 _LATEST_CTE 之后,列名与语义一个不变 —— 改前的文本硬编码
    在这里:身份键换了源头,取数不许跟着漂。

    ⚠ 原本钉三个消费方,`_BACKFILL_ASIN_SQL` 那一个已随 2026-09-03 换轨删除
    (存量入选改走 `workflows/blacklist_route`,判据从 A-L 旧码换成
    `error_taxonomy.is_permanent`)—— **不是被身份收口打掉的**,故不补钉一个
    已经不存在的常量,只钉住"别悄悄复活"。剩下两个照旧逐字钉。
    """
    assert not hasattr(bl, "_BACKFILL_ASIN_SQL")
    assert bl._CHANNEL_COUNT_SQL[len(bl._LATEST_CTE):] == """
SELECT count(*) FILTER (WHERE coalesce(btrim(p.brand), '') <> ''),
       count(*) FILTER (WHERE coalesce(btrim(p.brand), '') = ''),
       count(DISTINCT lower(btrim(p.brand)))
           FILTER (WHERE coalesce(btrim(p.brand), '') <> '')
FROM latest l
LEFT JOIN catalog.products p ON p.marketplace = 'US' AND p.asin = l.asin
WHERE l.cat = ANY(%(brandcats)s)
"""
    # 计数腿:0b 加的那档只读 opaque 还在,其余照 2026-09-03 换轨后的形状
    # (`permanent` / `%(perm)s` 随换轨去掉 —— 入选判据改走 `is_permanent`,
    #  不再是"数一数有几条命中 A-L 永久码";**不是被身份收口打掉的**)
    count_body = bl._BACKFILL_COUNT_SQL[len(bl._LATEST_CTE):]
    assert count_body.startswith("""
SELECT count(*) FILTER (WHERE cat = ANY(%(brandcats)s)) AS brand_cand,
       count(*) AS total,""")
    assert "AS permanent" not in count_body and "%(perm)s" not in count_body
    assert count_body.rstrip().endswith("FROM latest")


def test_channel_rebuild_source_case_follows_the_new_codes():
    """⚠ 2026-09-04 捞出的换轨漏改:`_CHANNEL_REBUILD_SQL` 的 source 文案是
    `CASE l.cat WHEN 'C' … WHEN 'E' …`(旧 A-L 码),而 `l.cat` 早已换成新码 ⇒
    两个 WHEN 一个都不命中 ⇒ `'沃尔玛-' || NULL` = **NULL**,渠道重建出来的
    每一行 source 都是空,**而且不报错**(SQL 照常 INSERT)。

    根治办法是让 CASE 由 `BRAND_CATEGORIES_CN` 派生:键与文案只有一个家,
    改一处不会留下另一处静默失配。"""
    for code, cn in bl.BRAND_CATEGORIES_CN.items():
        assert f"WHEN '{code}' THEN '{cn}'" in bl._CHANNEL_REBUILD_SQL
    assert set(bl.BRAND_CATEGORIES) == set(bl.BRAND_CATEGORIES_CN)
    for dead in ("WHEN 'C' THEN", "WHEN 'E' THEN"):     # 旧码不许复活
        assert dead not in bl._CHANNEL_REBUILD_SQL


def test_opaque_key_alphabet_comes_from_sku_codec():
    """字符类不许手写字面量:字母表的唯一之家是 services/sku_codec,
    抄一份出来就是第二份口径,剔掉 0/O/1/I/L/U 那条纪律漏改一处即失效。"""
    from services import sku_codec
    assert f"'^[{sku_codec._ALPHABET}]{{{sku_codec._LEN}}}$'" in bl._BACKFILL_COUNT_SQL
    assert "AND asin ~ '[A-Z]'" in bl._BACKFILL_COUNT_SQL   # 「至少一个字母」半条
