"""上架被拒的理由 = 在线产品的报错原因(所有者 2026-12-22)。

生产实证:同一块木质门牌,11-06、11-08 两次 feed 被沃尔玛明确以
Offensive Content 拒绝,11-09 第三次照样提交,11-10 被下架。病根是上架链只认
三个写死的错误码,而沃尔玛对同一条政策每次给不同的码。
"""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from api import feeds
from registry import resources
from services import error_taxonomy as et, feed_track, listing_sheet
from tests.test_problem_scan import _DSN, _pg_up
from workflows import feed_reject_backfill, problem_scan

OFFENSIVE = ("This item has been unpublished for violating Walmart's Marketplace "
             "*Prohibited Product Policy: Offensive Content*. If you believe this was "
             "done in error, submit an appeal in the Seller Center.")
IP = ("This item has been unpublished due to violation of Walmart Marketplace's "
      "Intellectual Property Policy (Copyright).")
DOOR_CODE = "EXT_DATA_ERROR_65506057606967"           # 门牌那两次的真实错误码


def _err(desc, code=DOOR_CODE, field="Defects Platform"):
    return {"code": code, "field": field, "description": desc}


# ── 归类 ──────────────────────────────────────────────────────────────────────

def test_门牌的真实错误码不在三个写死的码里_靠原文认出来():
    assert DOOR_CODE not in resources.WALMART_ERR_PROHIBITED
    for field in ("Defects Platform", " defects platform ", "RNA", None, "somethingNew"):
        ch, res = et.classify_feed_errors([_err(OFFENSIVE, field=field)], "failed")
        assert (ch, res.code, res.policy_name) == ("policy", "POLICY", "Offensive Content")


def test_政策拒排在第二条也不漏():
    errs = [_err("`color` is a required attribute", "X1", "color"), _err(OFFENSIVE)]
    ch, res = et.classify_feed_errors(errs, "failed")
    assert ch == "policy" and [c for c, _p, _t in res.atoms] == ["POLICY"]


def test_换了_field_名_永久类也认得出():
    """field 锚是归纳出来的两个名字。需申请资质那类故意不靠正文认(多半是我方类目
    选错),其余永久类用生产原文逐条钉。"""
    rows = [json.loads(x) for x in
            (Path(__file__).parent / "fixtures/reason_corpus.jsonl").open()]
    n = 0
    for r in rows:
        res = et.classify_reasons([r["text"]])
        if res.code == "GATED" or not et.is_permanent(res.code, res.unlisted_term):
            continue
        n += 1
        assert et.classify_feed_errors(
            [_err(r["text"], field=None)], "failed")[0] == "policy", r["text"][:120]
    assert n > 20


def test_一个月真实回执的每种措辞都走对通道():
    """2026-11-23 ~ 12-22 全部上架失败回执(2,938 条)按 (字段, 措辞) 去重。重放时
    查出「RNA Post Publish」+「removed due to intellectual property or brand」漏了 15 条。
    政策拒另外抹掉 field 再判一遍:沃尔玛换字段名时只剩正文可认。"""
    rows = [json.loads(x) for x in
            (Path(__file__).parent / "fixtures/feed_reject_corpus.jsonl").open(encoding="utf-8")]
    assert len(rows) > 50
    for r in rows:
        ch, res = et.classify_feed_errors([_err(r["text"], r["code"], r["field"])], "failed")
        assert ch == r["channel"], (ch, r["field"], r["text"][:120])
        if ch != "policy":
            continue
        assert et.is_permanent(res.code, res.unlisted_term), r["text"][:120]
        assert et.classify_feed_errors(
            [_err(r["text"], "NEW", "someNewField")], "failed")[0] == "policy", r["text"][:120]


