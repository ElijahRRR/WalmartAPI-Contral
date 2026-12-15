"""services/ebay_sync + workflows/ebay_sync:价格库存同步(设计 §七)。

三层:
  · 判断(`decide` / `plan`)是纯函数,直接喂数据;
  · 提交与工作流用内存里的假登记簿、假流水、假 eBay、假表格验(任何环境都跑);
  · 最后一组在沙箱 PG 上走真表:「哪一项上次没得到确认」那条 SQL、收口、记账,只有真库能验。

请求体的字段、每日修订上限、成功码的含义都与官方规范原件对表(refdata/specs/ebay/)。
"""

import ast
import contextlib
import inspect
import json
import os
import pathlib
import re
import socket
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from _ebay_fakes import FakeSheet
from api.ebay import _client
from registry import ebay, schedule
from services import ebay_listings, ebay_source, ebay_submit, ebay_sync as sync
from workflows import ebay_reconcile as rc, ebay_sync as wf

BANDS = [(Decimal("0"), None, Decimal("2"))]            # 落地价 × 2
WHEN = datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)
ACCT = {"name": "acct_a", "app": "app1", "env": "sandbox", "marketplace": "EBAY_US",
        "capacity": 1000, "proxy": None}


def row(asin="B0A", **over):
    """`ebay_listings.syncable` 的一行:已发布,eBay 上次确认的是 20.00 / 5 件。"""
    base = {"sku": f"E{asin}", "asin": asin, "offer_id": f"O{asin}", "listing_id": f"L{asin}",
            "sent_price": Decimal("20.00"), "sent_qty": 5, "sent_at": WHEN, "in_flight": False,
            "price_unconfirmed": False, "qty_unconfirmed": False, "revisions": 0}
    base.update(over)
    return base


def obs(asin="B0A", **over):
    """一次新鲜的观测:有货、单价 10、免运费(× 2 = 20.00,与 `row` 的现值一致)。"""
    base = dict(asin=asin, audit_status="approved", browse_node_id="n1", scraped_at=WHEN,
                fresh=True, outcome="ok", price=10.0, shipping=0.0, stock_count=20,
                stock_state="in_stock", stock_status="In Stock", offer_condition="N/A")
    base.update(over)
    return ebay_source.Observation(**base)


OUT_OF_STOCK = dict(stock_count=0, stock_state="out_of_stock", stock_status="Currently unavailable")


# ── 判断:一条刊登这一轮怎么办 ──────────────────────────────────────

def test_nothing_is_sent_when_ebay_already_has_the_right_price_and_quantity():
    d = sync.decide(row(), obs(), BANDS)
    assert not d.sends and d.kinds == () and not d.skip


def test_a_changed_amazon_price_reprices_and_leaves_the_quantity_alone():
    d = sync.decide(row(), obs(price=11.0, shipping=1.5), BANDS)      # 落地价 12.5 × 2
    assert (d.price, d.qty, d.kinds) == ("25.00", None, (sync.REPRICE,))
    assert d.text() == "B0A(EB0A):价 20.00 → 25.00"


def test_a_source_that_can_no_longer_sell_goes_to_zero_and_says_why():
    d = sync.decide(row(), obs(**OUT_OF_STOCK, price=None, shipping=None), BANDS)
    assert (d.qty, d.price, d.kinds) == (0, None, (sync.ZERO,))
    assert d.why_zero.startswith("亚马逊货源现在不能卖") and d.why_zero in d.text()
    assert d.price_gap == ""                    # 缺货的品价格采不到是常态,不点名


def test_low_amazon_stock_also_goes_to_zero():
    d = sync.decide(row(), obs(stock_count=3), BANDS)
    assert (d.qty, d.kinds) == (0, (sync.ZERO,)) and "库存不足" in d.why_zero


def test_a_zeroed_listing_is_restocked_when_the_source_can_sell_again():
    d = sync.decide(row(sent_qty=0), obs(), BANDS)
    assert (d.qty, d.price, d.kinds) == (ebay.LISTING_QTY, None, (sync.RESTOCK,))
    assert d.text() == "B0A(EB0A):数量 0 → 5"


def test_price_and_quantity_can_change_in_the_same_run():
    d = sync.decide(row(sent_qty=0), obs(price=15.0), BANDS)
    assert (d.qty, d.price) == (5, "30.00") and d.kinds == (sync.REPRICE, sync.RESTOCK)


@pytest.mark.parametrize("observation", [
    None,                                        # 这一轮没读到
    obs(scraped_at=None, fresh=False),           # 从没采到过
    obs(fresh=False, **OUT_OF_STOCK),            # 采过但太旧了 —— 哪怕旧数据说的是缺货
])
def test_a_stale_or_missing_observation_leaves_the_listing_untouched(observation):
    """读不到不是无货:不许因为采集断了就把刊登清零。"""
    d = sync.decide(row(), observation, BANDS)
    assert d.skip == sync.SKIP_STALE and not d.sends


@pytest.mark.parametrize("outcome", ["blocked", "parse_failed", "timeout", "captcha", "stale"])
def test_a_failed_scrape_is_not_an_out_of_stock_reading(outcome):
    """采集没成功也会落一行快照(字段全空,而且是新鲜的)。把它读成「库存未知 → 清零」,
    采集侧被亚马逊拦一轮,整个账号就被清零了 —— 而同步自己还会先推一批采集。"""
    blank = obs(outcome=outcome, price=None, shipping=None, stock_count=None, stock_state=None,
                stock_status=None, offer_condition=None)
    d = sync.decide(row(), blank, BANDS)
    assert not d.sends and d.skip == f"亚马逊最近一次采集没成功(结局 {outcome})"
    assert sync.decide(row(qty_unconfirmed=True), blank, BANDS).skip        # 也不「重发」


def test_stock_that_cannot_be_read_off_a_good_page_leaves_the_listing_alone():
    """页面采到了,却看不出有没有货:不是无货的证据。保留旧值并点名。"""
    d = sync.decide(row(), obs(stock_count=None, stock_state=None), BANDS)
    assert not d.sends and d.skip == "亚马逊库存未知"
    # 有货但没采到具体数量:按沃尔玛侧同一个保守量算,在售
    assert not sync.decide(row(), obs(stock_count=None, stock_state="in_stock"), BANDS).skip
    # 正面证据才清零:明确缺货、明确下架
    assert sync.decide(row(), obs(**OUT_OF_STOCK), BANDS).qty == 0
    assert sync.decide(row(), obs(outcome="not_found", stock_count=None, stock_state=None,
                                  price=None), BANDS).qty == 0
    # 历史行的 outcome 是空的,都是成功采集
    assert not sync.decide(row(), obs(outcome=None), BANDS).skip


def test_a_rejected_audit_zeroes_the_listing_even_when_the_observation_is_stale():
    """审核结论读的是产品主档,与采集新不新无关(设计 E6)。价格在观测过旧时不动。"""
    d = sync.decide(row(), obs(audit_status=ebay.AUDIT_REJECTED, fresh=False), BANDS)
    assert (d.qty, d.price, d.why_zero) == (0, None, sync.WHY_REVOKED)


@pytest.mark.parametrize("status", ["pending", None])
def test_an_audit_waiting_for_review_is_not_a_revocation(status):
    """approved → pending 是亚马逊页面改了字之后的自动重审排队,不是否决;当撤销处理,
    页面一改字 eBay 上的刊登就会被清零,而眼下没有哪条调度会去重审它。"""
    assert not sync.decide(row(), obs(audit_status=status), BANDS).sends


def test_the_rejected_literal_is_the_one_the_walmart_side_writes():
    """沃尔玛侧没有可引用的常量;那边改了写法这里会红。"""
    from workflows import catalog_health, risk_sync
    for module in (catalog_health, risk_sync):
        assert f"audit_status = '{ebay.AUDIT_REJECTED}'" in inspect.getsource(module)
    from services import product_ingest
    assert "THEN 'pending'" in inspect.getsource(product_ingest)     # 自动重审翻的是 pending


@pytest.mark.parametrize("observation,bands,why", [
    (obs(shipping=None), BANDS, "落地价算不出来"),          # 运费没采到:None 不当 0
    (obs(), None, "没有可用的定价配置"),                    # 这个账号在定价表里没有可用的行
])
def test_a_price_that_cannot_be_computed_is_left_alone_and_named(observation, bands, why):
    d = sync.decide(row(), observation, bands)
    assert d.price is None and not d.sends and why in d.price_gap


def test_quantity_still_changes_when_the_price_cannot_be_computed():
    d = sync.decide(row(sent_qty=0), obs(shipping=None), BANDS)
    assert (d.qty, d.price, d.kinds) == (5, None, (sync.RESTOCK,)) and d.price_gap


def test_a_price_difference_under_one_cent_is_not_sent():
    assert not sync.decide(row(sent_price=Decimal("20.004")), obs(), BANDS).sends
    assert sync.decide(row(sent_price=Decimal("19.99")), obs(), BANDS).price == "20.00"
    assert sync.decide(row(sent_price=None), obs(), BANDS).price == "20.00"     # 登记簿里没有值


def test_a_field_whose_last_send_was_never_confirmed_is_sent_again_even_if_unchanged():
    """上次发出去没得到确认:登记簿里的旧值未必还是 eBay 上的值,不能靠比差异。"""
    d = sync.decide(row(qty_unconfirmed=True), obs(), BANDS)
    assert (d.qty, d.price, d.kinds) == (5, None, (sync.RESEND,))
    d = sync.decide(row(price_unconfirmed=True), obs(), BANDS)
    assert (d.qty, d.price, d.kinds) == (None, "20.00", (sync.RESEND,))
    # 价格这一轮算不出来:没有目标值可发,这一项留到算得出来的那一轮
    assert not sync.decide(row(price_unconfirmed=True), obs(shipping=None), BANDS).sends
    # 观测过旧:整条不动,不拿旧值去「恢复」
    assert sync.decide(row(qty_unconfirmed=True), obs(fresh=False), BANDS).skip


def test_a_published_row_without_an_offer_id_is_named_not_guessed():
    d = sync.decide(row(offer_id=None), obs(**OUT_OF_STOCK), BANDS)
    assert d.skip == sync.SKIP_NO_OFFER and not d.sends


