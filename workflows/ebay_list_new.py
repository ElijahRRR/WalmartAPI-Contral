"""ebay_list_new — eBay 上架:按「eBay 上架表」点名 → 占位 → 三步提交(设计 docs/ebay_design.md §六)。

用法:
  python cli.py ebay_list_new --dry-run                    # 先看将上什么(不写库、不调 eBay、不写表)
  python cli.py ebay_list_new -p account=<账号名> -p limit=10
  python cli.py ebay_list_new                              # 表上所有账号

**上什么由飞书「eBay 上架表」定**(所有者 2026-12-10:像沃尔玛上架那样用表格当入口,
不由程序自动选品)。表上「店铺」「ASIN」两列由人填,一行 = 让这个 eBay 账号上这个
产品;其余列(SKU、eBay类目、eBay价格、是否上架、eBay编号、上架日期、未上架理由)
由程序回写。

开头先**推采集**(所有者 2026-12-11:像沃尔玛上架那样):本轮要看的产品里,12 小时内
没采过的先推一个采集批次、插队、等它采完(默认最多等 20 分钟,`-p gap_wait=` 可调)、
按批摄取,然后才过闸。推不上、等不到都不阻塞上架,没刷到的行照常过「亚马逊数据在
48 小时内」那道闸。

然后每个账号按表上的先后做:

  1. **续跑**表上那些上一轮占了位、还没发布的行(从停下的那一步接着走)。有提交结果
     不明、还没对过账的行**本轮不碰**(表上写 Unknown),先跑 `ebay_reconcile`。
  2. **新上**表上还没上过的行:逐条过闸(产品在库且审核通过、类目映射、品牌归属、
     亚马逊数据新不新、货源能不能卖、定制品、定价、类目属性),过不了的把原因写进
     「未上架理由」。**清单只定范围,不免任何闸。**
  3. **占一条发一条**:先把登记行、品牌、UPC 落库,再调 eBay 的三步(建商品 → 建报价
     → 发布),每一步调用前先落流水。

**表只定「上什么」;上没上以库里的登记簿为准。** 所以:
  · 已经上了的行,再跑不会重复上;回写的几列被人改了或清了,下一轮会按库里的写回去。
  · 一个产品在 eBay 全平台只能在一个账号上:表上把同一个 ASIN 填给两个店铺,先到的
    上,另一行写「已被某账号占着」。同一个店铺把同一个 ASIN 填了两行,只上一次,
    两行显示同一个结果。
  · 「是否上架」被人手工填了 Yes / Unknown 而库里没有这条的记录 → 这一行不上
    (尊重人工标记),摘要里点名。
  · 从表上删掉一行**不会**下架、也不会释放它占的位置。

参数:
  · `-p account=`:只跑这一个账号的行;空值报错,不退化成全部账号。
  · `-p limit=N`:每个账号本轮最多**提交** N 条(续跑的也算在内)。不给就把表上的做完,
    直到账号的刊登容量为止。过不了闸的行不占名额,所以本轮会往下多看一些行(要上的
    条数的 5 倍以内);再往后的行本轮不碰,也不为它们推采集。
  · `-p gap_wait=分钟`:推采集后最多等多久,缺省 20;`0` = 只推不等。

账号级的问题(授权失效、限流、eBay 额度超限、账号户口不齐、出口连不上)只停掉那一个
账号,摘要首行点名;连不上的账号在全部账号跑完后再补试一遍。结果不明的提交**不重发**。

`--dry-run`:不写库、不调 eBay、不写表、不推采集、不新调 LLM(只查缓存)。报出真跑时
将推采集刷新多少个,每个账号将续跑几条、将占位几条、将新占哪些品牌、将领几个 UPC,
以及各行按现有数据过不了闸的原因。
"""

import logging
from collections import Counter

from api.ebay import _client
from registry import db, ebay
from services import (ebay_accounts, ebay_admission, ebay_conform, ebay_listings, ebay_params,
                      ebay_pricing, ebay_refresh, ebay_sheet, ebay_submit, notify_fmt)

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


