"""每周浏览量(services/item_traffic + workflows/traffic_sync + item_reports.fetch 的两个开关)。

钉的是「错了也不报错」的那几类:空白当成 0 次、两份报表接得有缝或重叠、把上周的和这周的混在一起、
拿错日期的那一份接着等、第二份报表撞上每小时一次的额度就放弃、只回了一小半的报表当成全的、`--dry-run` 真建了报表。
"""

import contextlib
import datetime as dt
import os
import socket

import pytest

from api import reports
from services import item_reports as ir, item_traffic as it
from workflows import traffic_sync as wf

UTC = dt.timezone.utc
DAY = dt.date(2026, 12, 23)
NOW = dt.datetime(2026, 12, 24, 13, tzinfo=UTC)


# ── 要哪几天的 ──────────────────────────────────────────────────────────────

def test_two_reports_cover_sixty_days_without_gap_or_overlap():
    days = it.wanted(set(), NOW)
    assert days == [DAY, dt.date(2026, 11, 23)]
    seen = [d - dt.timedelta(days=n) for d in days for n in range(30)]                    # 一份看到那天为止的 30 天
    assert len(set(seen)) == len(seen) == 60 and max(seen) - min(seen) == dt.timedelta(days=59)


def test_the_day_is_cut_in_walmart_time():
    """北京时间 12-24 下午 3 点,美国西部还是 12-23:昨天是 12-22。"""
    assert it.wanted(set(), dt.datetime(2026, 12, 24, 7, tzinfo=UTC))[0] == dt.date(2026, 12, 22)


def test_a_rerun_within_three_days_keeps_the_same_days():
    got = {DAY - dt.timedelta(days=3)}
    assert it.wanted(got, NOW) == [dt.date(2026, 12, 20), dt.date(2026, 11, 20)]            # 中断了接着拿剩下那份
    assert it.wanted(got | {DAY - dt.timedelta(days=9)}, NOW)[0] == dt.date(2026, 12, 20)
    assert it.wanted({DAY - dt.timedelta(days=4)}, NOW)[0] == DAY                           # 上周的不算


# ── 解析 ────────────────────────────────────────────────────────────────────

def test_blank_views_are_unknown_not_zero():
    rows = [{"SKU_ID": "A", "pageviews_30days": "0"}, {"SKU_ID": "B", "pageviews_30days": ""}, {"SKU_ID": "C", "pageviews_30days": "1,204"},
            {"SKU_ID": "D", "pageviews_30days": "3.0"}, {"SKU_ID": "", "pageviews_30days": "9"}, {"SKU_ID": "E", "pageviews_30days": None}]
    assert it.parse(rows) == ({"A": 0, "B": None, "C": 1204, "D": 3, "E": None}, "")


def test_a_sku_listed_twice_keeps_the_larger_number():
    rows = [{"sku_id": "A", "pageviews_30days": v} for v in ("0", "4", "")] + [{"sku_id": "B", "pageviews_30days": v} for v in ("", "0")]
    assert it.parse(rows)[0] == {"A": 4, "B": 0}


@pytest.mark.parametrize("rows, why", [([], "0 行"), ([{"sku_id": "A", "views": "1"}], "没有 pageviews_30days"),
                                       ([{"offer": "1"}], "没有 sku_id、pageviews_30days")])
def test_a_report_without_the_two_columns_is_refused(rows, why):
    views, wrong = it.parse(rows)
    assert views == {} and why in wrong


# ── 单店流程 ────────────────────────────────────────────────────────────────

STORE = {"name": "S1", "client_id": "cid", "client_secret": "sec", "proxy": None}
WANT = [DAY, DAY - dt.timedelta(days=30)]