def test_the_stock_verdict_comes_from_the_single_shared_source(monkeypatch):
    """「货源能不能卖」只有一个出处:上架和同步问的是同一个函数。"""
    asked = []
    monkeypatch.setattr(sync.ebay_source, "stock_verdict",
                        lambda o: asked.append(o) or (False, "假的"))
    d = sync.decide(row(), obs(), BANDS)
    assert len(asked) == 1 and (d.qty, d.why_zero) == (0, "假的")
    from services import ebay_admission
    assert "ebay_source.sellable(" in inspect.getsource(ebay_admission)
    assert "stock_verdict(o)" in inspect.getsource(ebay_source.sellable)   # 上架问的是它的二态版


# ── 计划:哪些发、哪些不发 ──────────────────────────────────────────

def test_the_plan_sorts_zeroing_first_and_counts_everything_else():
    rows = [row("B0KEEP"), row("B0PRICE"), row("B0ZERO"), row("B0BACK", sent_qty=0),
            row("B0OLD"), row("B0FLY", in_flight=True), row("B0GAP")]
    observations = {"B0KEEP": obs("B0KEEP"), "B0PRICE": obs("B0PRICE", price=12.0),
                    "B0ZERO": obs("B0ZERO", **OUT_OF_STOCK), "B0BACK": obs("B0BACK"),
                    "B0OLD": obs("B0OLD", fresh=False), "B0GAP": obs("B0GAP", shipping=None)}
    p = sync.plan(rows, observations, BANDS)
    assert [d.asin for d in p["send"]] == ["B0ZERO", "B0PRICE", "B0BACK"]
    assert p["idle"] == 2 and p["in_flight"] == 1 and p["beyond"] == 0
    assert [d.asin for d in p["skipped"]] == ["B0OLD"]
    assert [d.asin for d in p["price_gaps"]] == ["B0GAP"]


def test_anything_that_sends_a_zero_goes_first_even_when_it_counts_as_a_resend():
    """上次回补没得到确认、其实到了;这一轮货源又没货:目标 0 与登记簿相同,归在「重发」里,
    但 eBay 上正挂着卖不了的货 —— 不能被 limit 挤到后面。"""
    rows = [row("B0PRICE"), row("B0BACK", sent_qty=0),
            row("B0LIVE", sent_qty=0, qty_unconfirmed=True)]
    observations = {"B0PRICE": obs("B0PRICE", price=12.0), "B0BACK": obs("B0BACK"),
                    "B0LIVE": obs("B0LIVE", **OUT_OF_STOCK)}
    p = sync.plan(rows, observations, BANDS, limit=1)
    assert [(d.asin, d.qty, d.kinds) for d in p["send"]] == [("B0LIVE", 0, (sync.RESEND,))]
    assert p["beyond"] == 2


def test_a_listing_with_an_unsettled_call_is_not_even_judged(monkeypatch):
    monkeypatch.setattr(sync, "decide", lambda *a: pytest.fail("在途的行不该被判"))
    assert sync.plan([row(in_flight=True)], {"B0A": obs(**OUT_OF_STOCK)}, BANDS)["in_flight"] == 1


def test_a_limit_keeps_the_most_urgent_changes_and_counts_the_rest():
    rows = [row("B0P1"), row("B0P2"), row("B0Z")]
    observations = {"B0P1": obs("B0P1", price=12.0), "B0P2": obs("B0P2", price=13.0),
                    "B0Z": obs("B0Z", **OUT_OF_STOCK)}
    p = sync.plan(rows, observations, BANDS, limit=2)
    assert [d.asin for d in p["send"]] == ["B0Z", "B0P1"] and p["beyond"] == 1


def test_a_listing_at_the_daily_revision_cap_is_held_back_and_named():
    rows = [row("B0HOT", revisions=ebay.REVISE_PER_DAY_CAP), row("B0OK", revisions=3)]
    observations = {a: obs(a, **OUT_OF_STOCK) for a in ("B0HOT", "B0OK")}
    p = sync.plan(rows, observations, BANDS)
    assert [d.asin for d in p["send"]] == ["B0OK"] and [d.asin for d in p["capped"]] == ["B0HOT"]


# ── 请求体与官方规范原件对表 ────────────────────────────────────────

_SPEC = json.loads((pathlib.Path(__file__).resolve().parent.parent / "refdata" / "specs" / "ebay"
                    / "sell_inventory_v1_oas3.json").read_text(encoding="utf-8"))
_SCHEMAS = _SPEC["components"]["schemas"]
_OP = _SPEC["paths"]["/bulk_update_price_quantity"]["post"]


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text))


def _desc(schema: str, prop: str) -> str:
    return _plain(_SCHEMAS[schema]["properties"][prop].get("description", ""))


def test_the_request_entry_only_uses_fields_the_spec_defines():
    both = sync.request_of(sync.decide(row(sent_qty=0), obs(price=15.0), BANDS), "EBAY_US")
    assert both == {"sku": "EB0A", "shipToLocationAvailability": {"quantity": 5},
                    "offers": [{"offerId": "OB0A", "availableQuantity": 5,
                                "price": {"value": "30.00", "currency": "USD"}}]}
    assert set(both) <= set(_SCHEMAS["PriceQuantity"]["properties"])
    assert set(both["offers"][0]) <= set(_SCHEMAS["OfferPriceQuantity"]["properties"])
    assert set(both["shipToLocationAvailability"]) <= \
        set(_SCHEMAS["ShipToLocationAvailability"]["properties"])
    assert set(both["offers"][0]["price"]) == set(_SCHEMAS["Amount"]["properties"])
    assert _SCHEMAS["Amount"]["properties"]["value"]["type"] == "string"        # 金额是字符串
    assert _SCHEMAS["BulkPriceQuantity"]["properties"]["requests"]["items"]["$ref"].endswith(
        "/PriceQuantity")


def test_only_the_changed_field_is_sent():
    price_only = sync.request_of(sync.decide(row(), obs(price=12.0), BANDS), "EBAY_US")
    assert price_only == {"sku": "EB0A", "offers": [{"offerId": "OB0A",
                                                    "price": {"value": "24.00", "currency": "USD"}}]}
    qty_only = sync.request_of(sync.decide(row(), obs(**OUT_OF_STOCK), BANDS), "EBAY_US")
    assert qty_only == {"sku": "EB0A", "shipToLocationAvailability": {"quantity": 0},
                        "offers": [{"offerId": "OB0A", "availableQuantity": 0}]}
    # 规范:报价里价格与数量至少给一个,不必都给
    assert "Either the availableQuantity field or the price container is required, but not " \
           "necessarily both" in _desc("OfferPriceQuantity", "price")


def test_quantity_is_set_in_both_places_because_the_listing_shows_the_smaller_one():
    """规范原文:listing 上的数量取「商品总量」与「报价数量」的较小值 —— 只改一处,回补会被另一处卡住。"""
    for schema, prop in (("OfferPriceQuantity", "availableQuantity"),
                         ("ShipToLocationAvailability", "quantity")):
        assert "the quantity specified on a listing will be the minimum value between" in \
            _desc(schema, prop)


def test_the_batch_size_and_revision_limit_are_the_numbers_in_the_spec():
    text = _plain(_OP["description"])
    assert "Each listing can be revised up to 250 times in one calendar day" in text
    assert ebay.REVISE_PER_DAY == 250
    assert "(up to 25)" in _desc("BulkPriceQuantity", "requests") and ebay.BULK_MAX == 25
    # 规范自己两处说法不一(所以批量大小做成了可调的 `-p batch=`):
    assert "Only one SKU (one product) can be updated per call" in text


def test_only_a_status_code_of_200_means_ebay_accepted_the_item():
    assert "For a completely successful update of an offer or inventory item record, a value " \
           "of 200 will appear in this field" in _desc("PriceQuantityResponse", "statusCode")
    assert {"statusCode", "offerId", "sku", "errors"} <= \
        set(_SCHEMAS["PriceQuantityResponse"]["properties"])
    assert set(_OP["responses"]) >= {"200", "207"}          # 207 = 部分成功,两种都要逐条看


def test_the_published_only_rule_is_in_the_spec():
    """同步只选已发布的行:规范写明这个接口不是给未发布的报价用的。"""
    assert "This call is not designed to work with unpublished offers" in \
        _desc("PriceQuantity", "offers")


# ── 假登记簿 + 假流水 + 假 eBay ─────────────────────────────────────

def not_sent():
    return _client.EbayTransportError("acct_a POST /x", httpx.ConnectError("c"),
                                      maybe_sent=False, direct=True)


def maybe_sent():
    return _client.EbayTransportError("acct_a POST /x", httpx.ReadTimeout("t"),
                                      maybe_sent=True, direct=True)


def api_error(status, error_id=None):
    errors = [{"errorId": error_id, "message": "A user error has occurred."}] if error_id else []
    return _client.EbayApiError(status, errors, "", "acct_a POST /bulk_update_price_quantity")


def accepted(request):
    return {"sku": request["sku"], "offerId": request["offers"][0]["offerId"], "statusCode": 200}


def refused(request, error_id=25709, message="Invalid value for price."):
    return {"sku": request["sku"], "offerId": request["offers"][0]["offerId"], "statusCode": 400,
            "errors": [{"errorId": error_id, "message": message}]}