def _gap_wait(params: dict) -> int:
    raw = _named(params, "gap_wait")
    if raw is None:
        return ebay.SCRAPE_WAIT_MINUTES
    if not raw.isdigit():
        raise RuntimeError(f"gap_wait 要是不小于 0 的整数(分钟),给的是 {raw!r}")
    return int(raw)


def _new_result() -> dict:
    return {"rows": 0, "already": 0, "published": [], "unknown": [], "rejected": [], "retry": [],
            "refused": Counter(), "refused_examples": {}, "marked": [], "not_reached": 0,
            "repeats": 0, "orphans": 0, "submitted": 0, "reserved": 0, "unknown_streak": 0,
            "stop": "", "stop_retryable": False, "error": "", "in_flight": 0,
            "capacity_left": None, "notes": [], "unsynced": []}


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


def _refuse(r: dict, reasons: dict, row: dict, why: str) -> None:
    """这一行这一轮不上:原因进表(「未上架理由」)、进摘要的计数。"""
    reasons[row["rownum"]] = why
    r["refused"][why] += 1
    bucket = r["refused_examples"].setdefault(why, [])
    if len(bucket) < 3:
        bucket.append(f"{row['asin']}(第 {row['rownum']} 行)")


def _submit(r: dict, reasons: dict, account: dict, account_row: dict, row: dict, listing: dict,
            content, price) -> None:
    """提交一条并记结果。连续多条结果不明就停掉这个账号:结果不明的提交占着位、
    占着 UPC 且不许回收,出口或 eBay 有问题时一条接一条发下去,只会越积越多。"""
    r["submitted"] += 1
    result, detail = ebay_submit.submit(account, account_row, listing, content, price,
                                        workflow=WORKFLOW)
    label = f"{listing['asin']}({listing['sku']},第 {row['rownum']} 行)"
    if result == ebay_submit.PUBLISHED:
        r["published"].append(f"{label} → eBay 编号 {detail}")
    elif result == ebay_submit.UNKNOWN:
        r["unknown"].append(f"{label}:{detail}这一步结果不明")
    elif result == ebay_submit.REJECTED:
        r["rejected"].append(f"{label}:{detail}")
    else:
        r["retry"].append(f"{label}:{detail}")
        reasons[row["rownum"]] = f"下轮再试:{detail}这一步 eBay 暂时出错"
    r["unknown_streak"] = r["unknown_streak"] + 1 if result == ebay_submit.UNKNOWN else 0
    if r["unknown_streak"] >= ebay.UNKNOWN_STREAK_STOP:
        raise ebay_submit.AccountStop(
            f"连续 {r['unknown_streak']} 条提交结果不明,先停下(跑 ebay_reconcile 查清楚再继续)")


def _budget_left(r: dict, limit: int | None) -> int | None:
    return None if limit is None else max(0, limit - r["submitted"])


def _sort_rows(account: dict, rows: list[dict], listings: dict, in_flight: set,
               r: dict, reasons: dict) -> tuple[list, list]:
    """把一个账号在表上的行按登记簿里的现状分开。输出:(要续跑的 [(行, 登记行)], 要新上的 [行])。

    不用动手的几类(已发布、在途、被拒)只计数 —— 它们在表上该显示什么由回写时的
    投影决定;被别的账号占着的、同账号重复填的,当场给原因。
    """
    name = account["name"]
    resume, fresh, seen = [], [], set()
    for row in rows:
        asin = row["asin"]
        if asin in seen:
            # 同一个店铺把同一个 ASIN 填了两行:只上一次,两行在表上显示同一个结果。
            r["repeats"] += 1
            continue
        seen.add(asin)
        listing = listings.get(asin)
        if listing is None:
            if row.get("listed") in (ebay.LISTED_YES, ebay.LISTED_UNKNOWN):
                r["marked"].append(f"{asin}(第 {row['rownum']} 行,表上写的 {row['listed']})")
            else:
                fresh.append(row)
        elif listing["account"] != name:
            _refuse(r, reasons, row, f"已被 eBay 账号 {listing['account']} 占着"
                                     "(一个产品在 eBay 只能在一个账号上)")
        elif listing["status"] == ebay.LISTING_PUBLISHED:
            r["already"] += 1
        elif listing["status"] == ebay.LISTING_REJECTED or listing["sku"] in in_flight:
            pass
        else:
            resume.append((row, listing))
    return resume, fresh


