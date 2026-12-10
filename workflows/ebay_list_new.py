"""ebay_list_new — eBay 上架:选品 → 占位 → 三步提交(设计 docs/ebay_design.md §六)。

用法:
  python cli.py ebay_list_new --dry-run                    # 先看将上什么(不写库、不调 eBay)
  python cli.py ebay_list_new -p account=<账号名> -p limit=10
  python cli.py ebay_list_new                              # 所有能用的账号,各自上到容量为止

每个账号依次做三件事:

  1. **续跑**上一轮占了位、还没发布的刊登(从停下的那一步接着走)。有写调用结果
     不明、还没对过账的刊登**本轮不碰**,先跑 `ebay_reconcile`。上次在请求发出之前
     就中断的调用不算结果不明(确定没发出),开头直接收口后照常续跑。
  2. **选品**:从候选池按分数往下挑,逐道闸过(类目映射、占用、品牌归属、货源
     新不新、二手/定制、定价、类目属性),每道闸挡了多少条都点名。
  3. **占位 + 提交**:一条一条来 —— 先把登记行、品牌、UPC 落库,再调 eBay 的三步
     (建商品 → 建报价 → 发布),每一步调用前先落流水。

参数:
  · `-p account=`:只跑这一个账号;空值报错,不退化成全部账号。
  · `-p limit=N`:每个账号本轮最多**提交** N 条(续跑的也算在内)。不给就到容量为止。

账号级的问题(授权失效、限流、eBay 额度超限、账号户口不齐、出口连不上)只停掉那一个
账号,摘要首行点名;连不上的账号在全部账号跑完后再补试一遍。结果不明的提交**不重发**,
留给 `ebay_reconcile`。

`--dry-run`:不写库、不调 eBay、不新调 LLM(只查缓存)。报出每个账号将续跑几条、
将占位几条、将新占哪些品牌、将领几个 UPC,以及各道闸挡下的条数。
"""

import logging

from api.ebay import _client
from registry import db, ebay
from services import (ebay_accounts, ebay_admission, ebay_conform, ebay_listings, ebay_pricing,
                      ebay_submit, notify_fmt)

DANGEROUS = True

logger = logging.getLogger("workflows.ebay_list_new")

NAME = "eBay 上架"
WORKFLOW = "ebay_list_new"

_STAGE_TEXT = {ebay.LISTING_RESERVED: "已占位,商品还没建",
               ebay.LISTING_ITEM_OK: "商品已建,报价还没建",
               ebay.LISTING_OFFER_OK: "报价已建,还没发布"}
_UPC_EMPTY = "UPC 池余量不足"
_SHOW = 10          # 摘要里每类最多列几条明细


def _named(params: dict, key: str) -> str | None:
    """点名参数:没给回 None;给了空值直接报错(不许空就当没给)。"""
    if key not in params:
        return None
    value = str(params[key]).strip()
    if not value:
        raise RuntimeError(f"参数 {key} 是空的(命令行里的变量没展开?)。拒绝继续。")
    return value


def _limit(params: dict) -> int | None:
    raw = _named(params, "limit")
    if raw is None:
        return None
    if not raw.isdigit() or int(raw) <= 0:
        raise RuntimeError(f"limit 要是正整数,给的是 {raw!r}")
    return int(raw)


def _new_result() -> dict:
    return {"published": [], "unknown": [], "rejected": [], "retry": [], "stuck": [],
            "not_reserved": [], "submitted": 0, "reserved": 0, "unknown_streak": 0,
            "stop": "", "stop_retryable": False, "error": "", "in_flight": 0,
            "capacity_left": None, "selection": None, "notes": []}


def _stop_text(stop: ebay_submit.AccountStop) -> tuple[str, bool]:
    """输入:账号级中止 → 输出:(摘要用的一句话, 值不值得补试)。

    归类词出自 `ebay_accounts.diagnose`。只有「请求没发出去」(出口波动)值得在
    本轮末尾补试;授权失效、限流、额度超限、户口不齐,再试一遍结果一样。
    """
    cause = stop.__cause__
    if isinstance(cause, _client.EbayTransportError):
        return f"{ebay_accounts.diagnose(cause)}:{stop.reason}", True
    if isinstance(cause, (_client.EbayApiError, _client.EbayAccountDeadError)):
        return f"{ebay_accounts.diagnose(cause)}:{stop.reason}", False
    return stop.reason, False


