"""services/ebay_submit:三步提交与对账(设计 §6.4、§6.5)。

提交与对账的分支逻辑用内存里的假登记簿验(任何环境都跑);最后一组在沙箱 PG 上
走真表,确认流水、登记簿、UPC 三处一起对得上。
"""

import contextlib
import os
import socket
import uuid

import httpx
import pytest

from api.ebay import _client
from registry import ebay
from services import ebay_listings, ebay_submit as sub

CONTENT = {"title": "Cotton Kitchen Towels", "description": "Soft.",
           "image_urls": ["https://img.example/1.jpg"],
           "aspects": {"Brand": ["Unbranded"]}, "signature": "sig-1"}
ROW = {"payment_policy_id": "p1", "return_policy_id": "r1", "fulfillment_policy_id": "f1",
       "merchant_location_key": "loc1"}
ACCT = {"name": "acct_a", "app": "app1", "env": "sandbox", "marketplace": "EBAY_US"}


def api_error(status, error_id=None):
    errors = [{"errorId": error_id, "message": "x"}] if error_id else []
    return _client.EbayApiError(status, errors, "", "acct_a POST /x")


def transport(maybe_sent):
    cause = httpx.ReadTimeout("t") if maybe_sent else httpx.ConnectError("c")
    return _client.EbayTransportError("acct_a POST /x", cause, maybe_sent=maybe_sent, direct=True)


# ── 归类 ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("err,kind", [
    (transport(False), "not_sent"),
    (transport(True), "unknown"),
    (_client.EbayUnreadableError("201 但没有 offerId"), "unknown"),
    (_client.EbayAccountDeadError("acct_a", "invalid_grant"), "account"),
    (_client.EbayQuotaError("今天到上限"), "account"),
    (_client.EbayRateLimited(429, [], "", "x"), "account"),
    (api_error(400, int(ebay.ERR_SELLING_LIMIT)), "account"),
    (api_error(400, int(ebay.ERR_INCOMPLETE_ACCOUNT)), "account"),
    (api_error(500, int(ebay.ERR_SYSTEM)), "retry"),
    (api_error(500, int(ebay.ERR_CONCURRENT)), "retry"),
    (api_error(503), "retry"),
    (api_error(400, 25005), "terminal"),
    (api_error(400), "terminal"),
    (ValueError("想不到的错"), "unknown"),
])
def test_every_error_is_classified_once(err, kind):
    assert sub.classify(err) == kind


# ── 假登记簿 ─────────────────────────────────────────────────────────