def _load_state(account: dict, rows: list[dict]) -> tuple[dict, set, list, int]:
    env, name = account["env"], account["name"]
    with db.pg_conn() as conn:
        listings = ebay_listings.for_asins(conn, env, [row["asin"] for row in rows])
        in_flight = set(ebay_listings.in_flight_skus(conn, env, name))
        unfinished = ebay_listings.unfinished(conn, env, name)
        used = ebay_listings.used_capacity(conn, env, name)
    return listings, in_flight, unfinished, used


def _window(fresh: list[dict], left: int, budget: int | None) -> tuple[int, list[dict]]:
    """输入:还没上过的行 + 剩余容量 + 剩余条数 → 输出:(本轮最多新上几条, 本轮要看的行)。

    过不了闸的行不占名额,所以看的行比要上的多(`ADMISSION_OVERSAMPLE` 倍以内)。
    """
    want = max(0, min(len(fresh), left if budget is None else min(left, budget)))
    return want, fresh[: want * ebay.ADMISSION_OVERSAMPLE]


def _scope(account: dict, rows: list[dict], bands: list | None,
           limit: int | None) -> tuple[list[str], set[str], bool]:
    """输入:账号 + 它在表上的行 → 输出:(本轮要用到货源数据的 ASIN, 其中新上的那部分,
    这个账号真跑时会不会动)。

    只读库。这就是本轮推采集刷新的范围,也是本轮新上会看的行 —— 两处用同一个范围,
    才不会出现「没推采集的行被拿去过闸、又因为数据旧被写上原因」。
    户口不齐的账号真跑时一条都不会动(第三个值为 False):范围照算(空跑要拿它给人看
    各行过不过得了闸),但调用方不为它推采集。没有定价的账号不新上,只算续跑的。
    """
    runs = not ebay_conform.account_gap(ebay_accounts.account_row(account))
    listings, in_flight, _unfinished, used = _load_state(account, rows)
    resume, fresh = _sort_rows(account, rows, listings, in_flight, _new_result(), {})
    resume = resume if limit is None else resume[:limit]
    need = [listing["asin"] for _row, listing in resume
            if listing["status"] != ebay.LISTING_OFFER_OK]     # 只剩发布的不需要货源数据
    if bands is None:
        return need, set(), runs
    budget = None if limit is None else max(0, limit - len(resume))
    _want, considered = _window(fresh, account["capacity"] - used, budget)
    asins = [row["asin"] for row in considered]
    return need + asins, set(asins), runs


