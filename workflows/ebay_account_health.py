"""ebay_account_health — eBay 账号巡检:授权还活着吗、令牌快到期了吗、额度多少(设计 §4.4)。

用法:python cli.py ebay_account_health [-p account=<账号名>]
对每个配置齐的账号做三件事:

  1. 探活:真的去换一枚短期令牌。eBay 明确说授权无效 = 已被卖家撤销或过期,
     记「已撤销」,之后各工作流不再用这个账号,直到重新授权;换成功记「存活」。
     **网络不通、eBay 故障这类「没探到」不改结论**:没探到不等于判死。
  2. 到期预警:长期令牌剩余不足 30 天在首行预警;不足 7 天按失败报。
  3. 采样权限与额度:eBay 的响应原样落库,给人看、给上架链参考。
     额度为 0 或权限受限**不算**账号失效。

只读 eBay;只写自己的两处(令牌表里的短期令牌、账号户口里的探活结论与采样)。
`--dry-run` 时不调 eBay、不写库,只列出将巡检哪些账号。
"""

import logging
from datetime import datetime, timezone

from api.ebay import _client, account as account_api, oauth
from registry import ebay
from services import ebay_accounts, notify_fmt

DANGEROUS = False

logger = logging.getLogger("workflows.ebay_account_health")

NAME = "eBay 账号巡检"


def _limit_text(privileges: dict) -> str:
    """权限响应 → 给人看的一句额度。**缺了就说缺了**,不替 eBay 补一个数。"""
    if not privileges.get("sellerRegistrationCompleted"):
        return "卖家注册未完成"
    limit = privileges.get("sellingLimit")
    if not isinstance(limit, dict) or not limit:
        return "eBay 没返回月度上限"
    parts = []
    if limit.get("quantity") is not None:
        parts.append(f"{limit['quantity']} 件")
    amount = limit.get("amount")
    if isinstance(amount, dict) and amount.get("value") is not None:
        parts.append(f"{amount.get('value')} {amount.get('currency', '')}".strip())
    return "月度上限 " + " / ".join(parts) if parts else "eBay 没返回月度上限"


def _check(account: dict) -> dict:
    """输入:账号 dict → 输出:{alive, days_left, limit, problems}。单账号隔离:不向上抛。"""
    out = {"alive": None, "days_left": None, "limit": "", "problems": []}
    try:
        oauth.access_token(account, force=True)
    except _client.EbayAccountDeadError as e:
        out["alive"] = False
        ebay_accounts.set_health(account, ebay_accounts.HEALTH_REVOKED)
        out["problems"].append(f"凭证失效:{e.reason}")
        return out
    except Exception as e:                              # noqa: BLE001
        # 没探到:不改库里的结论。
        out["problems"].append(f"没探到({ebay_accounts.diagnose(e)}):{e}")
        return out
    out["alive"] = True
    ebay_accounts.set_health(account, ebay_accounts.HEALTH_ALIVE)

    expires = oauth.refresh_expires_at(account)
    if expires is not None:
        out["days_left"] = (expires - datetime.now(timezone.utc)).days

    try:
        privileges = account_api.get_privileges(account)
    except Exception as e:                              # noqa: BLE001
        # 采样失败:库里保留上一次的采样,只点名。
        out["problems"].append(f"权限没读到({ebay_accounts.diagnose(e)}),沿用上次采样:{e}")
    else:
        ebay_accounts.set_privileges(account, privileges)
        out["limit"] = _limit_text(privileges)
    return out


def run(params: dict) -> str:
    """输入:可选 account → 输出:逐账号的探活、到期天数、额度;首行点名有问题的账号。"""
    if "account" in params and not str(params["account"]).strip():
        raise RuntimeError("参数 account 是空的(命令行里的变量没展开?)。拒绝退化成全部账号。")
    names = [str(params["account"]).strip()] if params.get("account") else None

    accounts, skipped, note = ebay_accounts.configured_accounts(names)
    env = ebay.env()
    warns = [f"⚠ {note}"] if note else []
    skipped_rows = [f"{n}:{why}" for n, why in sorted(skipped.items())]

    if params.get("dry_run"):
        return notify_fmt.summary(
            notify_fmt.head(NAME, f"[空跑] {env}:将巡检 {len(accounts)} 个账号,不调 eBay、不写库"),
            sections=[("将巡检", [a["name"] for a in accounts]), ("不巡检", skipped_rows)],
            warns=warns)

    rows, dead, expiring, urgent, unreachable = [], [], [], [], []
    for a in accounts:
        r = _check(a)
        name = a["name"]
        if r["alive"] is False:
            dead.append(name)
        elif r["alive"] is None:
            unreachable.append(name)
        elif r["days_left"] is not None and r["days_left"] < ebay.REFRESH_FAIL_DAYS:
            urgent.append(name)
        elif r["days_left"] is not None and r["days_left"] < ebay.REFRESH_WARN_DAYS:
            expiring.append(name)
        state = {True: "存活", False: "已撤销", None: "没探到"}[r["alive"]]
        left = f",长期令牌剩 {r['days_left']} 天" if r["days_left"] is not None else ""
        limit = f",{r['limit']}" if r["limit"] else ""
        rows.append(f"{name}:{state}{left}{limit}")
        rows += [f"  ⚠ {p}" for p in r["problems"]]

    alarms = []
    if dead:
        alarms.append(f"授权失效 {len(dead)} 个({'、'.join(dead)})")
    if urgent:
        alarms.append(f"令牌不足 {ebay.REFRESH_FAIL_DAYS} 天 {len(urgent)} 个({'、'.join(urgent)})")
    if unreachable:
        alarms.append(f"没探到 {len(unreachable)} 个({'、'.join(unreachable)})")
    if expiring:
        alarms.append(f"令牌不足 {ebay.REFRESH_WARN_DAYS} 天 {len(expiring)} 个({'、'.join(expiring)})")
    gist = (f"{env}:" + ";".join(alarms)) if alarms else f"{env}:{len(accounts)} 个账号全部正常"
    text = notify_fmt.summary(
        notify_fmt.head(NAME, gist),
        metrics=[("巡检账号", len(accounts))],
        sections=[("逐账号", rows), ("没巡检", skipped_rows)],
        warns=warns,
        tail="授权失效或令牌将到期的账号:python cli.py ebay_authorize -p account=<账号名>"
        if (dead or urgent or expiring) else "")
    if dead or urgent:
        # 响亮失败:让 cli 把这一轮记成失败并通知,而不是报成功让人错过。
        raise RuntimeError(text)
    return text
