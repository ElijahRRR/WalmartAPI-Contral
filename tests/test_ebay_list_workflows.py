"""workflows/ebay_list_new 与 ebay_reconcile(设计 §六)。

上什么由「eBay 上架表」点名。编排逻辑用可控的上游验:表格是内存里的假表(真实代码走的
读写通道),登记簿、准入、提交是假的并记下调用顺序;最后一组在沙箱 PG 上用真的登记簿、
流水、UPC 池走一遍,只把 eBay 接口和准入换成假的。
"""

import contextlib
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from _ebay_fakes import FakeSheet
from api.ebay import _client
from registry import ebay
from services import ebay_listings, ebay_sheet, ebay_submit
from workflows import ebay_list_new as wf, ebay_reconcile as rc

BANDS = [(Decimal("0"), None, Decimal("2"))]
ROW = {"payment_policy_id": "p1", "return_policy_id": "r1", "fulfillment_policy_id": "f1",
       "merchant_location_key": "loc1"}
WHEN = datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)
_LIVE = (ebay.LISTING_RESERVED, ebay.LISTING_ITEM_OK, ebay.LISTING_OFFER_OK)


def acct(name="acct_a", capacity=1000, env="sandbox"):
    return {"name": name, "app": "app1", "env": env, "marketplace": "EBAY_US",
            "capacity": capacity, "proxy": None}


def line(asin, store="acct_a", **cells):
    """表上的一行(键是表头文字)。"""
    return {"店铺": store, "ASIN": asin, **cells}


def cand(asin, brand="acme"):
    return {"asin": asin, "brand_key": brand, "category_id": "63861", "price": "19.99",
            "content": {"title": f"Towels {asin}", "signature": f"sig-{asin}"}}


def held(asin, status=ebay.LISTING_RESERVED, account="acct_a", **over):
    """登记簿里的一行。"""
    base = {"sku": f"E{asin}", "env": "sandbox", "account": account, "marketplace_id": "EBAY_US",
            "asin": asin, "upc": "012345678905", "category_id": "63861", "status": status,
            "offer_id": None, "listing_id": None, "attempts": 0, "sent_price": None,
            "sent_qty": None, "sent_at": None, "published_at": None, "last_error": None}
    if status == ebay.LISTING_PUBLISHED:
        base.update(listing_id=f"L{asin}", sent_price="19.99", sent_qty=5, sent_at=WHEN,
                    published_at=WHEN)
    base.update(over)
    return base


def not_sent():
    return _client.EbayTransportError("acct_a PUT /x", httpx.ConnectError("c"),
                                      maybe_sent=False, direct=True)


def stop(reason="x", cause=None):
    err = ebay_submit.AccountStop(reason)
    err.__cause__ = cause
    return err


