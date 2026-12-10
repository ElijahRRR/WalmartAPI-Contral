"""workflows/ebay_list_new 与 ebay_reconcile(设计 §六)。

编排逻辑用可控的上游验(选品、占位、提交都是假的,记下调用顺序);最后一组在沙箱 PG
上用真的登记簿、流水、UPC 池走一遍,只把 eBay 接口和选品换成假的。
"""

import contextlib
import os
import socket
import uuid
from decimal import Decimal

import httpx
import pytest

from api.ebay import _client
from registry import ebay
from services import ebay_listings, ebay_submit
from workflows import ebay_list_new as wf, ebay_reconcile as rc

BANDS = [(Decimal("0"), None, Decimal("2"))]
ROW = {"payment_policy_id": "p1", "return_policy_id": "r1", "fulfillment_policy_id": "f1",
       "merchant_location_key": "loc1"}


def acct(name="acct_a", capacity=1000, env="sandbox"):
    return {"name": name, "app": "app1", "env": env, "marketplace": "EBAY_US",
            "capacity": capacity, "proxy": None}


def cand(asin, brand="acme"):
    return {"asin": asin, "brand_key": brand, "category_id": "63861", "price": "19.99",
            "content": {"title": f"Towels {asin}", "signature": f"sig-{asin}"}}


def row(asin, status=ebay.LISTING_RESERVED, **over):
    base = {"sku": f"E{asin}", "env": "sandbox", "account": "acct_a", "marketplace_id": "EBAY_US",
            "asin": asin, "upc": "012345678905", "category_id": "63861", "status": status,
            "offer_id": None, "listing_id": None, "attempts": 0}
    base.update(over)
    return base


def not_sent():
    return _client.EbayTransportError("acct_a PUT /x", httpx.ConnectError("c"),
                                      maybe_sent=False, direct=True)


class World:
    """可控的上游,并记下每一次写动作的顺序。"""

    def __init__(self, monkeypatch, accounts=None):
        self.accounts = accounts if accounts is not None else [acct()]
        self.skipped, self.note = {}, ""
        self.rows = {a["name"]: dict(ROW) for a in self.accounts}
        self.bands = {a["name"]: BANDS for a in self.accounts}
        self.band_problems = {}
        self.unfinished = {}            # 账号 → [登记行]
        self.in_flight = {}             # 账号 → [sku]
        self.unsent = {}                # 账号 → [(sku, 步骤)],开头会被收口的
        self.used = {}                  # 账号 → 已用容量
        self.ready = {}                 # 账号 → [候选]
        self.owners = {}
        self.prepared = {}              # asin → (内容, 价格, 原因)
        self.reserve_refusals = {}      # asin → 原因
        self.outcomes = {}              # asin → 结果 / 异常 / 列表(逐次)
        self.log: list[tuple] = []
        self.select_calls: list[dict] = []
        m = monkeypatch.setattr
        m(wf.ebay_accounts, "load_accounts", lambda names=None: (
            [a for a in self.accounts if names is None or a["name"] in names],
            dict(self.skipped), self.note))
        m(wf.ebay_accounts, "account_row", lambda a: self.rows.get(a["name"]))
        m(wf.ebay_pricing, "load_bands", lambda: (dict(self.bands), dict(self.band_problems)))
        m(wf.db, "pg_conn", self._conn)
        m(wf.ebay_listings, "in_flight_skus", lambda c, env, n: list(self.in_flight.get(n, [])))
        m(wf.ebay_listings, "close_unsent", lambda c, env, n: list(self.unsent.get(n, [])))
        m(wf.ebay_listings, "unfinished", lambda c, env, n: [dict(x) for x in
                                                              self.unfinished.get(n, [])])
        m(wf.ebay_listings, "used_capacity", lambda c, env, n: self.used.get(n, 0))
        m(wf.ebay_listings, "brand_owners", lambda c, env, keys: dict(self.owners))
        m(wf.ebay_listings, "reserve", self._reserve)
        m(wf.ebay_admission, "select", self._select)
        m(wf.ebay_admission, "prepare_listed", self._prepare)
        m(wf.ebay_submit, "submit", self._submit)

    @contextlib.contextmanager
    def _conn(self, *a, **k):
        yield None

    def _select(self, conn, account, bands, *, want, cache_only=False):
        self.select_calls.append({"account": account["name"], "want": want,
                                  "cache_only": cache_only})
        ready = self.ready.get(account["name"], [])[:want]
        return {"ready": ready, "pool": 50, "gated": {"库存不足": 4},
                "skipped": {"类目没有映射": 7}, "examples": {"类目没有映射": ["B0X1", "B0X2"]},
                "unsynced_categories": []}

    def _prepare(self, conn, account, bands, listing, *, cache_only=False):
        return self.prepared.get(listing["asin"], ({"signature": "s"}, "9.99", ""))

    def _reserve(self, conn, account, candidate, workflow):
        asin = candidate["asin"]
        if asin in self.reserve_refusals:
            self.log.append(("refused", asin))
            return None, self.reserve_refusals[asin]
        self.log.append(("reserve", account["name"], asin))
        return row(asin, account=account["name"]), ""

    def _submit(self, account, account_row, listing, content, price, *, workflow):
        asin = listing["asin"]
        self.log.append(("submit", account["name"], asin, content is None, price))
        outcome = self.outcomes.get(asin, (ebay_submit.PUBLISHED, f"L{asin}"))
        if isinstance(outcome, list):
            outcome = outcome.pop(0) if len(outcome) > 1 else outcome[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def writes(self):
        return [e for e in self.log if e[0] in ("reserve", "submit")]


def stop(reason="x", cause=None):
    err = ebay_submit.AccountStop(reason)
    err.__cause__ = cause
    return err


# ── 参数 ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("params,match", [
    ({"account": ""}, "account 是空的"),
    ({"limit": ""}, "limit 是空的"),
    ({"limit": "0"}, "正整数"),
    ({"limit": "十"}, "正整数"),
])
def test_bad_parameters_refuse_instead_of_degrading(monkeypatch, params, match):
    w = World(monkeypatch)
    with pytest.raises(RuntimeError, match=match):
        wf.run(params)
    assert w.log == [] and w.select_calls == []


