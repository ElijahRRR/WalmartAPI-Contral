"""services/ebay_refresh:eBay 上架前的采集刷新(设计 §6.1)。

所有者 2026-12-11:「需要推采集,像沃尔玛上架那样。」这里把沃尔玛侧的积木换成假的,
验 eBay 这一遍的顺序与沃尔玛上架链逐步对应:判新鲜 → 推批次 → 记台账 → 插队 →
等 → 按批摄取 → 落定台账;任何一步不成都不抛、但都出现在摘要里。
"""

import inspect
import re

import pytest

from registry import ebay
from services import amz_source, ebay_refresh as er


class Blocks:
    """假的沃尔玛侧积木,记下调用顺序。缺省:B0OLD 过期、B0NEVER 从没采过、其余新鲜。"""

    def __init__(self, monkeypatch):
        self.calls: list[tuple] = []
        self.seen = {"B0OLD": amz_source.Seen("2026-12-09", "ok", False),
                     "B0NEVER": amz_source.Seen(None, None, False)}
        self.submit = {"batch_id": 77, "inserted": 2}
        self.jump_ok = True
        m = monkeypatch.setattr
        m(er, "_batch_name", lambda: "ebay_listing_gap_20261211T090000")
        m(er.amz_source, "latest_seen", lambda asins: {
            a: self.seen.get(a, amz_source.Seen("2026-12-11", "ok", True)) for a in asins})
        m(er.scraper, "submit_batch", self._submit)
        m(er.scrape_batches, "record", lambda *a: self.calls.append(("record", *a)))
        m(er.scrape_batches, "prioritize", self._prioritize)
        m(er.scrape_batches, "wait_settled", self._wait)
        m(er.scrape_batches, "check_open", self._check_open)
        m(er.product_ingest, "pump_batches", self._pump)

    def _submit(self, name, asins):
        self.calls.append(("submit", name, list(asins)))
        if isinstance(self.submit, Exception):
            raise self.submit
        return self.submit

    def _prioritize(self, name, batch_id):
        self.calls.append(("prioritize", name, batch_id))
        return self.jump_ok

    def _wait(self, names, minutes):
        self.calls.append(("wait", list(names), minutes))
        return "等采集:1 个批次,已落定 1,耗时 3 分钟", 0

    def _pump(self, scraper, db, names):
        assert scraper is er.scraper and db is er.db            # 原样把两个模块传给沃尔玛侧的摄取
        self.calls.append(("pump", list(names)))
        return [], "按批摄取:1/1 批拉到底 / 拉取 2 条"

    def _check_open(self, prefix, hours):
        self.calls.append(("check_open", prefix, hours))
        return ["  ebay_listing_gap_20261211T090000:✅ 采完 2/2(失败 0)"]

    def steps(self):
        return [c[0] for c in self.calls]


NAME = "ebay_listing_gap_20261211T090000"
ASINS = ["B0FRESH", "B0OLD", "B0NEVER", "B0OLD", None, ""]


def test_the_steps_run_in_the_same_order_as_the_walmart_listing_chain(monkeypatch):
    b = Blocks(monkeypatch)
    lines = er.refresh(ASINS, execute=True, wait_minutes=20)
    assert b.calls == [
        ("submit", NAME, ["B0NEVER", "B0OLD"]),                 # 只推过期的;新鲜的不重刷
        ("record", NAME, 77, 2, "pushed", "ebay_list_new 同轮闭环 inserted=2"),
        ("prioritize", NAME, 77),
        ("wait", [NAME], 20),
        ("pump", [NAME]),
        ("check_open", ebay.SCRAPE_BATCH_PREFIX, ebay.SCRAPE_TIMEOUT_HOURS)]
    text = "\n".join(lines)
    assert f"本轮要看的 3 个 ASIN 里 2 个超过 {amz_source.SNAPSHOT_FRESH_HOURS} 小时没采" in text
    assert "(其中 1 个从没采过)" in text and f"已推批次 {NAME}(入库 2)" in text
    assert "等采集:1 个批次" in text and "按批摄取:1/1 批拉到底" in text and "✅ 采完 2/2" in text


def test_nothing_is_pushed_when_everything_was_scraped_recently(monkeypatch):
    b = Blocks(monkeypatch)
    lines = er.refresh(["B0FRESH", "B0ALSO"], execute=True, wait_minutes=20)
    assert b.calls == []
    assert lines == [f"采集:本轮要看的 2 个 ASIN 都在 {amz_source.SNAPSHOT_FRESH_HOURS} "
                     "小时内采过,不推采集"]
    assert er.refresh([], execute=True, wait_minutes=20) == [] and b.calls == []