class World:
    """一张假的上架表 + 假的登记簿 / 准入 / 提交;记下每一次写动作的顺序。"""

    def __init__(self, monkeypatch, rows=(), accounts=None):
        self.sheet = FakeSheet(monkeypatch, rows=rows)
        self.accounts = accounts if accounts is not None else [acct()]
        self.skipped, self.note = {}, ""
        self.account_rows = {a["name"]: dict(ROW) for a in self.accounts}
        self.bands = {a["name"]: BANDS for a in self.accounts}
        self.band_problems = {}
        self.registry: dict[str, dict] = {}     # asin → 登记行
        self.in_flight: set[str] = set()        # 有未落定调用的 SKU
        self.unsent = {}                        # 账号 → [(sku, 步骤)],开头会被收口的
        self.used = {}                          # 账号 → 已用容量(不给就数登记簿)
        self.owners = {}
        self.refusals = {}                      # asin → 准入给的原因
        self.prepared = {}                      # asin → (内容, 价格, 原因),续跑用
        self.reserve_refusals = {}              # asin → 没占上的原因
        self.outcomes = {}                      # asin → 结果 / 异常 / 列表(逐次)
        self.log: list[tuple] = []
        self.admit_calls: list[dict] = []
        self.refresh_calls: list[dict] = []
        self.refresh_error = None
        m = monkeypatch.setattr
        m(wf.ebay_refresh, "refresh", self._refresh)
        m(wf.ebay_accounts, "load_accounts", self._load_accounts)
        m(wf.ebay_accounts, "account_row", lambda a: self.account_rows.get(a["name"]))
        m(wf.ebay_pricing, "load_bands", lambda: (dict(self.bands), dict(self.band_problems)))
        m(wf.db, "pg_conn", self._conn)
        m(ebay_listings, "for_asins", lambda c, env, asins: {
            a: dict(self.registry[a]) for a in asins if a in self.registry})
        m(ebay_listings, "in_flight_skus", lambda c, env, n: sorted(
            l["sku"] for l in self.registry.values()
            if l["account"] == n and l["sku"] in self.in_flight))
        m(ebay_listings, "unfinished", lambda c, env, n: [
            dict(l) for l in self.registry.values()
            if l["account"] == n and l["status"] in _LIVE and l["sku"] not in self.in_flight])
        m(ebay_listings, "used_capacity", lambda c, env, n: self.used.get(n, sum(
            1 for l in self.registry.values()
            if l["account"] == n and l["status"] in ebay.LISTING_CAPACITY_STATUSES)))
        m(ebay_listings, "close_unsent", lambda c, env, n: list(self.unsent.get(n, [])))
        m(ebay_listings, "brand_owners", lambda c, env, keys: dict(self.owners))
        m(ebay_listings, "reserve", self._reserve)
        m(wf.ebay_admission, "admit", self._admit)
        m(wf.ebay_admission, "prepare_listed", self._prepare)
        m(wf.ebay_submit, "submit", self._submit)

    @contextlib.contextmanager
    def _conn(self, *a, **k):
        yield None

    def _load_accounts(self, names=None):
        ready = [a for a in self.accounts if names is None or a["name"] in names]
        known = {a["name"] for a in self.accounts}
        skipped = {n: why for n, why in self.skipped.items() if names is None or n in names}
        for n in names or []:
            if n not in known and n not in skipped:
                skipped[n] = "账号表里没有这个账号(sandbox 环境)"
        return ready, skipped, self.note

    def _refresh(self, asins, *, execute, wait_minutes):
        """假的推采集:只记下范围。真的那份在 tests/test_ebay_refresh.py 里验。"""
        self.log.append(("refresh", len(asins)))
        self.refresh_calls.append({"asins": list(asins), "execute": execute,
                                   "wait_minutes": wait_minutes})
        if self.refresh_error is not None:
            raise self.refresh_error
        return [f"采集:本轮要看 {len(asins)} 个 ASIN"] if asins else []

    def _admit(self, conn, account, bands, asins, *, want, cache_only=False):
        self.admit_calls.append({"account": account["name"], "asins": list(asins), "want": want,
                                 "cache_only": cache_only})
        out = {"ready": [], "reasons": {}, "untouched": [], "unsynced_categories": []}
        for asin in asins:
            if len(out["ready"]) >= want:
                out["untouched"].append(asin)
            elif asin in self.refusals:
                out["reasons"][asin] = self.refusals[asin]
            else:
                out["ready"].append(cand(asin))
        return out

    def _prepare(self, conn, account, bands, listing, *, cache_only=False):
        return self.prepared.get(listing["asin"], ({"signature": "s"}, "9.99", ""))

    def _reserve(self, conn, account, candidate, workflow):
        asin = candidate["asin"]
        if asin in self.reserve_refusals:
            self.log.append(("refused", asin))
            return None, self.reserve_refusals[asin]
        self.log.append(("reserve", account["name"], asin))
        self.registry[asin] = held(asin, account=account["name"])
        return dict(self.registry[asin]), ""

    def _submit(self, account, account_row, listing, content, price, *, workflow):
        asin = listing["asin"]
        self.log.append(("submit", account["name"], asin, content is None, price))
        outcome = self.outcomes.get(asin, (ebay_submit.PUBLISHED, f"L{asin}"))
        if isinstance(outcome, list):
            outcome = outcome.pop(0) if len(outcome) > 1 else outcome[0]
        if isinstance(outcome, Exception):
            raise outcome
        mine = self.registry[asin]
        if outcome[0] == ebay_submit.PUBLISHED:
            mine.update(status=ebay.LISTING_PUBLISHED, listing_id=outcome[1], sent_qty=5,
                        sent_price=mine["sent_price"] or price, sent_at=WHEN, published_at=WHEN)
        elif outcome[0] == ebay_submit.UNKNOWN:
            self.in_flight.add(mine["sku"])
        elif outcome[0] == ebay_submit.REJECTED:
            mine.update(status=ebay.LISTING_REJECTED, last_error={
                "error_ids": ["25005"], "errors": [{"message": "Invalid category ID."}]})
        return outcome

    def writes(self):
        return [e for e in self.log if e[0] in ("reserve", "submit")]

    def cells(self, rownum):
        return self.sheet.row(rownum)


# ── 参数与空表 ───────────────────────────────────────────────────────

@pytest.mark.parametrize("params,match", [
    ({"account": ""}, "account 是空的"),
    ({"limit": ""}, "limit 是空的"),
    ({"limit": "0"}, "正整数"),
    ({"limit": "十"}, "正整数"),
    ({"gap_wait": ""}, "gap_wait 是空的"),
    ({"gap_wait": "-1"}, "gap_wait 要是不小于 0 的整数"),
])
def test_bad_parameters_refuse_instead_of_degrading(monkeypatch, params, match):
    w = World(monkeypatch, [line("B0A")])
    with pytest.raises(RuntimeError, match=match):
        wf.run(params)
    assert w.log == [] and w.sheet.reads == 0 and w.sheet.writes == []


def test_an_empty_sheet_does_nothing(monkeypatch):
    w = World(monkeypatch, [])
    text = wf.run({})
    assert "没有可处理的行" in text.splitlines()[0] and w.log == []


def test_rows_for_a_store_that_cannot_be_used_are_named_and_left_alone(monkeypatch):
    w = World(monkeypatch, [line("B0A", "acct_x"), line("B0B", "ghost")], accounts=[])
    w.skipped = {"acct_x": "还没授权(先跑 ebay_authorize)"}
    text = wf.run({})
    assert "没有能用的账号" in text.splitlines()[0]
    assert "acct_x:还没授权(先跑 ebay_authorize)(表上 1 行没处理)" in text
    assert "ghost:账号表里没有这个账号" in text
    assert w.sheet.writes == []
    with pytest.raises(RuntimeError, match="还没授权"):
        wf.run({"account": "acct_x"})


def test_rows_missing_the_store_or_the_asin_are_reported_not_guessed(monkeypatch):
    w = World(monkeypatch, [line("B0A"), {"ASIN": "B0B"}, {"店铺": "acct_a"}])
    text = wf.run({})
    assert "表上 2 行「店铺」「ASIN」没填全,没处理(行号 3、4)" in text
    assert w.writes() == [("reserve", "acct_a", "B0A"), ("submit", "acct_a", "B0A", False, "19.99")]


# ── 推采集:范围与先后 ───────────────────────────────────────────────