class Book:
    """内存里的登记簿与流水:只实现提交与对账用到的那几个函数,语义与真的一致。"""

    def __init__(self, monkeypatch, listing):
        self.listing = dict(listing)
        self.calls: list[dict] = []
        self.sleeps = 0
        for name in ("call_begin", "call_started", "call_settle", "advance", "reject",
                     "note_failure", "open_calls", "get", "close_unsent"):
            monkeypatch.setattr(ebay_listings, name, getattr(self, name))
        monkeypatch.setattr(sub.db, "pg_conn", self._conn)
        monkeypatch.setattr(sub.time, "sleep", lambda s: setattr(self, "sleeps", self.sleeps + 1))

    @contextlib.contextmanager
    def _conn(self, *a, **k):
        yield None

    def call_begin(self, account, sku, step, *, target=None, workflow=None, batch_id=None):
        self.calls.append({"id": len(self.calls) + 1, "sku": sku, "step": step,
                           "status": ebay.CALL_PENDING, "target": target,
                           "post_started_at": None, "settled_by": None, "close_basis": None})
        return len(self.calls)

    def call_started(self, ids):
        marked = 0
        for c in self.calls:
            if c["id"] in ids and c["status"] == ebay.CALL_PENDING and not c["post_started_at"]:
                c["post_started_at"] = "now"
                marked += 1
        return marked

    def close_unsent(self, conn, env, account):
        closed = []
        for c in self.calls:
            if c["status"] == ebay.CALL_PENDING and not c["post_started_at"]:
                c.update(status=ebay.CALL_FAILED, settled_by="not_sent",
                         close_basis="进程在请求发出前中断")
                closed.append((c["sku"], c["step"]))
        return closed

    def call_settle(self, conn, call_id, status, *, settled_by, close_basis, http_status=None,
                    error_ids=None, raw=None, from_status=ebay.CALL_PENDING):
        c = self.calls[call_id - 1]
        if c["status"] != from_status:
            return False
        c.update(status=status, settled_by=settled_by, close_basis=close_basis)
        return True

    def advance(self, conn, sku, frm, to, **cols):
        if self.listing["status"] != frm:
            return False
        self.listing.update(status=to, **cols)
        return True

    def reject(self, conn, sku, frm, error):
        if self.listing["status"] != frm:
            return False
        self.listing.update(status=ebay.LISTING_REJECTED, last_error=error)
        return True

    def note_failure(self, conn, sku, error):
        self.listing["attempts"] = self.listing.get("attempts", 0) + 1
        return self.listing["attempts"]

    def open_calls(self, conn, env, account=None):
        return [dict(c) for c in self.calls if c["status"] in ebay.CALL_OPEN_STATUSES]

    def get(self, conn, sku):
        return dict(self.listing)

    def statuses(self):
        return [(c["step"], c["status"], c["settled_by"]) for c in self.calls]


def listing(status=ebay.LISTING_RESERVED, **over):
    row = {"sku": "EK7QM2X9RT4W", "env": "sandbox", "account": "acct_a",
           "marketplace_id": "EBAY_US", "asin": "B0TEST0001", "upc": "012345678905",
           "category_id": "63861", "status": status, "offer_id": None, "listing_id": None,
           "attempts": 0}
    row.update(over)
    return row


@pytest.fixture
def ebay_api(monkeypatch):
    """假的 eBay:记下调用;每个函数的返回值或异常由用例设。"""
    api = {"put": [], "create": ("364", []), "publish": ("110551913981", []),
           "calls": [], "readback": None}

    def result(key):
        value = api[key]
        if isinstance(value, Exception):
            raise value
        return value

    def put(account, sku, body):
        api["calls"].append(("put", sku))
        api["body"] = body
        return result("put")

    def get_item(account, sku):
        api["calls"].append(("get_item", sku))
        if isinstance(api["readback"], Exception):
            raise api["readback"]
        return api["readback"] if api["readback"] is not None else {"product": api["body"]["product"]}

    def create(account, offer):
        api["calls"].append(("create", offer["sku"]))
        api["offer"] = offer
        return result("create")

    def publish(account, offer_id):
        api["calls"].append(("publish", offer_id))
        return result("publish")

    monkeypatch.setattr(sub.inventory, "put_inventory_item", put)
    monkeypatch.setattr(sub.inventory, "get_inventory_item", get_item)
    monkeypatch.setattr(sub.inventory, "create_offer", create)
    monkeypatch.setattr(sub.inventory, "publish_offer", publish)
    return api


def run(row, account_row=ROW):
    return sub.submit(ACCT, account_row, row, CONTENT, "19.99", workflow="ebay_list_new")


# ── 提交 ─────────────────────────────────────────────────────────────

def test_the_happy_path_walks_all_three_steps_and_records_each(monkeypatch, ebay_api):
    book = Book(monkeypatch, listing())
    row = listing()
    assert run(row) == (sub.PUBLISHED, "110551913981")
    assert [c[0] for c in ebay_api["calls"]] == ["put", "get_item", "create", "publish"]
    assert book.statuses() == [(ebay.STEP_ITEM_PUT, "success", "response"),
                               (ebay.STEP_OFFER_CREATE, "success", "response"),
                               (ebay.STEP_OFFER_PUBLISH, "success", "response")]
    assert all(c["post_started_at"] for c in book.calls)        # 发出前都记过
    final = book.listing
    assert (final["status"], final["offer_id"], final["listing_id"]) == \
        ("published", "364", "110551913981")
    assert (final["sent_price"], final["sent_qty"], final["payload_sig"]) == ("19.99", 5, "sig-1")
    assert ebay_api["body"]["product"]["upc"] == ["012345678905"]
    assert ebay_api["offer"]["includeCatalogProductDetails"] is False