def _run_account(account: dict, rows: list[dict], bands: list | None, band_problem: str,
                 limit: int | None, state: dict, r: dict, reasons: dict,
                 planned: set[str]) -> None:
    """跑一个账号(真跑)。结果累加进 `r`,各行的原因进 `reasons`;账号级中止抛 AccountStop。

    `planned` 是开头定下的「本轮新上会看的 ASIN」(`_scope`):新上只在这个范围里做。
    """
    env, name = account["env"], account["name"]
    account_row = ebay_accounts.account_row(account)
    gap = ebay_conform.account_gap(account_row)
    if gap:
        # 户口不齐:占了位也发不出去,一条都不动。
        raise ebay_submit.AccountStop(gap)

    with db.pg_conn() as conn:
        # 库内能收口的先收口:上次在请求发出前就中断的调用,确定没发出,不用问 eBay。
        closed = ebay_listings.close_unsent(conn, env, name)
    if closed:
        r["notes"].append(f"{len(closed)} 次调用上次在发出前就中断了,已记成没发出,本轮接着走")
    listings, in_flight, unfinished, used = _load_state(account, rows)
    r["in_flight"] = len(in_flight)
    on_sheet = {row["asin"] for row in rows}
    r["orphans"] = sum(1 for l in unfinished if l["asin"] not in on_sheet)
    resume, fresh = _sort_rows(account, rows, listings, in_flight, r, reasons)

    # ── 1. 续跑 ──
    for row, listing in resume:
        if _budget_left(r, limit) == 0:
            r["not_reached"] += 1
            continue
        if listing["status"] == ebay.LISTING_OFFER_OK:
            _submit(r, reasons, account, account_row, row, listing, None, None)   # 只剩发布
            continue
        with db.pg_conn(autocommit=True) as conn:       # 只读 + LLM 缓存的幂等写
            content, price, why = ebay_admission.prepare_listed(conn, account, bands, listing)
        if content is None:
            # 这一轮备不出内容:登记行原样留着(它占着位),原因写进表,不记失败次数。
            _refuse(r, reasons, row, f"{_STAGE_TEXT[listing['status']]},这一轮接不下去:{why}")
            continue
        _submit(r, reasons, account, account_row, row, listing, content, price)

    # ── 2. 新上:表上还没上过的行,逐条过闸 ──
    left = account["capacity"] - used
    r["capacity_left"] = left
    if not fresh:
        return
    if left <= 0:
        r["not_reached"] += len(fresh)
        r["notes"].append(f"刊登容量 {account['capacity']} 已满,表上还有 {len(fresh)} 行没上")
        return
    if bands is None:
        why = band_problem or "定价表里没有这个账号的行"
        for row in fresh:
            _refuse(r, reasons, row, f"定价表:{why}")
        return
    if state["upc_empty"]:
        r["not_reached"] += len(fresh)
        r["notes"].append(f"没新上:{_UPC_EMPTY}(本轮前面的账号已经领不到号)")
        return
    in_scope = [row for row in fresh if row["asin"] in planned]
    r["not_reached"] += len(fresh) - len(in_scope)      # 范围之外的行本轮不碰
    want, fresh = _window(in_scope, left, _budget_left(r, limit))
    r["not_reached"] += len(in_scope) - len(fresh)
    if want <= 0:
        return
    by_asin = {row["asin"]: row for row in fresh}
    # autocommit:准入里只有读和 LLM 缓存的幂等写。放在一个大事务里,中途出错会把
    # 已经花钱问到的 LLM 结果一起回滚掉。
    with db.pg_conn(autocommit=True) as conn:
        adm = ebay_admission.admit(conn, account, bands, [row["asin"] for row in fresh], want=want)
    for asin, why in adm["reasons"].items():
        _refuse(r, reasons, by_asin[asin], why)
    r["not_reached"] += len(adm["untouched"])
    r["unsynced"] = adm["unsynced_categories"]

    # ── 3. 占位 + 提交:一条一条来,占一条发一条 ──
    for pos, cand in enumerate(adm["ready"]):
        row = by_asin[cand["asin"]]
        with db.pg_conn() as conn:
            listing, why = ebay_listings.reserve(conn, account, cand, WORKFLOW)
        if listing is None:
            _refuse(r, reasons, row, f"没占上位:{why}")
            if why == _UPC_EMPTY:
                state["upc_empty"] = True
                r["not_reached"] += len(adm["ready"]) - pos - 1
                break
            continue
        r["reserved"] += 1
        _submit(r, reasons, account, account_row, row, listing, cand["content"], cand["price"])


def _refused_rows(r: dict) -> list[str]:
    return [f"  不上 {n}:{why}(如 {'、'.join(r['refused_examples'].get(why, []))})"
            for why, n in sorted(r["refused"].items(), key=lambda kv: -kv[1])]