def test_scraping_is_pushed_first_for_exactly_the_rows_this_run_will_look_at(monkeypatch):
    """像沃尔玛上架那样:先推采集、等、摄取,再过闸。范围 = 要重新备内容的续跑行 + 要看的新行。"""
    w = World(monkeypatch, [line("B0DONE"), line("B0PUB"), line("B0ITEM"), line("B0FLY"),
                            line("B0REJ"), line("B0A"), line("B0B")])
    w.registry = {"B0DONE": held("B0DONE", ebay.LISTING_PUBLISHED),
                  "B0PUB": held("B0PUB", ebay.LISTING_OFFER_OK, sent_price="19.99"),
                  "B0ITEM": held("B0ITEM", ebay.LISTING_ITEM_OK),
                  "B0FLY": held("B0FLY", ebay.LISTING_ITEM_OK),
                  "B0REJ": held("B0REJ", ebay.LISTING_REJECTED)}
    w.in_flight = {"EB0FLY"}
    text = wf.run({})
    assert w.refresh_calls == [{"asins": ["B0ITEM", "B0A", "B0B"], "execute": True,
                                "wait_minutes": ebay.SCRAPE_WAIT_MINUTES}]
    assert w.log[0] == ("refresh", 3)                           # 在任何占位、提交之前
    assert "—— 采集 ——" in text and "采集:本轮要看 3 个 ASIN" in text


def test_with_a_limit_only_a_window_of_rows_is_scraped_and_judged(monkeypatch):
    """`-p limit=2` 不该把整张表推去采集:只看要上条数的若干倍,再往后的本轮不碰。"""
    asins = [f"B{i:02d}" for i in range(15)]
    w = World(monkeypatch, [line(a) for a in asins])
    w.refusals = {"B00": "定制品"}
    text = wf.run({"limit": "2"})
    window = asins[: 2 * ebay.ADMISSION_OVERSAMPLE]
    assert w.refresh_calls[0]["asins"] == window
    assert w.admit_calls[0]["asins"] == window and w.admit_calls[0]["want"] == 2
    assert [e[2] for e in w.writes() if e[0] == "reserve"] == ["B01", "B02"]   # 被挡的不占名额
    assert w.cells(2)["未上架理由"] == "定制品"
    assert w.cells(16)["未上架理由"] == "" and "没轮到 12" in text            # 窗口外不给原因


def test_the_wait_can_be_changed_or_turned_off(monkeypatch):
    w = World(monkeypatch, [line("B0A")])
    wf.run({"gap_wait": "0"})
    wf.run({"gap_wait": "45"})
    assert [c["wait_minutes"] for c in w.refresh_calls] == [0, 45]


def test_nothing_is_scraped_for_an_account_that_will_not_run_or_cannot_price(monkeypatch):
    w = World(monkeypatch, [line("B0A", "acct_a"), line("B0B", "acct_b"), line("B0C", "acct_c")],
              accounts=[acct("acct_a"), acct("acct_b"), acct("acct_c")])
    w.account_rows["acct_a"] = {}                               # 户口不齐:一条都不会动
    w.bands.pop("acct_b")                                       # 没有定价:不新上
    wf.run({})
    assert w.refresh_calls[0]["asins"] == ["B0C"]


def test_dry_run_does_not_push_scraping_but_says_it_would(monkeypatch):
    w = World(monkeypatch, [line("B0A")])
    text = wf.run({"dry_run": True})
    assert w.refresh_calls == [{"asins": ["B0A"], "execute": False,
                                "wait_minutes": ebay.SCRAPE_WAIT_MINUTES}]
    assert "不推采集" in text.splitlines()[0]


def test_a_failed_scrape_push_is_reported_and_does_not_block_listing(monkeypatch):
    w = World(monkeypatch, [line("B0A")])
    w.refresh_error = RuntimeError("采集服务连不上")
    text = wf.run({})
    assert w.writes() == [("reserve", "acct_a", "B0A"), ("submit", "acct_a", "B0A", False, "19.99")]
    assert "⚠ 采集:这一步出错了(RuntimeError:采集服务连不上),没刷到的行按现有数据过闸" in text


# ── 空跑 ─────────────────────────────────────────────────────────────

def test_dry_run_writes_nothing_anywhere_and_says_what_it_would_do(monkeypatch):
    w = World(monkeypatch, [line("B0DONE"), line("B0OLD"), line("B0FLY"), line("B0A"),
                            line("B0B"), line("B0C"), line("B0BAD")])
    w.registry = {"B0DONE": held("B0DONE", ebay.LISTING_PUBLISHED),
                  "B0OLD": held("B0OLD", ebay.LISTING_OFFER_OK),
                  "B0FLY": held("B0FLY", ebay.LISTING_ITEM_OK)}
    w.in_flight = {"EB0FLY"}
    w.refusals = {"B0BAD": "定制品"}
    w.owners = {"acme": "acct_a"}
    for name in ("reserve", "close_unsent"):
        monkeypatch.setattr(ebay_listings, name, lambda *a, _n=name: pytest.fail(f"空跑不许 {_n}"))
    monkeypatch.setattr(wf.ebay_submit, "submit", lambda *a, **k: pytest.fail("空跑不许提交"))
    text = wf.run({"dry_run": True})
    assert "[空跑]" in text.splitlines()[0] and w.sheet.writes == []
    assert "表上 7 行" in text and "已上架 1 行(不会重复上)" in text
    assert "将续跑 1 条(报价已建,还没发布 1)" in text
    assert "1 条有结果不明的提交,本轮不碰" in text
    assert "将占位 3 条,将领 UPC 3 个,将新占品牌 0 个" in text
    assert "B0A(第 5 行)→ 类目 63861,价 19.99:Towels B0A" in text
    assert "不上 1:定制品(如 B0BAD(第 8 行))" in text
    assert w.admit_calls[0]["cache_only"] is True
    assert w.admit_calls[0]["asins"] == ["B0A", "B0B", "B0C", "B0BAD"]      # 表上的先后


def test_dry_run_warns_when_the_account_is_not_set_up_but_still_judges_the_rows(monkeypatch):
    w = World(monkeypatch, [line("B0A")])
    w.account_rows = {}
    text = wf.run({"dry_run": True})
    assert "账号户口缺 付款政策、退货政策、物流政策、发货仓位" in text
    assert "真跑时这个账号一条都不会动" in text and "将占位 1 条" in text


