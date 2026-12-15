"""services/ebay_sheet:「eBay 上架表」的读、投影、回写(设计 §6.1)。

表格用内存里的假表顶替(tests/_ebay_fakes.FakeSheet),接的是真实代码走的那几个
飞书通道函数,所以按表头认列、拼范围、只写变化的格子都是真跑的。
"""

from datetime import datetime, timezone

import pytest

from _ebay_fakes import FakeSheet
from registry import ebay
from services import ebay_sheet as es


def listing(asin="B0A", status=ebay.LISTING_PUBLISHED, account="acct_a", **over):
    row = {"sku": f"E{asin}", "account": account, "asin": asin, "category_id": "63861",
           "status": status, "listing_id": None, "sent_price": None, "published_at": None,
           "last_error": None}
    if status == ebay.LISTING_PUBLISHED:
        row.update(listing_id="110551913981", sent_price="19.90", sent_qty=5,
                   sent_at=datetime(2026, 12, 12, 1, 5, tzinfo=timezone.utc),
                   published_at=datetime(2026, 12, 10, 18, 30, tzinfo=timezone.utc))
    row.update(over)
    return row


# ── 读 ───────────────────────────────────────────────────────────────

def test_rows_are_read_by_header_name_whatever_the_column_order(monkeypatch):
    header = ["备注", "ASIN", "未上架理由", "店铺", "SKU", "eBay价格", "是否上架", "eBay编号",
              "上架日期", "eBay类目", "最近同步时间", "eBay数量"]
    FakeSheet(monkeypatch, header=header, rows=[
        {"店铺": "acct_a", "ASIN": "B0A", "备注": "运营自己加的列"},
        {},                                                     # 空行跳过
        {"店铺": " acct_b ", "ASIN": "B0B", "是否上架": "Yes", "SKU": "EOLD"},
        {"ASIN": "B0C"},                                        # 只填了一半:照样返回
    ])
    rows = es.read_rows()
    assert [(r["rownum"], r["store"], r["asin"], r["listed"], r["sku"]) for r in rows] == [
        (2, "acct_a", "B0A", "", ""), (4, "acct_b", "B0B", "Yes", "EOLD"), (5, "", "B0C", "", "")]
    assert "备注" not in rows[0] and set(rows[0]) == set(ebay.LISTING_SHEET.columns) | {"rownum"}


def test_an_empty_sheet_reads_as_no_rows(monkeypatch):
    FakeSheet(monkeypatch)
    assert es.read_rows() == []


@pytest.mark.parametrize("header", [
    [h for h in FakeSheet.HEADER if h != "未上架理由"],                # 少一列
    [h for h in FakeSheet.HEADER if h != "eBay数量"],                  # 少了同步回写的那一列
    list(FakeSheet.HEADER) + ["SKU"],                                  # 重复
])
def test_a_header_that_does_not_match_refuses_all_reads_and_writes(monkeypatch, header):
    """列认不准就会把值写进别人的列,而且不报错:宁可这一轮不跑。"""
    sheet = FakeSheet(monkeypatch, header=header, rows=[{"店铺": "acct_a", "ASIN": "B0A"}])
    with pytest.raises(es.HeaderMismatch):
        es.read_rows()
    with pytest.raises(es.HeaderMismatch):
        es.write([(2, ["sku"], ["EK7"])])
    assert sheet.writes == []


def test_an_unregistered_sheet_says_which_settings_to_fill(monkeypatch):
    FakeSheet(monkeypatch, registered=False)
    with pytest.raises(LookupError, match="eBay 上架表") as e:
        es.read_rows()
    assert "FEISHU_EBAY_SHEET_TOKEN" in str(e.value) and "FEISHU_EBAY_LISTING_SHEET_ID" in str(e.value)


def test_header_names_are_registered_and_no_column_letter_is_hardcoded():
    """表头文字只在 registry 出生;代码里既不写中文表头,也不写列字母。"""
    import ast
    import inspect
    import re
    tree = ast.parse(inspect.getsource(es))
    docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                  if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and node.body
                  and isinstance(node.body[0], ast.Expr)
                  and isinstance(node.body[0].value, ast.Constant)}
    literals = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)
                and isinstance(node.value, str) and id(node) not in docstrings]
    heads = set(ebay.LISTING_SHEET.headers.values())
    assert not [x for x in literals if x in heads]
    assert not [x for x in literals if re.fullmatch(r"[A-Z]{1,2}\d+(:[A-Z]{1,2}\d+)?", x)]
    assert [x for x in literals if x == "A"] == ["A"]           # 只有「从第一列读起」这一处
    assert set(ebay.LISTING_SHEET.headers) == set(ebay.LISTING_SHEET.columns)
    assert set(es.MACHINE_FIELDS) == set(ebay.LISTING_SHEET.columns) - {"store", "asin"}
    assert es.MACHINE_FIELDS[0] == "sku" and es.MACHINE_FIELDS[-1] == "listed"


# ── 投影:表上该显示什么 ─────────────────────────────────────────────

ROW = {"rownum": 2, "store": "acct_a", "asin": "B0A"}


def test_a_published_listing_shows_yes_with_its_number_date_and_price():
    want = es.desired(ROW, listing(), False, "上一轮留下的原因")
    assert want == {"sku": "EB0A", "category": "63861", "price": "19.90", "qty": "5",
                    "listed": "Yes", "listing_id": "110551913981",
                    "list_date": "2026-12-11",                 # 北京时间的日期
                    "synced_at": "2026-12-12 09:05",           # eBay 最近一次确认收下的时刻,北京时间
                    "not_listed_reason": ""}