class Book:
    """内存里的登记簿(已发布的行)与流水,语义与真的一致;eBay 的应答由用例设。

    `answer`:一个函数(请求列表 → 逐条结果 或 异常),或按批回放的列表。
    """

    def __init__(self, monkeypatch, rows=()):
        self.rows = {r["sku"]: dict(r) for r in rows}
        self.calls: list[dict] = []
        self.log: list = []                      # 写动作的先后:begin / started / api / settle / confirm
        self.sent_batches: list[list[dict]] = []
        self.answer = lambda requests: [accepted(r) for r in requests]
        self.steal_before_send = False           # 模拟:另一个进程在发出前把流水收口了
        m = monkeypatch.setattr
        for name in ("calls_begin", "call_started", "call_settle", "confirm_sent", "syncable",
                     "close_unsent", "close_unconfirmed"):
            m(ebay_listings, name, getattr(self, name))
        m(sync.db, "pg_conn", self._conn)
        m(sync.inventory, "bulk_update_price_quantity", self._api)

    @contextlib.contextmanager
    def _conn(self, *a, **k):
        yield None

    # 流水
    def calls_begin(self, account, items, step, *, workflow, batch_id):
        ids = []
        for sku, target in items:
            self.calls.append({"id": len(self.calls) + 1, "sku": sku, "step": step,
                               "status": ebay.CALL_PENDING, "target": target, "batch": batch_id,
                               "started": False, "settled_by": None, "basis": None,
                               "error_ids": None, "workflow": workflow})
            ids.append(len(self.calls))
        self.log.append(("begin", [sku for sku, _t in items]))
        return ids

    def call_started(self, ids):
        if self.steal_before_send:
            self.calls[ids[0] - 1].update(status=ebay.CALL_FAILED, settled_by="not_sent")
        n = 0
        for c in self.calls:
            if c["id"] in ids and c["status"] == ebay.CALL_PENDING and not c["started"]:
                c["started"] = True
                n += 1
        self.log.append(("started", n))
        return n

    def call_settle(self, conn, call_id, status, *, settled_by, close_basis, http_status=None,
                    error_ids=None, raw=None, from_status=ebay.CALL_PENDING):
        c = self.calls[call_id - 1]
        if c["status"] != from_status:
            return False
        c.update(status=status, settled_by=settled_by, basis=close_basis, error_ids=error_ids)
        self.log.append(("settle", c["sku"], status))
        return True

    def close_unsent(self, conn, env, account):
        closed = []
        for c in self.calls:
            if c["status"] == ebay.CALL_PENDING and not c["started"]:
                c.update(status=ebay.CALL_FAILED, settled_by="not_sent")
                closed.append((c["sku"], c["step"]))
        return closed

    def close_unconfirmed(self, conn, env, account):
        closed = set()
        for c in self.calls:
            if c["status"] in ebay.CALL_OPEN_STATUSES and c["started"] \
                    and c["step"] == ebay.STEP_PRICE_QTY:
                c.update(status=ebay.CALL_UNCONFIRMED, settled_by="no_response")
                closed.add(c["sku"])
        return sorted(closed)

    # 登记簿
    def confirm_sent(self, conn, sku, price=None, qty=None):
        r = self.rows.get(sku)
        if r is None:
            return False
        if price is not None:
            r["sent_price"] = Decimal(str(price))
        if qty is not None:
            r["sent_qty"] = qty
        r["sent_at"] = datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc)
        self.log.append(("confirm", sku, price, qty))
        return True

    def _unconfirmed(self, sku, field):
        mine = [c for c in self.calls if c["sku"] == sku and c["step"] == ebay.STEP_PRICE_QTY
                and c["started"] and c["settled_by"] != "not_sent" and field in c["target"]]
        return bool(mine) and mine[-1]["status"] != ebay.CALL_SUCCESS

    def syncable(self, conn, env, account):
        out = []
        for r in self.rows.values():
            if r.get("account", "acct_a") != account:
                continue
            row_ = {k: v for k, v in r.items() if k != "account"}
            row_.update(
                in_flight=any(c["sku"] == r["sku"] and c["status"] in ebay.CALL_OPEN_STATUSES
                              for c in self.calls) or r.get("in_flight", False),
                price_unconfirmed=self._unconfirmed(r["sku"], "price"),
                qty_unconfirmed=self._unconfirmed(r["sku"], "qty"),
                revisions=r.get("revisions", 0))
            out.append(row_)
        return out

    # eBay
    def _api(self, account, requests):
        self.log.append(("api", [r["sku"] for r in requests]))
        self.sent_batches.append(requests)
        answer = self.answer.pop(0) if isinstance(self.answer, list) else self.answer
        if callable(answer):
            answer = answer(requests)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def ledger(self):
        return [(c["sku"], c["status"], c["settled_by"]) for c in self.calls]


def decisions(*pairs):
    """(行, 观测) → 要发的 Decision。"""
    return [sync.decide(r, o, BANDS) for r, o in pairs]


def new_out():
    return {"ok": [], "failed": [], "unconfirmed": []}


def push(book, ds, **kw):
    out = new_out()
    sync.push(ACCT, ds, out, workflow="ebay_sync", **kw)
    return out


# ── 提交 ─────────────────────────────────────────────────────────────

def test_the_ledger_is_written_and_marked_sent_before_the_request_goes_out(monkeypatch):
    book = Book(monkeypatch, [row("B0A"), row("B0B")])
    out = push(book, decisions((row("B0A"), obs("B0A", price=12.0)),
                               (row("B0B"), obs("B0B", **OUT_OF_STOCK))))
    assert [e[0] for e in book.log] == ["begin", "started", "api", "settle", "confirm",
                                        "settle", "confirm"]
    assert book.ledger() == [("EB0A", "success", "response"), ("EB0B", "success", "response")]
    assert len({c["batch"] for c in book.calls}) == 1           # 同一批同一个批次号
    assert [c["target"] for c in book.calls] == [{"offer_id": "OB0A", "price": "24.00"},
                                                 {"offer_id": "OB0B", "qty": 0}]
    assert [d.asin for d in out["ok"]] == ["B0A", "B0B"] and not out["failed"]


def test_only_what_ebay_confirmed_reaches_the_registry_and_only_the_field_that_was_sent(monkeypatch):
    book = Book(monkeypatch, [row("B0A"), row("B0B")])
    push(book, decisions((row("B0A"), obs("B0A", price=12.0)),
                         (row("B0B"), obs("B0B", **OUT_OF_STOCK))))
    assert (book.rows["EB0A"]["sent_price"], book.rows["EB0A"]["sent_qty"]) == (Decimal("24.00"), 5)
    assert (book.rows["EB0B"]["sent_price"], book.rows["EB0B"]["sent_qty"]) == (Decimal("20.00"), 0)
    assert ("confirm", "EB0A", "24.00", None) in book.log       # 只改价的那次不碰数量那一格
    assert ("confirm", "EB0B", None, 0) in book.log


def test_an_item_ebay_refuses_is_named_with_ebays_words_and_not_recorded(monkeypatch):
    book = Book(monkeypatch, [row("B0A"), row("B0B")])
    book.answer = lambda rs: [refused(rs[0]), accepted(rs[1])]
    out = push(book, decisions((row("B0A"), obs("B0A", price=12.0)),
                               (row("B0B"), obs("B0B", **OUT_OF_STOCK))))
    assert [d.asin for d in out["ok"]] == ["B0B"]
    (d, why), = out["failed"]
    assert d.asin == "B0A" and why == "被 eBay 拒绝(状态 400,错误码 25709):Invalid value for price."
    assert book.rows["EB0A"]["sent_price"] == Decimal("20.00")  # 登记簿的值不动
    assert book.ledger()[0] == ("EB0A", "failed", "response")
    assert book.calls[0]["error_ids"] == ["25709"]
    assert len(book.sent_batches) == 1                          # 不换接口、不当场重试


def test_an_item_missing_from_the_response_is_unconfirmed_not_assumed(monkeypatch):
    book = Book(monkeypatch, [row("B0A"), row("B0B")])
    book.answer = lambda rs: [accepted(rs[1])]
    out = push(book, decisions((row("B0A"), obs("B0A", price=12.0)),
                               (row("B0B"), obs("B0B", **OUT_OF_STOCK))))
    assert [d.asin for d, _why in out["unconfirmed"]] == ["B0A"]
    assert book.ledger()[0] == ("EB0A", ebay.CALL_UNCONFIRMED, "no_response")
    assert book.rows["EB0A"]["sent_price"] == Decimal("20.00")


def test_an_item_counts_as_accepted_only_if_every_result_for_it_is_200(monkeypatch):
    """一条请求里「商品总量」与「报价」是两处:一处成了、一处没成,不算 eBay 确认收下。"""
    book = Book(monkeypatch, [row("B0A")])
    book.answer = lambda rs: [{"sku": "EB0A", "statusCode": 200},                 # 商品总量
                              {"sku": "EB0A", "offerId": "OB0A", "statusCode": 400,
                               "errors": [{"errorId": 25002, "message": "x"}]}]   # 报价
    out = push(book, decisions((row("B0A"), obs("B0A", **OUT_OF_STOCK))))
    assert not out["ok"] and len(out["failed"]) == 1 and book.rows["EB0A"]["sent_qty"] == 5


def test_a_result_naming_the_offer_confirms_it_with_or_without_the_sku(monkeypatch):
    book = Book(monkeypatch, [row("B0A"), row("B0B")])
    book.answer = lambda rs: [{"offerId": "OB0A", "statusCode": 200},            # 只带 offerId
                              {"sku": "EB0B", "offerId": "OB0B", "statusCode": "200"}]
    out = push(book, decisions((row("B0A"), obs("B0A", price=12.0)),
                               (row("B0B"), obs("B0B", **OUT_OF_STOCK))))
    assert [d.asin for d in out["ok"]] == ["B0A", "B0B"]


def test_an_item_level_result_alone_does_not_confirm_the_offer(monkeypatch):
    """响应里只有「商品总量已更新」(只带 sku、没有 offerId):说明不了报价上的价格和数量
    改没改。不记账,记未确认,下一轮再发。"""
    book = Book(monkeypatch, [row("B0A")])
    book.answer = lambda rs: [{"sku": "EB0A", "statusCode": 200}]
    out = push(book, decisions((row("B0A"), obs("B0A", price=12.0))))
    assert not out["ok"] and not out["failed"]
    (d, why), = out["unconfirmed"]
    assert d.asin == "B0A" and "只有商品一级的结果" in why
    assert book.rows["EB0A"]["sent_price"] == Decimal("20.00")
    assert book.ledger() == [("EB0A", ebay.CALL_UNCONFIRMED, "no_response")]


def test_an_outcome_nobody_can_read_settles_as_unconfirmed_and_stays_out_of_flight(monkeypatch):
    """改价改库存设的是绝对值:结果不明不占着在途等对账,下一轮照目标值再发。"""
    book = Book(monkeypatch, [row("B0A")])
    book.answer = maybe_sent()
    out = push(book, decisions((row("B0A"), obs("B0A", **OUT_OF_STOCK))))
    assert [d.asin for d, _w in out["unconfirmed"]] == ["B0A"] and not out["ok"]
    assert book.ledger() == [("EB0A", ebay.CALL_UNCONFIRMED, "no_response")]
    again, = book.syncable(None, "sandbox", "acct_a")
    assert not again["in_flight"] and again["qty_unconfirmed"] and not again["price_unconfirmed"]
    assert book.rows["EB0A"]["sent_qty"] == 5                   # 登记簿不动