def test_no_usable_account_does_nothing_and_a_named_one_fails_loudly(monkeypatch):
    w = World(monkeypatch, accounts=[])
    w.skipped = {"acct_a": "还没授权(先跑 ebay_authorize)"}
    text = wf.run({})
    assert "没有能用的账号" in text.splitlines()[0] and "还没授权" in text
    with pytest.raises(RuntimeError, match="还没授权"):
        wf.run({"account": "acct_a"})


# ── 空跑 ─────────────────────────────────────────────────────────────

def test_dry_run_writes_nothing_and_says_what_would_be_claimed(monkeypatch):
    w = World(monkeypatch)
    w.ready = {"acct_a": [cand("B0A"), cand("B0B", brand="zeta"), cand("B0C", brand=None)]}
    w.owners = {"acme": "acct_a"}                               # 这个品牌本账号已经占着
    w.unfinished = {"acct_a": [row("B0OLD", ebay.LISTING_OFFER_OK)]}
    w.in_flight = {"acct_a": ["EFLY"]}
    monkeypatch.setattr(wf.ebay_listings, "reserve", lambda *a: pytest.fail("空跑不许占位"))
    monkeypatch.setattr(wf.ebay_listings, "close_unsent", lambda *a: pytest.fail("空跑不许收口"))
    monkeypatch.setattr(wf.ebay_submit, "submit", lambda *a, **k: pytest.fail("空跑不许提交"))
    text = wf.run({"dry_run": True})
    assert "[空跑]" in text.splitlines()[0]
    assert "将续跑 1 条(报价已建,还没发布 1)" in text
    assert "将占位 3 条,将领 UPC 3 个,将新占品牌 1 个" in text and "新占品牌:zeta" in text
    assert "1 条有结果不明的提交,本轮不碰" in text
    assert "没上 7:类目没有映射(如 B0X1、B0X2)" in text and "池的硬闸挡下:库存不足 4" in text
    assert w.select_calls == [{"account": "acct_a", "want": 1000, "cache_only": True}]