def test_the_price_and_quantity_shown_are_the_ones_ebay_last_confirmed():
    """同步清零成功后登记簿里是 0,表上跟着是 0;同步没确认的值不会出现在表上。"""
    zeroed = listing(sent_qty=0, sent_price="21.49",
                     sent_at=datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc))
    want = es.desired(ROW, zeroed, False, None)
    assert (want["qty"], want["price"], want["synced_at"], want["listed"]) == \
        ("0", "21.49", "2026-12-15 12:00", "Yes")               # 数量 0 仍是已上架:不下架
    never = listing(status=ebay.LISTING_ITEM_OK)                # 还没建报价:没有确认过的值
    assert not {"qty", "price", "synced_at"} & set(es.desired(ROW, never, False, None))


def test_a_listing_with_an_unsettled_call_shows_unknown():
    want = es.desired(ROW, listing(status=ebay.LISTING_OFFER_OK, sent_price="19.90"), True, None)
    assert (want["listed"], want["not_listed_reason"], want["price"]) == \
        ("Unknown", es.UNKNOWN_REASON, "19.90")
    assert "listing_id" not in want


def test_a_rejected_listing_shows_ebays_own_words():
    row = listing(status=ebay.LISTING_REJECTED, last_error={
        "status": 400, "error_ids": ["25005"],
        "errors": [{"errorId": 25005, "message": "Invalid category ID."}]})
    want = es.desired(ROW, row, False, None)
    assert want["listed"] == ""
    assert want["not_listed_reason"] == "被 eBay 拒绝,不再自动上:Invalid category ID.(错误码 25005)"
    overwritten = listing(status=ebay.LISTING_REJECTED,
                          last_error={"local": "catalog_overwrite", "fields": ["title"]})
    assert "商品内容被 eBay 目录改写(title)" in es.desired(ROW, overwritten, False, None)[
        "not_listed_reason"]


def test_a_row_still_in_progress_keeps_its_reason_unless_this_run_gives_one():
    half = listing(status=ebay.LISTING_ITEM_OK)
    assert "not_listed_reason" not in es.desired(ROW, half, False, None)
    assert es.desired(ROW, half, False, "下轮再试:建报价这一步 eBay 暂时出错")[
        "not_listed_reason"].startswith("下轮再试")
    assert es.desired(ROW, half, False, None)["listed"] == ""


def test_a_row_with_no_record_is_left_alone_except_for_this_runs_reason():
    assert es.desired(ROW, None, False, None) == {}             # 人手工标的东西不碰
    assert es.desired(ROW, None, False, "定制品") == {"not_listed_reason": "定制品"}


def test_only_cells_that_differ_are_written_and_a_price_shown_differently_is_not_a_change():
    rows = [{**ROW, "sku": "EB0A", "category": "63861", "price": "19.9", "qty": "5.0",
             "listed": "Yes", "listing_id": "110551913981", "list_date": "2026-12-11",
             "synced_at": "2026-12-12 09:05", "not_listed_reason": ""},
            {"rownum": 3, "store": "acct_a", "asin": "B0B", "sku": "", "category": "", "price": "",
             "qty": "", "listed": "Unknown", "listing_id": "", "list_date": "", "synced_at": "",
             "not_listed_reason": "旧"}]
    got = es.changes(rows, {"B0A": listing("B0A"), "B0B": listing("B0B")}, set(), {})
    assert [g[0] for g in got] == [3]                           # 第 2 行一个格子都没变
    assert got[0][1] == ["sku", "category", "price", "qty", "listing_id", "list_date",
                         "synced_at", "not_listed_reason", "listed"]   # SKU 最先、是否上架最后


def test_another_accounts_listing_is_never_projected_onto_this_row():
    """产品被别的账号占着:这一行不显示人家的码和编号,只收到调用方给的原因。"""
    rows = [{**ROW, "sku": "", "listed": "", "not_listed_reason": ""}]
    got = es.changes(rows, {"B0A": listing(account="acct_b")}, set(),
                     {2: "已被 eBay 账号 acct_b 占着"})
    assert got == [(2, ["not_listed_reason"], ["已被 eBay 账号 acct_b 占着"])]


# ── 写 ───────────────────────────────────────────────────────────────

def test_writes_land_in_the_right_columns_after_the_owner_reorders_them(monkeypatch):
    header = ["未上架理由", "店铺", "自己加的", "ASIN", "是否上架", "SKU", "eBay价格", "eBay编号",
              "上架日期", "eBay类目", "eBay数量", "最近同步时间"]
    sheet = FakeSheet(monkeypatch, header=header, rows=[
        {"店铺": "acct_a", "ASIN": "B0A", "未上架理由": "旧原因", "自己加的": "别动我"},
        {"店铺": "acct_a", "ASIN": "B0B"}])
    rows = es.read_rows()
    updates = es.changes(rows, {"B0A": listing("B0A")}, set(), {3: "定制品"})
    assert es.write(updates) == 2
    assert sheet.row(2) == {"未上架理由": "", "店铺": "acct_a", "自己加的": "别动我", "ASIN": "B0A",
                            "是否上架": "Yes", "SKU": "EB0A", "eBay价格": "19.90",
                            "eBay编号": "110551913981", "上架日期": "2026-12-11",
                            "eBay类目": "63861", "eBay数量": "5",
                            "最近同步时间": "2026-12-12 09:05"}
    assert sheet.row(3)["未上架理由"] == "定制品" and sheet.row(3)["SKU"] == ""


def test_a_dry_write_touches_nothing(monkeypatch):
    sheet = FakeSheet(monkeypatch, rows=[{"店铺": "acct_a", "ASIN": "B0A"}])
    assert es.write([(2, ["sku"], ["EK7"])], execute=False) == 0
    assert sheet.writes == [] and es.write([]) == 0