def test_after_an_unconfirmed_send_the_next_run_sends_again_even_if_amazon_went_back(monkeypatch):
    """清零发出去结果不明、其实到了;下一轮亚马逊又有货了,目标值与登记簿相同 ——
    只比差异就永远不会把 eBay 上那个 0 改回来。"""
    book = Book(monkeypatch, [row("B0A")])
    book.answer = [maybe_sent(), lambda rs: [accepted(r) for r in rs]]
    push(book, decisions((row("B0A"), obs("B0A", **OUT_OF_STOCK))))
    state, = book.syncable(None, "sandbox", "acct_a")
    d = sync.decide(state, obs("B0A"), BANDS)                   # 目标 5,登记簿也是 5
    assert (d.qty, d.kinds) == (5, (sync.RESEND,))
    assert [x.asin for x in push(book, [d])["ok"]] == ["B0A"]
    state, = book.syncable(None, "sandbox", "acct_a")
    assert not state["qty_unconfirmed"]                         # 确认过一次,就恢复成只比差异
    assert not sync.decide(state, obs("B0A"), BANDS).sends


def test_a_refused_item_is_also_sent_again_next_run(monkeypatch):
    book = Book(monkeypatch, [row("B0A")])
    book.answer = lambda rs: [refused(rs[0])]
    push(book, decisions((row("B0A"), obs("B0A", price=12.0))))
    state, = book.syncable(None, "sandbox", "acct_a")
    assert state["price_unconfirmed"] and not state["qty_unconfirmed"]


def test_a_request_that_never_left_stops_the_account_and_taints_nothing(monkeypatch):
    book = Book(monkeypatch, [row("B0A")])
    book.answer = not_sent()
    out = new_out()
    with pytest.raises(ebay_submit.AccountStop) as stop:
        sync.push(ACCT, decisions((row("B0A"), obs("B0A", **OUT_OF_STOCK))), out,
                  workflow="ebay_sync")
    assert isinstance(stop.value.__cause__, _client.EbayTransportError)
    assert book.ledger() == [("EB0A", "failed", "not_sent")]
    state, = book.syncable(None, "sandbox", "acct_a")
    assert not state["qty_unconfirmed"] and not state["in_flight"]      # 没到 eBay,什么都没动


@pytest.mark.parametrize("err,settled_by", [
    (_client.EbayAccountDeadError("acct_a", "invalid_grant"), "response"),
    (_client.EbayRateLimited(429, [], "", "x"), "response"),
    (_client.EbayQuotaError("今天到上限"), "not_sent"),          # 被本仓的配额计数拦下:没出去
])
def test_an_account_level_problem_stops_the_account(monkeypatch, err, settled_by):
    book = Book(monkeypatch, [row("B0A"), row("B0B")])
    book.answer = err
    with pytest.raises(ebay_submit.AccountStop):
        sync.push(ACCT, decisions((row("B0A"), obs("B0A", **OUT_OF_STOCK)),
                                  (row("B0B"), obs("B0B", **OUT_OF_STOCK))), new_out(),
                  workflow="ebay_sync", batch_size=1)
    assert book.ledger() == [("EB0A", "failed", settled_by)]    # 第二批没有再发
    assert len(book.sent_batches) == 1


def test_a_batch_ebay_turned_away_at_account_level_is_reported_not_dropped(monkeypatch):
    """限流、授权失效:请求到了 eBay 被整批挡回。这一批算试过了(已经记进修订次数),
    要出现在结果里;没到 eBay 的(连不上、本仓配额拦下)不算试过。"""
    book = Book(monkeypatch, [row("B0A")])
    book.answer = _client.EbayRateLimited(429, [], "", "acct_a POST /bulk_update_price_quantity")
    out = new_out()
    with pytest.raises(ebay_submit.AccountStop):
        sync.push(ACCT, decisions((row("B0A"), obs("B0A", **OUT_OF_STOCK))), out,
                  workflow="ebay_sync")
    (d, why), = out["failed"]
    assert d.asin == "B0A" and "整批被 eBay 拒绝" in why and "429" in why
    for unsent in (not_sent(), _client.EbayQuotaError("今天到上限")):
        book = Book(monkeypatch, [row("B0A")])
        book.answer = unsent
        out = new_out()
        with pytest.raises(ebay_submit.AccountStop):
            sync.push(ACCT, decisions((row("B0A"), obs("B0A", **OUT_OF_STOCK))), out,
                      workflow="ebay_sync")
        assert out == new_out()


@pytest.mark.parametrize("answer,bucket", [
    (maybe_sent(), "unconfirmed"),
    (api_error(400, 25002), "failed"),
    (_client.EbayRateLimited(429, [], "", "acct_a POST /x"), "failed"),
])
def test_a_batch_that_reached_ebay_stays_in_the_results_even_if_booking_it_fails(
        monkeypatch, answer, bucket):
    """整批一级的结果(不明、被拒)落账那一下若数据库出错,这一批不许从摘要里消失 ——
    它到过 eBay,不是「没发出去」。"""
    book = Book(monkeypatch, [row("B0A")])
    book.answer = answer

    def down(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(ebay_listings, "call_settle", down)
    out = new_out()
    with pytest.raises(RuntimeError, match="db down"):
        sync.push(ACCT, decisions((row("B0A"), obs("B0A", **OUT_OF_STOCK))), out,
                  workflow="ebay_sync")
    assert [d.asin for d, _why in out[bucket]] == ["B0A"]


def test_nothing_is_reported_confirmed_if_the_bookkeeping_transaction_fails(monkeypatch):
    """落定与记登记簿在一个事务里。中途数据库出错会整批回滚 —— 此前几条不许已经报成「确认」。"""
    book = Book(monkeypatch, [row("B0A"), row("B0B")])
    real = book.confirm_sent

    def flaky(conn, sku, price=None, qty=None):
        if sku == "EB0B":
            raise RuntimeError("数据库连接断了")
        return real(conn, sku, price, qty)

    monkeypatch.setattr(ebay_listings, "confirm_sent", flaky)
    out = new_out()
    with pytest.raises(RuntimeError, match="数据库连接断了"):
        sync.push(ACCT, decisions((row("B0A"), obs("B0A", price=12.0)),
                                  (row("B0B"), obs("B0B", **OUT_OF_STOCK))), out,
                  workflow="ebay_sync")
    assert out["ok"] == [] and out["failed"] == []
    assert [d.asin for d, _why in out["unconfirmed"]] == ["B0A", "B0B"]
    assert all("没能记账" in why for _d, why in out["unconfirmed"])


def test_a_batch_ebay_rejects_as_a_whole_is_named_and_never_split_or_resent(monkeypatch):
    """写操作永不自动兜底:整批被拒就整批点名,不拆成单条、不换接口再试。"""
    book = Book(monkeypatch, [row("B0A"), row("B0B")])
    book.answer = api_error(400, 25002)
    out = push(book, decisions((row("B0A"), obs("B0A", price=12.0)),
                               (row("B0B"), obs("B0B", **OUT_OF_STOCK))))
    assert len(book.sent_batches) == 1 and not out["ok"]
    assert [d.asin for d, _w in out["failed"]] == ["B0A", "B0B"]
    assert all("整批被 eBay 拒绝" in why and "25002" in why for _d, why in out["failed"])
    assert book.ledger() == [("EB0A", "failed", "response"), ("EB0B", "failed", "response")]


def test_the_sync_service_calls_exactly_one_ebay_write_endpoint():
    """不换接口重试、也没有任何下架或删除的出口(设计 §十 第 4、9 条)。"""
    tree = ast.parse(inspect.getsource(sync))
    used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
            and isinstance(n.value, ast.Name) and n.value.id == "inventory"}
    assert used == {"bulk_update_price_quantity"}
    from api.ebay import inventory
    names = {n for n in dir(inventory) if not n.startswith("_")}
    assert not {n for n in names if re.search(r"delete|withdraw|end_|remove", n)}


def test_batches_hold_at_most_the_registered_size_and_the_size_can_be_lowered(monkeypatch):
    rows = [row(f"B0{i:02d}") for i in range(ebay.BULK_MAX + 3)]
    ds = decisions(*[(r, obs(r["asin"], **OUT_OF_STOCK)) for r in rows])
    book = Book(monkeypatch, rows)
    assert len(push(book, ds)["ok"]) == len(rows)
    assert [len(b) for b in book.sent_batches] == [ebay.BULK_MAX, 3]
    book = Book(monkeypatch, rows[:3])
    push(book, ds[:3], batch_size=1)
    assert [len(b) for b in book.sent_batches] == [1, 1, 1]
    for bad in (0, ebay.BULK_MAX + 1):
        with pytest.raises(ValueError):
            sync.push(ACCT, ds, new_out(), workflow="ebay_sync", batch_size=bad)


def test_a_run_of_failed_batches_stops_the_account(monkeypatch):
    rows = [row(f"B0{i}") for i in range(6)]
    ds = decisions(*[(r, obs(r["asin"], **OUT_OF_STOCK)) for r in rows])
    book = Book(monkeypatch, rows)
    book.answer = maybe_sent()
    out = new_out()
    with pytest.raises(ebay_submit.AccountStop, match="连续 3 批"):
        sync.push(ACCT, ds, out, workflow="ebay_sync", batch_size=1)
    assert len(book.sent_batches) == ebay.UNKNOWN_STREAK_STOP   # 后面三条没再发
    assert len(out["unconfirmed"]) == 3                         # 前面的结果没丢


def test_one_good_batch_resets_the_streak(monkeypatch):
    rows = [row(f"B0{i}") for i in range(5)]
    ds = decisions(*[(r, obs(r["asin"], **OUT_OF_STOCK)) for r in rows])
    book = Book(monkeypatch, rows)
    ok = lambda rs: [accepted(r) for r in rs]                   # noqa: E731
    book.answer = [maybe_sent(), maybe_sent(), ok, maybe_sent(), maybe_sent()]
    out = push(book, ds, batch_size=1)
    assert len(book.sent_batches) == 5 and len(out["ok"]) == 1


