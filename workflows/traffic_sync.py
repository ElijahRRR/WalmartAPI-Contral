"""traffic_sync — 每周一次:向沃尔玛要每个在架款近 60 天的浏览量(store_review 判「流量不好」用)。

用法:
  python cli.py traffic_sync --dry-run          # 只报每家店还缺哪几天的,不建报表不写库
  python cli.py traffic_sync                    # 开店满 60 天、有在售款的店,约 1 小时 45 分钟,大半时间在等
  python cli.py traffic_sync -p store=X         # 单店(第一次先拿一家店试)
  python cli.py traffic_sync -p wait_min=60 -p poll_secs=300      # 一份报表最多等几分钟、隔几秒问一次,缺省即此

每家店拿两份 LISTING_QUALITY 报表:最近一天的,和它往前 30 天的,各看 30 天,接起来是近 60 天
(`services/item_traffic`)。**先要远的那份**(2026-12-29 改):判流量不好要两份都齐,可是 `store_review` 摘要里
「浏览量分几档、各档之后卖得怎样」只用得上远的那份,所有者定门槛看的就是它;一家店只到一份的时候,到的是它才有用。

**「创建报表每店每小时一份」是估的,第一次真跑没有证实**:程序按这个间隔等够了才建第二份(`item_reports.fetch` 的
`queue`),2026-W53 在真实店铺上第二份还是被沃尔玛回了 429,那家店只拿到一份。真实的间隔还不知道。被 429 的店这一轮
到此为止(结局 quota),**不重试**;沃尔玛回复里写着额度什么时候恢复的,摘要和日志里写出来(北京时间),照那个时间重跑
同一条命令。上面的「约 1 小时 45 分钟」也是按一小时一份估的。

中断了重跑同一条命令:拿到的不用再拿,建好没等到的接着等(第一份就没等到、又过了美国西部零点的,按新的一天重新要;
三天以内拿到过其中一份的,接着要原来那一对的另一份)。

**不进调度表**:标准选品技能每周分析店铺以前跑一次,提前几天跑好也行(取完 6 天以内都能用)。别在 03:00~05:00 之间
开跑:第二份隔一小时才建,3 点多开跑也会占掉 05:00 `item_id_sync` 的创建额度,那几家店的 item_id 要到第二天才补。

失败处理走店级重试标准(conventions §四),与 `item_id_sync` 同一套:跨店并发 → 凭证失效跳店 → 其余失败店串行补试
一次 → 仍失败的首行点名;一份都没拿到才判失败。没拿齐两份的店,`store_review` 这周不判它的流量,其余照算;
有的那一份照样写进 `在架逐款.csv`。
"""

import logging
import time
from datetime import datetime, timezone

from api import reports
from registry import db
from services import item_reports as ir, item_traffic as it, kpi, listing_value as lv, notify_fmt as nf, store_retry
from services import stores as stores_svc, walmart_catalog

DANGEROUS = False       # 只读沃尔玛(创建报表不改商品);写库只有 catalog.item_traffic 与报表台账
SUPPORTS_STORE = True   # 接受 -p store=X 单店范围(cli 链尾缺席店重赛靠它识别)

logger = logging.getLogger("workflows.traffic_sync")

WORKFLOW = "traffic_sync"


def _one_store(store: dict, want: list, wait_min: int, poll_secs: int) -> dict:
    """输入:店铺 + 要哪几天(远的那份在前,照这个次序要)+ 等待参数
    → 输出:{store, outcome, note, thin: 最近那份像是不全的话说明, days: [(哪天, 款数, 0 次的, 空白的)],
    far: 远的那份现在有没有, retry_at: 被沃尔玛限流时它说额度什么时候恢复(UTC;没说 = None)}。"""
    name, done, thin = store["name"], [], ""
    with db.pg_conn() as conn:
        have, live = it.days(conn, [name])[name], walmart_catalog.live_skus(conn, name)

    def result(outcome, note="", retry_at=None):
        return {"store": name, "outcome": outcome, "note": note, "thin": thin, "days": done,
                "far": min(want) in have or min(want) in {d[0] for d in done}, "retry_at": retry_at}

    todo = [d for d in want if d not in have]
    for day in todo:
        body, note = it.request(day)
        got = ir.fetch(store, WORKFLOW, report_type=it.REPORT, version=it.VERSION, body=body, note=note, same_note=True,
                       queue=True, wait_min=wait_min, poll_secs=poll_secs)
        if got["outcome"] != "ready":
            return result(got["outcome"], f"{day}:{got['note']}", got.get("retry_at"))
        views, wrong = it.parse(reports.parse_report_csv(got["blob"]))
        with db.pg_conn() as conn:
            if wrong:
                ir.mark_error(conn, got["row_id"], f"report: {wrong}")
                return result("error", f"{day}:{wrong}")
            it.save(conn, name, day, views, want if day == todo[-1] else {*want, *have})      # 新的一对拿齐以前,上一对先留着用
            ir.mark_downloaded(conn, got["row_id"], len(views))
            ir.mark_applied(conn, got["row_id"], {})
        done.append((day, len(views), sum(n == 0 for n in views.values()), sum(n is None for n in views.values())))
        if day == max(want) and (n := len(live & views.keys())) < it.MIN_COVER * len(live):
            thin = f"⚠ 在售 {len(live):,} 款,{day:%m-%d} 那份里只有其中 {n:,} 款,可能不全"
    return result("done")


