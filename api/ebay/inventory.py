"""Sell Inventory 接口:建商品、建报价、发布、反查、改价改库存。

**每个函数对应官方规范 `refdata/specs/ebay/sell_inventory_v1_oas3.json` 里的一个
operationId**(写在各自 docstring 里),路径、请求头、成功码、「找不到」的码都照
规范写,不凭记忆。只做接口适配:原样返回,不判业务。

三步上架:createOrReplaceInventoryItem → createOffer → publishOffer。
⚠ 写调用不在本层重试、也不在失败后自动换别的端点(见 _client 头注)。
"""

from urllib.parse import quote

from api.ebay import _client
from registry import ebay

#: 规范:getOffers 的 limit「不传时每页最多 100 条」。显式传 100,翻页步长才确定。
OFFERS_PAGE_SIZE = 100

# 规范里「这个东西不存在」的错误码(各操作 400 响应的 x-response-codes):
#   25702 {skuValue} could not be found or is not available in the system.
#   25710 We didn't find the resource/entity you are requesting.
#   25713 This Offer is not available.
_ITEM_NOT_FOUND = {"25702", "25710"}
_OFFER_NOT_FOUND = {"25713"}


def _language(ctx: dict) -> dict:
    """Content-Language 请求头(规范:建商品与建报价**必填**,如 en-US)。"""
    return {"Content-Language": ebay.CONTENT_LANGUAGE[ctx["marketplace"]]}


def _seg(value: str) -> str:
    return quote(str(value), safe="")


def _warnings(data) -> list[dict]:
    w = data.get("warnings") if isinstance(data, dict) else None
    return [x for x in w if isinstance(x, dict)] if isinstance(w, list) else []


def put_inventory_item(ctx: dict, sku: str, item: dict) -> list[dict]:
    """createOrReplaceInventoryItem:`PUT /inventory_item/{sku}`。

    输入:账号 dict + SKU + InventoryItem 请求体 → 输出:eBay 回的 warnings(可能为空)。
    成功码 200 / 201 / 204;**204 没有响应体是正常成功**。同一 SKU 重放是整体覆盖。
    """
    resp = _client.call(ctx, "PUT", ebay.INVENTORY, f"/inventory_item/{_seg(sku)}",
                        json_body=item, headers=_language(ctx),
                        ok=(200, 201, 204), empty_ok=True)
    return _warnings(resp.data)


def get_inventory_item(ctx: dict, sku: str) -> dict | None:
    """getInventoryItem:`GET /inventory_item/{sku}`。

    输入:账号 dict + SKU → 输出:InventoryItemWithSkuLocaleGroupid 原样;eBay 明确说
    没有这个 SKU(404,或 400 带 25702 / 25710)时返回 None。其它失败照常抛。
    """
    try:
        data = _client.call(ctx, "GET", ebay.INVENTORY, f"/inventory_item/{_seg(sku)}").data
    except _client.EbayApiError as e:
        if e.status == 404 or (e.status == 400 and set(e.error_ids) & _ITEM_NOT_FOUND):
            return None
        raise
    if not isinstance(data, dict):
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}返回 200 但商品读不懂({ctx.get('name')} {sku}):{str(data)[:200]}")
    return data


def create_offer(ctx: dict, offer: dict) -> tuple[str, list[dict]]:
    """createOffer:`POST /offer`。

    输入:账号 dict + EbayOfferDetailsWithKeys 请求体 → 输出:(offerId, warnings)。
    成功码只有 201。响应里没有 offerId 按读不懂处理 —— 报价可能已经建了,
    上层要当「结果不明」去反查,不能当失败重建。
    """
    resp = _client.call(ctx, "POST", ebay.INVENTORY, "/offer", json_body=offer,
                        headers=_language(ctx), ok=(201,))
    offer_id = resp.data.get("offerId") if isinstance(resp.data, dict) else None
    if not offer_id:
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}返回 201 但没有 offerId({ctx.get('name')} {offer.get('sku')}):"
            f"{str(resp.data)[:200]}")
    return str(offer_id), _warnings(resp.data)


def get_offers(ctx: dict, sku: str, *, listing_format: str | None = None) -> dict:
    """getOffers:`GET /offer?sku=…`,翻完所有页。

    输入:账号 dict + SKU(+ 可选的刊登形式)→ 输出:
    {"offers": [...], "total": eBay 自报的总数或 None, "pages": 翻了几页}。

    规范:同一个 SKU 可以同时有一个拍卖报价和一个一口价报价,所以结果可能是两条;
    `offset` 是**页号**(第一页 0、第二页 1…)。404 = eBay 明确说找不到,按零条返回
    (`total` 为 0)。**是否读全由调用方拿 total 与实收条数核对**,本函数只如实上报。
    """
    offers: list[dict] = []
    total, page = None, 0
    while True:
        params = {"sku": sku, "limit": str(OFFERS_PAGE_SIZE), "offset": str(page)}
        if listing_format:
            params["format"] = listing_format
        try:
            data = _client.call(ctx, "GET", ebay.INVENTORY, "/offer", params=params).data
        except _client.EbayApiError as e:
            if e.status == 404 and page == 0:
                return {"offers": [], "total": 0, "pages": 0}
            raise
        if not isinstance(data, dict) or not isinstance(data.get("offers", []), list):
            raise _client.EbayUnreadableError(
                f"{_client.VENDOR}返回 200 但报价列表读不懂({ctx.get('name')} {sku}):"
                f"{str(data)[:200]}")
        batch = [o for o in data.get("offers", []) if isinstance(o, dict)]
        offers += batch
        if isinstance(data.get("total"), int):
            total = data["total"]
        page += 1
        if not data.get("next") or not batch:
            break
    return {"offers": offers, "total": total, "pages": page}