def test_a_row_stopped_before_publish_needs_neither_content_nor_a_new_price(monkeypatch, ebay_api):
    """只剩发布:报价里的价格在建报价时已经记下,不许拿这一轮重算的价格盖掉。"""
    row = listing(ebay.LISTING_OFFER_OK, offer_id="364", sent_price="19.99", sent_qty=5)
    book = Book(monkeypatch, row)
    result = sub.submit(ACCT, ROW, dict(row), None, None, workflow="ebay_list_new")
    assert result == (sub.PUBLISHED, "110551913981")
    assert ebay_api["calls"] == [("publish", "364")]            # 前两步不重做
    assert (book.listing["sent_price"], book.listing["sent_qty"]) == ("19.99", 5)


def test_a_row_stopped_after_the_item_step_sends_the_item_again_before_reading_back(
        monkeypatch, ebay_api):
    """隔了一轮,产品内容可能变了:拿新内容去比上一轮建的商品,会把正常差异误判成被改写。"""
    book = Book(monkeypatch, listing(ebay.LISTING_ITEM_OK, payload_sig="上一轮的"))
    assert run(listing(ebay.LISTING_ITEM_OK))[0] == sub.PUBLISHED
    assert [c[0] for c in ebay_api["calls"]] == ["put", "get_item", "create", "publish"]
    assert book.listing["payload_sig"] == "sig-1"               # 以这一轮发的为准


def test_an_earlier_stage_cannot_resume_without_content(monkeypatch, ebay_api):
    Book(monkeypatch, listing())
    with pytest.raises(ValueError, match="需要内容与价格"):
        sub.submit(ACCT, ROW, listing(), None, None, workflow="ebay_list_new")
    assert ebay_api["calls"] == []


def test_the_price_and_quantity_are_recorded_when_the_offer_is_accepted(monkeypatch, ebay_api):
    """发布结果不明时,登记行里也已经有报价的价格 —— 对账收编后同步才比得出差异。"""
    book = Book(monkeypatch, listing())
    ebay_api["publish"] = transport(maybe_sent=True)
    assert run(listing())[0] == sub.UNKNOWN
    final = book.listing
    assert (final["status"], final["sent_price"], final["sent_qty"]) == \
        (ebay.LISTING_OFFER_OK, "19.99", 5)


def test_an_empty_read_back_is_retried_next_run(monkeypatch, ebay_api):
    book = Book(monkeypatch, listing())
    monkeypatch.setattr(sub.inventory, "get_inventory_item", lambda a, sku: None)
    result, why = run(listing())
    assert result == sub.RETRY_LATER and "读回来是空的" in why
    assert book.listing["status"] == ebay.LISTING_ITEM_OK


@pytest.mark.parametrize("key,step", [("put", ebay.STEP_ITEM_PUT),
                                      ("create", ebay.STEP_OFFER_CREATE),
                                      ("publish", ebay.STEP_OFFER_PUBLISH)])
def test_an_unknown_outcome_leaves_the_call_open_and_stops_right_there(
        monkeypatch, ebay_api, key, step):
    """发出去了没拿到响应:eBay 可能已经处理。不落定、不重发、不往下走。"""
    book = Book(monkeypatch, listing())
    ebay_api[key] = transport(maybe_sent=True)
    result, where = run(listing())
    assert result == sub.UNKNOWN
    assert book.calls[-1]["step"] == step and book.calls[-1]["status"] == ebay.CALL_PENDING
    assert book.calls[-1]["post_started_at"] is not None
    assert [c[0] for c in ebay_api["calls"]].count(key) == 1
    assert book.listing["status"] != ebay.LISTING_PUBLISHED