# ── 真跑:表是入口 ───────────────────────────────────────────────────

def test_rows_are_listed_in_sheet_order_and_the_results_are_written_back(monkeypatch):
    """占一条发一条;发布后把码、类目、价格、数量、Yes、编号、日期、同步时间写回这一行。"""
    w = World(monkeypatch, [line("B0A", **{"未上架理由": "上一轮留下的"}), line("B0B")])
    text = wf.run({})
    assert w.writes() == [("reserve", "acct_a", "B0A"), ("submit", "acct_a", "B0A", False, "19.99"),
                          ("reserve", "acct_a", "B0B"), ("submit", "acct_a", "B0B", False, "19.99")]
    assert w.cells(2) == {"店铺": "acct_a", "ASIN": "B0A", "SKU": "EB0A", "eBay类目": "63861",
                          "eBay价格": "19.99", "eBay数量": "5", "是否上架": "Yes",
                          "eBay编号": "LB0A", "上架日期": "2026-12-10",
                          "最近同步时间": "2026-12-10 11:00", "未上架理由": ""}
    assert w.cells(3)["是否上架"] == "Yes"
    assert "发布 2 条" in text.splitlines()[0] and "回写表格行数 2" in text
    assert w.admit_calls == [{"account": "acct_a", "asins": ["B0A", "B0B"], "want": 2,
                              "cache_only": False}]


def test_a_row_that_fails_a_gate_gets_its_reason_in_the_sheet_and_is_not_submitted(monkeypatch):
    w = World(monkeypatch, [line("B0A"), line("B0B")])
    w.refusals = {"B0A": "类目没有映射(亚马逊节点 3741271)"}
    text = wf.run({})
    assert w.writes() == [("reserve", "acct_a", "B0B"), ("submit", "acct_a", "B0B", False, "19.99")]
    assert w.cells(2)["未上架理由"] == "类目没有映射(亚马逊节点 3741271)"
    assert w.cells(2)["是否上架"] == "" and w.cells(2)["SKU"] == ""
    assert "不上 1 行" in text.splitlines()[0]
    assert "不上 1:类目没有映射(亚马逊节点 3741271)(如 B0A(第 2 行))" in text


def test_running_again_does_not_relist_and_restores_cells_someone_cleared(monkeypatch):
    """上没上以库里的登记簿为准:表上的回写列被清了,下一轮按库里的写回去,不会重复上。"""
    w = World(monkeypatch, [line("B0A")])
    w.registry = {"B0A": held("B0A", ebay.LISTING_PUBLISHED)}
    text = wf.run({})
    assert w.writes() == [] and w.admit_calls == []
    assert (w.cells(2)["是否上架"], w.cells(2)["eBay编号"], w.cells(2)["SKU"]) == ("Yes", "LB0A", "EB0A")
    assert "原已上架 1" in text and "发布 0 条" in text.splitlines()[0]
    before = list(w.sheet.writes)
    wf.run({})
    assert w.sheet.writes == before                             # 没变化就一个格子都不写


def test_the_same_asin_given_to_two_stores_goes_to_the_first_and_the_other_is_told(monkeypatch):
    w = World(monkeypatch, [line("B0A", "acct_a"), line("B0A", "acct_b")],
              accounts=[acct("acct_a"), acct("acct_b")])
    wf.run({})
    assert w.writes() == [("reserve", "acct_a", "B0A"), ("submit", "acct_a", "B0A", False, "19.99")]
    assert w.cells(2)["是否上架"] == "Yes"
    assert w.cells(3)["未上架理由"] == "已被 eBay 账号 acct_a 占着(一个产品在 eBay 只能在一个账号上)"
    assert (w.cells(3)["SKU"], w.cells(3)["eBay编号"], w.cells(3)["是否上架"]) == ("", "", "")


def test_a_row_repeated_for_the_same_store_is_listed_once(monkeypatch):
    w = World(monkeypatch, [line("B0A"), line("B0B"), line("B0A")])
    summary = wf.run({})
    assert "表上有 1 行与前面的行重复(同店铺同 ASIN),只上一次" in summary
    assert [e for e in w.writes() if e[0] == "reserve"] == [("reserve", "acct_a", "B0A"),
                                                           ("reserve", "acct_a", "B0B")]
    assert w.cells(4) == w.cells(2) and w.cells(4)["是否上架"] == "Yes"   # 两行显示同一个结果


def test_a_row_hand_marked_as_listed_with_no_record_is_respected_and_named(monkeypatch):
    w = World(monkeypatch, [line("B0A", **{"是否上架": "Yes"}), line("B0B", **{"是否上架": "Unknown"}),
                            line("B0C", **{"是否上架": "No"})])
    text = wf.run({})
    assert w.writes() == [("reserve", "acct_a", "B0C"), ("submit", "acct_a", "B0C", False, "19.99")]
    assert "2 行表上手工标了已上架、库里却没有记录,没上" in text
    assert w.cells(2)["是否上架"] == "Yes" and w.cells(2)["SKU"] == ""      # 没被改动


def test_only_the_named_account_is_touched(monkeypatch):
    w = World(monkeypatch, [line("B0A", "acct_a"), line("B0B", "acct_b")],
              accounts=[acct("acct_a"), acct("acct_b")])
    wf.run({"account": "acct_b"})
    assert w.writes() == [("reserve", "acct_b", "B0B"), ("submit", "acct_b", "B0B", False, "19.99")]
    assert w.cells(2) == {**{h: "" for h in FakeSheet.HEADER}, "店铺": "acct_a", "ASIN": "B0A"}


# ── 真跑:续跑、在途、被拒 ───────────────────────────────────────────

