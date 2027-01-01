"""每周浏览量(services/item_traffic + workflows/traffic_sync + item_reports.fetch 的两个开关)。

钉的是「错了也不报错」的那几类:空白当成 0 次、两份报表接得有缝或重叠、把上周的和这周的混在一起、
拿错日期的那一份接着等、第二份报表撞上每小时一次的额度就放弃、只回了一小半的报表当成全的、`--dry-run` 真建了报表;
先要的不是远的那份(只到一份的时候就没用)、只到一份的店整家读不出来、沃尔玛说了额度什么时候恢复却没告诉人。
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
    assert days == [dt.date(2026, 11, 23), DAY]                                           # 远的那份在前:先要它
    seen = [d - dt.timedelta(days=n) for d in days for n in range(30)]                    # 一份看到那天为止的 30 天
    assert len(set(seen)) == len(seen) == 60 and max(seen) - min(seen) == dt.timedelta(days=59)


def test_the_day_is_cut_in_walmart_time():
    """北京时间 12-24 下午 3 点,美国西部还是 12-23:昨天是 12-22。"""
    assert it.wanted(set(), dt.datetime(2026, 12, 24, 7, tzinfo=UTC))[-1] == dt.date(2026, 12, 22)


def test_a_rerun_within_three_days_keeps_the_same_days():
    got = {DAY - dt.timedelta(days=3)}
    assert it.wanted(got, NOW) == [dt.date(2026, 11, 20), dt.date(2026, 12, 20)]            # 中断了接着拿剩下那份
    assert it.wanted(got | {DAY - dt.timedelta(days=9)}, NOW)[-1] == dt.date(2026, 12, 20)
    assert it.wanted({DAY - dt.timedelta(days=4)}, NOW)[-1] == DAY                          # 上周的不算
    # 先到的是远的那份:三天以内重跑,也认得出它是哪一对的,接着要近的那份,不整对重来
    assert it.wanted({DAY - dt.timedelta(days=33)}, NOW) == [dt.date(2026, 11, 20), dt.date(2026, 12, 20)]
    assert it.wanted({DAY - dt.timedelta(days=34)}, NOW) == [dt.date(2026, 11, 23), DAY]
    assert it.wanted({DAY - dt.timedelta(days=30)}, NOW) == [dt.date(2026, 11, 23), DAY]    # 同一天重跑:还是这一对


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
WANT = [DAY - dt.timedelta(days=30), DAY]               # 远的那份在前(`it.wanted` 的次序)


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


def test_one_store_asks_for_the_older_report_first_and_saves_both(monkeypatch):
    """先要远的那份:只到一份的时候,到的是它,store_review 的浏览量分档才有数。"""
    log = _wire(monkeypatch)
    r = wf._one_store(STORE, WANT, 60, 300)
    assert r["outcome"] == "done" and not r["thin"] and r["days"] == [(d, 3, 1, 1) for d in WANT] and log["applied"] == [1, 2]
    assert [k["body"]["additionalInfo"]["assortmentAdditionalMetaData"]["snapshotDate"] for k in log["asked"]] == ["2026-11-23", "2026-12-23"]
    assert [k["note"] for k in log["asked"]] == ["snapshotDate=2026-11-23", "snapshotDate=2026-12-23"]
    assert all(k["same_note"] and k["queue"] and (k["report_type"], k["version"]) == ("LISTING_QUALITY", "v1") for k in log["asked"])
    assert log["saved"][0] == (WANT[0], {"A": 0, "B": None, "C": 7}, set(WANT)) and r["far"] and r["retry_at"] is None


def test_a_day_already_saved_is_not_asked_again(monkeypatch):
    log = _wire(monkeypatch, have=[WANT[0]])
    assert wf._one_store(STORE, WANT, 60, 300)["days"][0][0] == DAY and len(log["asked"]) == 1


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
    assert r["outcome"] == "timeout" and r["note"].startswith("2026-12-23:") and len(log["saved"]) == 1 and not log["error"]
    assert wf._line(r) == "  S1:11-23 3 款,0 次 1,空白 1;2026-12-23:说明" and r["far"]              # 到手的是远的那份
    _wire(monkeypatch, outcomes=("timeout",))
    assert not wf._one_store(STORE, WANT, 60, 300)["far"]                                            # 头一份就没到:两份都没有


def test_a_store_refused_by_walmart_says_when_its_quota_comes_back(monkeypatch):
    """第二份被沃尔玛 429:这家店到此为止,不重试;回复里写的额度恢复时间一路带到结果里。"""
    at = dt.datetime(2026, 12, 29, 7, 42, tzinfo=UTC)
    log = _wire(monkeypatch, outcomes=("ready", "quota"))
    inner = wf.ir.fetch
    monkeypatch.setattr(wf.ir, "fetch", lambda store, workflow, **kw: {**inner(store, workflow, **kw), "retry_at": at})
    r = wf._one_store(STORE, WANT, 60, 300)
    assert (r["outcome"], r["retry_at"], r["far"], len(log["asked"])) == ("quota", at, True, 2)


def test_a_report_with_other_columns_is_not_saved(monkeypatch):
    log = _wire(monkeypatch, rows=[{"sku": "A"}])
    r = wf._one_store(STORE, WANT, 60, 300)
    assert r["outcome"] == "error" and "sku_id" in r["note"] and not log["saved"] and log["error"][0][1].startswith("report:")


def test_a_newest_report_without_half_the_goods_on_sale_is_pointed_out(monkeypatch):
    """沃尔玛偶尔只回一小半。照样存(没在里面的款不判,不会错下),但要说出来;一个月以前那份里本来就没有后来才上架的。"""
    log = _wire(monkeypatch, rows=[{"sku_id": "A", "pageviews_30days": "0"}])
    r = wf._one_store(STORE, WANT, 60, 300)
    assert r["outcome"] == "done" and len(log["saved"]) == 2
    assert wf._line(r) == "  S1:11-23 1 款,0 次 1;12-23 1 款,0 次 1;⚠ 在售 3 款,12-23 那份里只有其中 1 款,可能不全"
    _wire(monkeypatch, have=[DAY], rows=[{"sku_id": "A", "pageviews_30days": "0"}])
    assert not wf._one_store(STORE, WANT, 60, 300)["thin"]                                           # 只拿远的那份:不拿它比
    _wire(monkeypatch, have=[WANT[0]], rows=[{"sku_id": "A", "pageviews_30days": "0"}])
    assert wf._one_store(STORE, WANT, 60, 300)["thin"]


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
    assert "  S2:2026-11-23、2026-12-23" in text and "按每小时只能建一份估" in text                      # 远的那份排在前面


def test_summary_names_the_stores_that_are_not_complete(monkeypatch):
    done = lambda n, **kw: {"store": n, "outcome": "done", "note": "", "thin": "", "days": [(DAY, 5000, 3100, 0)], **kw}      # noqa: E731
    late = done("S2", outcome="quota", note="2026-11-23:限流")
    _wire_run(monkeypatch, fan=lambda stores, fn, workers, log_label: ([late, done("S1")], [], [("S3", "代理波动")], ""))
    text = wf.run({})
    assert text.splitlines()[0].startswith("⚠ traffic_sync:1/2 家店有了近 60 天的浏览量;没拿齐 1 家,重跑同一条命令接着取;⚠ 缺席 1 店:S3(代理波动)")
    assert text.splitlines()[1:] == ["  S2:12-23 5,000 款,0 次 3,100;2026-11-23:限流", "  S1:12-23 5,000 款,0 次 3,100"]
    # 沃尔玛说了额度什么时候恢复的:首行写给人看(北京时间),几家都说了的取最晚的;其中几家已经有远的那份也说
    at = dt.datetime(2026, 12, 29, 7, 42, tzinfo=UTC)
    late = [done("S1", outcome="quota", retry_at=at, far=True), done("S2", outcome="quota", retry_at=at - dt.timedelta(minutes=30), far=False)]
    _wire_run(monkeypatch, fan=lambda *a, **k: (late, [], [], ""))
    assert wf.run({}).splitlines()[0].startswith(
        "⚠ traffic_sync:0/2 家店有了近 60 天的浏览量;没拿齐 2 家,沃尔玛说创建额度北京时间 12-29 15:42 恢复,那以后重跑同一条命令接着取"
        "(其中 1 家已经有远的那份,store_review 的浏览量分档用得上),用时")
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


def test_fetch_passes_on_when_walmart_says_the_quota_comes_back(monkeypatch, caplog):
    """沃尔玛 429:结局是 quota,不抛、不重试;回复里写的恢复时间进结局、台账备注和日志(北京时间)。没写的不编。"""
    at, marked = dt.datetime(2026, 12, 29, 7, 42, tzinfo=UTC), []
    _ledger(monkeypatch)
    monkeypatch.setattr(ir, "mark_error", lambda conn, rid, note: marked.append(note))

    def refuse(e):
        def create(store, rt, ver, body=None, **kw):
            raise e
        monkeypatch.setattr(reports, "create_report_request", create)
        return ir.fetch(STORE, "traffic_sync", report_type="LISTING_QUALITY", version="v1", queue=True)
    with caplog.at_level("WARNING", logger="services.item_reports"):
        got = refuse(reports.ReportQuotaError("S1 LISTING_QUALITY 报表创建被沃尔玛限流(429)", at))
    assert (got["outcome"], got["retry_at"]) == ("quota", at)
    assert got["note"] == "S1 LISTING_QUALITY 报表创建被沃尔玛限流(429),沃尔玛说下一份额度北京时间 12-29 15:42 才有"
    assert marked == ["quota: " + got["note"]] and "12-29 15:42" in caplog.text
    got = refuse(reports.ReportQuotaError("S1 本小时已创建过一次(本地限速桶)"))
    assert (got["outcome"], got["retry_at"], got["note"]) == ("quota", None, "S1 本小时已创建过一次(本地限速桶)")


def test_create_reads_the_time_walmart_gives_with_a_429(monkeypatch):
    """沃尔玛回 429 时头里写着下一枚额度什么时候到(见过 epoch 毫秒和 ISO 两种写法):带在异常上;没写的说没写。"""
    from api import _client
    at = dt.datetime(2026, 12, 29, 7, 42, tzinfo=UTC)
    monkeypatch.setattr(_client, "rate_acquire", lambda b, c: 0.0)
    monkeypatch.setattr(_client, "get_token", lambda *a: "tok")
    for head, want in (({"x-next-replenishment-time": str(int(at.timestamp() * 1000))}, at), ({"x-next-replenishment-time": "2026-12-29T07:42:00Z"}, at),
                       ({"x-next-replenishment-time": "soon"}, None), ({}, None)):
        monkeypatch.setattr(_client, "safe_post_ex", lambda *a, head=head, **k: (429, head, None))
        with pytest.raises(reports.ReportQuotaError) as e:
            reports.create_report_request(STORE, "LISTING_QUALITY", "v1", wait=True)
        assert e.value.at == want and ("回复里没写额度什么时候恢复" in str(e.value)) == (want is None)
    assert _client.replenish_at({"x-next-replenishment-time": str(at.timestamp())}) == at and _client.replenish_at(None) is None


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
    near, far = DAY, DAY - dt.timedelta(days=30)
    for day in (old, old - dt.timedelta(days=30)):
        it.save(conn, a, day, {"X": 5}, [old, old - dt.timedelta(days=30)])
        it.save(conn, b, day, {"X": 5}, [old, old - dt.timedelta(days=30)])
    it.save(conn, a, near, {"X": 0, "Y": None, "NEW": 2}, WANT)
    assert it.days(conn, [a, b, "TS_C"]) == {a: {near}, b: {old, old - dt.timedelta(days=30)}, "TS_C": set()}             # 上周的清掉了
    # 只有一份:不判(第一项里没有这家店),可是有的那一格照样读得出来,另一格是 None
    assert it.read(conn, [a], DAY + dt.timedelta(days=1)) == ({}, {(a, "X"): (0, None), (a, "Y"): (None, None), (a, "NEW"): (2, None)}, {a: (near, None)})
    it.save(conn, a, far, {"X": 3, "Y": 0}, WANT)
    it.save(conn, a, near, {"X": 1, "Y": None, "NEW": 2}, WANT)                                                            # 同一天重拿:整份替换
    last, views, two = it.read(conn, [a, b], DAY + dt.timedelta(days=1))
    assert last == {a: near, b: old} and views == {(a, "X"): (1, 3), (a, "Y"): (None, 0), (a, "NEW"): (2, None), (b, "X"): (5, 5)}
    assert two == {a: (near, far), b: (old, old - dt.timedelta(days=30))}
    assert it.read(conn, [a, b], DAY + dt.timedelta(days=2))[0] == {a: near}                                             # b 那份超过 8 天了
    assert it.read(conn, [a], DAY)[0] == {} and it.read(conn, [], DAY) == ({}, {}, {})                                   # 钉住以前的日子:那天还没有


def test_a_store_with_only_the_older_report_is_read_but_not_judged(conn):
    """先要的是远的那份:只到了它的店,31~60 天前那一格读得出来(够看浏览量分档),近 30 天那一格是 None(不判)。
    上一对还齐着的时候接着用上一对;太旧的一份当没有。"""
    s, near, far = "TS_A", DAY, DAY - dt.timedelta(days=30)
    it.save(conn, s, far, {"X": 3, "Y": 0}, WANT)
    assert it.read(conn, [s], near + dt.timedelta(days=1)) == ({}, {(s, "X"): (None, 3), (s, "Y"): (None, 0)}, {s: (None, far)})
    assert it.read(conn, [s], near + dt.timedelta(days=8))[2] == {s: (None, far)}
    assert it.read(conn, [s], near + dt.timedelta(days=9)) == ({}, {}, {}) and it.read(conn, [s], near) == ({}, {}, {})      # 太旧;那天还没到
    old = [d - dt.timedelta(days=7) for d in WANT]
    for day in old:
        it.save(conn, s, day, {"X": 9}, {*WANT, *old})
    last, views, two = it.read(conn, [s], near + dt.timedelta(days=1))                         # 上一对两份都齐:判流量用它
    assert last == {s: old[1]} and views == {(s, "X"): (9, 9)} and two == {s: (old[1], old[0])}


def test_the_ledger_tells_reports_of_one_type_apart_on_a_real_database(conn):
    s, kind = "TS_A", it.REPORT
    ids = [ir.record_pending(conn, s, kind, "v1", "traffic_sync", note=it.request(d)[1]) for d in WANT]
    for i in ids:
        ir.mark_submitted(conn, i, f"R{i}")
    assert ir.open_request(conn, s, kind, "snapshotDate=2026-12-23")["id"] == ids[1]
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