def _wire(monkeypatch, *, have=(), outcomes=("ready", "ready"), rows=None):
    log = {"asked": [], "saved": [], "applied": [], "error": []}
    left = list(outcomes)
    monkeypatch.setattr(wf.db, "pg_conn", lambda: contextlib.nullcontext(object()))
    monkeypatch.setattr(wf.walmart_catalog, "live_skus", lambda conn, name: {"A", "B", "NEW"})
    monkeypatch.setattr(it, "days", lambda conn, stores: {s: set(have) for s in stores})
    monkeypatch.setattr(it, "save", lambda conn, store, day, views, keep: log["saved"].append((day, views, set(keep))))

    def fetch(store, workflow, **kw):
        log["asked"].append(kw)
        return {"outcome": left.pop(0), "note": "说明", "row_id": len(log["asked"]), "request_id": "R", "blob": b""}
    monkeypatch.setattr(ir, "fetch", fetch)
    monkeypatch.setattr(ir, "mark_downloaded", lambda conn, rid, n: None)
    monkeypatch.setattr(ir, "mark_applied", lambda conn, rid, c: log["applied"].append(rid))
    monkeypatch.setattr(ir, "mark_error", lambda conn, rid, note: log["error"].append((rid, note)))
    monkeypatch.setattr(wf.reports, "parse_report_csv", lambda blob: rows if rows is not None else [
        {"sku_id": "A", "pageviews_30days": "0"}, {"sku_id": "B", "pageviews_30days": ""}, {"sku_id": "C", "pageviews_30days": "7"}])
    return log


def test_one_store_asks_for_both_days_and_saves_them(monkeypatch):
    log = _wire(monkeypatch)
    r = wf._one_store(STORE, WANT, 60, 300)
    assert r["outcome"] == "done" and not r["thin"] and r["days"] == [(d, 3, 1, 1) for d in WANT] and log["applied"] == [1, 2]
    assert [k["body"]["additionalInfo"]["assortmentAdditionalMetaData"]["snapshotDate"] for k in log["asked"]] == ["2026-12-23", "2026-11-23"]
    assert [k["note"] for k in log["asked"]] == ["snapshotDate=2026-12-23", "snapshotDate=2026-11-23"]
    assert all(k["same_note"] and k["queue"] and (k["report_type"], k["version"]) == ("LISTING_QUALITY", "v1") for k in log["asked"])
    assert log["saved"][0] == (DAY, {"A": 0, "B": None, "C": 7}, set(WANT))


def test_a_day_already_saved_is_not_asked_again(monkeypatch):
    log = _wire(monkeypatch, have=[DAY])
    assert wf._one_store(STORE, WANT, 60, 300)["days"][0][0] == WANT[1] and len(log["asked"]) == 1


def test_last_weeks_pair_stays_until_the_new_one_is_complete(monkeypatch):
    """新的只拿到一份就中断:上一对还在 8 天以内,这周照样能用;两份都到了才清掉。"""
    old = {d - dt.timedelta(days=7) for d in WANT}
    log = _wire(monkeypatch, have=old, outcomes=("ready", "timeout"))
    assert wf._one_store(STORE, WANT, 60, 300)["outcome"] == "timeout" and [k for _d, _v, k in log["saved"]] == [set(WANT) | old]
    log = _wire(monkeypatch, have=old)
    wf._one_store(STORE, WANT, 60, 300)
    assert [k for _d, _v, k in log["saved"]] == [set(WANT) | old, set(WANT)]


def test_an_unfinished_report_stops_the_store_and_keeps_what_it_has(monkeypatch):
    log = _wire(monkeypatch, outcomes=("ready", "timeout"))
    r = wf._one_store(STORE, WANT, 60, 300)
    assert r["outcome"] == "timeout" and r["note"].startswith("2026-11-23:") and len(log["saved"]) == 1 and not log["error"]
    assert wf._line(r) == "  S1:12-23 3 款,0 次 1,空白 1;2026-11-23:说明"


def test_a_report_with_other_columns_is_not_saved(monkeypatch):
    log = _wire(monkeypatch, rows=[{"sku": "A"}])
    r = wf._one_store(STORE, WANT, 60, 300)
    assert r["outcome"] == "error" and "sku_id" in r["note"] and not log["saved"] and log["error"][0][1].startswith("report:")