def _line(r: dict) -> str:
    """输入:一家店的结果 → 输出:摘要里的一行。"""
    said = ";".join(f"{day:%m-%d} {n:,} 款,0 次 {zero:,}" + (f",空白 {blank:,}" if blank else "") for day, n, zero, blank in r["days"])
    return f"  {r['store']}:" + (";".join(filter(None, (said, r["thin"], r["note"]))) or "都已经有了")


def _again(late: list[dict]) -> str:
    """输入:没拿齐的店的结果 → 输出:首行里那半句:什么时候重跑、其中几家已经有远的那份。

    被沃尔玛限流的店,回复里写了额度什么时候恢复的,取最晚的那个(到那时每家都能再建);一家都没写的不猜。
    """
    at, far = max((r["retry_at"] for r in late if r.get("retry_at")), default=None), sum(bool(r.get("far")) for r in late)
    return ((f"沃尔玛说创建额度北京时间 {at.astimezone(kpi.CN_TZ):%m-%d %H:%M} 恢复,那以后重跑同一条命令接着取" if at
             else "重跑同一条命令接着取")
            + (f"(其中 {far} 家已经有远的那份,store_review 的浏览量分档用得上)" if far else ""))


def run(params: dict) -> str:
    """输入:params(store/wait_min/poll_secs;cli 注入 dry_run)→ 输出:每家店拿到哪几天、多少款没人看;
    被限流的店沃尔玛说什么时候能再建。"""
    unknown = set(params) - {"execute", "dry_run", "store", "wait_min", "poll_secs"}
    if unknown:
        raise ValueError(f"traffic_sync 不支持参数:{sorted(unknown)}")
    wait_min, poll_secs = int(params.get("wait_min", ir.DEFAULT_WAIT_MIN)), int(params.get("poll_secs", ir.DEFAULT_POLL_SECS))
    only, now, t0 = params.get("store"), datetime.now(timezone.utc), time.monotonic()
    stores = stores_svc.load_stores([only] if only else None)
    with db.pg_conn() as conn:
        names = [s["name"] for s in stores]
        due, have = it.due(conn, names), it.days(conn, names)
    stores = [s for s in stores if s["name"] in due]
    if not stores:
        return f"⛔ 没有店可拿:{only or '全部店'}没有凭证、没有在售的款,或者开店不满 {lv.MIN_SELL_DAYS} 天(还判不了流量)"
    want = {s["name"]: it.wanted(have[s["name"]], now) for s in stores}
    lack = {n: [d for d in ds if d not in have[n]] for n, ds in want.items()}

    if params.get("dry_run"):
        return "\n".join([f"🧪 [DRY-RUN] traffic_sync:{len(stores)} 家店,还缺 {sum(map(len, lack.values()))} 份报表"
                          "(每店先要远的那份;按每小时只能建一份估,隔一小时再建近的那份)。不建报表不写库"]
                         + [f"  {n}:" + ("、".join(map(str, ds)) or "都已经有了") for n, ds in lack.items()])

    results, dead, absent, gate = store_retry.fan_out(
        stores, lambda s: _one_store(s, want[s["name"]], wait_min, poll_secs), stores_svc.STORE_WORKERS, log_label="取浏览量")
    results.sort(key=lambda r: stores_svc.sort_key(r["store"]))
    done = [r for r in results if r["outcome"] == "done"]
    late = [r for r in results if r["outcome"] in ("quota", "timeout")]
    bad = [r for r in results if r["outcome"] == "error"]
    thin = sum(r["thin"] != "" for r in results)
    lines = [f"{'✅' if len(done) == len(stores) and not thin else '⚠'} traffic_sync:{len(done)}/{len(stores)} 家店有了近 60 天的浏览量"
             + (f";没拿齐 {len(late)} 家,{_again(late)}" if late else "")
             + (f";报表有问题 {len(bad)} 家,先看下面写的原因" if bad else "")
             + (f";报表可能不全 {thin} 家" if thin else "")
             + nf.absent_tail(absent, gate, tail="台账保留 requestId,重跑接着等")
             + f",用时 {(time.monotonic() - t0) / 60:.0f} 分钟"]
    lines += [gate] if gate else []
    lines += [_line(r) for r in late + bad + done]
    if dead:
        lines.append(f"  凭证失效跳过:{'、'.join(dead)}")
    if not done and not any(r["days"] for r in results):
        raise RuntimeError("\n".join(["traffic_sync:一份浏览量都没拿到", *lines]))
    return "\n".join(lines)