def _record(r: dict, listing: dict, outcome: tuple[str, str]) -> None:
    result, detail = outcome
    label = f"{listing['asin']}({listing['sku']})"
    if result == ebay_submit.PUBLISHED:
        r["published"].append(f"{label} → listing {detail}")
    elif result == ebay_submit.UNKNOWN:
        r["unknown"].append(f"{label}:{detail}这一步结果不明")
    elif result == ebay_submit.REJECTED:
        r["rejected"].append(f"{label}:{detail}")
    else:
        r["retry"].append(f"{label}:{detail}")


def _submit(r: dict, account: dict, row: dict | None, listing: dict, content, price) -> None:
    """提交一条并记结果。连续多条结果不明就停掉这个账号:结果不明的提交占着位、
    占着 UPC 且不许回收,出口或 eBay 有问题时一条接一条发下去,只会越积越多。"""
    r["submitted"] += 1
    outcome = ebay_submit.submit(account, row, listing, content, price, workflow=WORKFLOW)
    _record(r, listing, outcome)
    r["unknown_streak"] = r["unknown_streak"] + 1 if outcome[0] == ebay_submit.UNKNOWN else 0
    if r["unknown_streak"] >= ebay.UNKNOWN_STREAK_STOP:
        raise ebay_submit.AccountStop(
            f"连续 {r['unknown_streak']} 条提交结果不明,先停下(跑 ebay_reconcile 查清楚再继续)")


def _budget_left(r: dict, limit: int | None) -> int | None:
    return None if limit is None else max(0, limit - r["submitted"])


def _run_account(account: dict, bands: list | None, band_problem: str, limit: int | None,
                 state: dict, r: dict) -> None:
    """跑一个账号(真跑)。结果累加进 `r`;账号级中止抛 AccountStop,由调用方记。"""
    env, name = account["env"], account["name"]
    row = ebay_accounts.account_row(account)
    gap = ebay_conform.account_gap(row)
    if gap:
        # 户口不齐:占了位也发不出去,一条都不动。
        raise ebay_submit.AccountStop(gap)

    with db.pg_conn() as conn:
        # 库内能收口的先收口:上次在请求发出前就中断的调用,确定没发出,不用问 eBay。
        closed = ebay_listings.close_unsent(conn, env, name)
        if closed:
            r["notes"].append(f"{len(closed)} 次调用上次在发出前就中断了,已记成没发出,本轮接着走")
        r["in_flight"] = len(ebay_listings.in_flight_skus(conn, env, name))
        pending = ebay_listings.unfinished(conn, env, name)

    # ── 1. 续跑 ──
    for listing in pending:
        if _budget_left(r, limit) == 0:
            break
        if listing["status"] == ebay.LISTING_OFFER_OK:
            _submit(r, account, row, listing, None, None)       # 只剩发布,不需要内容与价格
            continue
        with db.pg_conn(autocommit=True) as conn:       # 只读 + LLM 缓存的幂等写
            content, price, why = ebay_admission.prepare_listed(conn, account, bands, listing)
        if content is None:
            # 这一轮备不出内容:行原样留着(它占着位),点名原因,不记失败次数。
            r["stuck"].append(f"{listing['asin']}({listing['sku']},"
                              f"{_STAGE_TEXT[listing['status']]}):{why}")
            continue
        _submit(r, account, row, listing, content, price)

    # ── 2. 选品 ──
    with db.pg_conn() as conn:
        left = account["capacity"] - ebay_listings.used_capacity(conn, env, name)
    r["capacity_left"] = left
    budget = _budget_left(r, limit)
    want = left if budget is None else min(left, budget)
    if want <= 0:
        return
    if bands is None:
        r["notes"].append(f"没选新品:{band_problem or '定价表里没有这个账号的行'}")
        return
    if state["upc_empty"]:
        r["notes"].append(f"没选新品:{_UPC_EMPTY}(本轮前面的账号已经领不到号)")
        return
    # autocommit:选品里只有读和 LLM 缓存的幂等写。放在一个大事务里,中途出错会把
    # 已经花钱问到的 LLM 结果一起回滚掉。
    with db.pg_conn(autocommit=True) as conn:
        sel = ebay_admission.select(conn, account, bands, want=want)
    r["selection"] = sel

    # ── 3. 占位 + 提交:一条一条来,占一条发一条 ──
    for cand in sel["ready"]:
        with db.pg_conn() as conn:
            listing, why = ebay_listings.reserve(conn, account, cand, WORKFLOW)
        if listing is None:
            r["not_reserved"].append(f"{cand['asin']}:{why}")
            if why == _UPC_EMPTY:
                state["upc_empty"] = True
                break
            continue
        r["reserved"] += 1
        _submit(r, account, row, listing, cand["content"], cand["price"])