def test_a_newest_report_without_half_the_goods_on_sale_is_pointed_out(monkeypatch):
    """沃尔玛偶尔只回一小半。照样存(没在里面的款不判,不会错下),但要说出来;一个月以前那份里本来就没有后来才上架的。"""
    log = _wire(monkeypatch, rows=[{"sku_id": "A", "pageviews_30days": "0"}])
    r = wf._one_store(STORE, WANT, 60, 300)
    assert r["outcome"] == "done" and len(log["saved"]) == 2
    assert wf._line(r) == "  S1:12-23 1 款,0 次 1;11-23 1 款,0 次 1;⚠ 在售 3 款,12-23 那份里只有其中 1 款,可能不全"
    _wire(monkeypatch, have=[DAY], rows=[{"sku_id": "A", "pageviews_30days": "0"}])
    assert not wf._one_store(STORE, WANT, 60, 300)["thin"]


# ── run():空跑、摘要、零店 ──────────────────────────────────────────────────

def _wire_run(monkeypatch, stores=("S1", "S2", "EMPTY"), have=None, fan=None):
    monkeypatch.setattr(wf.db, "pg_conn", lambda: contextlib.nullcontext(object()))
    monkeypatch.setattr(wf.stores_svc, "load_stores", lambda names=None: [dict(STORE, name=n) for n in stores if not names or n in names])
    monkeypatch.setattr(it, "due", lambda conn, names: {"S1", "S2"} & set(names))
    monkeypatch.setattr(it, "days", lambda conn, names: {n: set((have or {}).get(n, ())) for n in names})
    monkeypatch.setattr(wf, "datetime", type("T", (), {"now": staticmethod(lambda tz: NOW)}))
    monkeypatch.setattr(wf.store_retry, "fan_out", fan or (lambda *a, **k: pytest.fail("空跑不许动沃尔玛")))


def test_dry_run_only_says_what_is_missing(monkeypatch):
    _wire_run(monkeypatch, have={"S1": [DAY]})
    text = wf.run({"dry_run": True, "execute": True})
    assert "2 家店,还缺 3 份报表" in text and "  S1:2026-11-23" in text and "EMPTY" not in text        # 没有在售款的店不拿


def test_summary_names_the_stores_that_are_not_complete(monkeypatch):
    done = lambda n, **kw: {"store": n, "outcome": "done", "note": "", "thin": "", "days": [(DAY, 5000, 3100, 0)], **kw}      # noqa: E731
    late = done("S2", outcome="quota", note="2026-11-23:限流")
    _wire_run(monkeypatch, fan=lambda stores, fn, workers, log_label: ([late, done("S1")], [], [("S3", "代理波动")], ""))
    text = wf.run({})
    assert text.splitlines()[0].startswith("⚠ traffic_sync:1/2 家店有了近 60 天的浏览量;没拿齐 1 家,重跑同一条命令接着取;⚠ 缺席 1 店:S3(代理波动)")
    assert text.splitlines()[1:] == ["  S2:12-23 5,000 款,0 次 3,100;2026-11-23:限流", "  S1:12-23 5,000 款,0 次 3,100"]
    _wire_run(monkeypatch, fan=lambda *a, **k: ([done("S1"), done("S2", outcome="error", note="报表 0 行")], [], [], ""))
    assert "报表有问题 1 家,先看下面写的原因" in wf.run({}).splitlines()[0] and "重跑" not in wf.run({})               # 重跑也是一样的结果
    _wire_run(monkeypatch, fan=lambda *a, **k: ([done("S1"), done("S2", thin="⚠ 可能不全")], [], [], ""))
    assert wf.run({}).startswith("⚠ traffic_sync:2/2 家店有了近 60 天的浏览量;报表可能不全 1 家,用时")
    clock = iter([0.0, 104.4 * 60])
    monkeypatch.setattr(wf, "time", type("T", (), {"monotonic": staticmethod(lambda: next(clock))}))
    _wire_run(monkeypatch, fan=lambda *a, **k: ([done("S1"), done("S2")], [], [], ""))
    assert wf.run({}).splitlines()[0] == "✅ traffic_sync:2/2 家店有了近 60 天的浏览量,用时 104 分钟"


