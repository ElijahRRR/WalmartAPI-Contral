"""ebay_reconcile — eBay 对账:把结果不明的提交查清楚(设计 docs/ebay_design.md §6.5)。

用法:
  python cli.py ebay_reconcile --dry-run            # 只查、只报,不落定
  python cli.py ebay_reconcile [-p account=<账号名>]

上架的每一步写调用都先落流水再发请求。发出去了却没拿到可读的响应(超时、连接断、
响应读不懂),流水就停在「未落定」—— eBay 可能已经处理了,所以**不许重发**。本
工作流逐条去 eBay 反查,给出三种结论之一:

  · **已达**:eBay 上查得到 → 收编:流水落成功,登记簿推进一步(补上 offerId / listingId);
  · **未达**:隔几秒确认两次 eBay 上都没有 → 流水落失败,登记簿不动;下一轮
    `ebay_list_new` 会按原方法把这一步再走一遍;
  · **读不到**:反查失败、读不全、同一个 SKU 查到多个报价 → 记「无结论」,不补交,
    留到下一轮对账或等人看。读不到不等于没有。

另:请求发出之前进程就中断的(流水里没有「请求发出」的时刻),确定没发出,直接落失败。
改价改库存(`ebay_sync`)发出后没落定的**不反查**:那个接口设的是绝对值,记成「未确认」,
下一轮 `ebay_sync` 照目标值再发一次即可。

只读 eBay,不补交任何东西。写库只写两处:流水的结论、登记簿的推进。收尾时按登记簿
的现状回写「eBay 上架表」:查清楚的行,表上的 Unknown 变成 Yes 或清掉。
`--dry-run` 时照常去 eBay 反查,但一行都不写(库和表都不写),只报每条将怎么落。
"""

import logging

from registry import db, ebay
from services import ebay_accounts, ebay_params, ebay_sheet, ebay_submit, notify_fmt

DANGEROUS = True

logger = logging.getLogger("workflows.ebay_reconcile")

NAME = "eBay 对账"


def run(params: dict) -> str:
    """输入:可选 account → 输出:每个账号已达 / 未达 / 读不到 各几条,逐条说明。"""
    ebay_params.reject_unknown(params, ("account",), "ebay_reconcile")
    if "account" in params and not str(params["account"]).strip():
        raise RuntimeError("参数 account 是空的(命令行里的变量没展开?)。拒绝退化成全部账号。")
    only = str(params["account"]).strip() if params.get("account") else None
    dry = bool(params.get("dry_run"))
    env = ebay.env()

    accounts, skipped, note = ebay_accounts.load_accounts([only] if only else None)
    warns = [f"⚠ {note}"] if note else []
    skipped_rows = [f"{n}:{why}" for n, why in sorted(skipped.items())]

    total = {"reached": 0, "not_reached": 0, "unreadable": 0, "not_sent": 0, "resend": 0}
    sections, failed = [], []
    for a in accounts:
        try:
            out = ebay_submit.reconcile(a, write=not dry)
        except Exception as e:                          # noqa: BLE001 单账号隔离
            logger.exception("eBay 账号 %s 对账出错", a["name"])
            failed.append(a["name"])
            sections.append((a["name"], [f"⚠ 对账出错({ebay_accounts.diagnose(e)}):{e}"[:400]]))
            continue
        for k in total:
            total[k] += out.get(k, 0)
        sections.append((a["name"], out["rows"]))

    # 回写上架表。表没登记或写不上不算对账失败(库里已经落定),但要说出来。
    written = 0
    if accounts and not dry:
        names = {a["name"] for a in accounts}
        try:
            rows = [r for r in ebay_sheet.read_rows() if r["asin"] and r["store"] in names]
            with db.pg_conn() as conn:
                written = ebay_sheet.project(conn, env, rows)
        except Exception as e:                          # noqa: BLE001
            logger.exception("eBay 上架表回写失败")
            warns.append(f"⚠ 上架表没回写成功({type(e).__name__}:{e}"[:300]
                         + ");库里的结论是对的,下一轮上架或对账会再写")

    open_before = sum(total.values())
    gist = []
    if failed:
        gist.append(f"出错 {len(failed)} 个账号({'、'.join(failed)})")
    if not open_before and not failed:
        gist.append("没有未落定的提交")
    else:
        gist.append(f"已达 {total['reached']},未达 {total['not_reached']},"
                    f"读不到 {total['unreadable']}")
    text = notify_fmt.summary(
        notify_fmt.head(NAME, ("[空跑] " if dry else "") + f"{env}:" + ";".join(gist)),
        metrics=[("账号", len(accounts)), ("未落定的提交", open_before)],
        notes=[("已达(收编)", total["reached"]), ("未达(下轮上架重走这一步)", total["not_reached"]),
               ("读不到(无结论,不补交)", total["unreadable"]),
               ("请求没发出", total["not_sent"]),
               ("改价改库存未确认(下轮同步再发)", total["resend"]), ("回写表格行数", written)],
        sections=sections + [("没对账的账号", skipped_rows)],
        warns=warns,
        tail="未达的那几条:python cli.py ebay_list_new 会接着走"
        if total["not_reached"] or total["not_sent"] else "")
    if failed or (only and not accounts):
        raise RuntimeError(text)            # 响亮失败:让 cli 记成失败并通知
    return text