def test_dry_run_warns_when_the_account_is_not_set_up_but_still_shows_the_selection(monkeypatch):
    w = World(monkeypatch)
    w.rows = {}
    w.ready = {"acct_a": [cand("B0A")]}
    text = wf.run({"dry_run": True})
    assert "账号户口缺 付款政策、退货政策、物流政策、发货仓位" in text
    assert "真跑时这个账号一条都不会动" in text and "将占位 1 条" in text


def test_dry_run_counts_resumes_against_the_limit(monkeypatch):
    w = World(monkeypatch)
    w.unfinished = {"acct_a": [row("B01"), row("B02")]}
    w.used = {"acct_a": 2}
    wf.run({"dry_run": True, "limit": "5"})
    assert w.select_calls[0]["want"] == 3


# ── 真跑:顺序与续跑 ─────────────────────────────────────────────────

def test_each_candidate_is_reserved_and_then_submitted_before_the_next_is_reserved(monkeypatch):
    """占一条发一条:账号中途停下时,不会留下一堆占了位、占了 UPC 却没发的行。"""
    w = World(monkeypatch)
    w.ready = {"acct_a": [cand("B0A"), cand("B0B")]}
    text = wf.run({})
    assert w.writes() == [("reserve", "acct_a", "B0A"), ("submit", "acct_a", "B0A", False, "19.99"),
                          ("reserve", "acct_a", "B0B"), ("submit", "acct_a", "B0B", False, "19.99")]
    assert "发布 2 条" in text.splitlines()[0]
    assert w.select_calls == [{"account": "acct_a", "want": 1000, "cache_only": False}]


def test_unfinished_rows_are_resumed_first_and_count_against_the_limit(monkeypatch):
    w = World(monkeypatch)
    w.unfinished = {"acct_a": [row("B01", ebay.LISTING_OFFER_OK), row("B02", ebay.LISTING_ITEM_OK)]}
    w.used = {"acct_a": 2}
    w.ready = {"acct_a": [cand("B0A"), cand("B0B")]}
    wf.run({"limit": "3"})
    assert w.writes() == [
        ("submit", "acct_a", "B01", True, None),                # 只剩发布:不带内容、不带新价格
        ("submit", "acct_a", "B02", False, "9.99"),             # 重新备的内容与价格
        ("reserve", "acct_a", "B0A"), ("submit", "acct_a", "B0A", False, "19.99")]
    assert w.select_calls[0]["want"] == 1                       # 3 条里续跑用掉 2 条


def test_a_row_whose_content_cannot_be_rebuilt_is_left_alone_and_named(monkeypatch):
    w = World(monkeypatch)
    w.unfinished = {"acct_a": [row("B01")]}
    w.prepared = {"B01": (None, None, "亚马逊观测超过 48 小时或没有")}
    text = wf.run({})
    assert w.writes() == []
    assert "续跑做不成:B01(EB01,已占位,商品还没建):亚马逊观测超过 48 小时或没有" in text


def test_rows_with_unsettled_calls_are_reported_and_point_to_reconcile(monkeypatch):
    w = World(monkeypatch)
    w.in_flight = {"acct_a": ["EFLY1", "EFLY2"]}
    text = wf.run({})
    assert "2 条有结果不明的提交,本轮没碰" in text
    assert text.splitlines()[-1].endswith("python cli.py ebay_reconcile")


def test_calls_that_died_before_sending_are_closed_at_the_start_and_reported(monkeypatch):
    w = World(monkeypatch)
    w.unsent = {"acct_a": [("EB01", "offer_publish")]}
    w.unfinished = {"acct_a": [row("B01", ebay.LISTING_OFFER_OK)]}
    text = wf.run({})
    assert w.writes() == [("submit", "acct_a", "B01", True, None)]
    assert "1 次调用上次在发出前就中断了,已记成没发出" in text