def test_nothing_done_is_a_failure(monkeypatch):
    _wire_run(monkeypatch, fan=lambda *a, **k: ([], ["S1"], [("S2", "网络未达")], ""))
    with pytest.raises(RuntimeError, match="(?s)一份浏览量都没拿到.*S2.*凭证失效跳过:S1"):
        wf.run({})
    late = {"store": "S1", "outcome": "timeout", "note": "没等到", "thin": "", "days": []}
    _wire_run(monkeypatch, fan=lambda *a, **k: ([late], [], [], ""))
    with pytest.raises(RuntimeError, match="没等到"):
        wf.run({})
    _wire_run(monkeypatch, stores=("EMPTY",))
    assert wf.run({}).startswith("⛔ 没有店可拿:全部店") and wf.run({"store": "EMPTY"}).startswith("⛔ 没有店可拿:EMPTY")
    with pytest.raises(ValueError):
        wf.run({"days": "90"})


def test_workflow_flags():
    """只读沃尔玛;认 -p store=X;不进调度表(由选品技能在每周分析店铺以前跑)。"""
    from registry import schedule
    assert wf.DANGEROUS is False and wf.SUPPORTS_STORE is True
    assert not [j for j in schedule.JOBS if "traffic_sync" in str(j)]


# ── item_reports.fetch:接着等哪一份、额度没到就等 ────────────────────────────

def _ledger(monkeypatch, row=None):
    seen = {"open": []}
    monkeypatch.setattr(ir.db, "pg_conn", lambda: contextlib.nullcontext(object()))
    monkeypatch.setattr(ir, "expire_stale", lambda conn, store, rt: 0)
    monkeypatch.setattr(ir, "open_request", lambda conn, store, rt, note=None: seen["open"].append((rt, note)) or row)
    monkeypatch.setattr(ir, "record_pending", lambda conn, store, rt, ver, wfname, note="": 7)
    for name in ("mark_submitted", "mark_ready", "mark_error"):
        monkeypatch.setattr(ir, name, lambda *a: None)
    monkeypatch.setattr(ir, "wait_ready", lambda store, rid, **kw: seen.update(wait=kw) or ("READY", 1))
    monkeypatch.setattr(reports, "create_report_request", lambda store, rt, ver, body=None, **kw: seen.update(body=body, kw=kw) or {"requestId": "R"})
    monkeypatch.setattr(reports, "get_download_url", lambda store, rid: ("http://dl", None))
    monkeypatch.setattr(reports, "download_report", lambda url, proxy: b"csv")
    return seen


def test_fetch_creates_the_report_it_was_asked_for_and_waits_for_a_slot(monkeypatch):
    seen = _ledger(monkeypatch)
    got = ir.fetch(STORE, "traffic_sync", report_type="LISTING_QUALITY", version="v1", body={"a": 1}, note="snapshotDate=2026-12-23",
                   same_note=True, queue=True)
    assert got["outcome"] == "ready" and got["blob"] == b"csv" and got["created"] and seen["open"] == [("LISTING_QUALITY", "snapshotDate=2026-12-23")]
    assert seen["body"] == {"a": 1} and seen["wait"]["report_type"] == "LISTING_QUALITY"
    assert seen["kw"] == {"data_start": None, "data_end": None, "wait": True}
    ir.fetch(STORE, "item_id_sync")
    assert seen["kw"]["wait"] is False                                                      # 缺省不等,没额度就放弃


def test_fetch_uses_a_report_that_is_already_on_its_way(monkeypatch):
    row = {"id": 3, "request_id": "OLD", "status": "submitted", "submitted_at": None, "created_at": None}
    seen = _ledger(monkeypatch, row=row)
    got = ir.fetch(STORE, "traffic_sync", queue=True)
    assert (got["request_id"], got["created"]) == ("OLD", False) and "body" not in seen and seen["open"] == [("ITEM", None)]


# ── 真库 ────────────────────────────────────────────────────────────────────
# ⚠ 测试夹具地址(非标准端口 55432,不可能连到生产库);整场事务最后一律回滚。