def test_审查中的码挂在政策字段下也不算拒绝():
    """审查通知会提政策名;还没判的品进了永久黑名单就出不来。"""
    e = _err("This item is currently under compliance review for a possible violation "
             "of Walmart's Prohibited Products Policy.",
             resources.WALMART_ERR_ASYNC_REVIEW[0], "RNA Post Publish")
    assert et.classify_feed_errors([e], "failed") == ("async", None)


@pytest.mark.parametrize("desc,field", [
    # 只是提到政策名,不是在说这个产品不许卖
    ("`Product Name` contains a restricted word. For more information see "
     "Walmart's Prohibited Products Policy.", "productName"),
    ("Images must not contain logos that violate intellectual property rights",
     "mainImageUrl"),
    ("`Safety Warnings` is a required attribute", "safetyWarnings"),
    ("`Copyright Year` is a required attribute", "copyrightYear"),
    ("You must request approval in Health & Compliance", "specProductType"),
    ("Price must be greater than 0", "price"), ("", None)])
def test_字段校验类报错不许当成禁售(desc, field):
    """在线报错那张规则表判据串很短,直接拿来扫回执会把"没填好"判成"不许卖"。"""
    assert et.classify_feed_errors([_err(desc, "X9", field)], "failed") == (
        "operational", None)


def test_带警告的成功不算被拒_审查中不算被拒():
    assert et.classify_feed_errors([_err(OFFENSIVE)], "success")[0] == "operational"
    code = sorted(resources.WALMART_ERR_ASYNC_REVIEW)[0]
    for text in ("under review", "This item is currently under compliance review for a "
                 "possible violation of Walmart's Prohibited Products Policy"):
        assert et.classify_feed_errors([_err(text, code, "QARTH")], "failed") == (
            "async", None)


def test_OTHER_的词条要进事件():
    """`is_permanent` 对 OTHER 只认词条;事件里不写,黑名单重建一次就丢一次。"""
    res = et.classify_reasons(["Removed due to a business decision by Walmart"])
    assert res.code == "OTHER" and et.is_permanent(res.code, res.unlisted_term)
    assert et.event_detail(res, "x")["taxonomy_term"] == res.unlisted_term


# ── 上架表终态 ────────────────────────────────────────────────────────────────

def test_政策拒是终态_优先于其余一切():
    c = listing_sheet.classify_receipt
    v = ("policy", "POLICY", True)
    assert c("failed", DOOR_CODE, v)[0] == "PROHIBITED"
    assert c("failed", resources.WALMART_ERR_SKU_LOCKED, v)[0] == "PROHIBITED"
    assert c("failed", sorted(resources.WALMART_ERR_ASYNC_REVIEW)[0], v)[0] == "PROHIBITED"
    # 归类不够格永久拉黑的(PT 选错)仍走 FAILED 重试;内容拒停下等人改文案
    assert c("failed", "X", ("policy", "PT_WRONG", False))[0] == "FAILED"
    for ch in ("content_ai", "policy"):
        assert c("failed", "X", (ch, "CONTENT", False))[0] == "CONTENT_REJECTED"
    # 三个写死的码:归类读过正文说是「类目选错」就以它为准(黑名单也没收)
    known = sorted(resources.WALMART_ERR_PROHIBITED)[0]
    assert c("failed", known, ("policy", "PT_WRONG", False))[0] == "FAILED"
    assert c("failed", known)[0] == c("success", known, ("operational", "", False))[0] \
        == "PROHIBITED"
    assert c("success", "", ("content_ai", "CONTENT", False))[0] == "SUCCESS"
    assert c("failed", "X")[0] == "FAILED"                   # 没有明细:老口径


def _sheet(monkeypatch, rows):
    """上架表换成内存行,返回写表记录 {range: 首行值}。"""
    from api import feishu
    from registry.resources import Spreadsheet
    monkeypatch.setattr(resources, "LISTING_SHEET", Spreadsheet(
        name="上架表", token="TOK", sheet_id="SID", columns=resources.LISTING_SHEET.columns))
    monkeypatch.setattr(listing_sheet, "read_rows", lambda: rows)
    writes = {}
    monkeypatch.setattr(feishu, "sheet_write_ranges", lambda s, ups: (
        writes.update({rng: vals[0] for rng, vals in ups}), len(ups))[1])
    return writes