def test_a_201_without_an_offer_id_is_unknown_not_a_rejection(monkeypatch, ebay_api):
    book = Book(monkeypatch, listing())
    ebay_api["create"] = _client.EbayUnreadableError("201 但没有 offerId")
    assert run(listing())[0] == sub.UNKNOWN
    assert book.listing["status"] == ebay.LISTING_ITEM_OK       # 没被置成 rejected


def test_a_request_that_never_left_stops_the_account_and_is_not_a_rejection(monkeypatch, ebay_api):
    """请求没发出 ≠ 平台拒收:流水单记一档,登记簿不动,账号本轮停。"""
    book = Book(monkeypatch, listing())
    ebay_api["put"] = transport(maybe_sent=False)
    with pytest.raises(sub.AccountStop):
        run(listing())
    assert book.statuses() == [(ebay.STEP_ITEM_PUT, "failed", "not_sent")]
    assert book.listing["status"] == ebay.LISTING_RESERVED and book.listing["attempts"] == 0


@pytest.mark.parametrize("err", [
    api_error(400, int(ebay.ERR_SELLING_LIMIT)),
    _client.EbayAccountDeadError("acct_a", "invalid_grant"),
    _client.EbayRateLimited(429, [], "", "x"),
])
def test_account_level_problems_stop_the_account_without_blaming_the_listing(
        monkeypatch, ebay_api, err):
    book = Book(monkeypatch, listing(ebay.LISTING_OFFER_OK, offer_id="364"))
    ebay_api["publish"] = err
    with pytest.raises(sub.AccountStop):
        run(listing(ebay.LISTING_OFFER_OK, offer_id="364"))
    assert book.statuses() == [(ebay.STEP_OFFER_PUBLISH, "failed", "response")]
    assert book.listing["status"] == ebay.LISTING_OFFER_OK      # 这条没被拒


def test_a_clear_rejection_is_terminal_for_that_listing(monkeypatch, ebay_api):
    book = Book(monkeypatch, listing())
    ebay_api["publish"] = api_error(400, 25005)                 # invalid category ID
    assert run(listing()) == (sub.REJECTED, "发布")
    assert book.listing["status"] == ebay.LISTING_REJECTED
    assert book.listing["last_error"]["error_ids"] == ["25005"]


def test_ebay_system_errors_are_retried_later_and_rejected_after_three(monkeypatch, ebay_api):
    book = Book(monkeypatch, listing())
    ebay_api["put"] = api_error(500, int(ebay.ERR_SYSTEM))
    assert run(listing())[0] == sub.RETRY_LATER
    assert run(listing())[0] == sub.RETRY_LATER
    assert book.listing["status"] == ebay.LISTING_RESERVED and book.listing["attempts"] == 2
    assert run(listing())[0] == sub.REJECTED                    # 第三次:不再试
    assert book.listing["status"] == ebay.LISTING_REJECTED
    assert "已满 3 次" in book.listing["last_error"]["local"]


def test_an_item_rewritten_by_the_ebay_catalog_is_never_published(monkeypatch, ebay_api):
    """UPC 匹配到 eBay 目录里的别的产品:标题等被改写,继续发布就是挂错商品。"""
    book = Book(monkeypatch, listing())
    ebay_api["readback"] = {"product": {"title": "GoPro HERO", "description": "Soft.",
                                        "imageUrls": ["https://img.example/1.jpg"],
                                        "aspects": {"Brand": ["Unbranded"]}}}
    result, why = run(listing())
    assert result == sub.REJECTED and "被 eBay 目录改写:title" in why
    assert ("create", "EK7QM2X9RT4W") not in ebay_api["calls"]
    assert book.listing["last_error"] == {"local": "catalog_overwrite", "fields": ["title"]}