def test_a_full_account_selects_nothing(monkeypatch):
    w = World(monkeypatch, accounts=[acct(capacity=10)])
    w.used = {"acct_a": 10}
    w.ready = {"acct_a": [cand("B0A")]}
    wf.run({})
    assert w.select_calls == [] and w.writes() == []


def test_selection_is_capped_by_remaining_capacity(monkeypatch):
    w = World(monkeypatch, accounts=[acct(capacity=10)])
    w.used = {"acct_a": 8}
    wf.run({"limit": "50"})
    assert w.select_calls[0]["want"] == 2


def test_an_account_without_pricing_resumes_but_selects_nothing(monkeypatch):
    w = World(monkeypatch)
    w.bands = {}
    w.band_problems = {"acct_a": "区间不相接:一个止于 20,下一个起于 25"}
    w.unfinished = {"acct_a": [row("B01", ebay.LISTING_OFFER_OK)]}
    text = wf.run({})
    assert w.writes() == [("submit", "acct_a", "B01", True, None)] and w.select_calls == []
    assert "没选新品:区间不相接" in text and "⚠ 定价表 acct_a:区间不相接" in text


# ── 真跑:账号级问题 ─────────────────────────────────────────────────

def test_an_account_that_is_not_set_up_is_stopped_before_anything_is_reserved(monkeypatch):
    w = World(monkeypatch, accounts=[acct("acct_a"), acct("acct_b")])
    w.rows["acct_a"] = {**ROW, "return_policy_id": None}
    w.ready = {"acct_a": [cand("B0A")], "acct_b": [cand("B0B")]}
    text = wf.run({})
    assert w.writes() == [("reserve", "acct_b", "B0B"), ("submit", "acct_b", "B0B", False, "19.99")]
    first = text.splitlines()[0]
    assert "中止 1 个账号(acct_a)" in first and "发布 1 条" in first
    assert "本轮中止:账号户口缺 退货政策(先跑 ebay_bootstrap_account)" in text


def test_an_account_level_refusal_stops_that_account_only_and_is_not_retried(monkeypatch):
    w = World(monkeypatch, accounts=[acct("acct_a"), acct("acct_b")])
    w.ready = {"acct_a": [cand("B0A"), cand("B0B")], "acct_b": [cand("B0C")]}
    limit_hit = _client.EbayApiError(400, [{"errorId": int(ebay.ERR_SELLING_LIMIT)}], "", "x")
    w.outcomes = {"B0A": stop("Selling limit exceeded", limit_hit)}
    text = wf.run({})
    assert w.writes() == [("reserve", "acct_a", "B0A"), ("submit", "acct_a", "B0A", False, "19.99"),
                          ("reserve", "acct_b", "B0C"), ("submit", "acct_b", "B0C", False, "19.99")]
    assert "本轮中止:eBay400:Selling limit exceeded" in text and "补试" not in text


def test_an_account_whose_request_never_left_is_retried_once_at_the_end(monkeypatch):
    """出口连不上:全部账号跑完后再来一遍。已经占位的那条走续跑,不会重新占位。"""
    w = World(monkeypatch, accounts=[acct("acct_a"), acct("acct_b")])
    w.ready = {"acct_a": [cand("B0A")], "acct_b": [cand("B0C")]}
    w.outcomes = {"B0A": [stop("连不上", not_sent()), (ebay_submit.PUBLISHED, "L1")]}
    original_unfinished = wf.ebay_listings.unfinished

    def unfinished(c, env, name):
        # 第二遍时,第一遍占下的那条已经在登记簿里
        if name == "acct_a" and ("reserve", "acct_a", "B0A") in w.log:
            w.ready["acct_a"] = []
            return [row("B0A")]
        return original_unfinished(c, env, name)
    monkeypatch.setattr(wf.ebay_listings, "unfinished", unfinished)
    text = wf.run({})
    assert w.writes() == [
        ("reserve", "acct_a", "B0A"), ("submit", "acct_a", "B0A", False, "19.99"),
        ("reserve", "acct_b", "B0C"), ("submit", "acct_b", "B0C", False, "19.99"),
        ("submit", "acct_a", "B0A", False, "9.99")]             # 补试:续跑,没有第二次占位
    assert "发布 2 条" in text.splitlines()[0] and "中止" not in text.splitlines()[0]
    assert "补试过一遍的账号:acct_a" in text