@pytest.mark.parametrize("verdict,want", [
    (("policy", "POLICY", True), "PROHIBITED"),
    (("content_ai", "CONTENT", False), "CONTENT_REJECTED")])
def test_两个反哺器都按归类写终态(monkeypatch, verdict, want):
    """接线一断,政策拒又落回 FAILED 接着重试 —— 就是门牌被拒两次还提交第三次。"""
    from tests.test_list_new import _sheet_row
    row = _sheet_row(2, feed_id="F1", listed="Yes", list_result="处理中")
    key = ("F1", listing_sheet.row_sku(row))
    writes = _sheet(monkeypatch, [row])
    monkeypatch.setattr(feed_track, "item_results", lambda f: {key[1]: ("failed", "X")})
    monkeypatch.setattr(feed_track, "item_errors", lambda f: {})
    monkeypatch.setattr(feed_track, "item_codes", lambda f: {})
    monkeypatch.setattr(feed_track, "item_verdicts",
                        lambda pairs: {k: verdict for k in pairs if k == key})
    listing_sheet.sync_from_ledger()
    assert [v[0] for v in writes.values()] == [want]

    import contextlib
    row = _sheet_row(2, listed="Unknown")
    writes = _sheet(monkeypatch, [row])

    class _C(contextlib.nullcontext):
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def execute(self, sql, args=None):
            self.sql = sql

        def fetchone(self):
            return (1,)

        def fetchall(self):
            if "ops.feed_items" in self.sql:
                return [("T1", key[1], "F1", "failed", "X", "原话")]
            return [("T1", row["asin"], "0022")] if "upc_pool" in self.sql else []
    monkeypatch.setattr(listing_sheet.db, "pg_conn", lambda: _C())
    freed = []
    monkeypatch.setattr(listing_sheet.upc_pool, "mark_used",
                        lambda c, pairs: pytest.fail("被拒的行不许把 UPC 标成已用"))
    monkeypatch.setattr(listing_sheet.upc_pool, "release",
                        lambda c, upcs, reason: freed.extend(upcs))
    key = ("F1", listing_sheet.row_sku(row))
    listing_sheet.heal_unknown()
    (w,) = writes.values()
    assert (w[0], w[4], freed) == ("No", want, ["0022"])


def test_FAILED_行不许绕过三次上限(monkeypatch):
    """「是否上架=No、无 feedid、上架结果=FAILED」此前被当新行直接收,永不计次。"""
    from tests.test_list_new import _PRODUCT_OK, _sheet_row, _wire_execute_env, ln
    monkeypatch.setattr(ln.amz_source, "latest_seen", lambda asins: {
        a: ln.amz_source.Seen(None, None, False) for a in asins})
    rows = [_sheet_row(2, asin="B0FAILED01", listed="No", list_result="FAILED"),
            _sheet_row(3, asin="B0AAAAAOK1")]
    seen = _wire_execute_env(monkeypatch, rows, {
        r["asin"]: {**_PRODUCT_OK, "asin": r["asin"]} for r in rows})
    asked = []
    monkeypatch.setattr(ln, "_retry_rows",
                        lambda *a, **k: (asked.append(1), ([], 0))[1])
    try:
        ln.run({"execute": True})
    except (TypeError, ValueError):
        pytest.fail("_retry_rows 的返回形状变了,同步这里的桩")
    assert asked and [w["asin"] for w in seen["claim_wants"]] == ["B0AAAAAOK1"]


# ── 真库:poll_feed → 事件 → 黑名单 → 上架表裁决 → 回填 ───────────────────────