def test_a_failed_read_back_waits_for_the_next_run_instead_of_guessing(monkeypatch, ebay_api):
    book = Book(monkeypatch, listing())
    ebay_api["readback"] = api_error(500)
    assert run(listing())[0] == sub.RETRY_LATER
    assert book.listing["status"] == ebay.LISTING_ITEM_OK
    assert ("create", "EK7QM2X9RT4W") not in ebay_api["calls"]


def test_missing_policies_stop_the_account_and_nothing_is_created_for_it(monkeypatch, ebay_api):
    book = Book(monkeypatch, listing(ebay.LISTING_ITEM_OK))
    with pytest.raises(sub.AccountStop, match="ebay_bootstrap_account"):
        run(listing(ebay.LISTING_ITEM_OK), account_row=None)
    assert [c[0] for c in ebay_api["calls"]] == ["put", "get_item"]   # 没去建报价,更没去建政策
    assert book.listing["status"] == ebay.LISTING_ITEM_OK       # 这条没被拒,补齐户口后接着走


def test_a_call_already_closed_by_another_process_is_not_sent(monkeypatch, ebay_api):
    """对账与上架同时在跑:流水行在发出前被落定成「没发出」,那就真的不发。

    否则账上写着没发出,eBay 上却真收到了 —— 下一轮会照着账再发一遍。
    """
    book = Book(monkeypatch, listing())
    begin = book.call_begin

    def begin_then_closed_elsewhere(*a, **k):
        cid = begin(*a, **k)
        book.close_unsent(None, "sandbox", "acct_a")
        return cid
    monkeypatch.setattr(ebay_listings, "call_begin", begin_then_closed_elsewhere)
    with pytest.raises(RuntimeError, match="已被别处落定"):
        run(listing())
    assert ebay_api["calls"] == [] and book.listing["status"] == ebay.LISTING_RESERVED


# ── 对账 ─────────────────────────────────────────────────────────────

def open_call(book, step, started=True, status=ebay.CALL_PENDING, target=None):
    cid = book.call_begin(ACCT, book.listing["sku"], step, target=target)
    if started:
        book.call_started([cid])
    book.calls[cid - 1]["status"] = status
    return cid


@pytest.fixture
def lookups(monkeypatch):
    world = {"item": [None], "offers": [{"offers": [], "total": 0}], "offer": [None]}

    def nxt(key):
        seq = world[key]
        value = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(sub.inventory, "get_inventory_item", lambda a, sku: nxt("item"))
    monkeypatch.setattr(sub.inventory, "get_offers", lambda a, sku, listing_format=None: nxt("offers"))
    monkeypatch.setattr(sub.inventory, "get_offer", lambda a, offer_id: nxt("offer"))
    return world


def test_a_call_that_died_before_sending_is_closed_as_not_sent(monkeypatch, lookups):
    book = Book(monkeypatch, listing())
    open_call(book, ebay.STEP_OFFER_PUBLISH, started=False)
    monkeypatch.setattr(sub.inventory, "get_offer", lambda *a: pytest.fail("确定没发出,不用问 eBay"))
    out = sub.reconcile(ACCT)
    assert out["not_sent"] == 1 and book.statuses() == [(ebay.STEP_OFFER_PUBLISH, "failed", "not_sent")]


def test_a_dry_reconcile_reports_unsent_calls_without_closing_them(monkeypatch, lookups):
    book = Book(monkeypatch, listing())
    open_call(book, ebay.STEP_ITEM_PUT, started=False)
    out = sub.reconcile(ACCT, write=False)
    assert out["not_sent"] == 1 and book.calls[0]["status"] == ebay.CALL_PENDING