def test_unfinished_rows_are_resumed_first_and_count_against_the_limit(monkeypatch):
    w = World(monkeypatch, [line("B0A"), line("B01"), line("B02"), line("B0B")])
    w.registry = {"B01": held("B01", ebay.LISTING_OFFER_OK, sent_price="18.50"),
                  "B02": held("B02", ebay.LISTING_ITEM_OK)}
    text = wf.run({"limit": "3"})
    assert w.writes() == [
        ("submit", "acct_a", "B01", True, None),                # 只剩发布:不带内容、不带新价格
        ("submit", "acct_a", "B02", False, "9.99"),             # 重新备的内容与价格
        ("reserve", "acct_a", "B0A"), ("submit", "acct_a", "B0A", False, "19.99")]
    assert w.admit_calls[0]["want"] == 1                        # 3 条里续跑用掉 2 条
    assert w.cells(3)["eBay价格"] == "18.50"                     # 建报价时的价格,没被重算的盖掉
    assert w.cells(5)["未上架理由"] == "" and w.cells(5)["是否上架"] == ""   # 没轮到:不给原因
    assert "没轮到 1" in text


def test_a_row_whose_content_cannot_be_rebuilt_is_left_alone_and_says_why(monkeypatch):
    w = World(monkeypatch, [line("B01")])
    w.registry = {"B01": held("B01")}
    w.prepared = {"B01": (None, None, "亚马逊数据超过 48 小时没更新或没采过")}
    wf.run({})
    assert w.writes() == []
    assert w.cells(2)["未上架理由"] == \
        "已占位,商品还没建,这一轮接不下去:亚马逊数据超过 48 小时没更新或没采过"
    assert w.cells(2)["SKU"] == "EB01" and w.cells(2)["是否上架"] == ""


def test_a_row_with_an_unsettled_call_is_not_touched_and_shows_unknown(monkeypatch):
    w = World(monkeypatch, [line("B0FLY")])
    w.registry = {"B0FLY": held("B0FLY", ebay.LISTING_OFFER_OK, sent_price="19.99")}
    w.in_flight = {"EB0FLY"}
    text = wf.run({})
    assert w.writes() == []
    assert (w.cells(2)["是否上架"], w.cells(2)["未上架理由"]) == ("Unknown", ebay_sheet.UNKNOWN_REASON)
    assert "1 条有结果不明的提交,本轮没碰" in text
    assert text.splitlines()[-1].endswith("python cli.py ebay_reconcile")


def test_a_publish_with_no_clear_answer_writes_unknown_not_yes(monkeypatch):
    w = World(monkeypatch, [line("B0A")])
    w.outcomes = {"B0A": (ebay_submit.UNKNOWN, "发布")}
    text = wf.run({})
    assert w.cells(2)["是否上架"] == "Unknown" and w.cells(2)["eBay编号"] == ""
    assert "结果不明 1 条" in text.splitlines()[0]


def test_a_rejection_puts_ebays_words_in_the_sheet_and_is_not_retried(monkeypatch):
    w = World(monkeypatch, [line("B0A")])
    w.outcomes = {"B0A": (ebay_submit.REJECTED, "发布")}
    wf.run({})
    assert w.cells(2)["未上架理由"] == "被 eBay 拒绝,不再自动上:Invalid category ID.(错误码 25005)"
    w.log.clear()
    wf.run({})
    assert w.writes() == []                                     # 被拒的行不会再自动上


def test_a_retryable_failure_says_so_in_the_sheet(monkeypatch):
    w = World(monkeypatch, [line("B0A")])
    w.outcomes = {"B0A": (ebay_submit.RETRY_LATER, "建报价")}
    text = wf.run({})
    assert w.cells(2)["未上架理由"] == "下轮再试:建报价这一步 eBay 暂时出错"
    assert "下轮再试 1" in text


def test_calls_that_died_before_sending_are_closed_at_the_start_and_reported(monkeypatch):
    w = World(monkeypatch, [line("B01")])
    w.registry = {"B01": held("B01", ebay.LISTING_OFFER_OK, sent_price="19.99")}
    w.unsent = {"acct_a": [("EB01", "offer_publish")]}
    text = wf.run({})
    assert w.writes() == [("submit", "acct_a", "B01", True, None)]
    assert "1 次调用上次在发出前就中断了,已记成没发出" in text


def test_reserved_listings_no_longer_on_the_sheet_are_not_resumed_but_named(monkeypatch):
    """表是入口:从表上删掉的行不再接着上;它还占着容量与 UPC,所以要说出来。"""
    w = World(monkeypatch, [line("B0A")])
    w.registry = {"B0GONE": held("B0GONE", ebay.LISTING_ITEM_OK)}
    text = wf.run({})
    assert ("submit", "acct_a", "B0GONE", False, "9.99") not in w.log
    assert "1 条占了位还没发布的刊登已不在上架表里,没续跑" in text


# ── 真跑:容量、定价、账号级问题 ─────────────────────────────────────

def test_a_full_account_lists_nothing_new_and_gives_no_per_row_reason(monkeypatch):
    w = World(monkeypatch, [line("B0A")], accounts=[acct(capacity=10)])
    w.used = {"acct_a": 10}
    text = wf.run({})
    assert w.admit_calls == [] and w.writes() == []
    assert "刊登容量 10 已满,表上还有 1 行没上" in text and w.cells(2)["未上架理由"] == ""


def test_new_listings_are_capped_by_remaining_capacity(monkeypatch):
    w = World(monkeypatch, [line(f"B0{i}") for i in range(5)], accounts=[acct(capacity=10)])
    w.used = {"acct_a": 8}
    text = wf.run({"limit": "50"})
    assert w.admit_calls[0]["want"] == 2 and "没轮到 3" in text