def test_a_second_failure_on_the_retry_pass_is_final(monkeypatch):
    w = World(monkeypatch)
    w.ready = {"acct_a": [cand("B0A")]}
    w.outcomes = {"B0A": stop("连不上", not_sent())}
    monkeypatch.setattr(wf.ebay_listings, "unfinished",
                        lambda c, env, n: [row("B0A")] if w.log else [])
    text = wf.run({})
    assert [e[0] for e in w.writes()] == ["reserve", "submit", "submit"]   # 只补试一遍
    assert "中止 1 个账号(acct_a)" in text.splitlines()[0] and "网络未达:连不上" in text


def test_a_run_of_unknown_outcomes_stops_the_account(monkeypatch):
    """结果不明的提交占着位、占着 UPC 且不许回收:接连出现就别再往下发了。"""
    w = World(monkeypatch)
    w.ready = {"acct_a": [cand(f"B0{i}") for i in range(6)]}
    w.outcomes = {f"B0{i}": (ebay_submit.UNKNOWN, "建商品") for i in range(6)}
    text = wf.run({})
    assert len([e for e in w.writes() if e[0] == "submit"]) == ebay.UNKNOWN_STREAK_STOP
    assert f"连续 {ebay.UNKNOWN_STREAK_STOP} 条提交结果不明" in text
    assert "结果不明 3 条" in text.splitlines()[0]


def test_scattered_unknown_outcomes_do_not_stop_the_account(monkeypatch):
    w = World(monkeypatch)
    w.ready = {"acct_a": [cand(f"B0{i}") for i in range(5)]}
    w.outcomes = {"B00": (ebay_submit.UNKNOWN, "发布"), "B02": (ebay_submit.UNKNOWN, "发布")}
    text = wf.run({})
    assert len(w.writes()) == 10 and "发布 3 条" in text.splitlines()[0]


def test_an_empty_upc_pool_stops_reserving_for_every_account(monkeypatch):
    w = World(monkeypatch, accounts=[acct("acct_a"), acct("acct_b")])
    w.ready = {"acct_a": [cand("B0A"), cand("B0B")], "acct_b": [cand("B0C")]}
    w.reserve_refusals = {"B0A": "UPC 池余量不足"}
    text = wf.run({})
    assert w.writes() == [] and w.log == [("refused", "B0A")]
    assert [c["account"] for c in w.select_calls] == ["acct_a"]     # 后面的账号不再选品
    assert "UPC 池余量不足" in text.splitlines()[0]


def test_a_lost_race_for_one_product_does_not_stop_the_rest(monkeypatch):
    w = World(monkeypatch)
    w.ready = {"acct_a": [cand("B0A"), cand("B0B")]}
    w.reserve_refusals = {"B0A": "产品已被账号 acct_b 占着(状态 reserved)"}
    text = wf.run({})
    assert w.writes() == [("reserve", "acct_a", "B0B"), ("submit", "acct_a", "B0B", False, "19.99")]
    assert "没占上位:B0A:产品已被账号 acct_b 占着" in text


def test_an_unexpected_error_in_one_account_spares_the_others_and_fails_the_run(monkeypatch):
    w = World(monkeypatch, accounts=[acct("acct_a"), acct("acct_b")])
    w.ready = {"acct_a": [cand("B0A")], "acct_b": [cand("B0C")]}
    w.outcomes = {"B0A": RuntimeError("登记行 EB0A 不在预期的状态 reserved")}
    with pytest.raises(RuntimeError) as e:
        wf.run({})
    text = str(e.value)
    assert ("submit", "acct_b", "B0C", False, "19.99") in w.log
    assert "出错 1 个账号(acct_a)" in text.splitlines()[0]
    assert "出错中断:RuntimeError:登记行 EB0A 不在预期的状态" in text


