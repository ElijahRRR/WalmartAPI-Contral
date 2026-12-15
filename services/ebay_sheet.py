"""「eBay 上架表」的读写(registry.ebay.LISTING_SHEET;设计 docs/ebay_design.md §6.1)。

这张表是上架的入口:「店铺」「ASIN」两列由人填,一行 = 让这个 eBay 账号上这个产品;
其余列由程序回写(上架、对账、同步收尾时都回写)。做法与沃尔玛上架表同一套:

  · **列按表头名定位**(`services/sheet_layout`),源码里没有写死的列字母。表头缺失
    或重复 → 整轮拒绝读写,宁可不跑也不写错列。
  · 读只走 `feishu.sheet_values_rows`,写只走 `feishu.sheet_write_ranges`。

**表只定「上什么」,不是判据。** 上没上、上到哪一步、编号是多少,一律以库里的登记簿
为准;程序回写的列是登记簿的投影(`desired`)。投影每轮重算、只写有变化的格子,
所以某次回写失败、或有人误改了这几列,下一轮会自己改回来。
"""

import logging

from api import feishu
from registry import ebay
from services import ebay_listings, sheet_layout

logger = logging.getLogger("services.ebay_sheet")

HeaderMismatch = sheet_layout.HeaderMismatch

#: 程序回写的列,也是回写时的先后:SKU 最先、「是否上架」最后 —— 写入跨多个请求而
#: 中途失败时,最多留下「有码还没标上架」的行,不会出现「标了上架却没有码」。
MACHINE_FIELDS = ("sku", "category", "price", "qty", "listing_id", "list_date", "synced_at",
                  "not_listed_reason", "listed")

UNKNOWN_REASON = "有提交结果不明,先跑 ebay_reconcile"

#: 进程内列布局缓存(每进程读一次表头行);测试用 `reset_layout_cache()` 清掉。
_LAYOUT: dict[str, int] | None = None


def reset_layout_cache() -> None:
    """输入:无 → 输出:无。清空列布局缓存,下次用时重读表头行。"""
    global _LAYOUT
    _LAYOUT = None


def _sheet():
    """输入:无 → 输出:登记条目;没登记就报错并写明要填哪两个变量。"""
    try:
        return ebay.LISTING_SHEET.require()
    except LookupError as e:
        raise LookupError(
            f"{e}\n→ 「{ebay.LISTING_SHEET.name}」登记在 <DATA_ROOT>/.env:FEISHU_EBAY_SHEET_TOKEN、"
            "FEISHU_EBAY_LISTING_SHEET_ID(建表步骤见 docs/ebay_runbook.md 第八节)") from e


def _read_header_row() -> list[str]:
    return sheet_layout.read_header_row(_sheet())


def _index_map() -> dict[str, int]:
    """输入:无 → 输出:{字段名: 1-based 列号};表头对不上抛 HeaderMismatch(fail-closed)。"""
    global _LAYOUT
    if _LAYOUT is None:
        _LAYOUT = sheet_layout.resolve(ebay.LISTING_SHEET, _read_header_row())
    return _LAYOUT


def read_rows() -> list[dict]:
    """输入:无 → 输出:表内数据行 [{rownum, store, asin, sku, …}](键 = 登记的字段名)。

    「店铺」「ASIN」都空的行跳过;只填了一个的行照样返回(由调用方点名「这行没填全」)。
    取值按物理列号回填字段名,所有者挪了列顺序也对得上;登记之外的列读进来就丢掉。
    """
    sheet = _sheet()
    idx = _index_map()
    total = feishu.sheet_row_count(sheet)
    if total < 2:
        return []
    width = max(idx.values())
    by_pos = {i: f for f, i in idx.items()}
    rows = []
    for rownum, raw in feishu.sheet_values_rows(sheet, "A", feishu._col_letter(width), 2, total):
        cells = [(str(c).strip() if c is not None else "") for c in raw] + [""] * width
        row = {f: cells[i - 1] for i, f in by_pos.items()}
        if row["store"] or row["asin"]:
            row["rownum"] = rownum
            rows.append(row)
    return rows


def _price_text(value) -> str:
    return "" if value is None else f"{float(value):.2f}"


def _time_text(value) -> str:
    """时刻 → 北京时间「年-月-日 时:分」;没有回空串。"""
    return value.astimezone(ebay.CN_TZ).strftime("%Y-%m-%d %H:%M") if value else ""


