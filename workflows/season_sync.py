"""season_sync — 每周一次:把采集到的亚马逊排名收成每款每周一行,再统计哪些词的货在集体下滑(store_review 判「过季」用)。

用法:
  python cli.py season_sync --dry-run        # 只报还有哪几周没收,不写库
  python cli.py season_sync                  # 收齐到上一个整周,每收一周就统计那一周的退潮词。平常几分钟;第一次要把以前的周都收一遍
  python cli.py season_sync -p weeks=8       # 这一次最多收几周(第一次嫌久可以分几次跑,重跑同一条命令接着收)
  python cli.py season_sync -p relearn=1     # 不重读采集,只把各周的退潮词重算一遍(改了 services/season 里的数字以后跑)

一次收了好几周(第一次、落下几周以后)和 `relearn` 的摘要后面,一周一行列出此前各周的退潮词和快到线的词:
哪个词哪一周开始退潮、比那个节日晚了几周,就看这几行;调门槛以前先看它。每一次只列这一次收的那几周:分几次收的、
中途断过的,收齐以后跑一次 `-p relearn=1`,它把收过的各周全列出来。

只读采集快照,只写 `catalog.rank_weekly`、`catalog.season_terms` 两张表;不调沃尔玛,不读写飞书。怎么算「大跌」
「退潮词」都在 `services/season`,这里只管按周跑。一周 = 周一到周日(北京时间),只收过完了的整周;一周一个事务,
排名和那一周的退潮词一起落库,中断了重跑接着收。

**不进调度表**:标准选品技能每周分析店铺以前跑一次,和 `traffic_sync` 谁先谁后都行。哪一周没跑,`store_review` 最多
沿用到上上周的排名,再旧就整类不判过季(数据确认里会写),其余照算;落下几周不用补什么,再跑一次会一起收齐。

上一周一条排名都没收到(采集停了,或排名字段改了名)= 失败,那一周不落库:拿不到数的时候宁可这一周不判。
"""

import logging
import time
from datetime import datetime, timedelta

from registry import db, resources
from services import kpi, season
from services.params import flag

DANGEROUS = False       # 只读采集快照;写库只有两张自己的表,重跑幂等

logger = logging.getLogger("workflows.season_sync")

#: 摘要里列几个退潮词;此前各周一行里列几个退潮词、几个快到线的词
SHOW, PAST = 15, (6, 3)
#: 上一周常采的货收到的款数不到前一周的这个比例,多半是采集停过
THIN = 0.5


def _split(tide: season.Tide) -> tuple[list, list]:
    """输入:一周的 `Tide` → 输出:(那一周的退潮词,款数多的在前;快到线还没过线的词,占比高的在前),各是 [(词, (款数, 大跌的, …))]。"""
    return (sorted(((t, x) for t, x in tide.terms.items() if x[2] == tide.week), key=lambda x: (-x[1][0], x[0])),
            sorted(tide.near.items(), key=lambda x: (-x[1][1] / x[1][0], x[0])))


def _said(xs: list, most: int, sure: bool = False) -> str:
    """输入:[(词, (款数, 大跌的, …))] + 最多列几个(+ 要不要带上保守估计)→ 输出:「词 款数 占比」连成的一句,列不下的只报个数。"""
    return "、".join(f"{off.name} {n:,} 款 {k / n:.0%}" + (f"(保守估计 {off.sure:.0%})" if sure else "")
                     for t, (n, k, *_w) in xs[:most] for off in (season.Off(t, n, k),)) + (
        f";其余 {len(xs) - most} 个" if len(xs) > most else "")


def _terms(tide: season.Tide) -> list[str]:
    """输入:一周的 `Tide` → 输出:摘要里的两行:那一周的退潮词、快到线还没过线的词(实际占比和保守估计都写:
    没过线的是保守估计,款数少的词实际占比可能已经过半)。一个退潮词都没有的那一周也写明看的是保守估计:
    下一行「快到线的词」里可能就有实际占比过了半的,只写「没有哪个词过半」读起来是两句打架的话。"""
    top, near = _split(tide)
    return ([f"  退潮词 {len(top)} 个(带这个词的货过半大跌):{_said(top, SHOW)}" if top else "  退潮词:没有(按保守估计,没有哪个词的货过半大跌)"]
            + ([f"  快到线的词 {len(near)} 个(不算:看的是保守估计,就是 95% 把握的下限,它还没到线;款数少的词实际占比过了半也可能是碰巧):"
                f"{_said(near, SHOW, True)}"] if near else []))


