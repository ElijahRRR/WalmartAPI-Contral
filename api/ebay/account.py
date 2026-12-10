"""Sell Account 接口(官方规范 refdata/specs/ebay/sell_account_v1_oas3.json)。一端点一函数。"""

from api.ebay import _client
from registry import ebay


def get_privileges(ctx: dict) -> dict:
    """输入:账号 dict → 输出:eBay 响应原样 {sellerRegistrationCompleted, sellingLimit?}。

    `sellingLimit` 没有月度上限的账号**整个不返回**,有上限的也可能只回件数或
    只回金额。本函数原样返回,「缺了算无限还是算读不到」是业务判断,归调用方。
    """
    data = _client.call(ctx, "GET", ebay.ACCOUNT, "/privilege").data
    if not isinstance(data, dict) or "sellerRegistrationCompleted" not in data:
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}返回 200 但权限响应读不懂({ctx.get('name')}):{str(data)[:200]}")
    return data