_DSN = os.environ.get("WALMART_TEST_PG_DSN", "host=127.0.0.1 port=55432 user=postgres dbname=walmart_data")


@pytest.fixture
def conn(monkeypatch):
    try:
        socket.create_connection(("127.0.0.1", 55432), timeout=1).close()
    except OSError:
        pytest.skip("沙箱 PG 127.0.0.1:55432 未启动")
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    from registry import db
    with db.pg_conn() as c:
        yield c
        c.rollback()


def test_saved_views_are_read_back_as_two_halves(conn):
    a, b, old = "TS_A", "TS_B", DAY - dt.timedelta(days=7)
    for day in (old, old - dt.timedelta(days=30)):
        it.save(conn, a, day, {"X": 5}, WANT[:0] + [old, old - dt.timedelta(days=30)])
        it.save(conn, b, day, {"X": 5}, [old, old - dt.timedelta(days=30)])
    it.save(conn, a, DAY, {"X": 0, "Y": None, "NEW": 2}, WANT)
    assert it.days(conn, [a, b, "TS_C"]) == {a: {DAY}, b: {old, old - dt.timedelta(days=30)}, "TS_C": set()}            # 上周的清掉了
    assert it.read(conn, [a], DAY + dt.timedelta(days=1)) == ({}, {})                                                    # 只有一份:不判
    it.save(conn, a, WANT[1], {"X": 3, "Y": 0}, WANT)
    it.save(conn, a, DAY, {"X": 1, "Y": None, "NEW": 2}, WANT)                                                             # 同一天重拿:整份替换
    last, views = it.read(conn, [a, b], DAY + dt.timedelta(days=1))
    assert last == {a: DAY, b: old} and views == {(a, "X"): (1, 3), (a, "Y"): (None, 0), (a, "NEW"): (2, None), (b, "X"): (5, 5)}
    assert it.read(conn, [a, b], DAY + dt.timedelta(days=2))[0] == {a: DAY}                                              # b 那份超过 8 天了
    assert it.read(conn, [a], DAY)[0] == {} and it.read(conn, [], DAY) == ({}, {})                                       # 钉住以前的日子:那天还没有


def test_the_ledger_tells_reports_of_one_type_apart_on_a_real_database(conn):
    s, kind = "TS_A", it.REPORT
    ids = [ir.record_pending(conn, s, kind, "v1", "traffic_sync", note=it.request(d)[1]) for d in WANT]
    for i in ids:
        ir.mark_submitted(conn, i, f"R{i}")
    assert ir.open_request(conn, s, kind, "snapshotDate=2026-12-23")["id"] == ids[0]
    assert ir.open_request(conn, s, kind, "snapshotDate=2026-10-01") is None and ir.open_request(conn, s, "ITEM") is None
    assert ir.open_request(conn, s, kind)["id"] in ids


def test_only_stores_that_can_be_judged_are_asked_for(conn):
    """有在售的款、第一款上架满 60 天的店才拿:新店一个月以前的那份是空的,永远拿不齐。"""
    with conn.cursor() as cur:
        for store, sku, listed, gone, status in (("TS_A", "X", 61, None, "PUBLISHED"), ("TS_A", "Y", 1, None, "PUBLISHED"),
                                                 ("TS_NEW", "X", 59, None, "PUBLISHED"), ("TS_GONE", "X", 90, 1, "PUBLISHED"),
                                                 ("TS_DOWN", "X", 90, None, "UNPUBLISHED"), ("TS_BACK", "X", 90, 30, "PUBLISHED"),
                                                 ("TS_BACK", "Y", 1, None, "PUBLISHED")):
            cur.execute("INSERT INTO catalog.walmart_items (store, sku, last_seen_at, created_at, missing_since, published_status) VALUES "
                        "(%s, %s, now(), now() - make_interval(days => %s), now() - make_interval(days => %s), %s)", (store, sku, listed, gone, status))
    assert it.due(conn, ["TS_A", "TS_NEW", "TS_GONE", "TS_DOWN", "TS_BACK", "TS_NONE"]) == {"TS_A", "TS_BACK"}
