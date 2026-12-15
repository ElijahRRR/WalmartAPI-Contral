"""ebay_sync — eBay 价格库存同步:让已上架刊登的价格和数量跟上亚马逊(设计 docs/ebay_design.md §七)。

用法:
  python cli.py ebay_sync --dry-run                        # 先看将改什么(不写库、不调 eBay、不写表、不推采集)
  python cli.py ebay_sync -p account=<账号名> -p limit=10
  python cli.py ebay_sync                                  # 所有能用的账号

管的是每个账号登记簿里**已发布**的刊登(不看上架表:从表上删了行的刊登照样同步)。

开头先**推采集**(与上架同一套):这些刊登的产品里 12 小时内没采过的,推一个采集批次、
插队、等它采完(默认最多等 20 分钟,`-p gap_wait=` 可调)、按批摄取。只在 eBay 上架的
产品没有别的链替它刷新亚马逊数据,不推就只会越放越旧。推不上、等不到都不阻塞同步。

然后逐条按亚马逊**最近一次观测**算「现在该是多少」:

  · **数量**:货源现在能卖(不是已下架、二手/翻新、不可售、无购物车、缺货,且亚马逊
    可见库存不低于门槛)→ 5;不能卖 → 0。产品审核被否决 → 0。
    **不下架、不删除**:数量为 0 的刊登在 eBay 上是「缺货」,有货了再改回 5。
  · **价格**:落地价 × 该账号在「eBay 定价表」里的倍率。算不出来(运费没采到、定价表
    有缺口)→ 价格不动,数量照改。
  · **读不到的整条不动**,摘要点名:观测超过 48 小时没更新、没采到、最近一次采集没成功
    (被拦截、解析失败)、或页面采到了却看不出有没有货。读不到不是无货,清零要有正面证据。

**只发变化的**:目标值与登记簿里 eBay 最近一次确认收下的值比,不同才发;价格差不足
1 分不发。一批最多 25 条走批量改价改库存接口:先落流水,逐条读 eBay 的结果,eBay 确认
的才更新登记簿。清零的排最前。

失败与结果不明:
  · 被 eBay 拒绝的逐条点名,**不换接口、不拆批、不当场重试**;
  · 结果不明(发出去了没拿到这一条的结果)的**不需要对账**:这个接口设的是绝对值,
    下一轮同步对它不比差异、照目标值再发一次。被拒的也一样;
  · 每条刊登 eBay 每天最多改 250 次;最近 24 小时已发满 200 次的不发,点名;
  · 账号级的问题(授权失效、限流、出口连不上、连续几批整批没成)只停掉那一个账号,
    摘要首行点名;连不上的账号在全部账号跑完后再补试一遍 —— **只补发第一遍没发出去的
    那几条**,试过了的(成了、被拒、结果不明)不再碰。
  · 定价表这一轮读不到:所有账号的价格不动,数量照改(清零不能被一张读不到的表卡住)。

收尾按登记簿的现状回写「eBay 上架表」(「eBay价格」「eBay数量」「最近同步时间」)。

参数:
  · `-p account=`:只跑这一个账号;空值报错,不退化成全部账号。
  · `-p limit=N`:每个账号本轮最多**发** N 条(清零优先)。第一次真跑建议带上。
  · `-p batch=N`:一批几条(1~25,缺省 25)。官方规范对「25」数的是商品还是报价说法
    不一;真账号上若整批被拒,用 `-p batch=1` 一条一条发。
  · `-p gap_wait=分钟`:推采集后最多等多久,缺省 20;`0` = 只推不等。

本工作流不在调度表里,手动跑(设计 D14:频率等跑通后再定)。
"""

import dataclasses
import logging
from collections import Counter

from api.ebay import _client
from registry import db, ebay
from services import (ebay_accounts, ebay_listings, ebay_params, ebay_pricing, ebay_refresh,
                      ebay_sheet, ebay_source, ebay_submit, ebay_sync, notify_fmt)

DANGEROUS = True

logger = logging.getLogger("workflows.ebay_sync")

