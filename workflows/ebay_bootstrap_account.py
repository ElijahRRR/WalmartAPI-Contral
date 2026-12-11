"""ebay_bootstrap_account — 给一个 eBay 账号开通上架要用的东西(设计 docs/ebay_design.md §二)。

用法(每个账号一次;条款都是必填,没有默认值):
  python cli.py ebay_bootstrap_account --dry-run -p account=<账号名> \\
      -p handling_days=2 -p shipping_service=<eBay 物流服务码> \\
      -p returns_accepted=1 -p return_days=30 -p return_payer=BUYER \\
      -p ship_from_zip=<邮编> -p ship_from_country=US
  (看过空跑结果后,去掉 --dry-run 真跑)

eBay 规定:用接口建刊登之前,卖家必须先开通「业务政策」,并且每条报价都要带付款、
退货、物流三份政策和一个发货仓位。本工作流按顺序做四件事,**每一件都先查后建**:

  1. 开通业务政策(卖家程序 SELLING_POLICY_MANAGEMENT)。eBay 处理开通申请最长要
     24 小时;申请后还没生效就到此为止,之后重跑。
  2. 付款 / 退货 / 物流三份政策。先按名字查(政策名在一个站点内唯一),查到且条款
     一致就直接采用;查不到才新建。物流政策是一个国内免运费选项。
  3. 发货仓位(仓库型,只要邮编 + 国家)。同样先查后建。
  4. 把拿到的三个政策编号和仓位键写进账号户口,上架时从这里取。

**可重入**:重跑不会建出第二套。建的时候没拿到明确结果的(超时等),不重发,当场
按名字反查一次;还查不到就如实报「结果不明」,稍后重跑会再查。

**已有同名但条款不同**:不改 eBay 上现有的、也不采用它,直接报出来差在哪 —— 要么
按现有条款的参数重跑,要么在 eBay 后台把政策改成想要的再重跑。

`--dry-run`:只读 eBay(查程序、查政策、查仓位),不建任何东西、不写库,报出每一项
将采用现有的还是将新建,并打印将要发出的请求体。
"""

import json
import logging

from api.ebay import account as account_api, inventory
from registry import ebay
from services import ebay_accounts, ebay_setup, ebay_submit, notify_fmt

DANGEROUS = True

logger = logging.getLogger("workflows.ebay_bootstrap_account")

NAME = "eBay 账号开通"

_LABEL = {"payment": "付款政策", "return": "退货政策", "fulfillment": "物流政策",
          "location": "发货仓位"}
_COLUMN = {"payment": "payment_policy_id", "return": "return_policy_id",
           "fulfillment": "fulfillment_policy_id", "location": "merchant_location_key"}
_ID_FIELD = {"payment": "paymentPolicyId", "return": "returnPolicyId",
             "fulfillment": "fulfillmentPolicyId"}
_LOOKUP = {"payment": account_api.get_payment_policy_by_name,
           "return": account_api.get_return_policy_by_name,
           "fulfillment": account_api.get_fulfillment_policy_by_name}
_CREATE = {"payment": account_api.create_payment_policy,
           "return": account_api.create_return_policy,
           "fulfillment": account_api.create_fulfillment_policy}

HAVE, CREATED, WOULD_CREATE = "已有且一致", "新建", "将新建"
DIFFERS, UNKNOWN, FAILED = "已有但条款不同", "结果不明", "没建成"
_DONE = (HAVE, CREATED)


def _ensure(*, lookup, differences, create, dry: bool) -> tuple[str, str | None, list[str]]:
    """先查后建一项。输出:(状态, 编号或 None, 说明行)。账号级问题抛 AccountStop。

    `lookup()` 回 (现有对象, 编号) 或 None;`create()` 回新编号,或 None 表示 eBay 说
    已经有了(那就再查一次)。查的时候出错原样上抛:读不到不等于没有。
    """
    found = lookup()
    if found is None and not dry:
        try:
            new_id = create()
        except Exception as err:                        # noqa: BLE001 按请求结局分类处置
            kind = ebay_submit.classify(err)
            if kind in ("account", "not_sent"):
                raise ebay_submit.AccountStop(str(err)[:300]) from err
            if kind != "unknown":
                return FAILED, None, [str(err)[:400]]
            # 结果不明:不重发,当场反查一次。查到就按查到的算;查不到如实报不明。
            try:
                found = lookup()
            except Exception as again:                  # noqa: BLE001
                return UNKNOWN, None, [f"建的时候没拿到明确结果,反查也没读到:{again}"[:400]]
            if found is None:
                return UNKNOWN, None, ["建的时候没拿到明确结果,eBay 上暂时查不到;稍后重跑会再查"]
        else:
            if new_id is not None:
                return CREATED, new_id, []
            found = lookup()
            if found is None:
                return UNKNOWN, None, ["eBay 说已经存在,却查不到;稍后重跑"]
    if found is None:
        return WOULD_CREATE, None, []
    existing, existing_id = found
    diff = differences(existing)
    if diff:
        return DIFFERS, None, diff
    return HAVE, existing_id, []


def _policy(account: dict, kind: str, body: dict, dry: bool):
    marketplace, name = account["marketplace"], ebay.POLICY_NAMES[kind]

    def lookup():
        existing = _LOOKUP[kind](account, marketplace, name)
        return None if existing is None else (existing, str(existing[_ID_FIELD[kind]]))

    return _ensure(lookup=lookup, dry=dry,
                   differences=lambda e: ebay_setup.policy_differences(kind, e, body),
                   create=lambda: _CREATE[kind](account, body))