def test_dry_run_only_says_what_would_be_pushed(monkeypatch):
    b = Blocks(monkeypatch)
    lines = er.refresh(ASINS, execute=False, wait_minutes=20)
    assert b.calls == []                                        # 不推、不等、不写台账
    assert "真跑时会先推采集批次刷新它们、最多等 20 分钟" in lines[0]


def test_waiting_can_be_turned_off(monkeypatch):
    b = Blocks(monkeypatch)
    lines = er.refresh(ASINS, execute=True, wait_minutes=0)
    assert b.steps() == ["submit", "record", "prioritize"]
    assert "只推不等" in lines[-1]


def test_a_name_clash_means_the_earlier_push_succeeded_and_is_waited_on(monkeypatch):
    b = Blocks(monkeypatch)
    b.submit = er.scraper.BatchExistsError(55, NAME)
    lines = er.refresh(ASINS, execute=True, wait_minutes=20)
    assert b.calls[1] == ("record", NAME, 55, 2, "pushed", "撞名 409:沿用已有批次")
    assert b.steps() == ["submit", "record", "prioritize", "wait", "pump", "check_open"]
    assert "上一次推送其实成功了" in lines[0]


def test_a_failed_push_is_recorded_and_reported_but_never_raised(monkeypatch):
    """推采集不成不阻塞上架:没刷到的行按现有数据过闸。但台账和摘要里都要有。"""
    b = Blocks(monkeypatch)
    b.submit = RuntimeError("推送批次连续 3 次失败")
    lines = er.refresh(ASINS, execute=True, wait_minutes=20)
    assert b.calls[1] == ("record", NAME, None, 2, "failed", "推送批次连续 3 次失败")
    assert b.steps() == ["submit", "record"]                    # 没有批次可等
    assert lines[0].startswith("⚠ 采集:") and "推采集失败" in lines[0]


def test_a_failed_queue_jump_is_said_out_loud(monkeypatch):
    b = Blocks(monkeypatch)
    b.jump_ok = False
    assert "⚠ 插队没成功" in er.refresh(ASINS, execute=True, wait_minutes=20)[0]


def test_a_ledger_that_cannot_be_settled_does_not_break_the_run(monkeypatch):
    Blocks(monkeypatch)

    def boom(prefix, hours):
        raise RuntimeError("采集侧 500")
    monkeypatch.setattr(er.scrape_batches, "check_open", boom)
    lines = er.refresh(ASINS, execute=True, wait_minutes=20)
    assert "⚠ 采集台账没落定:采集侧 500" in lines[-1] and "按批摄取" in "\n".join(lines)


def test_the_batch_prefix_cannot_be_mistaken_for_a_walmart_one():
    """采集台账全项目共用,各链按前缀(LIKE 'xxx%')圈自己的批次:前缀互相包含就会落定别人的。"""
    name = er._batch_name()
    assert re.fullmatch(re.escape(ebay.SCRAPE_BATCH_PREFIX) + r"\d{8}T\d{6}", name)
    for other in ("listing_gap_", "audit_gap_", "wm-refresh-", "wm-audit-", "missing-"):
        assert not ebay.SCRAPE_BATCH_PREFIX.startswith(other)
        assert not other.startswith(ebay.SCRAPE_BATCH_PREFIX)


def test_the_freshness_rule_and_defaults_are_the_walmart_ones():
    """新不新鲜用沃尔玛侧那一个判据(不另设小时数);等待的缺省与沃尔玛上架相同。"""
    from workflows import list_new
    src = inspect.getsource(er)
    assert "amz_source.latest_seen" in src and "SNAPSHOT_FRESH_HOURS" in src
    assert not re.search(r"hours\s*=\s*\d+", src)
    walmart = inspect.getsource(list_new)
    assert f'params.get("gap_wait", {ebay.SCRAPE_WAIT_MINUTES})' in walmart
    for call in ("scraper.submit_batch", "scrape_batches.record", "scrape_batches.prioritize",
                 "scrape_batches.wait_settled", "product_ingest.pump_batches"):
        assert call in walmart and call in src, call           # 两边用的是同一组积木


@pytest.mark.parametrize("asins,stale,never", [
    (["B0FRESH"], [], 0), (["B0OLD", "B0FRESH"], ["B0OLD"], 0),
    (["B0NEVER", "B0OLD"], ["B0NEVER", "B0OLD"], 1)])
def test_stale_of_separates_never_scraped_from_merely_old(monkeypatch, asins, stale, never):
    Blocks(monkeypatch)
    assert er.stale_of(asins) == (stale, never)