def test_a_ledger_row_closed_by_someone_else_before_sending_means_the_batch_is_not_sent(monkeypatch):
    """账上写着没发出,就必须真的没发出。"""
    book = Book(monkeypatch, [row("B0A"), row("B0B")])
    book.steal_before_send = True
    out = push(book, decisions((row("B0A"), obs("B0A", price=12.0)),
                               (row("B0B"), obs("B0B", **OUT_OF_STOCK))))
    assert book.sent_batches == [] and not out["ok"] and len(out["failed"]) == 2
    assert {c["settled_by"] for c in book.calls} == {"not_sent"}
    assert all(not r["price_unconfirmed"] and not r["qty_unconfirmed"]
               for r in book.syncable(None, "sandbox", "acct_a"))


# ── 工作流 ───────────────────────────────────────────────────────────

class World(Book):
    """假登记簿 + 假流水 + 假 eBay(Book),再加可控的账号、定价、观测、采集和一张假表格。"""

    def __init__(self, monkeypatch, rows=(), accounts=None, sheet_rows=()):
        super().__init__(monkeypatch, rows)
        self.accounts = accounts if accounts is not None else [dict(ACCT)]
        self.skipped, self.note = {}, ""
        self.bands = {a["name"]: BANDS for a in self.accounts}
        self.band_problems = {}
        self.obs = {r["asin"]: obs(r["asin"]) for r in rows}
        self.refresh_calls: list[dict] = []
        self.refresh_error = None
        self.sheet = FakeSheet(monkeypatch, rows=sheet_rows)
        m = monkeypatch.setattr
        m(wf.db, "pg_conn", self._conn)
        m(wf.ebay, "env", lambda: "sandbox")
        m(wf.ebay_accounts, "load_accounts", self._load_accounts)
        m(wf.ebay_pricing, "load_bands", lambda: (self.bands, self.band_problems))
        m(wf.ebay_source, "observations", lambda asins: {a: self.obs[a] for a in asins
                                                         if a in self.obs})
        m(wf.ebay_refresh, "refresh", self._refresh)
        m(ebay_listings, "for_asins", self._for_asins)
        m(ebay_listings, "in_flight_skus", lambda conn, env, account: [])

    def _load_accounts(self, names=None):
        ready = [a for a in self.accounts if names is None or a["name"] in names]
        skipped = dict(self.skipped)
        for n in names or []:
            if n not in {a["name"] for a in ready}:
                skipped.setdefault(n, "账号表里没有这个账号")
        return ready, skipped, self.note

    def _refresh(self, asins, *, execute, wait_minutes, who):
        self.log.append(("refresh", len(asins)))
        self.refresh_calls.append({"asins": list(asins), "execute": execute,
                                   "wait_minutes": wait_minutes, "who": who})
        if self.refresh_error is not None:
            raise self.refresh_error
        return [f"采集:本轮要看的 {len(asins)} 个 ASIN"]

    def _for_asins(self, conn, env, asins):
        return {r["asin"]: {"sku": r["sku"], "account": r.get("account", "acct_a"),
                            "asin": r["asin"], "category_id": "63861",
                            "status": ebay.LISTING_PUBLISHED, "listing_id": r["listing_id"],
                            "sent_price": r["sent_price"], "sent_qty": r["sent_qty"],
                            "sent_at": r["sent_at"], "published_at": WHEN, "last_error": None}
                for r in self.rows.values() if r["asin"] in asins}

    def writes(self):
        return [e for e in self.log if e[0] in ("begin", "started", "api", "settle", "confirm")]


def three_cases(monkeypatch, **kw):
    """改价、清零、回补各一例,外加一条不用动的、一条观测过旧的。"""
    w = World(monkeypatch, [row("B0PRICE"), row("B0ZERO"), row("B0BACK", sent_qty=0),
                            row("B0SAME"), row("B0OLD")], **kw)
    w.obs.update({"B0PRICE": obs("B0PRICE", price=12.0),
                  "B0ZERO": obs("B0ZERO", **OUT_OF_STOCK),
                  "B0OLD": obs("B0OLD", fresh=False, **OUT_OF_STOCK)})
    return w


@pytest.mark.parametrize("params,match", [
    ({"account": " "}, "参数 account 是空的"),
    ({"limit": "0"}, "limit 要是不小于 1 的整数"),
    ({"limit": "abc"}, "limit 要是"),
    ({"batch": "26"}, "batch 要是 1~25 的整数"),
    ({"batch": "0"}, "batch 要是 1~25 的整数"),
    ({"gap_wait": "-1"}, "gap_wait 要是不小于 0 的整数"),
    ({"gap_wait": ""}, "参数 gap_wait 是空的"),
])
def test_bad_parameters_refuse_instead_of_degrading(monkeypatch, params, match):
    w = three_cases(monkeypatch)
    with pytest.raises(RuntimeError, match=match):
        wf.run(params)
    assert w.writes() == [] and w.refresh_calls == []


def test_one_reprice_one_zero_and_one_restock_end_to_end(monkeypatch):
    """设计 §十二 第 5 步:改价、清零、回补各一例。"""
    w = three_cases(monkeypatch, sheet_rows=[{"店铺": "acct_a", "ASIN": a, "是否上架": "Yes"}
                                            for a in ("B0PRICE", "B0ZERO", "B0BACK", "B0OLD")])
    text = wf.run({})
    assert [r["sku"] for r in w.sent_batches[0]] == ["EB0ZERO", "EB0PRICE", "EB0BACK"]   # 清零最先
    got = {s: (float(r["sent_price"]), r["sent_qty"]) for s, r in w.rows.items()}
    assert got == {"EB0PRICE": (24.0, 5), "EB0ZERO": (20.0, 0), "EB0BACK": (20.0, 5),
                   "EB0SAME": (20.0, 5), "EB0OLD": (20.0, 5)}
    first = text.splitlines()[0]
    assert first == "eBay 同步 | sandbox:清零 1、改价 1、回补 1、重发 0;观测过旧等没动 1 条"
    assert "acct_a:已发布 5 条;清零 1、改价 1、回补 1、重发 0;不用动 1;观测过旧等没动 1;" \
           "失败 0;未确认 0" in text
    assert "清零:B0ZERO(EB0ZERO):数量 5 → 0(亚马逊货源现在不能卖" in text
    assert "改价:B0PRICE(EB0PRICE):价 20.00 → 24.00" in text
    assert "回补:B0BACK(EB0BACK):数量 0 → 5" in text
    assert f"没动 1 条:{sync.SKIP_STALE}(如 B0OLD)" in text
    # 表格:eBay 确认收下的值与时刻
    cells = {r["ASIN"]: r for r in (w.sheet.row(n) for n in range(2, 6))}
    assert (cells["B0PRICE"]["eBay价格"], cells["B0PRICE"]["eBay数量"]) == ("24.00", "5")
    assert (cells["B0ZERO"]["eBay数量"], cells["B0ZERO"]["是否上架"]) == ("0", "Yes")    # 清零不是下架
    assert cells["B0BACK"]["eBay数量"] == "5"
    assert cells["B0ZERO"]["最近同步时间"] == "2026-12-15 12:00"
    assert cells["B0OLD"]["最近同步时间"] == "2026-12-10 11:00"       # 没动的行,时间不变


def test_a_second_run_with_nothing_changed_sends_nothing(monkeypatch):
    w = three_cases(monkeypatch)
    wf.run({})
    w.log.clear()
    text = wf.run({})
    assert w.writes() == []
    assert text.splitlines()[0].startswith("eBay 同步 | sandbox:清零 0、改价 0、回补 0、重发 0")


def test_dry_run_writes_nothing_anywhere_and_says_what_it_would_do(monkeypatch):
    w = three_cases(monkeypatch, sheet_rows=[{"店铺": "acct_a", "ASIN": "B0PRICE"}])
    text = wf.run({"dry_run": True})
    assert w.writes() == [] and w.calls == [] and w.sheet.writes == []
    assert w.refresh_calls[0]["execute"] is False
    assert text.splitlines()[0] == ("eBay 同步 | [空跑] sandbox:将清零 1、将改价 1、将回补 1、"
                                   "将重发 0;观测过旧等没动 1 条(不写库、不调 eBay、不写表、不推采集)")
    assert "已发布 5 条;将清零 1、将改价 1、将回补 1、将重发 0;不用动 1;观测过旧等没动 1" in text
    for sample in ("将清零:B0ZERO(EB0ZERO):数量 5 → 0", "将改价:B0PRICE(EB0PRICE):价 20.00 → 24.00",
                   "将回补:B0BACK(EB0BACK):数量 0 → 5", "(如 B0OLD)"):
        assert sample in text


def test_dry_run_does_not_settle_leftovers_but_says_the_real_run_will(monkeypatch):
    w = World(monkeypatch, [row("B0A", in_flight=True)])
    closed = []
    monkeypatch.setattr(ebay_listings, "close_unsent", lambda *a: closed.append("unsent") or [])
    monkeypatch.setattr(ebay_listings, "close_unconfirmed", lambda *a: closed.append("un") or [])
    text = wf.run({"dry_run": True})
    assert closed == [] and "1 条有未落定的调用,没碰(空跑不收口" in text
    assert w.refresh_calls[0]["asins"] == []                    # 在途的不看,也不为它推采集


def test_leftovers_from_an_interrupted_run_are_closed_first_and_sent_again(monkeypatch):
    """上一轮改价改库存发出后进程断了:先落成未确认,这一轮照目标值再发。"""
    w = World(monkeypatch, [row("B0A")])
    w.calls.append({"id": 1, "sku": "EB0A", "step": ebay.STEP_PRICE_QTY,
                    "status": ebay.CALL_PENDING, "target": {"offer_id": "OB0A", "qty": 0},
                    "batch": "old", "started": True, "settled_by": None, "basis": None,
                    "error_ids": None, "workflow": "ebay_sync"})
    text = wf.run({})
    assert w.calls[0]["status"] == ebay.CALL_UNCONFIRMED
    assert w.sent_batches == [[{"sku": "EB0A", "shipToLocationAvailability": {"quantity": 5},
                                "offers": [{"offerId": "OB0A", "availableQuantity": 5}]}]]
    assert "1 条上次改价改库存发出后没落定,已记成未确认,本轮照目标值再发" in text
    assert "重发:B0A(EB0A):数量 5 → 5" in text