def test_rejections_and_retries_are_listed_with_their_reasons(monkeypatch):
    w = World(monkeypatch)
    w.ready = {"acct_a": [cand("B0A"), cand("B0B"), cand("B0C")]}
    w.outcomes = {"B0A": (ebay_submit.REJECTED, "商品内容被 eBay 目录改写:title"),
                  "B0B": (ebay_submit.RETRY_LATER, "建报价")}
    text = wf.run({})
    assert "被拒:B0A(EB0A):商品内容被 eBay 目录改写:title" in text
    assert "下轮再试:B0B(EB0B):建报价" in text
    assert "acct_a:发布 1,结果不明 0,被拒 1,下轮再试 1;容量还剩 997" in text


# ── 对账工作流 ───────────────────────────────────────────────────────

@pytest.fixture
def rc_world(monkeypatch):
    world = {"accounts": [acct("acct_a"), acct("acct_b")], "skipped": {}, "out": {}, "writes": []}
    monkeypatch.setattr(rc.ebay_accounts, "load_accounts", lambda names=None: (
        [a for a in world["accounts"] if names is None or a["name"] in names],
        dict(world["skipped"]), ""))

    def reconcile(account, *, write=True):
        world["writes"].append((account["name"], write))
        out = world["out"].get(account["name"])
        if isinstance(out, Exception):
            raise out
        return out or {"reached": 0, "not_reached": 0, "unreadable": 0, "not_sent": 0, "rows": []}
    monkeypatch.setattr(rc.ebay_submit, "reconcile", reconcile)
    return world


def test_reconcile_reports_each_verdict_and_says_what_happens_next(rc_world):
    rc_world["out"] = {"acct_a": {"reached": 2, "not_reached": 1, "unreadable": 1, "not_sent": 0,
                                  "rows": ["EK1 offer_publish:已达,报价已发布,listing 110"]}}
    text = rc.run({})
    assert "已达 2,未达 1,读不到 1" in text.splitlines()[0]
    assert "EK1 offer_publish:已达" in text and "未落定的提交 4" in text
    assert text.splitlines()[-1].endswith("ebay_list_new 会接着走")
    assert rc_world["writes"] == [("acct_a", True), ("acct_b", True)]


def test_reconcile_dry_run_looks_but_does_not_settle(rc_world):
    text = rc.run({"dry_run": True, "account": "acct_b"})
    assert rc_world["writes"] == [("acct_b", False)]
    assert "[空跑]" in text.splitlines()[0] and "没有未落定的提交" in text


def test_reconcile_isolates_a_failing_account_and_fails_the_run(rc_world):
    rc_world["out"] = {"acct_a": RuntimeError("库连不上")}
    with pytest.raises(RuntimeError) as e:
        rc.run({})
    assert rc_world["writes"] == [("acct_a", True), ("acct_b", True)]
    assert "出错 1 个账号(acct_a)" in str(e.value).splitlines()[0]


def test_reconcile_refuses_an_empty_account_and_a_named_account_it_cannot_use(rc_world):
    with pytest.raises(RuntimeError, match="account 是空的"):
        rc.run({"account": ""})
    rc_world["accounts"], rc_world["skipped"] = [], {"acct_x": "上次探活判定授权已撤销"}
    with pytest.raises(RuntimeError, match="授权已撤销"):
        rc.run({"account": "acct_x"})


# ── 沙箱 PG:真的登记簿、流水、UPC 池 ────────────────────────────────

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


def _db(sql, *params):
    import psycopg
    with psycopg.connect(_DSN) as c:
        return c.execute(sql, params).fetchall()