def test_an_item_that_reached_ebay_is_adopted(monkeypatch, lookups):
    book = Book(monkeypatch, listing())
    open_call(book, ebay.STEP_ITEM_PUT)
    lookups["item"] = [{"sku": "EK7QM2X9RT4W", "product": {}}]
    out = sub.reconcile(ACCT)
    assert out["reached"] == 1 and book.listing["status"] == ebay.LISTING_ITEM_OK
    assert book.statuses() == [(ebay.STEP_ITEM_PUT, "success", "reconcile")]


def test_not_reached_needs_two_confirmations_and_leaves_the_row_for_the_next_run(
        monkeypatch, lookups):
    book = Book(monkeypatch, listing())
    open_call(book, ebay.STEP_ITEM_PUT)
    out = sub.reconcile(ACCT)
    assert out["not_reached"] == 1 and book.sleeps == 1         # 隔了一次再确认
    assert book.statuses() == [(ebay.STEP_ITEM_PUT, "failed", "reconcile")]
    assert book.listing["status"] == ebay.LISTING_RESERVED      # 下轮按原方法再走这一步


def test_the_second_look_wins_when_the_first_saw_nothing(monkeypatch, lookups):
    book = Book(monkeypatch, listing())
    open_call(book, ebay.STEP_ITEM_PUT)
    lookups["item"] = [None, {"sku": "E", "product": {}}]
    assert sub.reconcile(ACCT)["reached"] == 1


def test_one_offer_is_adopted_with_its_id(monkeypatch, lookups):
    book = Book(monkeypatch, listing(ebay.LISTING_ITEM_OK))
    open_call(book, ebay.STEP_OFFER_CREATE, target={"price": "19.99", "qty": 5})
    lookups["offers"] = [{"offers": [{"offerId": "364"}], "total": 1}]
    sub.reconcile(ACCT)
    final = book.listing
    assert (final["status"], final["offer_id"], final["sent_price"], final["sent_qty"]) == \
        (ebay.LISTING_OFFER_OK, "364", "19.99", 5)              # 当时发的价格与数量一并记上


def test_a_resent_item_call_is_settled_without_moving_a_row_already_past_it(monkeypatch, lookups):
    """续跑时重发商品的那次结果不明:登记行本来就在 item_ok,收编只落流水,不报「没有推进」。"""
    book = Book(monkeypatch, listing(ebay.LISTING_ITEM_OK))
    open_call(book, ebay.STEP_ITEM_PUT)
    lookups["item"] = [{"sku": "E", "product": {}}]
    out = sub.reconcile(ACCT)
    assert out["reached"] == 1 and not any("没有推进" in r for r in out["rows"])
    assert book.calls[0]["status"] == ebay.CALL_SUCCESS
    assert book.listing["status"] == ebay.LISTING_ITEM_OK


def test_two_offers_for_one_sku_are_never_auto_picked(monkeypatch, lookups):
    book = Book(monkeypatch, listing(ebay.LISTING_ITEM_OK))
    open_call(book, ebay.STEP_OFFER_CREATE)
    lookups["offers"] = [{"offers": [{"offerId": "1"}, {"offerId": "2"}], "total": 2}]
    out = sub.reconcile(ACCT)
    assert out["unreadable"] == 1 and "不自动选" in out["rows"][0]
    assert book.statuses() == [(ebay.STEP_OFFER_CREATE, ebay.CALL_NO_VERDICT, "reconcile")]
    assert book.listing["status"] == ebay.LISTING_ITEM_OK


@pytest.mark.parametrize("page", [
    {"offers": [{"offerId": "1"}], "total": 2},                 # eBay 说 2 条,只给了 1 条
    {"offers": [], "total": None},                              # 没报总数
    {"offers": [{"offerId": "1"}, {"offerId": "1"}], "total": 2},   # 重复行
])
def test_a_short_read_is_never_read_as_zero_or_one(monkeypatch, lookups, page):
    """读不全不是零:少读一页会把 2 读成 1、把 1 读成 0。"""
    book = Book(monkeypatch, listing(ebay.LISTING_ITEM_OK))
    open_call(book, ebay.STEP_OFFER_CREATE)
    lookups["offers"] = [page]
    out = sub.reconcile(ACCT)
    assert out["unreadable"] == 1 and out["reached"] == 0 and out["not_reached"] == 0
    assert book.calls[0]["status"] == ebay.CALL_NO_VERDICT