def test_scraping_is_pushed_first_for_the_listings_about_to_be_judged(monkeypatch):
    w = three_cases(monkeypatch)
    wf.run({"gap_wait": "0"})
    assert w.refresh_calls == [{"asins": ["B0PRICE", "B0ZERO", "B0BACK", "B0SAME", "B0OLD"],
                                "execute": True, "wait_minutes": 0, "who": "ebay_sync"}]
    assert w.log[0] == ("refresh", 5)                           # 在任何提交之前
    w2 = three_cases(monkeypatch)
    wf.run({})
    assert w2.refresh_calls[0]["wait_minutes"] == ebay.SCRAPE_WAIT_MINUTES


def test_a_failed_scrape_push_is_reported_and_does_not_block_the_sync(monkeypatch):
    w = three_cases(monkeypatch)
    w.refresh_error = RuntimeError("采集服务连不上")
    text = wf.run({})
    assert "⚠ 采集:这一步出错了(RuntimeError:采集服务连不上),没刷到的按现有数据处理" in text
    assert len(w.sent_batches) == 1


def test_a_limit_caps_what_each_account_sends_and_says_what_is_left(monkeypatch):
    w = three_cases(monkeypatch)
    text = wf.run({"limit": "1"})
    assert [r["sku"] for b in w.sent_batches for r in b] == ["EB0ZERO"]
    assert "还有 2 条要改的本轮没轮到(limit)" in text


def test_the_batch_size_parameter_reaches_the_submit_step(monkeypatch):
    w = three_cases(monkeypatch)
    wf.run({"batch": "1"})
    assert [len(b) for b in w.sent_batches] == [1, 1, 1]


def test_failed_and_unconfirmed_items_are_named_on_the_first_line_and_in_detail(monkeypatch):
    w = three_cases(monkeypatch)
    w.answer = lambda rs: [refused(rs[0]), accepted(rs[1])]     # 第三条响应里没有
    text = wf.run({})
    assert text.splitlines()[0] == ("eBay 同步 | sandbox:清零 0、改价 1、回补 0、重发 0;失败 1 条;"
                                   "未确认 1 条;观测过旧等没动 1 条")
    assert "⚠ 失败:B0ZERO(EB0ZERO):数量 5 → 0" in text and "Invalid value for price." in text
    assert "⚠ 未确认(下一轮照目标值再发):B0BACK(EB0BACK):数量 0 → 5 —— eBay 的响应里没有这一条的结果" in text
    assert w.rows["EB0ZERO"]["sent_qty"] == 5 and w.rows["EB0BACK"]["sent_qty"] == 0


def test_a_rejected_audit_is_zeroed_and_called_out(monkeypatch):
    w = World(monkeypatch, [row("B0BAD")])
    w.obs["B0BAD"] = obs("B0BAD", audit_status=ebay.AUDIT_REJECTED)
    text = wf.run({})
    assert w.rows["EB0BAD"]["sent_qty"] == 0
    assert "其中 1 条清零是因为产品审核已否决" in text and "数量 5 → 0(审核已否决)" in text


def test_an_account_without_usable_pricing_still_syncs_quantity_and_names_the_gap(monkeypatch):
    w = three_cases(monkeypatch)
    w.bands, w.band_problems = {}, {"acct_a": "区间不相接:一个止于 20,下一个起于 25"}
    text = wf.run({})
    assert [r["sku"] for r in w.sent_batches[0]] == ["EB0ZERO", "EB0BACK"]      # 数量照改
    assert all("price" not in r["offers"][0] for r in w.sent_batches[0])        # 价格不动
    assert "⚠ 定价表 acct_a:区间不相接" in text
    assert "⚠ 在售但价格没更新 3 条:这个账号没有可用的定价配置" in text


def test_a_listing_at_the_revision_cap_is_not_sent_and_is_named(monkeypatch):
    w = World(monkeypatch, [row("B0HOT", revisions=ebay.REVISE_PER_DAY_CAP)])
    w.obs["B0HOT"] = obs("B0HOT", **OUT_OF_STOCK)
    text = wf.run({})
    assert w.sent_batches == []
    assert "1 条最近 24 小时已改满 200 次(eBay 每天最多 250 次),没发(如 B0HOT)" in text


def test_only_the_named_account_is_touched(monkeypatch):
    rows = [row("B0A"), {**row("B0B"), "account": "acct_b"}]
    w = World(monkeypatch, rows, accounts=[dict(ACCT), {**ACCT, "name": "acct_b"}])
    w.obs = {a: obs(a, **OUT_OF_STOCK) for a in ("B0A", "B0B")}
    wf.run({"account": "acct_b"})
    assert [r["sku"] for b in w.sent_batches for r in b] == ["EB0B"]


def test_a_named_account_that_cannot_be_used_fails_loudly_and_none_at_all_does_nothing(monkeypatch):
    w = World(monkeypatch, [row("B0A")], accounts=[])
    w.skipped = {"acct_x": "没勾启用"}
    with pytest.raises(RuntimeError, match="没有能用的账号"):
        wf.run({"account": "acct_x"})
    text = wf.run({})
    assert "没有能用的账号,什么都没做" in text and "acct_x:没勾启用" in text
    assert w.writes() == []


def test_an_account_whose_request_never_left_is_retried_once_at_the_end(monkeypatch):
    rows = [row("B0A"), {**row("B0B"), "account": "acct_b"}]
    w = World(monkeypatch, rows, accounts=[dict(ACCT), {**ACCT, "name": "acct_b"}])
    w.obs = {a: obs(a, **OUT_OF_STOCK) for a in ("B0A", "B0B")}
    ok = lambda rs: [accepted(r) for r in rs]                   # noqa: E731
    w.answer = [not_sent(), ok, ok]
    text = wf.run({})
    assert [b[0]["sku"] for b in w.sent_batches] == ["EB0A", "EB0B", "EB0A"]    # 先跑完别的,再补试
    assert w.rows["EB0A"]["sent_qty"] == 0 and "⚠ 补试过一遍的账号:acct_a" in text
    assert "中止" not in text.splitlines()[0]


def test_a_second_failure_on_the_retry_pass_is_final_and_named_first(monkeypatch):
    w = World(monkeypatch, [row("B0A")])
    w.obs["B0A"] = obs("B0A", **OUT_OF_STOCK)
    w.answer = [not_sent(), not_sent()]
    text = wf.run({})
    assert len(w.sent_batches) == 2
    assert text.splitlines()[0].startswith("eBay 同步 | sandbox:中止 1 个账号(acct_a)")
    assert "⚠ 本轮中止:网络未达:" in text
    assert "⚠ 1 条要改的没发出去(账号中途停下),下一轮再发(如 B0A)" in text


def test_the_retry_pass_only_sends_what_never_went_out(monkeypatch):
    """第一遍:A 被 eBay 拒绝,B 没发出去(连不上)。补试只发 B —— 重新算一遍计划的话,
    A 上次没得到确认,会在同一轮里被再发一次(不当场重试),还会在摘要里出现两回。"""
    w = World(monkeypatch, [row("B0A"), row("B0B")])
    w.obs = {a: obs(a, **OUT_OF_STOCK) for a in ("B0A", "B0B")}
    w.answer = [lambda rs: [refused(rs[0])], not_sent(), lambda rs: [accepted(r) for r in rs]]
    text = wf.run({"batch": "1"})
    assert [b[0]["sku"] for b in w.sent_batches] == ["EB0A", "EB0B", "EB0B"]
    assert "失败 1 条" in text.splitlines()[0] and text.count("⚠ 失败:B0A(EB0A)") == 1
    assert (w.rows["EB0A"]["sent_qty"], w.rows["EB0B"]["sent_qty"]) == (5, 0)


def test_the_retry_pass_does_not_get_a_fresh_limit_or_a_fresh_plan(monkeypatch):
    """limit=2:A 成了,B 没发出去。补试只补 B,不会顺手把第三条也发了;「不用动」的条数
    也还是第一遍算的,不把刚改完的 A 算进去。"""
    w = World(monkeypatch, [row("B0A"), row("B0B"), row("B0C"), row("B0SAME")])
    w.obs = {**{a: obs(a, **OUT_OF_STOCK) for a in ("B0A", "B0B", "B0C")},
             "B0SAME": obs("B0SAME")}
    ok = lambda rs: [accepted(r) for r in rs]                   # noqa: E731
    w.answer = [ok, not_sent(), ok]
    text = wf.run({"batch": "1", "limit": "2"})
    assert [b[0]["sku"] for b in w.sent_batches] == ["EB0A", "EB0B", "EB0B"]
    assert w.rows["EB0C"]["sent_qty"] == 5
    assert "清零 2、改价 0、回补 0、重发 0;不用动 1;" in text
    assert "还有 1 条要改的本轮没轮到(limit)" in text


def test_a_rate_limited_batch_shows_up_in_the_summary(monkeypatch):
    w = World(monkeypatch, [row("B0A"), row("B0B")])
    w.obs = {a: obs(a, **OUT_OF_STOCK) for a in ("B0A", "B0B")}
    w.answer = [_client.EbayRateLimited(429, [], "", "acct_a POST /x")]
    text = wf.run({"batch": "1"})
    assert len(w.sent_batches) == 1                             # 限流不补试
    assert "失败 1 条" in text.splitlines()[0]
    assert "⚠ 失败:B0A(EB0A):数量 5 → 0" in text and "整批被 eBay 拒绝" in text
    assert "⚠ 1 条要改的没发出去(账号中途停下),下一轮再发(如 B0B)" in text


def test_an_unreadable_pricing_table_never_blocks_zeroing(monkeypatch):
    """定价表读不到:价格一律不动(保留旧值并点名),数量照改。"""
    w = three_cases(monkeypatch)

    def boom():
        raise RuntimeError("飞书 500")

    monkeypatch.setattr(wf.ebay_pricing, "load_bands", boom)
    text = wf.run({})
    assert [r["sku"] for r in w.sent_batches[0]] == ["EB0ZERO", "EB0BACK"]
    assert all("price" not in r["offers"][0] for r in w.sent_batches[0])
    assert "定价表没读到、价格没动" in text.splitlines()[0]
    assert "⚠ 定价表没读到(RuntimeError:飞书 500):本轮所有账号的**价格不动**,数量照改" in text
    assert "⚠ 在售但价格没更新 3 条:定价表这一轮没读到" in text
    assert w.rows["EB0PRICE"]["sent_price"] == Decimal("20.00")