def _dry_account(account: dict, rows: list[dict], bands: list | None, band_problem: str,
                 limit: int | None, planned: set[str]) -> list[str]:
    """空跑一个账号:只读库,不写、不调 eBay、不新调 LLM。输出给人看的行。"""
    env = account["env"]
    r, reasons = _new_result(), {}
    out = [f"表上 {len(rows)} 行"]
    gap = ebay_conform.account_gap(ebay_accounts.account_row(account))
    if gap:
        out.append(f"⚠ {gap} —— 真跑时这个账号一条都不会动")
    listings, in_flight, unfinished, used = _load_state(account, rows)
    resume, fresh = _sort_rows(account, rows, listings, in_flight, r, reasons)
    left = account["capacity"] - used
    if r["already"]:
        out.append(f"已上架 {r['already']} 行(不会重复上)")
    if in_flight:
        out.append(f"⚠ {len(in_flight)} 条有结果不明的提交,本轮不碰(先跑 ebay_reconcile)")
    resume = resume if limit is None else resume[:limit]
    if resume:
        stages = Counter(listing["status"] for _row, listing in resume)
        out.append("将续跑 " + str(len(resume)) + " 条(" + ";".join(
            f"{_STAGE_TEXT[s]} {n}" for s, n in stages.items()) + ")")
    budget = None if limit is None else max(0, limit - len(resume))
    out.append(f"刊登容量 {account['capacity']},还剩 {left};表上还没上过的 {len(fresh)} 行")
    in_scope = [row for row in fresh if row["asin"] in planned]
    beyond = len(fresh) - len(in_scope)
    want, fresh = _window(in_scope, left, budget)
    beyond += len(in_scope) - len(fresh)
    ready = []
    if (fresh or beyond) and bands is None:
        out.append(f"⚠ 不新上:定价表 {band_problem or '里没有这个账号的行'}")
    elif fresh and want > 0:
        by_asin = {row["asin"]: row for row in fresh}
        with db.pg_conn(autocommit=True) as conn:
            adm = ebay_admission.admit(conn, account, bands, [row["asin"] for row in fresh],
                                       want=want, cache_only=True)
            ready = adm["ready"]
            keys = sorted({c["brand_key"] for c in ready if c["brand_key"]})
            owned = ebay_listings.brand_owners(conn, env, keys) if keys else {}
        for asin, why in adm["reasons"].items():
            _refuse(r, reasons, by_asin[asin], why)
        new_brands = [k for k in keys if k not in owned]
        out.append(f"将占位 {len(ready)} 条,将领 UPC {len(ready)} 个,"
                   f"将新占品牌 {len(new_brands)} 个")
        if new_brands:
            out.append("  新占品牌:" + "、".join(new_brands[:_SHOW])
                       + (f" 等 {len(new_brands)} 个" if len(new_brands) > _SHOW else ""))
        out += [f"  {c['asin']}(第 {by_asin[c['asin']]['rownum']} 行)→ 类目 {c['category_id']},"
                f"价 {c['price']}:{c['content']['title']}" for c in ready[:_SHOW]]
        if len(ready) > _SHOW:
            out.append(f"  …其余 {len(ready) - _SHOW} 条从略")
        beyond += len(adm["untouched"])
        if adm["unsynced_categories"]:
            out.append("⚠ 类目属性没同步:python cli.py ebay_taxonomy_sync -p categories="
                       + ",".join(adm["unsynced_categories"][:20]))
    if beyond and bands is not None:
        out.append(f"  还有 {beyond} 行本轮没轮到(容量或 limit)")
    out += _refused_rows(r)
    if r["marked"]:
        out.append(f"⚠ {len(r['marked'])} 行表上手工标了已上架、库里却没有记录,不会上:"
                   + "、".join(r["marked"][:3]))
    pending = r["refused"].get(ebay_admission.PENDING_LLM, 0)
    if pending:
        out.append(f"⚠ 其中 {pending} 行的类目属性要真跑时现调 LLM 才知道能不能上,"
                   "所以真跑能上的条数可能比上面多")
    return out