def _dry_account(account: dict, bands: list | None, band_problem: str,
                 limit: int | None) -> list[str]:
    """空跑一个账号:只读库,不写、不调 eBay、不新调 LLM。输出给人看的行。"""
    env, name = account["env"], account["name"]
    rows = []
    gap = ebay_conform.account_gap(ebay_accounts.account_row(account))
    if gap:
        rows.append(f"⚠ {gap} —— 真跑时这个账号一条都不会动")
    with db.pg_conn() as conn:
        in_flight = ebay_listings.in_flight_skus(conn, env, name)
        pending = ebay_listings.unfinished(conn, env, name)
        left = account["capacity"] - ebay_listings.used_capacity(conn, env, name)
        if in_flight:
            rows.append(f"⚠ {len(in_flight)} 条有结果不明的提交,本轮不碰(先跑 ebay_reconcile)")
        resume = pending if limit is None else pending[:limit]
        if resume:
            stages = {}
            for listing in resume:
                stages[listing["status"]] = stages.get(listing["status"], 0) + 1
            rows.append("将续跑 " + str(len(resume)) + " 条(" + ";".join(
                f"{_STAGE_TEXT[s]} {n}" for s, n in stages.items()) + ")")
        budget = None if limit is None else max(0, limit - len(resume))
        want = left if budget is None else min(left, budget)
        rows.append(f"容量 {account['capacity']},还剩 {left}")
        if want <= 0:
            rows.append("不选新品(容量已满或本轮条数已被续跑用完)")
            return rows
        if bands is None:
            rows.append(f"⚠ 不选新品:{band_problem or '定价表里没有这个账号的行'}")
            return rows
        sel = ebay_admission.select(conn, account, bands, want=want, cache_only=True)
        ready = sel["ready"]
        keys = sorted({c["brand_key"] for c in ready if c["brand_key"]})
        owned = ebay_listings.brand_owners(conn, env, keys) if keys else {}
    new_brands = [k for k in keys if k not in owned]
    rows.append(f"将占位 {len(ready)} 条,将领 UPC {len(ready)} 个,"
                f"将新占品牌 {len(new_brands)} 个")
    if new_brands:
        rows.append("  新占品牌:" + "、".join(new_brands[:_SHOW])
                    + (f" 等 {len(new_brands)} 个" if len(new_brands) > _SHOW else ""))
    rows += [f"  {c['asin']} → 类目 {c['category_id']},价 {c['price']}:{c['content']['title']}"
             for c in ready[:_SHOW]]
    if len(ready) > _SHOW:
        rows.append(f"  …其余 {len(ready) - _SHOW} 条从略")
    rows += _selection_rows(sel)
    pending_llm = sel["skipped"].get(ebay_admission.PENDING_LLM, 0)
    if pending_llm:
        rows.append(f"⚠ 另有 {pending_llm} 条的类目属性要真跑时现调 LLM 才知道能不能上,"
                    "所以真跑的条数可能比上面多")
    return rows


def _selection_rows(sel: dict | None) -> list[str]:
    """选品漏斗:候选池多大、池自己的硬闸挡了多少、eBay 各道闸挡了多少(带样例)。"""
    if sel is None:
        return []
    rows = [f"候选池 {sel['pool']} 个"]
    if sel["gated"]:
        rows.append("  池的硬闸挡下:" + ";".join(f"{k} {v}" for k, v in sorted(
            sel["gated"].items(), key=lambda kv: -kv[1])))
    for reason, n in sorted(sel["skipped"].items(), key=lambda kv: -kv[1]):
        examples = "、".join(sel["examples"].get(reason, [])[:3])
        rows.append(f"  没上 {n}:{reason}(如 {examples})")
    if sel["unsynced_categories"]:
        rows.append("⚠ 类目属性没同步:python cli.py ebay_taxonomy_sync -p categories="
                    + ",".join(sel["unsynced_categories"][:20]))
    return rows


def _account_rows(name: str, r: dict) -> list[str]:
    head = (f"{name}:发布 {len(r['published'])},结果不明 {len(r['unknown'])},"
            f"被拒 {len(r['rejected'])},下轮再试 {len(r['retry'])}")
    if r["capacity_left"] is not None:
        head += f";容量还剩 {r['capacity_left'] - r['reserved']}"
    rows = [head]
    if r["stop"]:
        rows.append(f"⚠ 本轮中止:{r['stop']}")
    if r["error"]:
        rows.append(f"⚠ 出错中断:{r['error']}")
    if r["in_flight"]:
        rows.append(f"⚠ {r['in_flight']} 条有结果不明的提交,本轮没碰(先跑 ebay_reconcile)")
    for label, key in (("结果不明", "unknown"), ("被拒", "rejected"), ("下轮再试", "retry"),
                       ("续跑做不成", "stuck"), ("没占上位", "not_reserved")):
        items = r[key]
        rows += [f"  {label}:{x}" for x in items[:_SHOW]]
        if len(items) > _SHOW:
            rows.append(f"  …{label}其余 {len(items) - _SHOW} 条从略")
    rows += [f"  {x}" for x in r["notes"]]
    rows += [f"  {x}" for x in _selection_rows(r["selection"])]
    return rows