needs_pg = pytest.mark.skipif(not _pg_up(), reason="沙箱 PG 未启动")
STORE, SKU, ASIN = "REJ_T1", "A7REJECT2345", "B0REJECT01"


class _Pin:
    """把 pg_conn() 钉在同一个事务上,用例结束整体回滚(commit 变空操作)。"""

    def __init__(self, conn):
        self._c, self.calls = conn, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def commit(self):
        self.calls.append("commit")

    def rollback(self):
        self.calls.append("rollback")

    def __getattr__(self, k):
        return getattr(self._c, k)


@pytest.fixture
def pg(monkeypatch):
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    from registry import db
    real = db.pg_conn
    with real() as conn:
        pin = _Pin(conn)
        monkeypatch.setattr(db, "pg_conn", lambda *a, **k: pin)
        try:
            yield pin
        finally:
            conn.rollback()


def _seed(conn, feed="FREJ1", *, workflow="list_new", feed_type="MP_ITEM", sku=SKU,
          status="submitted", raw=None):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO catalog.listing_sources (store, sku, source_type,"
                    " source_key, workflow) VALUES (%s,%s,'amz',%s,'test')"
                    " ON CONFLICT DO NOTHING", (STORE, sku, ASIN))
        cur.execute("INSERT INTO catalog.products (marketplace, asin, title, brand)"
                    " VALUES ('US', %s, 'Door Sign', 'RejBrandX')"
                    " ON CONFLICT DO NOTHING", (ASIN,))
        cur.execute("INSERT INTO ops.feed_items (feed_id, sku, store, workflow,"
                    " feed_type, status, raw_status, submitted_at)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s, now())",
                    (feed, sku, STORE, workflow, feed_type, status, raw))


def _poll(monkeypatch, errs, feed="FREJ1", sku=SKU, state="DATA_ERROR"):
    monkeypatch.setattr(feeds, "get_feed_status",
                        lambda s, f: {"feedStatus": "PROCESSED"})
    monkeypatch.setattr(feeds, "iter_feed_items", lambda s, f: iter([
        {"sku": sku, "ingestionStatus": state,
         "ingestionErrors": {"ingestionError": errs}}]))
    monkeypatch.setattr(feeds, "mark_feed_done", lambda f, ok: None)
    return feed_track.poll_feed({"name": STORE}, feed)


def _one(conn, sql, *a):
    with conn.cursor() as cur:
        cur.execute(sql, a)
        return cur.fetchall()


_EVENTS = ("SELECT detail FROM catalog.product_events WHERE store=%s AND event=%s"
           " ORDER BY occurred_at")
_BLACK = "SELECT reason, taxonomy_code, taxonomy_src FROM catalog.asin_blacklist WHERE asin=%s"


@needs_pg
def test_一次被拒就进事件进黑名单_上架表当场终态(pg, monkeypatch):
    _seed(pg)
    _poll(monkeypatch, [_err("`color` is required", "X1", "color"), _err(OFFENSIVE)])
    ((d,),) = _one(pg, _EVENTS, STORE, "problem_categorized")
    assert (d["category"], d["feed_id"], d["reason"]) == ("POLICY", "FREJ1", OFFENSIVE)
    assert d["atoms"][0]["policy_name"] == "Offensive Content"
    ((f,),) = _one(pg, _EVENTS, STORE, "list_feed_failed")
    assert "Offensive Content" in f["reason"]                 # 失败回执也带沃尔玛原话
    ((why, code, src),) = _one(pg, _BLACK, ASIN)              # 键是 ASIN,别的店也拦
    assert (why, code, src) == (OFFENSIVE, "POLICY", "feed")
    v = feed_track.item_verdicts([("FREJ1", SKU), ("FREJ1", "没有的")])
    assert v == {("FREJ1", SKU): ("policy", "POLICY", True)}
    assert listing_sheet.classify_receipt("failed", "X1", v[("FREJ1", SKU)])[0] == "PROHIBITED"