def test_an_account_level_refusal_is_not_retried(monkeypatch):
    w = World(monkeypatch, [row("B0A")])
    w.obs["B0A"] = obs("B0A", **OUT_OF_STOCK)
    w.answer = [_client.EbayAccountDeadError("acct_a", "invalid_grant")]
    text = wf.run({})
    assert len(w.sent_batches) == 1 and "⚠ 本轮中止:凭证失效:" in text


def test_an_unexpected_error_in_one_account_spares_the_others_and_fails_the_run(monkeypatch):
    rows = [row("B0A"), {**row("B0B"), "account": "acct_b"}]
    w = World(monkeypatch, rows, accounts=[dict(ACCT), {**ACCT, "name": "acct_b"}])
    w.obs = {a: obs(a, **OUT_OF_STOCK) for a in ("B0A", "B0B")}
    real = sync.plan

    def boom(rows_, observations, bands, limit=None):
        if rows_ and rows_[0]["asin"] == "B0A":
            raise KeyError("想不到的错")
        return real(rows_, observations, bands, limit)

    monkeypatch.setattr(wf.ebay_sync, "plan", boom)
    with pytest.raises(RuntimeError) as e:
        wf.run({})
    assert "出错 1 个账号(acct_a)" in str(e.value).splitlines()[0]
    assert w.rows["EB0B"]["sent_qty"] == 0                      # 另一个账号照常同步


def test_a_failed_write_back_is_reported_but_does_not_undo_the_sync(monkeypatch):
    w = three_cases(monkeypatch, sheet_rows=[{"店铺": "acct_a", "ASIN": "B0ZERO"}])
    w.sheet.fail_writes = RuntimeError("飞书 500")
    text = wf.run({})
    assert w.rows["EB0ZERO"]["sent_qty"] == 0
    assert "表格没回写" in text.splitlines()[0] and "⚠ 上架表没回写成功(RuntimeError:飞书 500" in text


def test_listings_are_selected_from_the_registry_not_from_the_sheet(monkeypatch):
    """从表上删了行的刊登照样同步:它还挂在 eBay 上卖。"""
    w = World(monkeypatch, [row("B0GONE")], sheet_rows=[])
    w.obs["B0GONE"] = obs("B0GONE", **OUT_OF_STOCK)
    wf.run({})
    assert w.rows["EB0GONE"]["sent_qty"] == 0
    assert "ebay_sheet.read_rows" not in inspect.getsource(wf._rows)


def test_the_sync_is_manual_only_and_marked_dangerous():
    """设计 D14:同步频率跑通后再定,本 PR 不进调度表。"""
    assert wf.DANGEROUS is True
    assert "ebay_sync" not in json.dumps([str(j) for j in schedule.JOBS], ensure_ascii=False)


# ── 对账:改价改库存不反查 ───────────────────────────────────────────

def test_reconcile_does_not_look_up_a_price_quantity_call_it_marks_it_for_resending(monkeypatch):
    calls = [{"id": 1, "env": "sandbox", "account": "acct_a", "sku": "EB0A",
              "step": ebay.STEP_PRICE_QTY, "status": ebay.CALL_PENDING,
              "target": {"qty": 0}, "post_started_at": WHEN, "created_at": WHEN}]
    closed = []
    m = monkeypatch.setattr
    m(ebay_listings, "open_calls", lambda conn, env, account=None: [dict(c) for c in calls])
    m(ebay_listings, "get", lambda conn, sku: {"sku": sku, "status": ebay.LISTING_PUBLISHED})
    m(ebay_listings, "close_unconfirmed", lambda conn, env, account: closed.append(account) or ["EB0A"])
    m(ebay_listings, "close_unsent", lambda *a: pytest.fail("没有没发出的"))
    m(ebay_listings, "call_settle", lambda *a, **k: pytest.fail("改价改库存不逐条落 no_verdict"))
    m(ebay_submit.db, "pg_conn", contextlib.nullcontext)
    for name in ("get_inventory_item", "get_offers", "get_offer"):
        m(ebay_submit.inventory, name, lambda *a, **k: pytest.fail("不该去 eBay 反查"))
    out = ebay_submit.reconcile(ACCT)
    assert closed == ["acct_a"]
    assert (out["resend"], out["unreadable"], out["reached"], out["not_reached"]) == (1, 0, 0, 0)
    assert "不反查,下一轮 ebay_sync 照目标值再发" in out["rows"][0]
    closed.clear()
    assert ebay_submit.reconcile(ACCT, write=False)["resend"] == 1 and closed == []     # 空跑不落


def test_the_reconcile_summary_counts_the_resend_bucket(monkeypatch):
    m = monkeypatch.setattr
    m(rc.ebay, "env", lambda: "sandbox")
    m(rc.ebay_accounts, "load_accounts", lambda names=None: ([dict(ACCT)], {}, ""))
    m(rc.ebay_submit, "reconcile", lambda a, write=True: {
        "reached": 0, "not_reached": 0, "unreadable": 0, "not_sent": 0, "resend": 2,
        "rows": ["EB0A price_qty:…"]})
    m(rc.ebay_sheet, "read_rows", lambda: [])
    m(rc.ebay_sheet, "project", lambda conn, env, rows: 0)
    m(rc.db, "pg_conn", contextlib.nullcontext)
    text = rc.run({})
    assert "改价改库存未确认(下轮同步再发)" in text and "没有未落定的提交" not in text


# ── 沙箱 PG:真表上的选行、记账、收口 ───────────────────────────────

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
def pg(monkeypatch):
    """真表里放三条已发布的刊登(独立环境名隔离);eBay 是假的。用完删掉。"""
    import psycopg
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    env = f"t_{uuid.uuid4().hex[:10]}"
    tag = uuid.uuid4().hex[:6].upper()
    account = {**ACCT, "name": "acct_pg", "env": env}
    skus = [f"E{tag}SYNC{i}" for i in range(3)]
    asins = [f"B0{tag}{i}" for i in range(3)]
    with psycopg.connect(_DSN) as c:
        for sku, asin in zip(skus, asins):
            c.execute(f"INSERT INTO {ebay.LISTINGS_TABLE} (sku, env, account, marketplace_id, "
                      "asin, category_id, status, offer_id, listing_id, sent_price, sent_qty, "
                      "sent_at, published_at) VALUES (%s, %s, 'acct_pg', 'EBAY_US', %s, '63861', "
                      "'published', %s, %s, 20.00, 5, now() - interval '2 days', "
                      "now() - interval '3 days')", (sku, env, asin, f"O{sku}", f"L{sku}"))
    api = {"batches": [], "answer": lambda rs: [accepted(r) for r in rs]}

    def bulk(acc, requests):
        api["batches"].append(requests)
        answer = api["answer"](requests) if callable(api["answer"]) else api["answer"]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(sync.inventory, "bulk_update_price_quantity", bulk)
    yield {"env": env, "account": account, "skus": skus, "asins": asins, "api": api}
    with psycopg.connect(_DSN) as c:
        for table in (ebay.CALLS_TABLE, ebay.LISTINGS_TABLE):
            c.execute(f"DELETE FROM {table} WHERE env = %s", (env,))


def _syncable(pg):
    import psycopg
    with psycopg.connect(_DSN) as c:
        return ebay_listings.syncable(c, pg["env"], "acct_pg")


def _decide_all(pg, observations):
    rows = _syncable(pg)
    return sync.plan(rows, {r["asin"]: observations[i] for i, r in enumerate(rows)}, BANDS)


@needs_pg
def test_pg_published_rows_come_back_in_publish_order_with_a_clean_slate(pg):
    rows = _syncable(pg)
    assert [r["sku"] for r in rows] == pg["skus"]
    assert all(not r["in_flight"] and not r["price_unconfirmed"] and not r["qty_unconfirmed"]
               and r["revisions"] == 0 for r in rows)
    assert (float(rows[0]["sent_price"]), rows[0]["sent_qty"], rows[0]["offer_id"]) == \
        (20.0, 5, f"O{pg['skus'][0]}")


@needs_pg
def test_pg_a_confirmed_sync_books_the_ledger_and_only_the_sent_fields(pg):
    a0, a1, a2 = pg["asins"]
    p = _decide_all(pg, [obs(a0, price=12.0), obs(a1, **OUT_OF_STOCK), obs(a2)])
    out = new_out()
    sync.push(pg["account"], p["send"], out, workflow="ebay_sync")
    assert len(out["ok"]) == 2 and len(pg["api"]["batches"]) == 1
    got = _db(f"SELECT sku, sent_price::float, sent_qty, sent_at > now() - interval '1 minute' "
              f"FROM {ebay.LISTINGS_TABLE} WHERE env = %s ORDER BY sku", pg["env"])
    assert got == [(pg["skus"][0], 24.0, 5, True), (pg["skus"][1], 20.0, 0, True),
                   (pg["skus"][2], 20.0, 5, False)]             # 没动的那条,时刻不变
    calls = _db(f"SELECT sku, step, status, settled_by, target, post_started_at IS NOT NULL, "
                f"batch_id FROM {ebay.CALLS_TABLE} WHERE env = %s ORDER BY sku", pg["env"])
    assert [c[:4] for c in calls] == [
        (pg["skus"][0], "price_qty", "success", "response"),
        (pg["skus"][1], "price_qty", "success", "response")]
    assert calls[0][4] == {"offer_id": f"O{pg['skus'][0]}", "price": "24.00"}
    assert calls[1][4] == {"offer_id": f"O{pg['skus'][1]}", "qty": 0}
    assert all(c[5] for c in calls) and calls[0][6] == calls[1][6]
    rows = _syncable(pg)
    assert [r["revisions"] for r in rows] == [1, 1, 0]
    assert all(not r["price_unconfirmed"] and not r["qty_unconfirmed"] for r in rows)