def get_offer(ctx: dict, offer_id: str) -> dict | None:
    """getOffer:`GET /offer/{offerId}`。

    输入:账号 dict + offerId → 输出:EbayOfferDetailsWithAll 原样(`status` 是
    PUBLISHED 或 UNPUBLISHED,已发布的带 `listing.listingId`);eBay 明确说没有这个
    报价(404,或 400 带 25713)时返回 None。
    """
    try:
        data = _client.call(ctx, "GET", ebay.INVENTORY, f"/offer/{_seg(offer_id)}").data
    except _client.EbayApiError as e:
        if e.status == 404 or (e.status == 400 and set(e.error_ids) & _OFFER_NOT_FOUND):
            return None
        raise
    if not isinstance(data, dict) or not data.get("status"):
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}返回 200 但报价读不懂({ctx.get('name')} {offer_id}):{str(data)[:200]}")
    return data


def publish_offer(ctx: dict, offer_id: str) -> tuple[str, list[dict]]:
    """publishOffer:`POST /offer/{offerId}/publish`。

    输入:账号 dict + offerId → 输出:(listingId, warnings)。成功码只有 200。
    ⚠ **不幂等**。响应里没有 listingId 按读不懂处理:listing 可能已经建了,
    上层要当「结果不明」去反查。
    """
    resp = _client.call(ctx, "POST", ebay.INVENTORY, f"/offer/{_seg(offer_id)}/publish",
                        ok=(200,))
    listing_id = resp.data.get("listingId") if isinstance(resp.data, dict) else None
    if not listing_id:
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}返回 200 但没有 listingId({ctx.get('name')} {offer_id}):"
            f"{str(resp.data)[:200]}")
    return str(listing_id), _warnings(resp.data)


def bulk_update_price_quantity(ctx: dict, requests: list[dict]) -> list[dict]:
    """bulkUpdatePriceQuantity:`POST /bulk_update_price_quantity`。

    输入:账号 dict + requests(每项 {sku, shipToLocationAvailability{quantity},
    offers[{offerId, availableQuantity, price{value, currency}}]})→ 输出:逐条结果
    [{sku, offerId, statusCode, errors, warnings}]。

    成功码 200(响应体 BulkPriceQuantityResponse)与 207 Multi-Status。⚠ 规范给 207 标的
    响应体是通用的 `Error`,不是逐条结果 —— 207 实际回什么形状要真账号上看(设计 §十一
    第 10 项)。本函数对两种码一视同仁:**有 `responses` 就原样交出去由上层逐条看
    statusCode;没有就按读不懂处理**(上层记成未确认、下一轮再发),不猜。
    一次最多几条规范两处说法不一(「一个商品的 25 个报价」与「最多 25 个商品」),调用方按
    registry.ebay.BULK_MAX 切片,本函数超了直接拒。设的是绝对值,重放无害。
    """
    if not requests or len(requests) > ebay.BULK_MAX:
        raise ValueError(f"一次改价改库存 1~{ebay.BULK_MAX} 条,收到 {len(requests)} 条")
    resp = _client.call(ctx, "POST", ebay.INVENTORY, "/bulk_update_price_quantity",
                        json_body={"requests": requests}, ok=(200, 207))
    rows = resp.data.get("responses") if isinstance(resp.data, dict) else None
    if not isinstance(rows, list):
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}返回 {resp.status} 但改价改库存的逐条结果读不懂"
            f"({ctx.get('name')}):{str(resp.data)[:200]}")
    return [r for r in rows if isinstance(r, dict)]


# ── 发货仓位 ─────────────────────────────────────────────────────────

def get_inventory_location(ctx: dict, key: str) -> dict | None:
    """getInventoryLocation:`GET /location/{merchantLocationKey}`。

    输入:账号 dict + 仓位键 → 输出:InventoryLocationResponse 原样;eBay 明确说没有
    (404,或 400 带 25805「Not Found」)时返回 None。别的失败原样抛。
    """
    try:
        data = _client.call(ctx, "GET", ebay.INVENTORY, f"/location/{_seg(key)}").data
    except _client.EbayApiError as e:
        if e.status == 404 or (e.status == 400 and ebay.ERR_LOCATION_NOT_FOUND in e.error_ids):
            return None
        raise
    if not isinstance(data, dict) or not data.get("merchantLocationKey"):
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}返回 200 但仓位读不懂({ctx.get('name')} {key}):{str(data)[:200]}")
    return data


def create_inventory_location(ctx: dict, key: str, body: dict) -> bool:
    """createInventoryLocation:`POST /location/{merchantLocationKey}`,成功码只有 204。

    输入:账号 dict + 仓位键 + InventoryLocationFull 请求体 → 输出:True = 建成;
    False = eBay 说这个键已经存在(409,或 400 带 25803「already exists」)。
    规范:仓位键与地址「once set, these values can not be changed」。
    """
    try:
        _client.call(ctx, "POST", ebay.INVENTORY, f"/location/{_seg(key)}", json_body=body,
                     ok=(204,))
    except _client.EbayApiError as e:
        if e.status == 409 or (e.status == 400 and ebay.ERR_ALREADY_EXISTS in e.error_ids):
            return False
        raise
    return True