NAME = "eBay 同步"
WORKFLOW = "ebay_sync"
_SHOW = 5           # 摘要里每类最多列几条明细
_OBS_CHUNK = 500    # 一次读多少个 ASIN 的观测
_BANDS_UNREAD = "定价表这一轮没读到"


def _named(params: dict, key: str) -> str | None:
    """点名参数:没给回 None;给了空值直接报错(不许空就当没给)。"""
    if key not in params:
        return None
    value = str(params[key]).strip()
    if not value:
        raise RuntimeError(f"参数 {key} 是空的(命令行里的变量没展开?)。拒绝继续。")
    return value


def _number(params: dict, key: str, *, low: int, high: int | None = None) -> int | None:
    raw = _named(params, key)
    if raw is None:
        return None
    if not raw.isdigit() or int(raw) < low or (high is not None and int(raw) > high):
        span = f" {low}~{high} " if high is not None else f"不小于 {low} "
        raise RuntimeError(f"{key} 要是{span}的整数,给的是 {raw!r}")
    return int(raw)


def _new_result() -> dict:
    return {"published": 0, "plan": None, "ok": [], "failed": [], "unconfirmed": [],
            "stop": "", "stop_retryable": False, "error": "", "notes": []}


def _untried(r: dict) -> list:
    """计划里要发、却还没试过的(账号中止时排在后面的那些):没有流水、没到过 eBay。"""
    if r["plan"] is None:
        return []
    tried = {d.sku for d in r["ok"]} | {d.sku for d, _why in r["failed"] + r["unconfirmed"]}
    return [d for d in r["plan"]["send"] if d.sku not in tried]


def _stop_text(stop: ebay_submit.AccountStop) -> tuple[str, bool]:
    """输入:账号级中止 → 输出:(摘要用的一句话, 值不值得补试)。归类词出自 `ebay_accounts.diagnose`。

    只有「请求没发出去」(出口波动)值得在本轮末尾补试。
    """
    cause = stop.__cause__
    if isinstance(cause, _client.EbayTransportError):
        return f"{ebay_accounts.diagnose(cause)}:{stop.reason}", True
    if isinstance(cause, (_client.EbayApiError, _client.EbayAccountDeadError)):
        return f"{ebay_accounts.diagnose(cause)}:{stop.reason}", False
    return stop.reason, False


def _rows(account: dict, *, close: bool) -> tuple[list[dict], list[str]]:
    """输入:账号 dict + 要不要先收口 → 输出:(`syncable` 的行, 收口时要说的话)。

    收口两种残局(都只在库里做,不问 eBay):请求发出前就中断的调用 → 没发出;改价改库存
    发出后没落定的 → 未确认(下面照目标值再发)。空跑不收口。
    """
    env, name = account["env"], account["name"]
    notes = []
    with db.pg_conn() as conn:
        if close:
            unsent = ebay_listings.close_unsent(conn, env, name)
            hanging = ebay_listings.close_unconfirmed(conn, env, name)
            if unsent:
                notes.append(f"{len(unsent)} 次调用上次在发出前就中断了,已记成没发出")
            if hanging:
                notes.append(f"{len(hanging)} 条上次改价改库存发出后没落定,已记成未确认,本轮照目标值再发")
        rows = ebay_listings.syncable(conn, env, name)
    return rows, notes


def _observations(asins: list[str]) -> dict:
    out: dict = {}
    for i in range(0, len(asins), _OBS_CHUNK):
        out.update(ebay_source.observations(asins[i:i + _OBS_CHUNK]))
    return out


def _examples(decisions: list, n: int = 3) -> str:
    return "、".join(d.asin for d in decisions[:n])


def _kind_counts(decisions: list) -> Counter:
    return Counter(k for d in decisions for k in d.kinds)


def _count_text(counts: Counter, prefix: str = "") -> str:
    return "、".join(f"{prefix}{k} {counts.get(k, 0)}" for k in ebay_sync.KINDS)