def run(params: dict) -> str:
    """输入:可选 account / limit → 输出:每个账号发布了几条、哪些结果不明或被拒、各道闸挡了多少。"""
    only = _named(params, "account")
    limit = _limit(params)
    dry = bool(params.get("dry_run"))
    env = ebay.env()

    accounts, skipped, note = ebay_accounts.load_accounts([only] if only else None)
    warns = [f"⚠ {note}"] if note else []
    skipped_rows = [f"{n}:{why}" for n, why in sorted(skipped.items())]
    if not accounts:
        text = notify_fmt.summary(
            notify_fmt.head(NAME, f"{env}:没有能用的账号,什么都没做"),
            sections=[("没跑的账号", skipped_rows)], warns=warns)
        if only:
            raise RuntimeError(text)        # 点了名却用不了:响亮失败
        return text

    bands, band_problems = ebay_pricing.load_bands()
    warns += [f"⚠ 定价表 {n}:{why}" for n, why in sorted(band_problems.items())
              if n in {a["name"] for a in accounts}]

    if dry:
        sections = [(a["name"], _dry_account(a, bands.get(a["name"]),
                                             band_problems.get(a["name"], ""), limit))
                    for a in accounts]
        return notify_fmt.summary(
            notify_fmt.head(NAME, f"[空跑] {env}:{len(accounts)} 个账号,不写库、不调 eBay、"
                                  "不新调 LLM"),
            sections=sections + [("没跑的账号", skipped_rows)], warns=warns)

    state = {"upc_empty": False}
    results = {a["name"]: _new_result() for a in accounts}

    def attempt(account: dict) -> None:
        name = account["name"]
        r = results[name]
        r.update(stop="", stop_retryable=False, notes=[], unknown_streak=0)
        try:
            _run_account(account, bands.get(name), band_problems.get(name, ""), limit, state, r)
        except ebay_submit.AccountStop as stop:
            r["stop"], r["stop_retryable"] = _stop_text(stop)
            logger.warning("eBay 账号 %s 本轮中止:%s", name, r["stop"])
        except Exception as e:                          # noqa: BLE001 单账号隔离
            r["error"] = f"{type(e).__name__}:{e}"[:500]
            logger.exception("eBay 账号 %s 出错中断", name)

    for a in accounts:
        attempt(a)
    # 连不上的账号串行补试一遍(已经提交过的不会重来:续跑只接着没走完的行)。
    retried = [a["name"] for a in accounts if results[a["name"]]["stop_retryable"]]
    for a in accounts:
        if a["name"] in retried:
            attempt(a)

    total = {k: sum(len(r[k]) for r in results.values())
             for k in ("published", "unknown", "rejected", "retry")}
    stopped = [n for n, r in results.items() if r["stop"]]
    errored = [n for n, r in results.items() if r["error"]]
    gist = [f"发布 {total['published']} 条"]
    if stopped:
        gist.insert(0, f"中止 {len(stopped)} 个账号({'、'.join(stopped)})")
    if errored:
        gist.insert(0, f"出错 {len(errored)} 个账号({'、'.join(errored)})")
    if total["unknown"]:
        gist.append(f"结果不明 {total['unknown']} 条")
    if state["upc_empty"]:
        gist.append(_UPC_EMPTY)
    if retried:
        warns.append(f"⚠ 补试过一遍的账号:{'、'.join(retried)}")
    text = notify_fmt.summary(
        notify_fmt.head(NAME, f"{env}:" + ";".join(gist)),
        metrics=[("账号", len(accounts)), ("发布", total["published"])],
        notes=[("结果不明", total["unknown"]), ("被拒", total["rejected"]),
               ("下轮再试", total["retry"])],
        sections=[("逐账号", [_account_rows(n, r)[0] for n, r in results.items()])]
        + [(n, _account_rows(n, r)[1:]) for n, r in results.items()]
        + [("没跑的账号", skipped_rows)],
        warns=warns,
        tail="结果不明的提交不会重发,查清楚用:python cli.py ebay_reconcile"
        if total["unknown"] or any(r["in_flight"] for r in results.values()) else "")
    if errored:
        raise RuntimeError(text)            # 意料之外的错:让 cli 记成失败并通知
    return text