def _account_rows(name: str, r: dict) -> list[str]:
    head = (f"{name}:表上 {r['rows']} 行,原已上架 {r['already']},本轮发布 {len(r['published'])},"
            f"结果不明 {len(r['unknown'])},被拒 {len(r['rejected'])},下轮再试 {len(r['retry'])},"
            f"不上 {sum(r['refused'].values())},没轮到 {r['not_reached']}")
    if r["capacity_left"] is not None:
        head += f";容量还剩 {r['capacity_left'] - r['reserved']}"
    rows = [head]
    if r["stop"]:
        rows.append(f"⚠ 本轮中止:{r['stop']}")
    if r["error"]:
        rows.append(f"⚠ 出错中断:{r['error']}")
    if r["in_flight"]:
        rows.append(f"⚠ {r['in_flight']} 条有结果不明的提交,本轮没碰(先跑 ebay_reconcile)")
    if r["marked"]:
        rows.append(f"⚠ {len(r['marked'])} 行表上手工标了已上架、库里却没有记录,没上:"
                    + "、".join(r["marked"][:3]))
    if r["orphans"]:
        rows.append(f"⚠ {r['orphans']} 条占了位还没发布的刊登已不在上架表里,没续跑(仍占着容量与 UPC)")
    if r["repeats"]:
        rows.append(f"  表上有 {r['repeats']} 行与前面的行重复(同店铺同 ASIN),只上一次,显示同一个结果")
    for label, key in (("发布", "published"), ("结果不明", "unknown"), ("被拒", "rejected"),
                       ("下轮再试", "retry")):
        items = r[key]
        rows += [f"  {label}:{x}" for x in items[:_SHOW]]
        if len(items) > _SHOW:
            rows.append(f"  …{label}其余 {len(items) - _SHOW} 条从略")
    rows += _refused_rows(r)
    rows += [f"  {x}" for x in r["notes"]]
    if r["unsynced"]:
        rows.append("⚠ 类目属性没同步:python cli.py ebay_taxonomy_sync -p categories="
                    + ",".join(r["unsynced"][:20]))
    return rows