def test_a_published_offer_is_adopted_with_its_listing_id(monkeypatch, lookups):
    book = Book(monkeypatch, listing(ebay.LISTING_OFFER_OK, offer_id="364",
                                     sent_price="19.99", sent_qty=5))
    open_call(book, ebay.STEP_OFFER_PUBLISH, target={"offer_id": "364"})
    lookups["offer"] = [{"offerId": "364", "status": "PUBLISHED", "listing": {"listingId": "110"}}]
    sub.reconcile(ACCT)
    final = book.listing
    assert (final["status"], final["listing_id"], final["sent_price"], final["sent_qty"]) == \
        (ebay.LISTING_PUBLISHED, "110", "19.99", 5)


def test_an_unpublished_offer_confirmed_twice_means_the_publish_never_landed(monkeypatch, lookups):
    book = Book(monkeypatch, listing(ebay.LISTING_OFFER_OK, offer_id="364"))
    open_call(book, ebay.STEP_OFFER_PUBLISH)
    lookups["offer"] = [{"offerId": "364", "status": "UNPUBLISHED"}]
    out = sub.reconcile(ACCT)
    assert out["not_reached"] == 1 and book.sleeps == 1
    assert book.listing["status"] == ebay.LISTING_OFFER_OK


def test_a_failed_lookup_becomes_no_verdict_and_is_not_resubmitted(monkeypatch, lookups):
    book = Book(monkeypatch, listing(ebay.LISTING_OFFER_OK, offer_id="364"))
    open_call(book, ebay.STEP_OFFER_PUBLISH)
    lookups["offer"] = [api_error(500)]
    out = sub.reconcile(ACCT)
    assert out["unreadable"] == 1
    assert book.statuses() == [(ebay.STEP_OFFER_PUBLISH, ebay.CALL_NO_VERDICT, "reconcile")]


def test_a_no_verdict_call_can_be_resolved_by_a_later_run(monkeypatch, lookups):
    book = Book(monkeypatch, listing(ebay.LISTING_OFFER_OK, offer_id="364"))
    open_call(book, ebay.STEP_OFFER_PUBLISH, status=ebay.CALL_NO_VERDICT)
    lookups["offer"] = [{"offerId": "364", "status": "PUBLISHED", "listing": {"listingId": "110"}}]
    sub.reconcile(ACCT)
    assert book.calls[0]["status"] == ebay.CALL_SUCCESS
    assert book.listing["status"] == ebay.LISTING_PUBLISHED


def test_a_dry_reconcile_reports_without_settling(monkeypatch, lookups):
    book = Book(monkeypatch, listing())
    open_call(book, ebay.STEP_ITEM_PUT)
    lookups["item"] = [{"sku": "E", "product": {}}]
    out = sub.reconcile(ACCT, write=False)
    assert out["reached"] == 1 and book.calls[0]["status"] == ebay.CALL_PENDING
    assert book.listing["status"] == ebay.LISTING_RESERVED


# ── 沙箱 PG:真表上走一遍 ───────────────────────────────────────────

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
def pg_row(monkeypatch):
    """在真表里占一个位(独立环境名隔离,自带一个 UPC),用完连 UPC 一起删。"""
    import psycopg
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    monkeypatch.setattr(sub.time, "sleep", lambda s: None)
    env = f"t_{uuid.uuid4().hex[:10]}"
    upc = f"0998{uuid.uuid4().int % 10**8:08d}"
    account = {**ACCT, "env": env}
    with psycopg.connect(_DSN) as c:
        c.execute("INSERT INTO catalog.upc_pool (upc, status, created_at) "
                  "VALUES (%s, '', '2000-01-01')", (upc,))
        row, why = ebay_listings.reserve(c, account, {"asin": "B0TEST0001", "brand_key": None,
                                                      "category_id": "63861"}, "test")
        assert row and row["upc"] == upc, why
    yield account, row
    with psycopg.connect(_DSN) as c:
        for table in (ebay.CALLS_TABLE, ebay.LISTINGS_TABLE):
            c.execute(f"DELETE FROM {table} WHERE env = %s", (env,))
        c.execute("DELETE FROM catalog.upc_pool WHERE upc = %s", (upc,))


