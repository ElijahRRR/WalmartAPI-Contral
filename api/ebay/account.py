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


# ── 卖家程序(业务政策的开通)─────────────────────────────────────────

def get_opted_in_programs(ctx: dict) -> list[str]:
    """getOptedInPrograms:`GET /program/get_opted_in_programs`。

    输入:账号 dict → 输出:已开通的程序类型列表(规范:一个都没开通时 programs 是空数组)。
    """
    data = _client.call(ctx, "GET", ebay.ACCOUNT, "/program/get_opted_in_programs").data
    programs = data.get("programs") if isinstance(data, dict) else None
    if programs is None:
        programs = []       # 规范只保证「没开通时返回空数组」;整个字段缺席按没开通读
    if not isinstance(programs, list):
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}返回 200 但程序列表读不懂({ctx.get('name')}):{str(data)[:200]}")
    return [str(p.get("programType")) for p in programs
            if isinstance(p, dict) and p.get("programType")]


def opt_in_to_program(ctx: dict, program_type: str) -> bool:
    """optInToProgram:`POST /program/opt_in`,请求体 {"programType": …}。

    输入:账号 dict + 程序类型 → 输出:True = 这次申请被接受;False = eBay 说已经开通过
    (409 带 25803「already exists」)。规范:eBay 处理开通申请**最长要 24 小时**,
    之后用 getOptedInPrograms 确认,所以 True 不等于已经生效。
    """
    try:
        _client.call(ctx, "POST", ebay.ACCOUNT, "/program/opt_in",
                     json_body={"programType": program_type}, ok=(200,), empty_ok=True)
    except _client.EbayApiError as e:
        if e.status == 409 and ebay.ERR_ALREADY_EXISTS in e.error_ids:
            return False
        raise
    return True


# ── 三份业务政策 ─────────────────────────────────────────────────────
#
# 路径照规范原样写:createFulfillmentPolicy 的路径在规范里带尾斜杠
# (`/fulfillment_policy/`),另两个不带。

_POLICY = {
    "fulfillment": ("/fulfillment_policy/", "/fulfillment_policy/get_by_policy_name",
                    "fulfillmentPolicyId"),
    "payment": ("/payment_policy", "/payment_policy/get_by_policy_name", "paymentPolicyId"),
    "return": ("/return_policy", "/return_policy/get_by_policy_name", "returnPolicyId"),
}


def _create_policy(ctx: dict, kind: str, body: dict) -> str:
    path, _, id_field = _POLICY[kind]
    resp = _client.call(ctx, "POST", ebay.ACCOUNT, path, json_body=body, ok=(201,))
    policy_id = resp.data.get(id_field) if isinstance(resp.data, dict) else None
    if not policy_id:
        # 政策可能已经建了:上层按「结果不明」处理(下次先按名字查),不能当失败重建。
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}返回 201 但没有 {id_field}({ctx.get('name')}):{str(resp.data)[:200]}")
    return str(policy_id)


def _policy_by_name(ctx: dict, kind: str, marketplace_id: str, name: str) -> dict | None:
    _, path, id_field = _POLICY[kind]
    try:
        data = _client.call(ctx, "GET", ebay.ACCOUNT, path,
                            params={"marketplace_id": marketplace_id, "name": name}).data
    except _client.EbayApiError as e:
        if e.status == 404 or (e.status == 400 and ebay.ERR_ACCOUNT_NOT_FOUND in e.error_ids):
            return None
        raise
    if not isinstance(data, dict) or not data.get(id_field):
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}返回 200 但政策读不懂({ctx.get('name')} {name}):{str(data)[:200]}")
    return data


def create_fulfillment_policy(ctx: dict, body: dict) -> str:
    """createFulfillmentPolicy:`POST /fulfillment_policy/`。输入:账号 dict + FulfillmentPolicyRequest → 输出:fulfillmentPolicyId。成功码只有 201。"""
    return _create_policy(ctx, "fulfillment", body)


def create_payment_policy(ctx: dict, body: dict) -> str:
    """createPaymentPolicy:`POST /payment_policy`。输入:账号 dict + PaymentPolicyRequest → 输出:paymentPolicyId。成功码只有 201。"""
    return _create_policy(ctx, "payment", body)


def create_return_policy(ctx: dict, body: dict) -> str:
    """createReturnPolicy:`POST /return_policy`。输入:账号 dict + ReturnPolicyRequest → 输出:returnPolicyId。成功码只有 201。"""
    return _create_policy(ctx, "return", body)


def get_fulfillment_policy_by_name(ctx: dict, marketplace_id: str, name: str) -> dict | None:
    """getFulfillmentPolicyByName:`GET /fulfillment_policy/get_by_policy_name?marketplace_id=&name=`。

    输入:账号 dict + 站点 + 政策名 → 输出:FulfillmentPolicy 原样;eBay 明确说没有
    (400 带 20404「not found」,或 404)时返回 None。别的失败原样抛:读不到 ≠ 没有。
    """
    return _policy_by_name(ctx, "fulfillment", marketplace_id, name)


def get_payment_policy_by_name(ctx: dict, marketplace_id: str, name: str) -> dict | None:
    """getPaymentPolicyByName:`GET /payment_policy/get_by_policy_name?marketplace_id=&name=`。输入输出同上(PaymentPolicy)。"""
    return _policy_by_name(ctx, "payment", marketplace_id, name)


def get_return_policy_by_name(ctx: dict, marketplace_id: str, name: str) -> dict | None:
    """getReturnPolicyByName:`GET /return_policy/get_by_policy_name?marketplace_id=&name=`。输入输出同上(ReturnPolicy)。"""
    return _policy_by_name(ctx, "return", marketplace_id, name)