def run(params: dict) -> str:
    """输入:可选 account / limit → 输出:每个账号发布了几条、哪些结果不明或被拒、各行不上的原因。"""
    ebay_params.reject_unknown(params, ("account", "limit", "gap_wait"), WORKFLOW)
    only = _named(params, "account")
    limit = _limit(params)
    gap_wait = _gap_wait(params)
    dry = bool(params.get("dry_run"))
    env = ebay.env()

    sheet_rows = ebay_sheet.read_rows()
    incomplete = [r["rownum"] for r in sheet_rows if not (r["store"] and r["asin"])]
    sheet_rows = [r for r in sheet_rows if r["store"] and r["asin"]]
    by_store: dict[str, list[dict]] = {}
    for row in sheet_rows:
        by_store.setdefault(row["store"], []).append(row)
    stores = [only] if only else list(by_store)
    incomplete_warn = (f"⚠ 表上 {len(incomplete)} 行「店铺」「ASIN」没填全,没处理(行号 "
                       + "、".join(str(n) for n in incomplete[:10]) + ")") if incomplete else ""
    if not stores:
        return notify_fmt.summary(
            notify_fmt.head(NAME, f"{env}:「{ebay.LISTING_SHEET.name}」里没有可处理的行,什么都没做"),
            warns=[incomplete_warn])

    accounts, skipped, note = ebay_accounts.load_accounts(stores)
    warns = [f"⚠ {note}"] if note else []
    if incomplete_warn:
        warns.append(incomplete_warn)
    skipped_rows = [f"{n}:{why}(表上 {len(by_store.get(n, []))} 行没处理)"
                    for n, why in sorted(skipped.items())]
    if not accounts:
        text = notify_fmt.summary(
            notify_fmt.head(NAME, f"{env}:没有能用的账号,什么都没做(表上 {len(sheet_rows)} 行)"),
            sections=[("没跑的店铺", skipped_rows)], warns=warns)
        if only:
            raise RuntimeError(text)        # 点了名却用不了:响亮失败
        return text

    bands, band_problems = ebay_pricing.load_bands()
    names = {a["name"] for a in accounts}
    warns += [f"⚠ 定价表 {n}:{why}" for n, why in sorted(band_problems.items()) if n in names]

    # 本轮看哪些行,先定下来:推采集刷新的是它们,新上过闸的也只是它们。
    planned: dict[str, set[str]] = {}
    wanted: list[str] = []
    for a in accounts:
        try:
            asins, new, runs = _scope(a, by_store.get(a["name"], []), bands.get(a["name"]), limit)
        except Exception as e:                          # noqa: BLE001 这个账号稍后自己会报同一个错
            logger.warning("eBay 账号 %s 定范围时出错:%s", a["name"], e)
            asins, new, runs = [], set(), False
        planned[a["name"]] = new
        if runs:
            wanted += asins
    try:
        refresh_lines = ebay_refresh.refresh(wanted, execute=not dry, wait_minutes=gap_wait)
    except Exception as e:                              # noqa: BLE001 推采集不成不阻塞上架
        logger.exception("eBay 上架推采集出错")
        refresh_lines = [f"⚠ 采集:这一步出错了({type(e).__name__}:{e}"[:300]
                         + "),没刷到的行按现有数据过闸"]

    if dry:
        sections = [(a["name"], _dry_account(a, by_store.get(a["name"], []), bands.get(a["name"]),
                                             band_problems.get(a["name"], ""), limit,
                                             planned[a["name"]]))
                    for a in accounts]
        return notify_fmt.summary(
            notify_fmt.head(NAME, f"[空跑] {env}:{len(accounts)} 个账号,不写库、不调 eBay、"
                                  "不写表、不推采集、不新调 LLM"),
            sections=[("采集", refresh_lines)] + sections + [("没跑的店铺", skipped_rows)],
            warns=warns)

    state = {"upc_empty": False}
    results = {a["name"]: _new_result() for a in accounts}
    reasons: dict[int, str] = {}

    def attempt(account: dict) -> None:
        name = account["name"]
        rows = by_store.get(name, [])
        r = results[name]
        r.update(stop="", stop_retryable=False, notes=[], unknown_streak=0, rows=len(rows),
                 already=0, marked=[], not_reached=0, repeats=0, refused=Counter(),
                 refused_examples={})
        try:
            _run_account(account, rows, bands.get(name), band_problems.get(name, ""), limit,
                         state, r, reasons, planned[name])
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

    # 回写表格:登记簿的现状 + 本轮各行的原因。写不上不影响已经上架的(库里有账),
    # 下一轮会再写;但要说出来。
    touched = [row for name in names for row in by_store.get(name, [])]
    try:
        with db.pg_conn() as conn:
            written = ebay_sheet.project(conn, env, touched, reasons)
    except Exception as e:                              # noqa: BLE001
        logger.exception("eBay 上架表回写失败")
        written = None
        warns.append(f"⚠ 上架表没回写成功({type(e).__name__}:{e}"[:300] + ");库里的记录是对的,"
                     "下一轮上架或对账会再写")

    total = {k: sum(len(r[k]) for r in results.values())
             for k in ("published", "unknown", "rejected", "retry")}
    refused = sum(sum(r["refused"].values()) for r in results.values())
    stopped = [n for n, r in results.items() if r["stop"]]
    errored = [n for n, r in results.items() if r["error"]]
    gist = [f"发布 {total['published']} 条"]
    if stopped:
        gist.insert(0, f"中止 {len(stopped)} 个账号({'、'.join(stopped)})")
    if errored:
        gist.insert(0, f"出错 {len(errored)} 个账号({'、'.join(errored)})")
    if total["unknown"]:
        gist.append(f"结果不明 {total['unknown']} 条")
    if refused:
        gist.append(f"不上 {refused} 行")
    if state["upc_empty"]:
        gist.append(_UPC_EMPTY)
    if written is None:
        gist.append("表格没回写")
    if retried:
        warns.append(f"⚠ 补试过一遍的账号:{'、'.join(retried)}")
    text = notify_fmt.summary(
        notify_fmt.head(NAME, f"{env}:" + ";".join(gist)),
        metrics=[("账号", len(accounts)), ("发布", total["published"])],
        notes=[("结果不明", total["unknown"]), ("被拒", total["rejected"]),
               ("下轮再试", total["retry"]), ("不上(原因已写进表)", refused),
               ("回写表格行数", written or 0)],
        sections=[("采集", refresh_lines),
                  ("逐账号", [_account_rows(n, r)[0] for n, r in results.items()])]
        + [(n, _account_rows(n, r)[1:]) for n, r in results.items()]
        + [("没跑的店铺", skipped_rows)],
        warns=warns,
        tail="结果不明的提交不会重发,查清楚用:python cli.py ebay_reconcile"
        if total["unknown"] or any(r["in_flight"] for r in results.values()) else "")
    if errored:
        raise RuntimeError(text)            # 意料之外的错:让 cli 记成失败并通知
    return text