@needs_pg
def test_拒绝理由进轮询摘要_不认识的措辞不许说成理由明确(pg, monkeypatch):
    _seed(pg)
    head, _ = _poll(monkeypatch, [_err(OFFENSIVE)])
    assert "Offensive Content×1" in head[feed_track.REJECT_NOTE]
    new = "This item was declined by the new Marketplace Integrity standard."
    note, items, _b = feed_track.record_rejects(pg, [
        {"store": STORE, "sku": SKU, "feed_id": "F9", "errs": [_err(new, field="RNA")]}])
    assert "理由明确" not in note and "未识别 1 个" in note and "Integrity" in note
    assert items[0]["event_detail"]["reason"] == new          # 事件照写,原文留着


@needs_pg
def test_字段校验失败不进黑名单不写归类事件(pg, monkeypatch):
    _seed(pg)
    _poll(monkeypatch, [_err("`Safety Warnings` is a required attribute", "X1", "x")])
    assert _one(pg, _EVENTS, STORE, "problem_categorized") == []
    assert _one(pg, _BLACK, ASIN) == []


@needs_pg
def test_改码被拒与整feed拒收不许拉黑(pg, monkeypatch):
    """改码的那个 ASIN 正在正常卖;整 feed 拒收是一条报错摊给几百个 SKU。"""
    _seed(pg, "FREJ2", workflow="sku_migrate")
    _poll(monkeypatch, [_err(OFFENSIVE)], "FREJ2")
    _seed(pg, "FREJ3", sku="A7REJECT9999")
    monkeypatch.setattr(feeds, "get_feed_status", lambda s, f: {
        "feedStatus": "ERROR", "ingestionErrors": {"ingestionError": [_err(OFFENSIVE)]}})
    monkeypatch.setattr(feeds, "iter_feed_items", lambda s, f: iter([]))
    feed_track.poll_feed({"name": STORE}, "FREJ3")
    assert _one(pg, "SELECT status, raw_status FROM ops.feed_items WHERE feed_id='FREJ3'"
                ) == [("failed", feed_track.FEED_REFUSED)]
    assert _one(pg, _EVENTS, STORE, "problem_categorized") == []
    assert _one(pg, _BLACK, ASIN) == []
    assert feed_track.item_verdicts([("FREJ3", "A7REJECT9999")]) == {}


@needs_pg
def test_在途时存的报错不许顶掉最终的拒绝理由(pg, monkeypatch):
    """首轮还在处理、带一条「审查中」,次轮才给政策拒:上架表与黑名单要说同一件事。"""
    _seed(pg)
    _poll(monkeypatch, [_err("under compliance review",
                             sorted(resources.WALMART_ERR_ASYNC_REVIEW)[0], "QARTH")],
          state="INPROGRESS")
    assert _one(pg, _BLACK, ASIN) == []
    _poll(monkeypatch, [_err(OFFENSIVE)])
    assert _one(pg, _BLACK, ASIN)[0][1] == "POLICY"
    assert feed_track.item_verdicts([("FREJ1", SKU)]) == {
        ("FREJ1", SKU): ("policy", "POLICY", True)}


@needs_pg
def test_上架拒不许冒充在线报错的上次归类(pg, monkeypatch):
    """否则:上架被拒过、后来又上去再因同类政策被下架的品,第二次因"码没变"不入账。"""
    _seed(pg)
    _poll(monkeypatch, [_err(OFFENSIVE)])
    rows = _one(pg, problem_scan._SQL_LAST_CAT.replace(
        "%(ev)s", "'problem_categorized'"))
    assert [r for r in rows if r[0] == STORE] == []


