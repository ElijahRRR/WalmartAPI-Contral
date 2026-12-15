"""ebay_authorize — 给一个 eBay 卖家账号授权,把换到的长期令牌落库(设计 §4.4)。

每个账号做一次,长期令牌约 18 个月有效;到期前或被卖家撤销后要重做。分两步跑:

  1. 取链接:   python cli.py ebay_authorize -p account=<账号名>
     打印一条授权链接。用浏览器打开,登录**这个**卖家账号,点同意。
     浏览器会跳到一个可能打不开的页面 —— 没关系,把地址栏里的
     `code=…` 和 `state=…` 两个值拷下来(授权码几分钟内有效)。
  2. 交回授权码:python cli.py ebay_authorize -p account=<账号名> -p code=<…> -p state=<…>
     换成令牌并落库,打印长期令牌的到期日。

环境看 EBAY_ENV(留空 = 生产)。账号要先在飞书「eBay 账号表」里在册、勾了启用,
并且它的应用在「eBay 应用表」里配齐。

DANGEROUS:第 2 步会写令牌表。`--dry-run` 时只核对、不换令牌、不落库。
"""

import logging

from api.ebay import oauth
from services import ebay_accounts, notify_fmt

DANGEROUS = True

logger = logging.getLogger("workflows.ebay_authorize")

NAME = "eBay 授权"


def _required(params: dict, key: str) -> str:
    """点名类参数:**空值即报错**。变量没展开时参数是空串,不许当成「没给」。"""
    if key in params and not str(params[key]).strip():
        raise RuntimeError(f"参数 {key} 是空的(命令行里的变量没展开?)。拒绝继续。")
    return str(params.get(key, "")).strip()


def run(params: dict) -> str:
    """输入:account(必填)、code 与 state(交回授权码时一起给)→ 输出:授权链接,或落库结果。"""
    name = _required(params, "account")
    code, state = _required(params, "code"), _required(params, "state")
    if not name:
        raise RuntimeError("必须点名一个账号:-p account=<账号名>")

    ready, skipped, note = ebay_accounts.configured_accounts([name])
    if not ready:
        raise RuntimeError(f"账号 {name} 不能授权:{skipped.get(name, '原因不明')}"
                           + (f"\n({note})" if note else ""))
    account = ready[0]
    expected = oauth.state_for(account)
    where = f"{name}(应用 {account['app']},{account['env']})"
    warns = [f"⚠ {note}"] if note else []

    if not code:
        if state:
            raise RuntimeError("只给了 state 没给 code:两个值要从同一个回调地址里一起拷。")
        return notify_fmt.summary(
            notify_fmt.head(NAME, f"{where} 的授权链接已生成,等人工在浏览器同意"),
            sections=[("用浏览器打开(登录的必须是这个卖家账号)", [oauth.authorize_url(account)]),
                      ("同意后把地址栏里的两个值拷回来", [
                          f"python cli.py ebay_authorize -p account={name} -p code=<code> -p state=<state>",
                          f"其中 state 应当是 {expected}"])],
            warns=warns)

    if not state:
        raise RuntimeError("给了 code 必须同时给 state:-p state=<回调地址里的 state>。\n"
                           "state 用来核对这个授权码确实是给这个账号的。")
    if state != expected:
        raise RuntimeError(
            f"state 对不上:这个授权码不是给账号 {name} 的。\n"
            f"  期望 {expected}\n  收到 {state}\n"
            "连着给几个账号授权时最容易把 A 的授权码粘到 B 的命令里。"
            "请重新取链接、重新授权,不要改 state 硬过。")

    if not params.get("execute"):
        return notify_fmt.summary(
            notify_fmt.head(NAME, f"[空跑] {where}:state 核对通过,将换取令牌并落库"),
            warns=warns)

    result = oauth.exchange_code(account, code)
    ebay_accounts.set_health(account, ebay_accounts.HEALTH_ALIVE)
    expires = result["refresh_expires_at"].astimezone().strftime("%Y-%m-%d")
    logger.info("eBay 账号 %s 授权完成,长期令牌到期 %s", name, expires)
    return notify_fmt.summary(
        notify_fmt.head(NAME, f"{where} 授权完成,长期令牌 {expires} 到期"),
        warns=warns,
        tail="下一步:python cli.py ebay_account_health")