def desired(row: dict, listing: dict | None, in_flight: bool, reason: str | None) -> dict:
    """输入:表上一行 + 它在登记簿里的行(本店铺名下的;没有为 None)+ 是否在途 +
    本轮给的原因(没有为 None)→ 输出:{字段: 应该是什么}(只含本函数说得出的列)。

    没有登记行:只有本轮给了原因才动「未上架理由」,别的列不碰(可能是人手工标的)。
    有登记行:码、类目跟登记簿;价格、数量是 **eBay 最近一次确认收下的值**(同步改价、
    清零、回补成功后跟着变),「最近同步时间」是那次确认的时刻 —— 同步核对过、但值没变
    的行,这一格不动;已发布 → Yes + 编号 + 日期、清掉理由;在途 → Unknown;被拒 →
    理由取登记簿里 eBay 的原话;其余(占了位还没发完)→ 本轮给了原因就写,没给就不动。
    """
    out: dict = {}
    if listing is None:
        if reason is not None:
            out["not_listed_reason"] = reason
        return out
    out["sku"] = listing["sku"]
    out["category"] = str(listing.get("category_id") or "")
    if listing.get("sent_price") is not None:
        out["price"] = _price_text(listing["sent_price"])
    if listing.get("sent_qty") is not None:
        out["qty"] = str(listing["sent_qty"])
    if listing.get("sent_at") is not None:
        out["synced_at"] = _time_text(listing["sent_at"])
    status = listing["status"]
    if status == ebay.LISTING_PUBLISHED:
        published = listing.get("published_at")
        out.update(listed=ebay.LISTED_YES, listing_id=str(listing.get("listing_id") or ""),
                   list_date=published.astimezone(ebay.CN_TZ).strftime("%Y-%m-%d")
                   if published else "", not_listed_reason="")
    elif in_flight:
        out.update(listed=ebay.LISTED_UNKNOWN, not_listed_reason=UNKNOWN_REASON)
    elif status == ebay.LISTING_REJECTED:
        why = ebay_listings.error_text(listing.get("last_error")) or "原因见登记簿"
        out.update(listed="", not_listed_reason=f"被 eBay 拒绝,不再自动上:{why}")
    else:
        out["listed"] = ""
        if reason is not None:
            out["not_listed_reason"] = reason
    return out


def _same(field: str, have: str, want: str) -> bool:
    if field in ("price", "qty"):
        try:
            return float(have) == float(want)       # 表里显示 19.9、库里是 19.90,不算变化
        except ValueError:
            return have == want
    return have == want


def changes(rows: list[dict], listings: dict[str, dict], in_flight: set[str],
            reasons: dict[int, str]) -> list[tuple[int, list[str], list]]:
    """输入:表上的行 + {asin: 登记行} + 在途的 SKU + {行号: 本轮原因} → 输出:
    [(行号, 字段序列, 值序列)],只含与表上现值不同的格子。

    一行对应的登记行必须是**它自己那个店铺**名下的:产品被别的账号占着时,这一行
    不投影那个账号的码和编号(只会收到调用方给的「已被某账号占着」)。
    """
    out = []
    for row in rows:
        listing = listings.get(row["asin"])
        if listing is not None and listing["account"] != row["store"]:
            listing = None
        want = desired(row, listing, bool(listing and listing["sku"] in in_flight),
                       reasons.get(row["rownum"]))
        fields = [f for f in MACHINE_FIELDS if f in want and not _same(f, row.get(f, ""), want[f])]
        if fields:
            out.append((row["rownum"], fields, [want[f] for f in fields]))
    return out


def write(updates: list[tuple[int, list[str], list]], execute: bool = True) -> int:
    """输入:`changes` 的产物 → 输出:写了几行。`execute=False` 只记日志不写。"""
    if not updates:
        return 0
    if not execute:
        for rownum, fields, values in updates[:20]:
            logger.info("[DRY-RUN] 将回写 eBay 上架表第 %d 行:%s", rownum,
                        dict(zip(fields, values)))
        return 0
    feishu.sheet_write_ranges(
        ebay.LISTING_SHEET, sheet_layout.rows_ranges(ebay.LISTING_SHEET, _index_map(), updates))
    return len(updates)


def project(conn, env: str, rows: list[dict], reasons: dict[int, str] | None = None,
            execute: bool = True) -> int:
    """输入:连接 + 环境 + 表上的行(+ 本轮各行的原因)→ 输出:回写了几行。

    从登记簿重读这些产品的现状,算出每行应有的值,只把变了的格子写回去。上架与
    对账收尾时都调它:对账把「结果不明」查清楚之后,表上的 Unknown 就是在这里变成
    Yes 或清掉的。
    """
    asins = sorted({r["asin"] for r in rows if r["asin"]})
    listings = ebay_listings.for_asins(conn, env, asins)
    in_flight: set[str] = set()
    for account in {l["account"] for l in listings.values()}:
        in_flight.update(ebay_listings.in_flight_skus(conn, env, account))
    return write(changes(rows, listings, in_flight, reasons or {}), execute=execute)