@needs_pg
def test_pg_an_unreadable_outcome_taints_only_the_field_that_was_sent_until_a_later_success(pg):
    a0, a1, a2 = pg["asins"]
    pg["api"]["answer"] = maybe_sent()
    p = _decide_all(pg, [obs(a0, price=12.0), obs(a1, **OUT_OF_STOCK), obs(a2)])
    out = new_out()
    sync.push(pg["account"], p["send"], out, workflow="ebay_sync")
    assert len(out["unconfirmed"]) == 2
    rows = _syncable(pg)
    assert [(r["price_unconfirmed"], r["qty_unconfirmed"], r["in_flight"]) for r in rows] == [
        (True, False, False), (False, True, False), (False, False, False)]
    assert _db(f"SELECT DISTINCT status, settled_by FROM {ebay.CALLS_TABLE} WHERE env = %s",
               pg["env"]) == [("unconfirmed", "no_response")]
    assert _db(f"SELECT sent_price::float, sent_qty FROM {ebay.LISTINGS_TABLE} WHERE sku = %s",
               pg["skus"][1]) == [(20.0, 5)]                    # 登记簿不动

    # 下一轮:亚马逊都回到了原样,目标值与登记簿相同 —— 被染的那一项仍然要发
    pg["api"]["answer"] = lambda rs: [accepted(r) for r in rs]
    p = _decide_all(pg, [obs(a0), obs(a1), obs(a2)])
    assert [(d.asin, d.price, d.qty, d.kinds) for d in p["send"]] == [
        (a0, "20.00", None, (sync.RESEND,)), (a1, None, 5, (sync.RESEND,))]
    sync.push(pg["account"], p["send"], new_out(), workflow="ebay_sync")
    rows = _syncable(pg)
    assert all(not r["price_unconfirmed"] and not r["qty_unconfirmed"] for r in rows)
    assert _decide_all(pg, [obs(a0), obs(a1), obs(a2)])["send"] == []


@needs_pg
def test_pg_a_request_that_never_left_neither_taints_nor_counts_as_a_revision(pg):
    a0, a1, a2 = pg["asins"]
    pg["api"]["answer"] = not_sent()
    p = _decide_all(pg, [obs(a0, **OUT_OF_STOCK), obs(a1), obs(a2)])
    with pytest.raises(ebay_submit.AccountStop):
        sync.push(pg["account"], p["send"], new_out(), workflow="ebay_sync")
    assert _db(f"SELECT status, settled_by, post_started_at IS NOT NULL FROM {ebay.CALLS_TABLE} "
               "WHERE env = %s", pg["env"]) == [("failed", "not_sent", True)]
    first = _syncable(pg)[0]
    assert (first["qty_unconfirmed"], first["revisions"], first["in_flight"]) == (False, 0, False)


@needs_pg
def test_pg_a_refused_item_keeps_ebays_error_and_is_sent_again_next_run(pg):
    a0, a1, a2 = pg["asins"]
    pg["api"]["answer"] = lambda rs: [refused(r) for r in rs]
    p = _decide_all(pg, [obs(a0, price=12.0), obs(a1), obs(a2)])
    out = new_out()
    sync.push(pg["account"], p["send"], out, workflow="ebay_sync")
    assert len(out["failed"]) == 1
    assert _db(f"SELECT status, http_status, error_ids, raw -> 0 ->> 'statusCode' "
               f"FROM {ebay.CALLS_TABLE} WHERE env = %s", pg["env"]) == \
        [("failed", 400, ["25709"], "400")]
    assert _syncable(pg)[0]["price_unconfirmed"] is True


@needs_pg
def test_pg_revisions_are_counted_over_the_last_24_hours_only(pg):
    import psycopg
    sku = pg["skus"][0]
    with psycopg.connect(_DSN) as c:
        for hours_ago, settled_by in ((1, "response"), (23, "no_response"), (25, "response"),
                                      (2, "not_sent")):
            c.execute(f"INSERT INTO {ebay.CALLS_TABLE} (env, account, sku, step, status, target, "
                      "post_started_at, settled_by) VALUES (%s, 'acct_pg', %s, 'price_qty', "
                      "'success', '{\"qty\": 5}', now() - make_interval(hours => %s), %s)",
                      (pg["env"], sku, hours_ago, settled_by))
    assert _syncable(pg)[0]["revisions"] == 2       # 25 小时前的、确定没发出的不算


@needs_pg
def test_pg_leftover_sent_calls_are_closed_as_unconfirmed_and_listing_steps_are_left_alone(pg):
    import psycopg
    s0, s1, _s2 = pg["skus"]
    with psycopg.connect(_DSN) as c:
        for sku, step, started in ((s0, "price_qty", True), (s0, "price_qty", False),
                                   (s1, "offer_publish", True)):
            c.execute(f"INSERT INTO {ebay.CALLS_TABLE} (env, account, sku, step, status, target, "
                      "post_started_at) VALUES (%s, 'acct_pg', %s, %s, 'pending', "
                      "'{\"qty\": 0}', CASE WHEN %s THEN now() END)",
                      (pg["env"], sku, step, started))
    assert [r["in_flight"] for r in _syncable(pg)] == [True, True, False]
    with psycopg.connect(_DSN) as c:
        assert ebay_listings.close_unconfirmed(c, pg["env"], "acct_pg") == [s0]
        assert ebay_listings.close_unsent(c, pg["env"], "acct_pg") == [(s0, "price_qty")]
    assert sorted(_db(f"SELECT sku, step, status, settled_by FROM {ebay.CALLS_TABLE} "
                      "WHERE env = %s", pg["env"])) == sorted([
        (s0, "price_qty", "unconfirmed", "no_response"),        # 发出过:未确认,下一轮再发
        (s0, "price_qty", "failed", "not_sent"),                # 没发出:就是没发出
        (s1, "offer_publish", "pending", None)])                # 上架的步骤不归这里管,仍在途
    rows = _syncable(pg)
    assert [r["in_flight"] for r in rows] == [False, True, False]
    assert rows[0]["qty_unconfirmed"] is True


@needs_pg
def test_pg_only_a_price_quantity_call_can_be_settled_as_unconfirmed(pg):
    """上架三步的结果不明必须保持未落定、等对账:谁误把它们落成「未确认」,一行都不动。"""
    import psycopg
    s0 = pg["skus"][0]
    with psycopg.connect(_DSN) as c:
        ids = [c.execute(f"INSERT INTO {ebay.CALLS_TABLE} (env, account, sku, step, status, "
                         "post_started_at) VALUES (%s, 'acct_pg', %s, %s, 'pending', now()) "
                         "RETURNING id", (pg["env"], s0, step)).fetchone()[0]
               for step in ("offer_publish", "price_qty")]
        settle = lambda i: ebay_listings.call_settle(                           # noqa: E731
            c, i, ebay.CALL_UNCONFIRMED, settled_by="no_response", close_basis="测试")
        assert settle(ids[0]) is False and settle(ids[1]) is True
    assert sorted(_db(f"SELECT step, status FROM {ebay.CALLS_TABLE} WHERE env = %s", pg["env"])) \
        == [("offer_publish", "pending"), ("price_qty", "unconfirmed")]
    assert "CALL_UNCONFIRMED" not in inspect.getsource(ebay_submit)     # 上架与对账的代码不碰这个状态


@needs_pg
def test_pg_confirm_sent_writes_one_field_without_touching_the_other(pg):
    import psycopg
    sku = pg["skus"][0]
    with psycopg.connect(_DSN) as c:
        assert ebay_listings.confirm_sent(c, sku, qty=0)
        assert ebay_listings.confirm_sent(c, sku, price="31.50")
        with pytest.raises(ValueError):
            ebay_listings.confirm_sent(c, sku)
    assert _db(f"SELECT sent_price::float, sent_qty FROM {ebay.LISTINGS_TABLE} WHERE sku = %s",
               sku) == [(31.5, 0)]


@needs_pg
def test_pg_the_whole_workflow_runs_on_real_tables(pg, monkeypatch):
    """真登记簿、真流水、真的收口 SQL;只有 eBay、观测、账号、定价、采集、表格是假的。"""
    a0, a1, a2 = pg["asins"]
    sheet = FakeSheet(monkeypatch, rows=[{"店铺": "acct_pg", "ASIN": a, "是否上架": "Yes"}
                                         for a in pg["asins"]])
    observations = {a0: obs(a0, price=12.0), a1: obs(a1, **OUT_OF_STOCK), a2: obs(a2, fresh=False)}
    m = monkeypatch.setattr
    m(wf.ebay, "env", lambda: pg["env"])
    m(wf.ebay_accounts, "load_accounts", lambda names=None: ([pg["account"]], {}, ""))
    m(wf.ebay_pricing, "load_bands", lambda: ({"acct_pg": BANDS}, {}))
    m(wf.ebay_source, "observations", lambda asins: {a: observations[a] for a in asins})
    m(wf.ebay_refresh, "refresh", lambda asins, *, execute, wait_minutes, who: [])

    before = _db(f"SELECT sku, sent_price, sent_qty, sent_at FROM {ebay.LISTINGS_TABLE} "
                 "WHERE env = %s ORDER BY sku", pg["env"])
    dry = wf.run({"dry_run": True})
    assert "将清零 1、将改价 1、将回补 0、将重发 0" in dry.splitlines()[0]
    assert pg["api"]["batches"] == [] and sheet.writes == []
    assert _db(f"SELECT count(*) FROM {ebay.CALLS_TABLE} WHERE env = %s", pg["env"]) == [(0,)]
    assert _db(f"SELECT sku, sent_price, sent_qty, sent_at FROM {ebay.LISTINGS_TABLE} "
               "WHERE env = %s ORDER BY sku", pg["env"]) == before

    text = wf.run({})
    assert text.splitlines()[0] == (f"eBay 同步 | {pg['env']}:清零 1、改价 1、回补 0、重发 0;"
                                    "观测过旧等没动 1 条")
    assert [r["sku"] for r in pg["api"]["batches"][0]] == [pg["skus"][1], pg["skus"][0]]
    assert _db(f"SELECT sent_price::float, sent_qty FROM {ebay.LISTINGS_TABLE} WHERE env = %s "
               "ORDER BY sku", pg["env"]) == [(24.0, 5), (20.0, 0), (20.0, 5)]
    assert (sheet.row(2)["eBay价格"], sheet.row(3)["eBay数量"], sheet.row(3)["是否上架"]) == \
        ("24.00", "0", "Yes")
    assert sheet.row(2)["最近同步时间"] and sheet.row(4)["eBay数量"] == "5"

    # 回补:第二轮亚马逊又有货了
    observations[a1] = obs(a1)
    assert "回补 1" in wf.run({}).splitlines()[0]
    assert _db(f"SELECT sent_qty FROM {ebay.LISTINGS_TABLE} WHERE sku = %s", pg["skus"][1]) == [(5,)]
    assert pg["api"]["batches"][-1] == [{
        "sku": pg["skus"][1], "shipToLocationAvailability": {"quantity": 5},
        "offers": [{"offerId": f"O{pg['skus'][1]}", "availableQuantity": 5}]}]