def _plan_rows(p: dict, *, dry: bool) -> list[str]:
    """计划里「没发」的那几类:观测过旧、价格算不出、到修订上限、在途、没轮到。"""
    rows = []
    for why, n in Counter(d.skip for d in p["skipped"]).most_common():
        rows.append(f"  没动 {n} 条:{why}(如 {_examples([d for d in p['skipped'] if d.skip == why])})")
    for why, n in Counter(d.price_gap for d in p["price_gaps"]).most_common():
        rows.append(f"⚠ 在售但价格没更新 {n} 条:{why}"
                    f"(如 {_examples([d for d in p['price_gaps'] if d.price_gap == why])})")
    if p["capped"]:
        rows.append(f"⚠ {len(p['capped'])} 条最近 {ebay.REVISE_WINDOW_HOURS} 小时已改满 "
                    f"{ebay.REVISE_PER_DAY_CAP} 次(eBay 每天最多 {ebay.REVISE_PER_DAY} 次),没发"
                    f"(如 {_examples(p['capped'])})")
    if p["in_flight"]:
        rows.append(f"⚠ {p['in_flight']} 条有未落定的调用,没碰"
                    + ("(空跑不收口;上次同步中断留下的,真跑时会先收口再同步)" if dry
                       else "(先跑 ebay_reconcile)"))
    if p["beyond"]:
        rows.append(f"  还有 {p['beyond']} 条要改的本轮没轮到(limit)")
    return rows


def _kind_rows(decisions: list, label: str = "") -> list[str]:
    """按 清零 / 改价 / 回补 / 重发 各列几条样例。一条同时改价又回补的,两处都出现。"""
    rows = []
    for kind in ebay_sync.KINDS:
        items = [d for d in decisions if kind in d.kinds]
        rows += [f"  {label}{kind}:{d.text()}" for d in items[:_SHOW]]
        if len(items) > _SHOW:
            rows.append(f"  …{label}{kind}其余 {len(items) - _SHOW} 条从略")
    return rows


def _dry_rows(r: dict) -> list[str]:
    p = r["plan"]
    send = p["send"]
    revoked = sum(1 for d in send if d.why_zero == ebay_sync.WHY_REVOKED)
    rows = [f"已发布 {r['published']} 条;{_count_text(_kind_counts(send), '将')};"
            f"不用动 {p['idle']};观测过旧等没动 {len(p['skipped'])}"]
    if revoked:
        rows.append(f"  其中 {revoked} 条清零是因为产品审核已否决")
    return rows + _kind_rows(send, "将") + _plan_rows(p, dry=True)


def _account_rows(name: str, r: dict) -> list[str]:
    p = r["plan"]
    head = f"{name}:已发布 {r['published']} 条;{_count_text(_kind_counts(r['ok']))}"
    if p is not None:
        head += f";不用动 {p['idle']};观测过旧等没动 {len(p['skipped'])}"
    head += f";失败 {len(r['failed'])};未确认 {len(r['unconfirmed'])}"
    rows = [head]
    if r["stop"]:
        rows.append(f"⚠ 本轮中止:{r['stop']}")
    if r["error"]:
        rows.append(f"⚠ 出错中断:{r['error']}")
    revoked = sum(1 for d in r["ok"] if d.why_zero == ebay_sync.WHY_REVOKED)
    if revoked:
        rows.append(f"  其中 {revoked} 条清零是因为产品审核已否决")
    rows += _kind_rows(r["ok"])
    for label, key, tail in (("失败", "failed", ""), ("未确认", "unconfirmed", "(下一轮照目标值再发)")):
        items = r[key]
        rows += [f"⚠ {label}{tail}:{d.text()} —— {why}" for d, why in items[:_SHOW]]
        if len(items) > _SHOW:
            rows.append(f"  …{label}其余 {len(items) - _SHOW} 条从略")
    untried = _untried(r)
    if untried:
        rows.append(f"⚠ {len(untried)} 条要改的没发出去(账号中途停下),下一轮再发(如 {_examples(untried)})")
    if p is not None:
        rows += _plan_rows(p, dry=False)
    rows += [f"  {x}" for x in r["notes"]]
    return rows