def test_an_account_without_pricing_resumes_but_lists_nothing_new(monkeypatch):
    w = World(monkeypatch, [line("B01"), line("B0A")])
    w.registry = {"B01": held("B01", ebay.LISTING_OFFER_OK, sent_price="19.99")}
    w.bands, w.band_problems = {}, {"acct_a": "区间不相接:一个止于 20,下一个起于 25"}
    text = wf.run({})
    assert w.writes() == [("submit", "acct_a", "B01", True, None)] and w.admit_calls == []
    assert w.cells(3)["未上架理由"] == "定价表:区间不相接:一个止于 20,下一个起于 25"
    assert "⚠ 定价表 acct_a:区间不相接" in text


def test_an_account_that_is_not_set_up_is_stopped_before_anything_is_reserved(monkeypatch):
    w = World(monkeypatch, [line("B0A", "acct_a"), line("B0B", "acct_b")],
              accounts=[acct("acct_a"), acct("acct_b")])
    w.account_rows["acct_a"] = {**ROW, "return_policy_id": None}
    text = wf.run({})
    assert w.writes() == [("reserve", "acct_b", "B0B"), ("submit", "acct_b", "B0B", False, "19.99")]
    first = text.splitlines()[0]
    assert "中止 1 个账号(acct_a)" in first and "发布 1 条" in first
    assert "本轮中止:账号户口缺 退货政策(先跑 ebay_bootstrap_account)" in text
    assert w.cells(2)["未上架理由"] == ""                        # 账号级的问题不写到每一行


def test_an_account_level_refusal_stops_that_account_only_and_is_not_retried(monkeypatch):
    w = World(monkeypatch, [line("B0A", "acct_a"), line("B0B", "acct_a"), line("B0C", "acct_b")],
              accounts=[acct("acct_a"), acct("acct_b")])
    limit_hit = _client.EbayApiError(400, [{"errorId": int(ebay.ERR_SELLING_LIMIT)}], "", "x")
    w.outcomes = {"B0A": stop("Selling limit exceeded", limit_hit)}
    text = wf.run({})
    assert w.writes() == [("reserve", "acct_a", "B0A"), ("submit", "acct_a", "B0A", False, "19.99"),
                          ("reserve", "acct_b", "B0C"), ("submit", "acct_b", "B0C", False, "19.99")]
    assert "本轮中止:eBay400:Selling limit exceeded" in text and "补试" not in text


def test_an_account_whose_request_never_left_is_retried_once_at_the_end(monkeypatch):
    """出口连不上:全部账号跑完后再来一遍。已经占位的那条走续跑,不会重新占位。"""
    w = World(monkeypatch, [line("B0A", "acct_a"), line("B0C", "acct_b")],
              accounts=[acct("acct_a"), acct("acct_b")])
    w.outcomes = {"B0A": [stop("连不上", not_sent()), (ebay_submit.PUBLISHED, "L1")]}
    text = wf.run({})
    assert w.writes() == [
        ("reserve", "acct_a", "B0A"), ("submit", "acct_a", "B0A", False, "19.99"),
        ("reserve", "acct_b", "B0C"), ("submit", "acct_b", "B0C", False, "19.99"),
        ("submit", "acct_a", "B0A", False, "9.99")]             # 补试:续跑,没有第二次占位
    assert "发布 2 条" in text.splitlines()[0] and "中止" not in text.splitlines()[0]
    assert "补试过一遍的账号:acct_a" in text and w.cells(2)["是否上架"] == "Yes"


def test_a_second_failure_on_the_retry_pass_is_final(monkeypatch):
    w = World(monkeypatch, [line("B0A")])
    w.outcomes = {"B0A": stop("连不上", not_sent())}
    text = wf.run({})
    assert [e[0] for e in w.writes()] == ["reserve", "submit", "submit"]   # 只补试一遍
    assert "中止 1 个账号(acct_a)" in text.splitlines()[0] and "网络未达:连不上" in text
    assert w.cells(2)["SKU"] == "EB0A" and w.cells(2)["是否上架"] == ""     # 占了位,还没上


def test_a_run_of_unknown_outcomes_stops_the_account(monkeypatch):
    """结果不明的提交占着位、占着 UPC 且不许回收:接连出现就别再往下发了。"""
    w = World(monkeypatch, [line(f"B0{i}") for i in range(6)])
    w.outcomes = {f"B0{i}": (ebay_submit.UNKNOWN, "建商品") for i in range(6)}
    text = wf.run({})
    assert len([e for e in w.writes() if e[0] == "submit"]) == ebay.UNKNOWN_STREAK_STOP
    assert f"连续 {ebay.UNKNOWN_STREAK_STOP} 条提交结果不明" in text
    assert w.sheet.col("是否上架") == ["Unknown"] * 3 + [""] * 3


def test_an_empty_upc_pool_stops_reserving_for_every_account(monkeypatch):
    w = World(monkeypatch, [line("B0A", "acct_a"), line("B0B", "acct_a"), line("B0C", "acct_b")],
              accounts=[acct("acct_a"), acct("acct_b")])
    w.reserve_refusals = {"B0A": "UPC 池余量不足"}
    text = wf.run({})
    assert w.writes() == [] and w.log == [("refresh", 3), ("refused", "B0A")]
    assert [c["account"] for c in w.admit_calls] == ["acct_a"]  # 后面的账号不再准入
    assert "UPC 池余量不足" in text.splitlines()[0]
    assert w.cells(2)["未上架理由"] == "没占上位:UPC 池余量不足"


def test_a_lost_race_for_one_product_does_not_stop_the_rest(monkeypatch):
    w = World(monkeypatch, [line("B0A"), line("B0B")])
    w.reserve_refusals = {"B0A": "产品已被账号 acct_b 占着(状态 reserved)"}
    wf.run({})
    assert w.writes() == [("reserve", "acct_a", "B0B"), ("submit", "acct_a", "B0B", False, "19.99")]
    assert w.cells(2)["未上架理由"] == "没占上位:产品已被账号 acct_b 占着(状态 reserved)"