@pytest.fixture
def pg_world(monkeypatch):
    """独立环境名隔离的一套真表:账号户口一行、UPC 三个;eBay 接口与选品是假的。"""
    import psycopg
    from services import ebay_conform
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    monkeypatch.setattr(ebay_submit.time, "sleep", lambda s: None)
    env = f"t_{uuid.uuid4().hex[:10]}"
    tag = uuid.uuid4().hex[:5].upper()
    account = acct("acct_pg", env=env)
    upcs = [f"0997{uuid.uuid4().int % 10**8:08d}" for _ in range(3)]
    asins = [f"B0{tag}{i}" for i in range(3)]
    with psycopg.connect(_DSN) as c:
        for upc in upcs:
            c.execute("INSERT INTO catalog.upc_pool (upc, status, created_at) "
                      "VALUES (%s, '', '2000-01-01')", (upc,))
        c.execute(f"INSERT INTO {ebay.ACCOUNTS_TABLE} (account, env, app, marketplace_id, "
                  "payment_policy_id, return_policy_id, fulfillment_policy_id, "
                  "merchant_location_key) VALUES (%s, %s, 'app1', 'EBAY_US', 'p1', 'r1', 'f1', "
                  "'loc1')", (account["name"], env))

    content = {a: {"title": f"Cotton Towels {a}", "description": "Soft.",
                   "image_urls": ["https://img.example/1.jpg"],
                   "aspects": {"Brand": ["Unbranded"]}, "signature": f"sig-{a}"} for a in asins}
    ready = [{"asin": a, "brand_key": f"brand-{tag.lower()}", "category_id": "63861",
              "price": "19.99", "content": content[a]} for a in asins]
    api = {"sent": {}, "publish_error": {}, "calls": []}

    def put(acc, sku, body):
        api["calls"].append("put")
        api["sent"][sku] = body
        return []

    def create(acc, offer):
        api["calls"].append("create")
        return f"OF{offer['sku'][-4:]}", []

    def publish(acc, offer_id):
        api["calls"].append("publish")
        err = api["publish_error"].pop(offer_id, None) or api["publish_error"].pop("*", None)
        if err:
            raise err
        return f"L{offer_id}", []

    m = monkeypatch.setattr
    m(wf.ebay_accounts, "load_accounts", lambda names=None: ([account], {}, ""))
    m(rc.ebay_accounts, "load_accounts", lambda names=None: ([account], {}, ""))
    m(wf.ebay_pricing, "load_bands", lambda: ({account["name"]: BANDS}, {}))
    m(wf.ebay_admission, "select", lambda conn, a, bands, *, want, cache_only=False: {
        "ready": [r for r in ready if not ebay_listings.holders(conn, env, [r["asin"]])][:want],
        "pool": 3, "gated": {}, "skipped": {}, "examples": {}, "unsynced_categories": []})
    m(wf.ebay_admission, "prepare_listed",
      lambda conn, a, bands, listing, *, cache_only=False: (content[listing["asin"]], "19.99", ""))
    m(ebay_submit.inventory, "put_inventory_item", put)
    m(ebay_submit.inventory, "get_inventory_item",
      lambda acc, sku: {"product": api["sent"][sku]["product"]} if sku in api["sent"] else None)
    m(ebay_submit.inventory, "create_offer", create)
    m(ebay_submit.inventory, "publish_offer", publish)
    assert ebay_conform.account_gap(ROW) == ""
    yield {"env": env, "account": account, "asins": asins, "upcs": upcs, "api": api}
    with psycopg.connect(_DSN) as c:
        for table in (ebay.CALLS_TABLE, ebay.LISTINGS_TABLE, ebay.BRAND_CLAIMS_TABLE,
                      ebay.ACCOUNTS_TABLE):
            c.execute(f"DELETE FROM {table} WHERE env = %s", (env,))
        c.execute("DELETE FROM catalog.upc_pool WHERE upc = ANY(%s)", (upcs,))


@needs_pg
def test_pg_dry_run_leaves_every_table_untouched(pg_world):
    text = wf.run({"dry_run": True})
    env = pg_world["env"]
    assert "将占位 3 条,将领 UPC 3 个,将新占品牌 1 个" in text
    assert _db(f"SELECT count(*) FROM {ebay.LISTINGS_TABLE} WHERE env = %s", env) == [(0,)]
    assert _db(f"SELECT count(*) FROM {ebay.CALLS_TABLE} WHERE env = %s", env) == [(0,)]
    assert _db(f"SELECT count(*) FROM {ebay.BRAND_CLAIMS_TABLE} WHERE env = %s", env) == [(0,)]
    assert _db("SELECT count(*) FROM catalog.upc_pool WHERE upc = ANY(%s) AND status <> ''",
               pg_world["upcs"]) == [(0,)]
    assert pg_world["api"]["calls"] == []