def _db(sql, *params):
    import psycopg
    with psycopg.connect(_DSN) as c:
        return c.execute(sql, params).fetchall()


@needs_pg
def test_pg_a_full_listing_leaves_ledger_registry_and_upc_consistent(pg_row, ebay_api):
    account, row = pg_row
    result = sub.submit(account, ROW, row, CONTENT, "19.99", workflow="ebay_list_new")
    assert result == (sub.PUBLISHED, "110551913981")
    assert _db(f"SELECT step, status, settled_by FROM {ebay.CALLS_TABLE} WHERE sku = %s ORDER BY id",
               row["sku"]) == [("item_put", "success", "response"),
                               ("offer_create", "success", "response"),
                               ("offer_publish", "success", "response")]
    status, offer_id, listing_id, price, qty = _db(
        f"SELECT status, offer_id, listing_id, sent_price, sent_qty FROM {ebay.LISTINGS_TABLE} "
        "WHERE sku = %s", row["sku"])[0]
    assert (status, offer_id, listing_id, float(price), qty) == \
        ("published", "364", "110551913981", 19.99, 5)
    assert _db("SELECT status, sku FROM catalog.upc_pool WHERE upc = %s", row["upc"]) == \
        [("used", row["sku"])]


@needs_pg
def test_pg_an_unknown_publish_is_in_flight_until_reconcile_adopts_it(pg_row, ebay_api, monkeypatch):
    import psycopg
    account, row = pg_row
    ebay_api["publish"] = transport(maybe_sent=True)
    assert sub.submit(account, ROW, row, CONTENT, "19.99", workflow="ebay_list_new")[0] == sub.UNKNOWN
    with psycopg.connect(_DSN) as c:
        assert ebay_listings.in_flight_skus(c, account["env"], "acct_a") == [row["sku"]]
        assert ebay_listings.unfinished(c, account["env"], "acct_a") == []   # 在途的不续跑

    monkeypatch.setattr(sub.inventory, "get_offer", lambda a, oid: {
        "offerId": oid, "status": "PUBLISHED", "listing": {"listingId": "110"}})
    out = sub.reconcile(account)
    assert out["reached"] == 1
    assert _db(f"SELECT status, listing_id, sent_qty FROM {ebay.LISTINGS_TABLE} WHERE sku = %s",
               row["sku"]) == [("published", "110", 5)]
    assert _db(f"SELECT status, settled_by FROM {ebay.CALLS_TABLE} WHERE sku = %s "
               "AND step = 'offer_publish'", row["sku"]) == [("success", "reconcile")]
    with psycopg.connect(_DSN) as c:
        assert ebay_listings.in_flight_skus(c, account["env"], "acct_a") == []


@needs_pg
def test_pg_a_rejected_first_step_returns_the_upc(pg_row, ebay_api):
    account, row = pg_row
    ebay_api["put"] = api_error(400, 25707)
    assert sub.submit(account, ROW, row, CONTENT, "19.99", workflow="ebay_list_new")[0] == sub.REJECTED
    assert _db("SELECT status, store FROM catalog.upc_pool WHERE upc = %s", row["upc"]) == [("", None)]
    assert _db(f"SELECT status FROM {ebay.LISTINGS_TABLE} WHERE sku = %s", row["sku"]) == [("rejected",)]