def test_an_unexpected_error_in_one_account_spares_the_others_and_fails_the_run(monkeypatch):
    w = World(monkeypatch, [line("B0A", "acct_a"), line("B0C", "acct_b")],
              accounts=[acct("acct_a"), acct("acct_b")])
    w.outcomes = {"B0A": RuntimeError("登记行 EB0A 不在预期的状态 reserved")}
    with pytest.raises(RuntimeError) as e:
        wf.run({})
    text = str(e.value)
    assert ("submit", "acct_b", "B0C", False, "19.99") in w.log
    assert "出错 1 个账号(acct_a)" in text.splitlines()[0]
    assert "出错中断:RuntimeError:登记行 EB0A 不在预期的状态" in text
    assert w.cells(3)["是否上架"] == "Yes"                       # 别的账号的结果照样回写了


def test_a_failed_write_back_is_reported_but_does_not_undo_the_listing(monkeypatch):
    """表写不上不影响已经上架的:库里有账,下一轮会再写。"""
    w = World(monkeypatch, [line("B0A")])
    w.sheet.fail_writes = RuntimeError("飞书 500")
    text = wf.run({})
    assert "发布 1 条" in text.splitlines()[0] and "表格没回写" in text.splitlines()[0]
    assert "上架表没回写成功" in text and w.registry["B0A"]["status"] == ebay.LISTING_PUBLISHED
    w.sheet.fail_writes = None
    w.log.clear()
    wf.run({})
    assert w.writes() == [] and w.cells(2)["是否上架"] == "Yes"   # 下一轮补上,且不重复上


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




def test_reconcile_writes_the_settled_result_back_to_the_sheet(rc_world, monkeypatch):
    """对账把「结果不明」查清楚后,表上的 Unknown 变成 Yes。"""
    sheet = FakeSheet(monkeypatch, rows=[
        line("B0A", **{"是否上架": "Unknown", "未上架理由": ebay_sheet.UNKNOWN_REASON, "SKU": "EB0A"}),
        line("B0Z", "someone_else", **{"是否上架": "Unknown"})])
    monkeypatch.setattr(rc.db, "pg_conn", contextlib.nullcontext)
    monkeypatch.setattr(ebay_listings, "for_asins", lambda c, env, asins: {
        "B0A": held("B0A", ebay.LISTING_PUBLISHED)} if "B0A" in asins else {})
    monkeypatch.setattr(ebay_listings, "in_flight_skus", lambda c, env, n: [])
    text = rc.run({})
    assert sheet.row(2)["是否上架"] == "Yes" and sheet.row(2)["eBay编号"] == "LB0A"
    assert sheet.row(2)["未上架理由"] == ""
    assert sheet.row(3)["是否上架"] == "Unknown"                 # 不是这次对账的账号:不动
    assert "回写表格行数 1" in text


def test_reconcile_dry_run_does_not_touch_the_sheet(rc_world, monkeypatch):
    sheet = FakeSheet(monkeypatch, rows=[line("B0A", **{"是否上架": "Unknown"})])
    rc.run({"dry_run": True})
    assert sheet.reads == 0 and sheet.writes == []


def test_reconcile_survives_a_sheet_that_cannot_be_written(rc_world, monkeypatch):
    """库里已经落定:表写不上只告警,不把对账记成失败。"""
    FakeSheet(monkeypatch, registered=False)
    text = rc.run({})
    assert "上架表没回写成功" in text and "没有未落定的提交" in text


# ── 沙箱 PG:真的登记簿、流水、UPC 池,加一张假的上架表 ───────────────

import os        # noqa: E402
import socket    # noqa: E402
import uuid      # noqa: E402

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
    """独立环境名隔离的一套真表:账号户口一行、UPC 三个;eBay 接口与准入是假的,表是假表。"""
    import psycopg
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    monkeypatch.setattr(ebay_submit.time, "sleep", lambda s: None)
    env = f"t_{uuid.uuid4().hex[:10]}"
    monkeypatch.setattr(ebay, "env", lambda: env)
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

    sheet = FakeSheet(monkeypatch, rows=[line(a, "acct_pg") for a in asins])
    content = {a: {"title": f"Cotton Towels {a}", "description": "Soft.",
                   "image_urls": ["https://img.example/1.jpg"],
                   "aspects": {"Brand": ["Unbranded"]}, "signature": f"sig-{a}"} for a in asins}
    api = {"sent": {}, "publish_error": {}, "calls": [], "refuse": {}}

    def admit(conn, a, bands, names, *, want, cache_only=False):
        out = {"ready": [], "reasons": {}, "untouched": [], "unsynced_categories": []}
        for asin in names:
            if len(out["ready"]) >= want:
                out["untouched"].append(asin)
            elif asin in api["refuse"]:
                out["reasons"][asin] = api["refuse"][asin]
            else:
                out["ready"].append({"asin": asin, "brand_key": f"brand-{tag.lower()}",
                                     "category_id": "63861", "price": "19.99",
                                     "content": content[asin]})
        return out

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
    m(wf.ebay_refresh, "refresh", lambda asins, *, execute, wait_minutes: [])
    m(wf.ebay_accounts, "load_accounts", lambda names=None: ([account], {}, ""))
    m(rc.ebay_accounts, "load_accounts", lambda names=None: ([account], {}, ""))
    m(wf.ebay_pricing, "load_bands", lambda: ({account["name"]: BANDS}, {}))
    m(wf.ebay_admission, "admit", admit)
    m(wf.ebay_admission, "prepare_listed",
      lambda conn, a, bands, listing, *, cache_only=False: (content[listing["asin"]], "19.99", ""))
    m(ebay_submit.inventory, "put_inventory_item", put)
    m(ebay_submit.inventory, "get_inventory_item",
      lambda acc, sku: {"product": api["sent"][sku]["product"]} if sku in api["sent"] else None)
    m(ebay_submit.inventory, "create_offer", create)
    m(ebay_submit.inventory, "publish_offer", publish)
    yield {"env": env, "account": account, "asins": asins, "upcs": upcs, "api": api,
           "sheet": sheet}
    with psycopg.connect(_DSN) as c:
        for table in (ebay.CALLS_TABLE, ebay.LISTINGS_TABLE, ebay.BRAND_CLAIMS_TABLE,
                      ebay.ACCOUNTS_TABLE):
            c.execute(f"DELETE FROM {table} WHERE env = %s", (env,))
        c.execute("DELETE FROM catalog.upc_pool WHERE upc = ANY(%s)", (upcs,))