def run(params: dict) -> str:
    """输入:可选 account / limit / batch / gap_wait → 输出:每个账号改价、清零、回补了几条,
    哪些失败或没得到确认,哪些因为观测过旧没动。"""
    ebay_params.reject_unknown(params, ("account", "limit", "batch", "gap_wait"), WORKFLOW)
    only = _named(params, "account")
    limit = _number(params, "limit", low=1)
    batch = _number(params, "batch", low=1, high=ebay.BULK_MAX) or ebay.BULK_MAX
    gap_wait = _number(params, "gap_wait", low=0)
    gap_wait = ebay.SCRAPE_WAIT_MINUTES if gap_wait is None else gap_wait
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

    names = {a["name"] for a in accounts}
    bands_read = True
    try:
        bands, band_problems = ebay_pricing.load_bands()
    except Exception as e:                              # noqa: BLE001 价格不动,数量照改
        # 读不到定价表不许卡住清零:价格这一轮一律不动(读不到 → 保留旧值并点名)。
        logger.exception("eBay 定价表读取失败")
        bands, band_problems, bands_read = {}, {}, False
        warns.append(f"⚠ 定价表没读到({type(e).__name__}:{e}"[:300]
                     + "):本轮所有账号的**价格不动**,数量照改")
    warns += [f"⚠ 定价表 {n}:{why}(这个账号的价格本轮不动,数量照改)"
              for n, why in sorted(band_problems.items()) if n in names]
    results = {a["name"]: _new_result() for a in accounts}

    # ── 1. 收口上一轮的残局,定下本轮要看哪些产品(推采集刷新的就是它们)──
    wanted: list[str] = []
    for a in accounts:
        r = results[a["name"]]
        try:
            rows, r["notes"] = _rows(a, close=not dry)
        except Exception as e:                          # noqa: BLE001 单账号隔离
            r["error"] = f"{type(e).__name__}:{e}"[:500]
            logger.exception("eBay 账号 %s 读登记簿出错", a["name"])
            continue
        r["published"] = len(rows)
        wanted += [row["asin"] for row in rows if not row["in_flight"]]
    try:
        refresh_lines = ebay_refresh.refresh(wanted, execute=not dry, wait_minutes=gap_wait,
                                             who=WORKFLOW)
    except Exception as e:                              # noqa: BLE001 推采集不成不阻塞同步
        logger.exception("eBay 同步推采集出错")
        refresh_lines = [f"⚠ 采集:这一步出错了({type(e).__name__}:{e}"[:300]
                         + "),没刷到的按现有数据处理"]

    # ── 2. 逐账号:算目标值 → 比差异 → 分批提交 ──
    def attempt(account: dict, *, retry: bool = False) -> None:
        """跑一个账号。`retry=True` 是末尾的补试:**不重新算计划**,只把第一遍没发出去的
        那几条再发一次。重算的话,第一遍被 eBay 拒绝的会在同一轮里被再发一遍(不当场
        重试),`limit` 也会被重新数一遍。"""
        name = account["name"]
        r = results[name]
        r.update(stop="", stop_retryable=False)
        try:
            if not retry:
                rows, _notes = _rows(account, close=False)  # 等采集的这段时间里登记簿可能变了,重读
                r["published"] = len(rows)
                obs = _observations([row["asin"] for row in rows if not row["in_flight"]])
                p = ebay_sync.plan(rows, obs, bands.get(name), limit)
                if not bands_read:
                    p["price_gaps"] = [dataclasses.replace(d, price_gap=_BANDS_UNREAD)
                                       for d in p["price_gaps"]]
                r["plan"] = p
            if not dry:
                ebay_sync.push(account, _untried(r), r, workflow=WORKFLOW, batch_size=batch)
        except ebay_submit.AccountStop as stop:
            r["stop"], r["stop_retryable"] = _stop_text(stop)
            logger.warning("eBay 账号 %s 本轮中止:%s", name, r["stop"])
        except Exception as e:                          # noqa: BLE001 单账号隔离
            r["error"] = f"{type(e).__name__}:{e}"[:500]
            logger.exception("eBay 账号 %s 同步出错中断", name)

    todo = [a for a in accounts if not results[a["name"]]["error"]]
    for a in todo:
        attempt(a)
    # 连不上的账号串行补试一遍:只发第一遍没发出去的。
    retried = [a["name"] for a in todo if results[a["name"]]["stop_retryable"]]
    for a in todo:
        if a["name"] in retried:
            attempt(a, retry=True)

    errored = [n for n, r in results.items() if r["error"]]
    stopped = [n for n, r in results.items() if r["stop"]]
    plans = [r["plan"] for r in results.values() if r["plan"] is not None]
    stale = sum(len(p["skipped"]) for p in plans)
    gist = []
    if errored:
        gist.append(f"出错 {len(errored)} 个账号({'、'.join(errored)})")
    if stopped:
        gist.append(f"中止 {len(stopped)} 个账号({'、'.join(stopped)})")
    if not bands_read:
        gist.append("定价表没读到、价格没动")

    if dry:
        will = _kind_counts([d for p in plans for d in p["send"]])
        gist.append(_count_text(will, "将"))
        if stale:
            gist.append(f"观测过旧等没动 {stale} 条")
        text = notify_fmt.summary(
            notify_fmt.head(NAME, f"[空跑] {env}:" + ";".join(gist)
                            + "(不写库、不调 eBay、不写表、不推采集)"),
            metrics=[("账号", len(accounts)),
                     ("已发布的刊登", sum(r["published"] for r in results.values()))],
            sections=[("采集", refresh_lines)]
            + [(n, _dry_rows(r) if r["plan"] is not None else [f"⚠ 出错中断:{r['error']}"])
               for n, r in results.items()]
            + [("没跑的账号", skipped_rows)],
            warns=warns)
        if errored:
            raise RuntimeError(text)
        return text

    # ── 3. 回写上架表:登记簿的现状(价格、数量、最近同步时间)。写不上不影响已经改了的。──
    written = None
    try:
        sheet_rows = [row for row in ebay_sheet.read_rows() if row["asin"] and row["store"] in names]
        with db.pg_conn() as conn:
            written = ebay_sheet.project(conn, env, sheet_rows)
    except Exception as e:                              # noqa: BLE001
        logger.exception("eBay 上架表回写失败")
        warns.append(f"⚠ 上架表没回写成功({type(e).__name__}:{e}"[:300]
                     + ");库里的记录是对的,下一轮同步、上架或对账会再写")

    done = _kind_counts([d for r in results.values() for d in r["ok"]])
    failed = sum(len(r["failed"]) for r in results.values())
    unconfirmed = sum(len(r["unconfirmed"]) for r in results.values())
    gist.append(_count_text(done))
    if failed:
        gist.append(f"失败 {failed} 条")
    if unconfirmed:
        gist.append(f"未确认 {unconfirmed} 条")
    if stale:
        gist.append(f"观测过旧等没动 {stale} 条")
    if written is None:
        gist.append("表格没回写")
    if retried:
        warns.append(f"⚠ 补试过一遍的账号:{'、'.join(retried)}")
    text = notify_fmt.summary(
        notify_fmt.head(NAME, f"{env}:" + ";".join(gist)),
        metrics=[("账号", len(accounts)),
                 ("已发布的刊登", sum(r["published"] for r in results.values())),
                 ("eBay 确认改了的", sum(len(r["ok"]) for r in results.values()))],
        notes=[("失败(已点名,不换接口重试)", failed),
               ("未确认(下一轮照目标值再发)", unconfirmed),
               ("观测过旧等没动", stale),
               ("回写表格行数", written or 0)],
        sections=[("采集", refresh_lines),
                  ("逐账号", [_account_rows(n, r)[0] for n, r in results.items()])]
        + [(n, _account_rows(n, r)[1:]) for n, r in results.items()]
        + [("没跑的账号", skipped_rows)],
        warns=warns)
    if errored:
        raise RuntimeError(text)            # 意料之外的错:让 cli 记成失败并通知
    return text