def _location(account: dict, body: dict, dry: bool):
    key = ebay.LOCATION_KEY

    def lookup():
        existing = inventory.get_inventory_location(account, key)
        return None if existing is None else (existing, key)

    return _ensure(lookup=lookup, dry=dry,
                   differences=lambda e: ebay_setup.location_differences(e, body),
                   create=lambda: key if inventory.create_inventory_location(account, key, body)
                   else None)


def _opt_in(account: dict, dry: bool) -> tuple[bool, str]:
    """输出:(业务政策是否已生效, 说明)。"""
    program = ebay.PROGRAM_SELLING_POLICY
    if program in account_api.get_opted_in_programs(account):
        return True, "业务政策:已开通"
    if dry:
        return False, "业务政策:还没开通,真跑时会申请开通(eBay 处理最长 24 小时)"
    try:
        accepted = account_api.opt_in_to_program(account, program)
    except Exception as err:                            # noqa: BLE001
        kind = ebay_submit.classify(err)
        if kind in ("account", "not_sent"):
            raise ebay_submit.AccountStop(str(err)[:300]) from err
        if kind != "unknown":
            raise RuntimeError(f"开通业务政策的申请没被 eBay 接受:{err}"[:400]) from err
        accepted = None
    if program in account_api.get_opted_in_programs(account):
        return True, "业务政策:本次开通,已生效"
    how = {True: "已提交开通申请", False: "eBay 说申请过了", None: "开通申请没拿到明确结果"}[accepted]
    return False, f"业务政策:{how},还没生效(eBay 处理最长 24 小时),之后重跑本工作流"


def run(params: dict) -> str:
    """输入:account + 条款参数 → 输出:四件事各自的结果;全部到位才算开通完成。"""
    name = str(params.get("account", "")).strip()
    if not name:
        raise RuntimeError("必须用 -p account=<账号名> 点名一个账号(空值也不行);本工作流不做全量。")
    try:
        terms = ebay_setup.parse_terms(params)
    except ebay_setup.BadTerms as e:
        raise RuntimeError("条款参数不全或读不懂(这些都是经营决定,程序不替你定默认值):\n  · "
                           + "\n  · ".join(e.problems)) from e
    dry = bool(params.get("dry_run"))
    env = ebay.env()

    accounts, skipped, note = ebay_accounts.load_accounts([name])
    if not accounts:
        raise RuntimeError(notify_fmt.summary(
            notify_fmt.head(NAME, f"{env} {name}:账号现在用不了,什么都没做"),
            sections=[("原因", [f"{n}:{why}" for n, why in skipped.items()])],
            warns=[f"⚠ {note}"] if note else []))
    account = accounts[0]
    marketplace = account["marketplace"]
    bodies = {kind: ebay_setup.policy_body(kind, marketplace, terms) for kind in ebay.POLICY_KINDS}
    bodies["location"] = ebay_setup.location_body(terms)

    rows, results = [], {}
    try:
        opted, line = _opt_in(account, dry)
        rows.append(line)
        if opted and not dry:
            ebay_accounts.set_setup(account, opted_in=True)
        if opted or dry:
            for item in (*ebay.POLICY_KINDS, "location"):
                state, item_id, lines = (_location(account, bodies[item], dry) if item == "location"
                                         else _policy(account, item, bodies[item], dry))
                results[item] = state
                label = _LABEL[item] + (f"「{ebay.POLICY_NAMES[item]}」" if item != "location"
                                        else f"「{ebay.LOCATION_KEY}」")
                rows.append(f"{label}:{state}" + (f"({item_id})" if item_id else ""))
                rows += [f"  {x}" for x in lines]
                if state == WOULD_CREATE:
                    rows.append("  将发出:" + json.dumps(bodies[item], ensure_ascii=False))
                if state in _DONE and not dry:
                    ebay_accounts.set_setup(account, **{_COLUMN[item]: item_id})
    except ebay_submit.AccountStop as stop:
        raise RuntimeError(notify_fmt.summary(
            notify_fmt.head(NAME, f"{env} {name}:中止({ebay_accounts.diagnose(stop.__cause__)})"),
            sections=[("已做到", rows), ("中止原因", [stop.reason])])) from stop
    except Exception as err:                            # noqa: BLE001 查的时候出错:读不到不等于没有
        raise RuntimeError(notify_fmt.summary(
            notify_fmt.head(NAME, f"{env} {name}:中断({ebay_accounts.diagnose(err)})"),
            sections=[("已做到", rows), ("中断原因", [f"{type(err).__name__}:{err}"[:400]])],
            tail="已到位的几项已写进账号户口;用同样的参数重跑会接着做。")) from err

    warns = [f"⚠ {note}"] if note else []
    if dry:
        return notify_fmt.summary(
            notify_fmt.head(NAME, f"[空跑] {env} {name}:只读 eBay,不建任何东西、不写库"),
            sections=[("将做的", rows)], warns=warns)
    if not opted:
        return notify_fmt.summary(
            notify_fmt.head(NAME, f"{env} {name}:等 eBay 开通业务政策,还没建政策与仓位"),
            sections=[("进度", rows)], warns=warns,
            tail=f"稍后重跑:python cli.py ebay_bootstrap_account -p account={name} …(同样的参数)")
    pending = [_LABEL[k] for k, s in results.items() if s not in _DONE]
    if pending:
        raise RuntimeError(notify_fmt.summary(
            notify_fmt.head(NAME, f"{env} {name}:还没开通完,{'、'.join(pending)}没到位"),
            sections=[("逐项", rows)], warns=warns,
            tail="到位的几项已写进账号户口;处理完上面的问题后用同样的参数重跑。"))
    return notify_fmt.summary(
        notify_fmt.head(NAME, f"{env} {name}:开通完成,三份政策与发货仓位都已写进账号户口"),
        sections=[("逐项", rows)], warns=warns,
        tail=f"下一步:python cli.py ebay_list_new --dry-run -p account={name}")