def _past(tides: list[season.Tide], which: str = "此前") -> list[str]:
    """输入:此前各周的 `Tide`(从早到晚)(+ 这几周怎么称呼)→ 输出:一周一行的退潮词和快到线的词;哪个词都没到半条线的周不列。
    快到线的词两个数都写(实际占比、保守估计):只写实际占比的话,过了半的看着像过了线、却没算退潮。

    一次收了好几周(头一次、落下几周以后)和 `relearn` 的摘要里带上:哪个词哪一周开始退潮、比那个节日晚几周,
    就看这几行;改了 `services/season` 里的数字以后重算,对着它看变了什么。
    """
    lines = []
    for tide in tides:
        top, near = _split(tide)
        if top or near:
            lines.append(f"    {tide.week:%m-%d}:{tide.goods:,} 款里 {tide.down / tide.goods:.1%} 大跌"
                         + (f";退潮 {_said(top, PAST[0])}" if top else "") + (f";快到线 {_said(near, PAST[1], True)}" if near else ""))
    return [f"  {which} {len(tides)} 周里有 {len(lines)} 周出过词(一周一行):", *lines] if lines else []


def _relearn() -> str:
    """输入:无 → 输出:摘要。不重读采集,各周的退潮词按现在的判法重算一遍。"""
    with db.pg_conn() as conn:
        weeks = season.learned(conn)
    if not weeks:
        return "⛔ season_sync:一周都还没收过,没有可重算的。先不带参数跑一次"
    tides = []
    for week in weeks:
        with db.pg_conn() as conn:
            tides.append(season.learn(conn, week))
        logger.info("season_sync 重算 %s 那一周:%d 个退潮词", week, len(tides[-1].terms))
    return "\n".join([f"✅ season_sync:重算了 {len(weeks)} 周的退潮词({weeks[0]:%m-%d} ~ {weeks[-1]:%m-%d} 那一周),没有重读采集",
                      *_terms(tides[-1]), *_past(tides[:-1])])


def run(params: dict) -> str:
    """输入:params(weeks/relearn;cli 注入 dry_run)→ 输出:收了哪几周、全部货里多少大跌、退潮词有哪些。"""
    unknown = set(params) - {"execute", "dry_run", "weeks", "relearn"}
    if unknown:
        raise ValueError(f"season_sync 不支持参数:{sorted(unknown)}")
    most = int(params.get("weeks", 0))
    if most < 0:
        raise ValueError(f"-p weeks= 不能是负数,读到 {most}")
    today, t0 = datetime.now(kpi.CN_TZ).date(), time.monotonic()
    last = season.week_of(today) - timedelta(days=7)
    with db.pg_conn() as conn:
        todo = season.pending(conn, today)
    if params.get("dry_run"):
        return (f"🧪 [DRY-RUN] season_sync:还有 {len(todo)} 周没收({todo[0]:%m-%d} ~ {todo[-1]:%m-%d} 那一周)。不写库" if todo
                else f"🧪 [DRY-RUN] season_sync:已经收到 {last:%m-%d} 那一周,没有要收的。不写库")
    if flag(params, "relearn"):
        return _relearn()

    done, tide, tides = [], None, []
    for week in todo[:most or None]:
        with db.pg_conn() as conn:
            n = season.roll(conn, week)
            if not n and week == last:
                raise RuntimeError(f"season_sync:{last} 那一周一条排名都没收到。采集停了,或者排名字段 {resources.AMZ_RANK_KEY} 改了名;"
                                   "这一周没有落库,store_review 最多沿用到上上周的排名")
            tide = season.learn(conn, week)
        done.append((week, n))
        tides.append(tide)
        logger.info("season_sync %s 那一周收了 %d 款,%d 个退潮词", week, n, len(tide.terms))
    got = [f"{w:%m-%d} {n:,} 款" for w, n in done if n]
    head = (f"收了 {len(done)} 周的排名" + (f"(最近的:{'、'.join(got[-3:])})" if got else "")
            + (f",其中 {len(done) - len(got)} 周采集里一条排名都没有" if len(got) < len(done) else ""))
    if left := todo[len(done):]:
        return "\n".join([f"⚠ season_sync:{head},还剩 {len(left)} 周没收。重跑同一条命令接着收", *_past(tides, "这一次收的")])
    with db.pg_conn() as conn:
        now, before = season.covered(conn, last), season.covered(conn, last - timedelta(days=7))
        tide = tide or season.load(conn, today)
    thin = now < THIN * before
    lines = [f"{'⚠' if thin else '✅'} season_sync:{head if done else '没有要收的'};排名收到 {last:%m-%d} 那一周(常采的货 {now:,} 款),"
             f"用时 {(time.monotonic() - t0) / 60:.0f} 分钟"]
    if thin:
        lines.append(f"  ⚠ 这一周常采的货只收到 {now:,} 款,前一周 {before:,} 款:采集可能停过。没采到的款按前一周的排名判,两周都没采到的不判")
    lines.append(f"  那一周或前一周有排名、有得比的货 {tide.goods:,} 款(变体合并以后),其中 {tide.down / tide.goods:.1%} 的排名比近一个季度掉了 {season.FALL} 倍以上"
                 if tide.goods else "  有得比的货一款都没有:一款货的排名至少要收满三周")
    return "\n".join(lines + _terms(tide) + _past(tides[:-1]))