@needs_pg
def test_pg_a_limited_run_lists_exactly_that_many_and_books_everything(pg_world):
    env = pg_world["env"]
    text = wf.run({"limit": "2"})
    assert "发布 2 条" in text.splitlines()[0]
    rows = _db(f"SELECT status, sent_price, sent_qty, listing_id IS NOT NULL, upc FROM "
               f"{ebay.LISTINGS_TABLE} WHERE env = %s ORDER BY created_at", env)
    assert [(r[0], float(r[1]), r[2], r[3]) for r in rows] == [("published", 19.99, 5, True)] * 2
    assert _db(f"SELECT step, count(*) FROM {ebay.CALLS_TABLE} WHERE env = %s AND "
               "status = 'success' GROUP BY step ORDER BY step", env) == \
        [("item_put", 2), ("offer_create", 2), ("offer_publish", 2)]
    assert _db("SELECT count(*) FROM catalog.upc_pool WHERE upc = ANY(%s) AND status = 'used'",
               pg_world["upcs"]) == [(2,)]
    assert _db(f"SELECT account FROM {ebay.BRAND_CLAIMS_TABLE} WHERE env = %s", env) == \
        [("acct_pg",)]

    # 第二轮:只剩一个没上的产品;已上的两个不会再占位
    text = wf.run({})
    assert "发布 1 条" in text.splitlines()[0]
    assert _db(f"SELECT count(*) FROM {ebay.LISTINGS_TABLE} WHERE env = %s AND "
               "status = 'published'", env) == [(3,)]


@needs_pg
def test_pg_an_unknown_publish_is_not_resent_until_reconcile_says_it_never_landed(
        pg_world, monkeypatch):
    env, api = pg_world["env"], pg_world["api"]
    api["publish_error"]["*"] = _client.EbayTransportError(
        "acct_pg POST /publish", httpx.ReadTimeout("t"), maybe_sent=True, direct=True)
    text = wf.run({"limit": "1"})
    assert "结果不明 1 条" in text.splitlines()[0]
    assert _db(f"SELECT status FROM {ebay.LISTINGS_TABLE} WHERE env = %s", env) == [("offer_ok",)]

    # 没对账就再跑:这条在途,不碰、不重发
    before = api["calls"].count("publish")
    text = wf.run({"limit": "1"})
    assert "1 条有结果不明的提交,本轮没碰" in text
    assert _db(f"SELECT count(*) FROM {ebay.CALLS_TABLE} c JOIN {ebay.LISTINGS_TABLE} l "
               "USING (sku) WHERE c.env = %s AND c.step = 'offer_publish' AND "
               "l.status = 'offer_ok'", env) == [(1,)]
    assert api["calls"].count("publish") == before + 1          # 多出来的那次是另一条新刊登的

    # 对账:eBay 说报价还没发布(确认两次)→ 未达
    monkeypatch.setattr(ebay_submit.inventory, "get_offer",
                        lambda acc, oid: {"offerId": oid, "status": "UNPUBLISHED"})
    text = rc.run({})
    assert "已达 0,未达 1,读不到 0" in text.splitlines()[0]

    # 再跑上架:这条从发布那一步接着走,用的还是建报价时的价格
    text = wf.run({"limit": "1"})
    assert "发布 1 条" in text.splitlines()[0]
    assert _db(f"SELECT status, sent_price::float FROM {ebay.LISTINGS_TABLE} WHERE env = %s "
               "ORDER BY created_at LIMIT 1", env) == [("published", 19.99)]
    assert _db(f"SELECT status, settled_by FROM {ebay.CALLS_TABLE} WHERE env = %s AND "
               "step = 'offer_publish' ORDER BY id LIMIT 1", env) == [("failed", "reconcile")]