@needs_pg
def test_pg_dry_run_leaves_every_table_and_the_sheet_untouched(pg_world):
    text = wf.run({"dry_run": True})
    env = pg_world["env"]
    assert "将占位 3 条,将领 UPC 3 个,将新占品牌 1 个" in text
    assert _db(f"SELECT count(*) FROM {ebay.LISTINGS_TABLE} WHERE env = %s", env) == [(0,)]
    assert _db(f"SELECT count(*) FROM {ebay.CALLS_TABLE} WHERE env = %s", env) == [(0,)]
    assert _db(f"SELECT count(*) FROM {ebay.BRAND_CLAIMS_TABLE} WHERE env = %s", env) == [(0,)]
    assert _db("SELECT count(*) FROM catalog.upc_pool WHERE upc = ANY(%s) AND status <> ''",
               pg_world["upcs"]) == [(0,)]
    assert pg_world["api"]["calls"] == [] and pg_world["sheet"].writes == []


@needs_pg
def test_pg_a_limited_run_lists_that_many_rows_books_everything_and_fills_the_sheet(pg_world):
    env, sheet, asins = pg_world["env"], pg_world["sheet"], pg_world["asins"]
    pg_world["api"]["refuse"][asins[1]] = "定制品"
    text = wf.run({"limit": "1"})
    assert "发布 1 条" in text.splitlines()[0]
    sku, status, price, qty = _db(
        f"SELECT sku, status, sent_price::float, sent_qty FROM {ebay.LISTINGS_TABLE} "
        "WHERE env = %s", env)[0]
    assert (status, price, qty) == ("published", 19.99, 5)
    first = sheet.row(2)
    assert (first["SKU"], first["是否上架"], first["eBay价格"], first["eBay类目"]) == \
        (sku, "Yes", "19.99", "63861")
    assert first["eBay编号"].startswith("LOF") and len(first["上架日期"]) == 10
    assert sheet.row(3)["未上架理由"] == "" and sheet.row(4)["未上架理由"] == ""   # 没轮到:不给原因

    # 第二轮不限条数:第 3 行被闸挡下并写明原因,第 4 行上架;第 2 行不重复上
    text = wf.run({})
    assert "发布 1 条" in text.splitlines()[0] and "原已上架 1" in text
    assert sheet.row(3)["未上架理由"] == "定制品" and sheet.row(3)["是否上架"] == ""
    assert sheet.row(4)["是否上架"] == "Yes"
    assert _db(f"SELECT count(*) FROM {ebay.LISTINGS_TABLE} WHERE env = %s AND "
               "status = 'published'", env) == [(2,)]
    assert _db("SELECT count(*) FROM catalog.upc_pool WHERE upc = ANY(%s) AND status = 'used'",
               pg_world["upcs"]) == [(2,)]
    assert _db(f"SELECT step, count(*) FROM {ebay.CALLS_TABLE} WHERE env = %s AND "
               "status = 'success' GROUP BY step ORDER BY step", env) == \
        [("item_put", 2), ("offer_create", 2), ("offer_publish", 2)]


@needs_pg
def test_pg_an_unknown_publish_shows_unknown_until_reconcile_settles_it(pg_world, monkeypatch):
    env, api, sheet = pg_world["env"], pg_world["api"], pg_world["sheet"]
    api["publish_error"]["*"] = _client.EbayTransportError(
        "acct_pg POST /publish", httpx.ReadTimeout("t"), maybe_sent=True, direct=True)
    text = wf.run({"limit": "1"})
    assert "结果不明 1 条" in text.splitlines()[0]
    assert (sheet.row(2)["是否上架"], sheet.row(2)["未上架理由"]) == \
        ("Unknown", ebay_sheet.UNKNOWN_REASON)
    assert sheet.row(2)["eBay价格"] == "19.99" and sheet.row(2)["eBay编号"] == ""

    # 没对账就再跑:这条在途,不碰、不重发
    publishes = api["calls"].count("publish")
    text = wf.run({"limit": "1"})
    assert "1 条有结果不明的提交,本轮没碰" in text
    assert api["calls"].count("publish") == publishes + 1       # 多出来的那次是下一行的
    assert sheet.row(2)["是否上架"] == "Unknown" and sheet.row(3)["是否上架"] == "Yes"

    # 对账:eBay 说报价已经发布 → 收编;表上的 Unknown 变成 Yes
    monkeypatch.setattr(ebay_submit.inventory, "get_offer", lambda acc, oid: {
        "offerId": oid, "status": "PUBLISHED", "listing": {"listingId": "110"}})
    text = rc.run({})
    assert "已达 1,未达 0,读不到 0" in text.splitlines()[0]
    assert (sheet.row(2)["是否上架"], sheet.row(2)["eBay编号"], sheet.row(2)["未上架理由"]) == \
        ("Yes", "110", "")
    assert _db(f"SELECT status, settled_by FROM {ebay.CALLS_TABLE} WHERE env = %s AND "
               "step = 'offer_publish' ORDER BY id LIMIT 1", env) == [("success", "reconcile")]