@needs_pg
def test_历史回填_空跑报数真跑入账再跑为零(pg, monkeypatch):
    _seed(pg, "FOLD1", status="failed")
    _seed(pg, "FOLD2", status="failed", raw=feed_track.FEED_REFUSED, sku="A7REJECT8888")
    at = datetime(2026, 11, 6, tzinfo=timezone.utc)
    with pg.cursor() as cur:
        cur.execute("UPDATE ops.feed_items SET resolved_at=%s WHERE store=%s", (at, STORE))
        for f, s in (("FOLD1", SKU), ("FOLD2", "A7REJECT8888")):
            cur.execute("INSERT INTO ops.feed_item_errors (feed_id, sku, seq, code, field,"
                        " description) VALUES (%s,%s,0,%s,'RNA',%s)", (f, s, DOOR_CODE, IP))
        cur.execute("INSERT INTO catalog.walmart_items (store, sku, published_status,"
                    " last_seen_at) VALUES (%s,%s,'PUBLISHED', now())", (STORE, SKU))
        # 同品牌、没被点名的另一个在售品;raw_status 还没有那一列时的整 feed 拒收;
        # 改码回执(在售品,绝不能拿来拉黑)
        cur.execute("INSERT INTO catalog.products (marketplace, asin, title, brand)"
                    " VALUES ('US','B0REJECT02','Other Sign','rejbrandx ')")
        cur.execute("INSERT INTO catalog.walmart_items (store, sku, published_status,"
                    " last_seen_at) VALUES ('REJ_T2','B0REJECT02','PUBLISHED', now())")
        cur.execute("INSERT INTO ops.feed_log (payload_key, workflow, store, feed_type,"
                    " feed_id, status) VALUES ('rej-k','list_new',%s,'MP_ITEM','FOLD3',"
                    "'failed')", (STORE,))
    _seed(pg, "FOLD3", status="failed", sku="A7REJECT7777")
    _seed(pg, "FOLD4", status="failed", sku="A7REJECT6666", workflow="sku_migrate")
    with pg.cursor() as cur:
        for f, s in (("FOLD3", "A7REJECT7777"), ("FOLD4", "A7REJECT6666")):
            cur.execute("INSERT INTO ops.feed_item_errors (feed_id, sku, seq, code, field,"
                        " description) VALUES (%s,%s,0,%s,'RNA',%s)", (f, s, DOOR_CODE, IP))
    pg.calls.clear()
    dry = feed_reject_backfill.run({"execute": False})
    assert pg.calls == ["rollback"]                 # 空跑真的回滚
    assert "历史上架失败回执 1 条" in dry and "仍有 1 条在架" in dry and "DRY-RUN" in dry
    assert "整 feed 拒收 2 条不算" in dry
    # 品牌也会被拉黑:同品牌没被点名的在架也要报出来
    assert "1 个品牌此刻共有 2 条在架(涉及 2 家店)" in dry and "RejBrandX" in dry
    with pg.cursor() as cur:                    # 空跑写过的由 rollback 清;这里是同一事务,手工清
        cur.execute("DELETE FROM catalog.product_events WHERE store=%s", (STORE,))
        cur.execute("DELETE FROM catalog.asin_blacklist WHERE asin=%s", (ASIN,))
        for tab in ("catalog.brand_blacklist", "catalog.brand_err_hits"):
            cur.execute(f"DELETE FROM {tab} WHERE brand='RejBrandX'")
        cur.execute("DELETE FROM ops.dedupe WHERE key=%s", (SKU,))
    pg.calls.clear()
    out = feed_reject_backfill.run({"execute": True})
    assert "理由明确 1 个" in out and "rollback" not in pg.calls
    assert _one(pg, "SELECT 1 FROM catalog.brand_blacklist WHERE brand='RejBrandX'")
    assert _one(pg, "SELECT occurred_at FROM catalog.product_events WHERE store=%s"
                " AND event='problem_categorized'", STORE) == [(at,)]   # 按当年的时间入账
    assert _one(pg, _BLACK, ASIN)[0][1] == "IP"
    assert "没有理由明确而未入账的" in feed_reject_backfill.run({"execute": True})
