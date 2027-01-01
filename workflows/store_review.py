"""store_review — 每周一次:确认数据 → 诊断每家店 → 挑出该下的货 → 出下架计划和补货方向(只读)。

用法:
  python cli.py store_review                          # 参与分配的全部店,按此刻的状态(窗口截到今天 UTC 零点)
                                                      # 参与 = 在营、店铺状态和支付状态都是 ACTIVE、有效目标大于 0
  python cli.py store_review -p out=<目录>             # 产出写到指定目录(选品技能传 <RUN>/analysis)
  python cli.py store_review -p held_csv=held.csv     # 扣掉已派工、还没上架的(表头 店铺,ASIN[,状态],与 alloc_plan 同一份)
  python cli.py store_review -p as_of=2026-12-20      # 钉住截止日:只用那一天以前的事,复现旧结果用
  python cli.py store_review -p views=2               # 近 60 天浏览不超过 2 次就算流量不好(缺省 0 次)

**先跑 traffic_sync**(每家店近 60 天的浏览量,要一个多小时):浏览量看到 8 天以前的不用,「流量不好」这一类整类不判。
两份报表只到了一份的店也不判,有的那一份照样写进在架逐款;远的那份到了,摘要里「浏览量说不说明问题」就有数。
**流量不好的判出来的全下,不管补不补得上**(所有者 2026-12-30 定):和过季一样只受一周的下架额度管(限额表「下架限制」× 7),
额度不够的排到下周;没人看的先下,一样的下可卖得久的。腾出来的位置本周补不补得上,看摘要里「补货的三个数」和最后「UPC 池」那两行。
**也先跑 season_sync**(把采集到的亚马逊排名按周收好,几分钟):没收到上一周或上上周的,「过季」这一类整类不判。
**过季有两条规则**(`services/season`):排名大跌;按季节日历(按往年那一季已经过完、标题又认得准的季节货,所有者 2026-12-31 定)。
季节日历是数据目录里的一份 CSV(`registry/paths.season_calendar_file`),没有它的时候候选不按日历拦,在架的也只判排名
大跌的;数据确认和摘要「过季」那一段会写明。摘要那一段还写着日历上的词现在各在哪一段、带季节词的在架款按日历逐款是什么结果。

产出(缺省 <DATA_ROOT>/reports/store_review/,每次覆盖):
  数据确认.csv      每项检查的结果,和不通过会影响什么
  店铺诊断.csv      每店达成率拆成五个数、主要短板(还没开卖的店不诊断)、走势、停售日期、浏览量、还差几款高产货、各类处置的款数
  货位产出表.csv    类目 × 采购价带:每个货位每月大约卖多少,补货先补哪里就看它
  在架逐款.csv      每个在架款一行:处置、依据、浏览量(两份报表各是哪天的、只到一份的也写)、沃尔玛库存(没读到的空着;
                    库存是 0 又不是系统清的不判流量)、过季的依据、这一款自己的排名史三列(「第一次有排名的那一周」
                    「自己的排名跌没跌」「从哪一周起大跌」:带不带退潮词的款都写,**只给人看,不进任何判断**;排名
                    不够新的那一周后两列空着;排名周表是从哪一周开始有的,摘要「过季」那一段写着)、退货、预计月销售额
                    (同类款的平均,照这一款在本店自己近 180 天卖过几单、可卖了几天修正;只给过季的排先后,不当下架的
                    理由。**数的大小没校准**:卖过的款估出来是之后实际卖出的三倍多,表头写着「只排先后」,别加起来
                    当一家店的月销售额)
  高产候选.csv      手里过审、还没上架的高产货:归属店是谁、收不收得了
  retire_plan.csv   本周下架计划:已排队、断货、高退货、过季、流量不好(列 = 标准选品技能 B4);
                    要执行仍走 retire_push 写飞书删除表
  找回清单.csv      近 90 天卖过、现在不在架的款:谁下的、为什么、哪天下的、采购现在有没有货、分配现在能不能重新上
                    (和发牌同一道闸);店铺或支付状态不正常、本周没参与的店里卖过的款也列(「店铺停了」;还挂在那家店里、
                    没被下架的,原因里写明)。
                    「结束日期已过」= 卖出以后一两天被人改了结束日期,谁改的还没查清:列出来是给所有者去查,本程序不改回去

摘要「补货方向」下面有一句**照这个方向补本周大约每天多卖多少钱**:只按各店手里真正收得进来的高产货算(归属店收得了的,
不超过这家店本周要补的),不按全部要补的款数;手里没有的货,方向再对也补不上。

**只读**:数据库开只读事务,不写飞书、不调沃尔玛。口径、阈值的来历与验证数据见 `docs/store_review.md`;
五类怎么判在 `services/store_review.arrange`,什么算过季在 `services/season`。
"""

import logging
import math
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

from registry import db, paths
from services import alloc_sheet, alloc_survey as sv
from services import clear_sheet, dispositions, kpi, listing_value as lv, report_csv, season
from services import store_review as sr, store_targets, stores as stores_svc, textfmt, walmart_catalog

DANGEROUS = False

logger = logging.getLogger("workflows.store_review")

#: 每种短板先做什么
FIRST = {
    "突然没单": "最后一单以后一直没有新单,照别的店的走势不该这样(隔了多久见数据确认,只有几个小时的先等下一份日报)。先看 KPI 看板里这几天的销售状态和有库存款数,再查承诺送达天数、后台有没有限制",
    "停售过": "近 30 天整店停售过。先查清原因(商品违规、绩效、账号验证),避免再停",
    "没上满": "近 30 天平均在架不到有效目标的 85%。现在还空着的,本周补货按空位分给它;刚补满的,再看一个月",
    "名额被不可售的款占着": "商品上限把不可售的款也算在内。先删掉修不好的不可售款,才有地方补货",
    "货的结构偏低": "低产的类目占得多。空位和下架腾出来的位置,先给它补高产的类目",
    "店铺自身偏弱": "同样的货在这家店卖得比别家少,上个月也是。先看「每款近30天浏览量」是不是也比别家少,再查承诺送达天数、倍率,单靠换货补不上差距",
    "店铺近 30 天偏弱": "同样的货近 30 天在这家店卖得比别家少,上个月还不弱(或还没有数)。先看「走势」和「停售日期」,再看「每款近30天浏览量」",
    "店铺可能偏弱,单太少或刚补满,还不能确定": "再看一个月的单量",
    "目标与上限不匹配": "这么少的货位做不到这个目标。改目标,或者改上限",
    lv.EVEN: "这家店没有特别短的一项。差距在全公司:每个货位平均卖得比目标要的少",
    lv.UNOPENED: "现在一款都不在架,近 30 天也没有单:还没开卖(比如刚恢复的店),不谈短板。本周要补的是它的全部货位,先上多少由所有者在确认预览时定",
}
#: 在架逐款里预计月销售额那一列的表头:数只排得出谁高谁低,大小没校准(`docs/store_review.md`「预计月销售额」的限度),
#: 表头上就写明,免得被加起来当金额用
EST = "预计月销售额(美元,只排先后,数没校准)"
#: 在架逐款里「过季」后面的三列:这一款自己的排名史(`season.Tide.facts` 的三项,照这个次序)。只给人看,不进任何判断
RANKED = ("第一次有排名的那一周", "自己的排名跌没跌", "从哪一周起大跌")
#: 摘要里过季的款按带的词分,列几个词
SEASON_TERMS = 6
#: 下架计划「原因」一列写什么
REASON = {sr.QUEUED: "周初已排队", sr.OOS: "持续断货", sr.RETURNS: "高退货", sr.SEASON: sr.SEASON, sr.UNSEEN: sr.UNSEEN}


def scope(cfg: dict, enabled, status: dict) -> tuple[dict, dict, dict]:
    """输入:限额表 + 在营店 + `kpi.latest_status()` 产物
    → 输出:({店: 目标与额度}, {店: 不算的原因}, {其中因为店铺或支付状态不正常没算的店: 原因})。

    店铺状态和支付状态都要 ACTIVE(标准选品技能 A1,判断在 `kpi.off_sale`);`cap` 有效目标 = min(单店最大在线数,
    商品上限),任一为 0 或没填 = 不参与(A2)。没填目标的照常参与,只是算不出达成率;两个状态没拿到的也参与。
    第三项给找回清单:这些店近 90 天卖过的款没人接着卖了,要列出来(规划外的、有效目标是 0 的不在里面)。
    限额表的上架限制不读(`store_targets.load_targets` 也不取这一列):下架下多少不看补不补得上(所有者 2026-12-30 定),
    本流程没有别处用它。
    """
    take, skip, stopped = {}, {}, {}
    for s in sorted(enabled):
        c = cfg.get(s) or {}
        most, limit = c.get("max_online") or 0, c.get("setup_limit") or 0
        off = kpi.off_sale(*status.get(s, ("", "")))
        if sv.is_excluded(s):
            skip[s] = "规划外"
        elif off:
            skip[s] = stopped[s] = off
        elif not min(most, limit):
            skip[s] = "有效目标为 0 或没填"
        else:
            take[s] = {"gmv": c.get("gmv") or None, "orders": c.get("orders") or None,
                       "most": most, "limit": limit, "cap": min(most, limit),
                       "retire": int(c.get("daily_retire") or dispositions.DESTRUCTIVE_PER_STORE),
                       **{k: c.get(k) for k in ("categories", "channel", "lead_limit")}}
    return take, skip, stopped


def _unticked(orders: list[tuple], enabled, as_of: date) -> dict[str, str]:
    """输入:订单行(全部店铺的)+ 在营店 + 截止日 → 输出:{不在启用的店里、可是近 30 天还有单的店: 写进「没算的店」的原因}。

    `scope` 只看在营店:一家店取消了「启用」就从报告里整个消失,它的货、它的单数都没人提(2026-12-31 实跑里碰到过)。
    规划外的店停掉是有意的,不写。店名改过的也会在这里出现:这里只知道它不在启用的店里。
    """
    sold = Counter(s for s, _po in {(o[0], o[5]) for o in orders if (as_of - sr._day(o[3])).days <= 30})      # 一张单多行只算一次
    return {s: f"不在启用的店里,近 30 天还有 {n:,} 单" for s, n in sorted(sold.items()) if s not in set(enabled) and not sv.is_excluded(s)}


def _params(params: dict) -> tuple[dict, date, int, dict | None]:
    """输入:params → 输出:(窗口, 截止日, 浏览不超过几次算流量不好, 已派工清单;没给 = None)。"""
    unknown = set(params) - {"execute", "dry_run", "as_of", "out", "views", "held_csv"}
    if unknown:
        raise ValueError(f"store_review 不支持参数:{sorted(unknown)}")
    win, poor = sv.sales_window(str(params.get("as_of", "")), 90), int(params.get("views", sr.POOR_VIEWS))
    if poor < 0:
        raise ValueError(f"-p views= 不能是负数,读到 {poor}")
    held = alloc_sheet.read_held_pairs(params["held_csv"]) if "held_csv" in params else None      # 空值会报错
    return win, date.fromisoformat(win["day"]), poor, held


def run(params: dict) -> str:
    """输入:params(as_of/out/views/held_csv)→ 输出:诊断与下架计划摘要,明细落 csv。"""
    win, as_of, poor, held = _params(params)
    now = not params.get("as_of")
    out = Path(str(params.get("out") or paths.reports_dir() / "store_review")).expanduser()
    try:
        cfg, enabled, sheet = store_targets.load_targets(), stores_svc.enabled_names(), clear_sheet.read_rows()
    except Exception as e:                          # noqa: BLE001
        return f"⛔ 飞书读不到({e}):没有目标、在营店和删除表就出不了下架计划"

    with db.pg_conn() as conn:
        conn.read_only = True
        status = kpi.latest_status(conn)
        stores, skipped, stopped = scope(cfg, enabled, status)
        if not stores:
            return "⛔ 没有一家店同时满足在营、店铺状态和支付状态正常、有效目标大于 0"
        selling = {s for s in enabled if not kpi.off_sale(*status.get(s, ("", "")))}
        raw = sr.load(conn, sorted(stores), selling, win, now, stopped)
        listed = walmart_catalog.shelf(conn, [s for s in enabled if not sv.is_excluded(s)])      # 暂停的店也算(同 alloc_plan)
    skipped.update(_unticked(raw["orders"], enabled, as_of))

    # ── 数据确认、产出表、补货方向 ────────────────────────────────────
    rows = sr.build(raw, as_of, now)
    live = [r for r in rows if r["online"]]
    checks, skip = sr.confirm(raw, rows, sorted(stores), as_of)
    checks.insert(0, _who(stores, skipped))
    try:
        table = lv.fit(rows)
    except ValueError as e:
        _save_checks(out, checks)
        return (f"⛔ {e}。没过的检查:{'、'.join(c[0] for c in checks if c[3] != '通过') or '没有'}"
                f"(明细 → {out / '数据确认.csv'})")
    lv.judge(live, table)
    way, (test, when) = lv.directions(live, table), sr.backtest(raw, as_of)
    checks.append(_way_check(test, when))
    if not test.way_ok:                             # 补货方向没过回测:这一周谁也不算高产格子
        for c in way.values():
            c.way = c.way if c.way == lv.THIN else lv.OFF
    cells = _cells(way, table, live)

    # ── 下架计划、手里的高产货 ──────────────────────────────────────────
    oos, bad = sr.fixed_rules(raw)
    opens = sr.openings(raw, live, stores, held or {})
    queued = {(s, k): (f"自动删除链已建议:{why}", do) for s, k, why, do in raw["queued"]}
    queued.update({(r["store"], r["sku"]): (f"删除表第 {r['rownum']} 行:{r['reason']}", r["action"] or "删除")
                   for r in sheet if r["result"] in clear_sheet.POLLABLE})
    # 不会再上的款和各自的原因(找回清单照写):刚因为没人看下掉的、高退货的、派了工的、还挂在哪家店的
    barred = {**dict.fromkeys(raw["tried"], f"近 {sr.LOST_DAYS} 天因为{sr.UNSEEN}下过"), **dict.fromkeys(bad, sr.RETURNS),
              **dict.fromkeys(held or (), "已经派工,还没上架"),
              **{a: f"{'、'.join(sorted(on))} 还挂着这一款" for a, on in listed.items()}}
    with db.pg_conn() as conn:
        conn.read_only = True
        gated, dropped = [], {}                                               # 本来算高产货、被过季闸拦下的(过季的、季末的都在);没进手里的各是哪一步没过
        ready = sr.stock(conn, stores, set(barred), raw["mine"], sr.refill(cells), as_of, raw["tide"], gated, dropped)
    have = Counter(x["store"] for x in ready if x["fit"] == sr.FITS)
    sold_known = sr.orders_ok(raw)                                            # 订单没同步 = 看不出最近卖没卖过:过季本周也不判
    fill = sr.arrange(live, queued, oos, bad, raw["views"], stores, opens, as_of, skip, poor, raw["tide"] if sold_known else None)
    for s, o in opens.items():                                                # 手里的货只拿来说补不补得上(摘要、店铺诊断),下多少不看它
        o.update(have=have[s], fill=fill[s], short=max(fill[s] - have[s], 0))
    mature = {asin: (sold, back) for asin, sold, back in raw["returns"]}
    for r in live:
        r["mature"], r["returned"] = mature.get(r["asin"], (0, 0))
        r["ranked"] = raw["tide"].facts(r["asin"], as_of, r["last"], r["bsr"], r["cat"])      # 它自己的排名史(`RANKED` 那三列);和判过季是同一份排名,也只给人看
        if not sold_known:                                                    # 掉下来以后卖没卖过看不出来:后两列空着,同排名不够新的那一周
            r["ranked"] = (r["ranked"][0], "", None)

    # ── 每家店差在哪 ────────────────────────────────────────────────────
    metrics, avg = sr.measure(raw, rows, table, stores, as_of)
    before = sr.last_month(raw, stores, as_of)
    for s, m in metrics.items():
        m["before"] = before.get(s)
    diag = {s: lv.diagnose(m, avg) for s, m in metrics.items()}
    lost_late = []                                                            # 卖过、不在架,可是过了季(或在季末)没列进找回清单的
    lost = sr.lost_items(raw, as_of, lost_late, ready, {**dropped, **barred})
    acts, by_store = Counter(r["act"] for r in live), defaultdict(Counter)
    for r in live:
        by_store[r["store"]][r["act"]] += 1
    _write(out, checks, metrics, diag, opens, by_store, raw["rates"], cells, live, ready, lost, raw["seen_days"])

    # ── 摘要 ────────────────────────────────────────────────────────────
    n = sum(acts[a] for a in sr.REMOVE)
    head = f"本周下架 {n:,} 款({len(stores)} 家店,截止 {as_of})"
    if n:
        head += ":" + "、".join(f"{REASON[a]} {acts[a]:,}" for a in sr.REMOVE if acts[a])
    off = [c[0] for c in checks if c[3] == "不通过"]
    L = [f"⚠ {head};{'、'.join(off)}没过,影响见下" if off else f"✅ {head}"]
    L += ["", f"▍数据确认({sum(c[3] == '通过' for c in checks)}/{len(checks)} 项通过)"]
    L += [f"  · {c[3]}|{c[0]}:{c[1]}。{c[4]}" for c in checks if c[3] != "通过"]
    if not now:
        L.append(f"  · 截止日钉在 {as_of},但删除表、目录总数、UPC、沃尔玛库存、手里的高产货只有此刻的数,浏览量只留着最近一次取的;季节日历也是现在这一份")
    if held is None:
        L.append("  · 没给 held_csv:派了工、还没上架的款没从空位里扣,也可能还算在手里的高产货里")
    L += ["", _company(metrics, avg)]
    L += _season_lines(live, raw["tide"], as_of, sold_known)
    L += _traffic_lines(rows, raw, skip, poor, now)
    L.append(f"▍在架的其余款:卖过 {acts[lv.SOLD]:,},还在观察(可卖不满 {lv.MIN_SELL_DAYS} 天){acts[lv.WATCH]:,},保留 {acts[lv.KEEP]:,}")
    L += _refill_lines(test, way, table, live, opens)
    soon = sum(dropped.get(a) == sr.HELD_AS[season.SOON] for a in gated)
    L += _stock_lines(ready, opens, len(gated) - soon, soon)
    L += _pace_lines(rows, opens, diag, ready)
    L += ["", "▍每家店差在哪(销售额达成 = 后面五个数相乘;要补 = 空位 + 下架腾出来的)"]
    L += textfmt.table(
        ["店铺", "销售额达成", "单量达成", "上满", "可卖天数", "结构", "店铺", "公司÷所需", "在架", "下架", "过季", "流量不好", "要补", "主要短板"],
        [[s, "没填目标" if d["达成率"] is None else f"{d['达成率']:.0%}", _per(_orders_rate(m), "没填目标"),
          f"{d['上满率']:.2f}", f"{d['可卖天数率']:.2f}", f"{d['结构系数']:.2f}", f"{d['店铺系数']:.2f}",
          "-" if d["公司产出÷所需"] is None else f"{d['公司产出÷所需']:.2f}", f"{m['online']:,}",
          *(f"{n:,}" for n in (sum(by_store[s][a] for a in sr.REMOVE), by_store[s][sr.SEASON], by_store[s][sr.UNSEEN], o["fill"])),
          " " + d["主要短板"] + (f"(还有:{d['其余短板']})" if d["其余短板"] else "") + _reach(d)]
         for s, d in _worst_first(diag) for m, o in ((metrics[s], opens[s]),)], align="<>>>>>>>>>>>><")
    moved = [f"{s} {m['trend']}" for s, m in metrics.items() if m["trend"].startswith("在")]
    if moved:
        L.append("▍近 15 天的单量跟全公司走得不一样:" + "、".join(moved))
    soon = sum(name == season.SOON for *_x, name in lost_late)
    L += _lost_lines(lost, len(lost_late) - soon, soon)
    # 下架不看 UPC 够不够(流量不好的判出来的全下),不够只在这一行说;派了工的不在空位里,可是上架时才领号(`upc_pool.claim` 在 list_new 里),另算
    need, sent = sum(fill.values()), sum(o["waiting"] for o in opens.values())
    L.append(f"▍UPC 池剩 {raw['upc_free']:,} 个,补满空位和下架腾出来的大约要 {need:,} 个"
             + (f",已派工、还没上架的另要 {sent:,} 个" if sent else "") + (" ⚠ 不够" if raw["upc_free"] < need + sent else ""))
    if skipped:
        L.append("▍没算的店:" + "、".join(f"{s}({why})" for s, why in skipped.items()))
    L += ["", f"▍明细 7 份 → {out}",
          "  要执行:所有者确认后,把 retire_plan.csv 里状态是「计划」的行用 retire_push 写进飞书删除表"]
    return "\n".join(L)


def _lost_lines(lost: list[dict], late: int, soon: int = 0) -> list[str]:
    """输入:找回清单 + 过了季没列进来的款数 + 在季末没列进来的款数 → 输出:找回清单那一段:谁下的各多少、分配现在能重新上的有几款;
    停了的店里卖过的款另起一行数(它们不管还在不在架都列;其中还挂在那家店里、没被下架的有几款也数出来)。"""
    if not (lost or late or soon):
        return []
    ours, away = ([x for x in lost if (x["who"] == sr.STORE_OFF) == off] for off in (False, True))
    lines = ["", f"▍近 {sr.LOST_DAYS} 天卖过、现在不在架 {len(ours):,} 款(共卖过 ${sum(x['money'] for x in ours):,.0f};"
             f"另有 {late:,} 款过了季{f'、{soon:,} 款在{season.SOON}、现在先不上' if soon else ''},没算进来):" + "、".join(f"{k} {n:,}" for k, n in Counter(x["who"] for x in ours).most_common())
             + f";其中分配现在能重新上的 {sum(bool(x['again']) for x in ours):,} 款(和发牌同一道闸;其余的各卡在哪,见找回清单)"]
    if ended := sum(x["who"] == sr.ENDED for x in ours):
        lines.append(f"  「{sr.ENDED}」的 {ended:,} 款目录里还在、只是不可售,本系统的删除和停用记录里都没有:多半是卖出以后一两天被改了结束日期,"
                     "谁改的要查;本程序不把结束日期改回去")
    if away:
        lines.append(f"  另有 {len(away):,} 款是停了、本周没参与的店近 {sr.LOST_DAYS} 天卖过的(共卖过 ${sum(x['money'] for x in away):,.0f}):"
                     + "、".join(f"{s} {n:,}" for s, n in Counter(x["store"] for x in away).most_common()) + ";其中"
                     + (f" {on:,} 款在那家店里还挂着、没被下架," if (on := sum(x["on"] for x in away)) else "")
                     + f"分配现在能上到别的店的 {sum(bool(x['again']) for x in away):,} 款")
    return lines


def _reach(d: dict) -> str:
    """输入:一家店的诊断 → 输出:没有单店短板、可是离目标还远的店补一句:货架上满、每款按全公司平均卖,能到目标的几成
    (目标和上限配不上;连一成都不到的另有「目标与上限不匹配」)。别的店是空串。"""
    part = d["公司产出÷所需"]
    return f";货架上满、每款按全公司平均卖,也只到目标的 {part:.0%}" if d["主要短板"] == lv.EVEN and part is not None and part < 1 else ""


def _pace_lines(rows: list[dict], opens: dict, diag: dict, ready: list[dict]) -> list[str]:
    """输入:全部行 + 各店空位与补货 + 诊断 + 手里的高产货 → 输出:本周要补的、实际上得了的、手里有的,
    三个数放在一行;还没开卖的店占了要补的多少。

    流量不好的判出来的全下,下架不看补不补得上:**补不补得上就看这一行**(和摘要最后 UPC 那一行)。所以本周要补的拆开写:
    原有的空位几个、本周下架腾出来的几个(`sr.arrange` 的产物减去空位;还超着上限的店没有空位,下架先抵掉超出的,抵完剩下的才算
    腾出来),两个数加起来就是本周要补的。
    实际上架按系统第一次看到这一款的日子数,从截止日往回七天一段,看近 `sr.PACE_WEEKS` 段里最多的一段和最近一段(`sr.pace`)。
    """
    need, fit = sum(o["fill"] for o in opens.values()), Counter(x["fit"] for x in ready)
    weeks, gaps = sum(sr.pace(rows).values(), Counter()), sum(max(o["gap"], 0) for o in opens.values())
    new = {s: opens[s]["fill"] for s, d in diag.items() if d["主要短板"] == lv.UNOPENED}
    lines = [f"▍补货的三个数放在一起看:本周要补 {need:,} 款(空位 {gaps:,} + 本周下架腾出来的 {need - gaps:,});"
             f"参与的店近 {sr.PACE_WEEKS} 周实际上架最多的一周 {max(weeks.values(), default=0):,} 款、"
             f"最近一周 {weeks[0]:,} 款;手里归属店收得了的高产货 {fit[sr.FITS]:,} 款(另有没有归属店的 {fit[sr.NO_OWNER]:,} 款)"]
    if new:
        lines.append(f"  要补的里面 {sum(new.values()):,} 款" + (f"({sum(new.values()) / need:.0%})" if need else "")
                     + f"是还没开卖的店的({'、'.join(f'{s} {n:,}' for s, n in new.items())}):先上多少由所有者在确认预览时定")
    return lines


def _who(stores: dict, skipped: dict) -> tuple:
    """输入:参与的店 + 没算的店 → 输出:数据确认表里的第一行。"""
    blank = [s for s, c in stores.items() if not c["gmv"]]
    said = f"{len(stores)} 家;没算的:" + ("、".join(f"{s}({why})" for s, why in skipped.items()) or "没有")
    return ("参与的店", said + (f";没填目标销售额的:{'、'.join(blank)}" if blank else ""), "每家都填了目标销售额",
            "提示" if blank else "通过", "没填目标的店算不出达成率,其余照算")


def _orders_rate(m: dict) -> float | None:
    """输入:一家店的计量 → 输出:近 30 天日均单数 ÷ 目标单数;没填目标 = None。"""
    return m["o30"] / 30 / m["goal"] if m["goal"] else None


def _per(v, blank="") -> str:
    """输入:比例或 None → 输出:百分数文本。"""
    return blank if v is None else f"{v:.0%}"


def _company(metrics: dict, avg: float) -> str:
    """输入:各店计量 + 每货位月销售额 → 输出:全公司一行。没填目标的店不算进达成率。"""
    money, orders = sum(m["gmv30"] for m in metrics.values()), sum(m["o30"] for m in metrics.values())
    said = (f"▍全公司:近 30 天日均 ${money / 30:,.0f}、{orders / 30:.1f} 单"
            + (f",一单 ${money / orders:.2f}" if orders else "") + f";每个货位每月卖 ${avg:.2f}")
    aimed, blank = [m for m in metrics.values() if m["target"]], sum(not m["target"] for m in metrics.values())
    if not aimed:
        return said + "。没有一家店填了目标销售额"
    goal, counted = sum(m["target"] for m in aimed), [m for m in metrics.values() if m["goal"]]
    return (said + f"。目标日均 ${goal:,.0f},达成 {sum(m['gmv30'] for m in aimed) / 30 / goal:.0%}"
            + (f";目标 {sum(m['goal'] for m in counted):,.0f} 单,达成 "
               f"{sum(m['o30'] for m in counted) / 30 / sum(m['goal'] for m in counted):.0%}" if counted else "")
            + f"。每个货位每月要卖 ${goal * 30 / sum(m['cap'] for m in aimed):.2f} 才到目标"
            + (f"({blank} 家没填目标,没算进来)" if blank else ""))


def _later(live: list[dict], what: str) -> str:
    """输入:处置完的在架行 + 哪一类 → 输出:这一类本周下多少、排到下周多少。"""
    acts = Counter(r["act"] for r in live if r["hit"] == what)
    return f"本周下 {acts[what]:,} 款" + (f",{acts[sr.WAIT]:,} 款排到下周" if acts[sr.WAIT] else "")


def _calendar_lines(tide, as_of: date, judged: bool = True) -> list[str]:
    """输入:排名与退潮词(带着季节日历)+ 截止日 + 在架的本周判不判过季 → 输出:季节日历里的词现在各在哪一段、哪天变,每一段先变的
    在前,最多列 `SEASON_TERMS` 个;日历用不了的话是为什么、少做了什么。排名判不了的那一周只有候选那一半是真的,在架的写明不判。
    已经过季的分两行写:在架的真会下的,和在架的不下的(只拦候选的词、又快能上的词);混在一起写,排在前面的几个恰好都是不下的。"""
    if why := tide.lack():
        return [f"  季节日历用不了:{why}。带季节词的候选这一趟没按日历拦,在架的也没按日历下"]
    phases, lines = tide.seasons(as_of), [f"  季节日历 {len(tide.marks)} 个词(日子都是按往年推的):"]
    over, wait = phases.get(season.OUT, []), "候选不上(季后采到的排名在前一成的照常上)"
    stay = [(m, back) for m, back in over if judged and (m.soft or season.near(back, as_of))]
    for phase, xs, what, when in (
            (season.CLOSING, phases.get(season.CLOSING), "带它们的候选现在不上", "起算过季"),
            (season.OUT, [x for x in over if x not in stay],
             f"{wait};在架的" + ("里标题认得准、季后没卖出过、又不在前一成的下掉" if judged else "本周不判"), "起放行"),
            (season.OUT, stay, f"{wait};在架的不拿它们下(不到一个季度又能上,或者日历里写着只拦候选)", "起放行"),
            (season.IN_SEASON, phases.get(season.IN_SEASON), "", "起不上"),
            (season.UNSURE, phases.get(season.UNSURE), "带它们的款不拦也不下", "")):
        if xs:
            odd = f"(结束日不够 {season.YEARS} 年、各年差得太远,或者旺季周数填得不对)" if phase == season.UNSURE else ""
            lines.append(f"    {phase} {len(xs)} 个{odd}{f',{what}' if what else ''}:"
                         + "、".join(f"「{m.term}」" + (f"({day:%m-%d} {when})" if day else "") for m, day in xs[:SEASON_TERMS])
                         + (f",其余 {len(xs) - SEASON_TERMS} 个" if len(xs) > SEASON_TERMS else ""))
    return lines


def _ended_line(live: list[dict]) -> list[str]:
    """输入:处置完的在架行 → 输出:带季节词的在架款,季节日历那一条逐款的结果各多少(`arrange` 写的 `cal`),不管那一行写的是什么
    原因:带退潮词的款写的是排名大跌那一条的原因,光看下面「没算过季」那一行会少数。一款带季节词的都没有 = 空的。
    该下的 + 各原因 = 带季节词的款数;头六个原因是 0 也写。"""
    rows = [r for r in live if r.get("cal")]
    if not rows:
        return []
    off = [r for r in rows if isinstance(r["cal"], season.Off)]
    why = Counter(r["cal"] for r in rows if not isinstance(r["cal"], season.Off))
    mine = lambda r: r["hit"] == sr.SEASON and bool(r["season"].rule)      # noqa: E731
    named = (season.STILL_SEASON, season.NOT_HEAD, season.NOT_SURE, season.SOLD_AFTER, season.STILL_TOP, season.NEXT_SOON)
    return [f"  带季节词的在架款 {len(rows):,} 款(其中 {sum(r['hit'] == sr.SEASON and not mine(r) for r in rows):,} 款按排名大跌判了过季),"
            f"按季节日历逐款的结果,不管那一行写的是什么原因:该下的 {len(off):,} 款(其中 {sum(not mine(r) for r in off):,} 款已经按别的原因判了);按日历不下的:"
            + "、".join(f"{k} {why[k]:,}" for k in (*named, *(k for k, _n in why.most_common() if k not in named)))]


def _season_lines(live: list[dict], tide, as_of: date, sold_known: bool = True) -> list[str]:
    """输入:处置完的在架行 + 排名与退潮词 + 截止日 + 看不看得出最近卖没卖过(`store_review.orders_ok`;看不出 = 本周不判)→ 输出:过季的一共多少、带的是哪些词、本周下多少,有按日历判出来的就写两条各多少;
    季节日历里的词现在各在哪一段(`_calendar_lines`,排名判不了的时候也写:上架闸不用排名)、
    带季节词的在架款按日历逐款的结果(`_ended_line`);带退潮词或季节词、可是没算过季的各是什么原因;对照(两种词都不带的款里,自己那三条
    碰巧都满足的占多少);哪些词快到线了(实际占比和保守估计都写:没过线的是保守估计,实际占比可能已经过半)。
    最后一句是排名周表从哪一周开始有(表里有数就写,本周判不判过季都写):在架逐款「第一次有排名的那一周」等于它的款,
    只是至少从那时起就有排名。"""
    start = [f"  排名周表最早的一周是 {tide.start}:在架逐款「{RANKED[0]}」写着这一周的款,是至少从那时起就有排名,不一定是那时才第一次有"] if tide.start else []
    if tide.gap(as_of):
        return [f"▍过季:本周不判({tide.gap(as_of)},先跑 season_sync)"] + _calendar_lines(tide, as_of, False) + start
    if not sold_known:
        return ["▍过季:本周不判(订单没同步,看不出最近和季后卖没卖过,先跑 order_sync)"] + _calendar_lines(tide, as_of, False) + start
    if not tide.tops:
        return [f"▍过季:本周判不了(排名收到 {tide.week:%m-%d} 那一周,可是各大类前一成的排名线算不出来,见数据确认)"] + _calendar_lines(tide, as_of, False) + start
    names = Counter(r["season"].name for r in live if r["hit"] == sr.SEASON)
    base = f"排名收到 {tide.week:%m-%d} 那一周,全部货里 {tide.down / max(tide.goods, 1):.1%} 的排名比近一个季度掉了 {season.FALL} 倍以上"
    top = names.most_common(SEASON_TERMS)
    said = "、".join(f"「{k}」{n:,}" for k, n in top) + (f",其余 {len(names) - len(top)} 个词 {sum(names.values()) - sum(n for _k, n in top):,}"
                                                         if len(names) > len(top) else "")
    lines = [f"▍过季 {sum(names.values()):,} 款({base};按带的词分:{said}):{_later(live, sr.SEASON)}" if names
             else f"▍过季:没有({base})"]
    rules = Counter(r["season"].rule or season.BY_FALL for r in live if r["hit"] == sr.SEASON)
    if rules.keys() - {season.BY_FALL}:
        lines.append("  怎么判出来的:" + "、".join(f"{k} {rules[k]:,} 款" for k in (season.BY_FALL, season.BY_CAL) if rules[k])
                     + "(两条都对得上的记在前一条)")
    lines += _calendar_lines(tide, as_of) + _ended_line(live)
    spared = Counter(r["spared"] for r in live if r.get("spared"))
    if spared:
        lines.append(f"  带退潮词或季节词、没算过季的在架款 {sum(spared.values()):,} 款:" + "、".join(f"{k} {n:,}" for k, n in spared.most_common()))
    plain = [r for r in live if not r.get("season") and not r.get("spared")]
    if plain:
        stray = sum(tide.alone(r["asin"], as_of, r["last"], r["bsr"], r["cat"]) is None for r in plain)
        lines.append(f"  对照:不带退潮词也不带季节词的在架款 {len(plain):,} 款里,{stray:,} 款({stray / len(plain):.1%})自己的排名也大跌、掉出了前一成、"
                     "掉下来以后没卖出过;带退潮词的常年货被错判的机会拿这个比例估")
    near = sorted(tide.near.items(), key=lambda x: (-x[1][1] / x[1][0], x[0]))[:SEASON_TERMS]
    if near:
        lines.append(f"  快到线的词(算不算退潮看保守估计,就是 95% 把握的下限,要到 {season.line(tide.goods, tide.down):.0%};"
                     "款数少的词,实际占比过了半也可能是碰巧,不算):"
                     + "、".join(f"「{off.name}」{n:,} 款里 {k / n:.0%}(保守估计 {off.sure:.0%})" for t, (n, k) in near for off in (season.Off(t, n, k),)))
    return lines + start


def _traffic_lines(rows: list[dict], raw: dict, skip: set, poor: int, now: bool) -> list[str]:
    """输入:处置完的行 + 取数产物 + 不判流量的店 + 门槛 + 是不是正式跑
    → 输出:流量不好的判出来多少、本周下多少、因为下架额度不够排到下周多少、「判出来的全下」是所有者哪天定的那一句、
    其中库存被系统清零的有多少(按原因报)、因为买不了没判的有多少(按店报)、别的没判的有多少、哪些店两份报表只到了一份、浏览量说不说明问题(只要远的那份,一家店两份都齐的都没有也照说)。"""
    half = {s: two for s, two in raw["seen_days"].items() if None in two}
    tail = ([f"  两份浏览量只到了一份的店 {len(half)} 家(两份都齐才判;有的那份已经写进在架逐款):"
             + "、".join(f"{s} {_two(two)}" for s, two in sorted(half.items()))]
            if half else [])
    bands, lost = sr.by_views(rows, raw["views"])
    if bands:
        tail.append("  浏览量说不说明问题:按 31~60 天前的浏览量分档,之后 30 天每千款卖出 "
                    + "、".join(f"{name}的 {x.orders / x.months * 1000:.1f} 单({x.n:,} 款)" for name, x in bands.items())
                    + (f"。后来下掉的有 {lost:,} 款报表里没有,没算进来:下掉的多半没人看,「0 次」那一档会偏高" if lost else ""))
    if not raw["seen_to"]:
        return [f"▍流量不好:{'没有哪家店两份浏览量都齐' if half else '没有近 60 天的浏览量'},一款没判。"
                + ("先跑 traffic_sync(要一个多小时)再重跑本命令" if now else "那时候的没有留着")] + tail
    live = [r for r in rows if r["online"]]
    hit, kept = [r for r in live if r["hit"] == sr.UNSEEN], [r for r in live if r["act"] == lv.KEEP]
    lines = [f"▍流量不好 {len(hit):,} 款(可卖满 {lv.MIN_SELL_DAYS} 天、近 {sr.SOLD_DAYS} 天没有店卖出过、近 60 天浏览不超过 {poor} 次;"
             f"浏览量看到 {min(raw['seen_to'].values()):%m-%d}):{_later(live, sr.UNSEEN)}"
             + ("(本周的下架额度不够)" if any(r["act"] == sr.WAIT for r in hit) else "")]
    if hit:
        lines.append("  判出来的全下,不管补不补得上(所有者 2026-12-30 定):只受一周的下架额度管,额度不够的排到下周。"
                     "腾出来的位置本周补不补得上,看下面「补货的三个数」和「UPC 池」两行")
    if shut := Counter(sr.ZEROED.get(r["zeroed"], sr.ZEROED_BY) for r in hit if r["qty"] <= 0):
        lines.append(f"  其中 {sum(shut.values()):,} 款的沃尔玛库存是系统清的零:{'、'.join(f'{k} {n:,}' for k, n in shut.most_common())};放着也卖不了,照判")
    bare = [r for r in live if r["bare"]]
    if own := Counter(r["store"] for r in bare if r["qty"] is not None and r["qty"] <= 0):
        lines.append(f"  另有 {sum(own.values()):,} 款也没人看,没判:沃尔玛库存是 0、又不是系统清的,买不了,没人看不赖货。"
                     f"{'、'.join(f'{s} {n:,}' for s, n in own.most_common())}。有意不卖的不用管;不是的话要查库存为什么是 0,不处理它们会一直占着位置")
    if late := sum(r["qty"] is not None and r["qty"] > 0 for r in bare):
        lines.append(f"  另有 {late:,} 款也没人看,没判:此刻有库存,可是近 60 天里有库存的日子不到 {sr.SEEN_DAYS} 天,等卖满了再判")
    if dark := sum(r["qty"] is None for r in bare):
        lines.append(f"  另有 {dark:,} 款也没人看,没判:没读到沃尔玛库存,不知道买不买得了")
    if blank := sum(None in r["views"] and r["store"] not in skip for r in kept):
        lines.append(f"  另有 {blank:,} 款也一直没卖过,但两张报表里至少一张没有它的浏览量,没判")
    if dull := Counter(r["store"] for r in kept if not r["bare"] and None not in r["views"] and sum(r["views"]) <= poor):
        lines.append(f"  另有 {sum(dull.values()):,} 款也没人看,没判:{'、'.join(f'{s} {n:,}' for s, n in dull.most_common())}"
                     f"(这家店没过上面的检查,或者近 60 天停着、可卖不到 {sr.SEEN_DAYS} 天)")
    return lines + tail


def _refill_lines(test: lv.Check, way: dict, table, live: list[dict], opens: dict) -> list[str]:
    """输入:补货方向的回测 + 补货方向 + 产出表 + 在架行 + 各店空位与补货(`fill` 本周要补几款、`have` 手里归属店收得了的高产货)
    → 输出:补货方向一段,和照这个方向补本周大约每天多卖多少钱。

    多卖多少**只按本周真正收得进来的高产货算**(每家店手里归属店收得了的,不超过它本周要补的),不按全部要补的款数:手里没有的货,
    方向再对也补不上。款数 × 不照方向补会落在高产格子以外的比例(拿近两个月上架的款估)× 回测里同一家店同一个月高产格子的新款
    每个货位每月多卖的钱(`Check.gap` 那个区间和它的中点)÷ 30。
    """
    if not test.way_ok:
        return ["▍补货方向:没过回测,本周不用。补货照旧按产品分排,货位产出表只供参考"]
    new = [way[table.cell(r)].way for r in live if lv.is_new(r)]
    away = sum(w not in lv.GOOD for w in new) / len(new) if new else None
    said = f"近两个月上架的 {len(new):,} 款里,{away:.0%} 不在高产格子里。" if new else ""
    lines = [f"▍补货方向:{said}回测里高产格子的新款每个货位每月卖 ${test.good.value:.2f},其余的 ${test.rest.value:.2f}。类目从高到低:"
             + " > ".join(c for c, _ in _by_category(way))]
    got, need = sum(min(o["have"], o["fill"]) for o in opens.values()), sum(o["fill"] for o in opens.values())
    if not got:
        return lines + ["  照这个方向补,本周多卖不了钱:" + (f"要补的店手里一款收得进来的高产货都没有(本周一共要补 {need:,} 款)" if need else "本周没有要补的位置")]
    hand = (f"各店真正收得进来的高产货 {got:,} 款(每家店手里归属店收得了的,不超过它本周要补的"
            + (f";本周一共要补 {need:,} 款,手里没有那么多)" if need > got else ")"))
    if away is None:
        return lines + [f"  照这个方向补本周多卖多少算不出来:近两个月没有新上架的款,估不出不照方向补会差多少。{hand}"]
    (lo, hi), usd = test.gap, lambda v: f"${v:,.0f}" if v >= 10 else f"${v:.2f}"      # noqa: E731
    low, mid, high = (got * away * gap / 30 for gap in (lo, (lo + hi) / 2, hi))
    return lines + [f"  照这个方向补,本周大约每天多卖 {usd(mid)}(少则 {usd(low)},多则 {usd(high)}):只算{hand};"
                    f"不照方向补,照近两个月上架的样子其中 {away:.0%} 会是高产格子以外的款,把这些换成高产格子的款,每个货位每月多卖 ${(lo + hi) / 2:.2f}"
                    f"(${lo:.2f}~${hi:.2f},回测里同一家店同一个月的差距)"]


def _stock_lines(ready: list[dict], opens: dict, gated: int = 0, soon: int = 0) -> list[str]:
    """输入:手里的高产货 + 各店空位与补货 + 被过季闸拦下的款数 + 在季末先不上的款数 → 输出:要补多少、手里的高产货够不够、有多少分不出去。"""
    late = [f"{gated:,} 款被过季闸拦下"] * bool(gated) + [f"{soon:,} 款在{season.SOON}、现在先不上"] * bool(soon)
    fit = Counter(x["fit"] for x in ready)
    lines = [f"▍手里的高产货 {len(ready):,} 款(过审、两周内采到过、还没上架;其中卖过的 {sum(x['sold'] > 0 for x in ready):,}):"
             + ("、".join(f"{why} {n:,}" for why, n in fit.most_common()) or "一款都没有")
             + (f"。另有 {'、'.join(late)},没算在里面" if late else "")]
    lack = [(s, o["short"]) for s, o in opens.items() if o["short"]]
    lines.append(f"  本周要补 {sum(o['fill'] for o in opens.values()):,} 款,"
                 + (f"{len(lack)} 家店自己的高产货不够,一共还缺 {sum(n for _s, n in lack):,} 款"
                    f"(没有归属店的 {fit[sr.NO_OWNER]:,} 款能补上一部分)" if lack else "每家店手里的高产货都够"))
    away = Counter(x["store"] for x in ready if x["fit"] == sr.AWAY)
    if away:
        lines.append(f"  有 {sum(away.values()):,} 款的品牌占在不参与分配的店名下,谁也分不到:"
                     + "、".join(f"{s} {n:,}" for s, n in away.most_common())
                     + "。店已经终止的,放掉它占的品牌就能用上(store_release,要所有者点头);只是暂停的不要放")
    return lines


def _way_check(test: lv.Check, when: list[date]) -> tuple:
    """输入:回测结果 + 用上的那几天 → 输出:数据确认表里的最后一行:补货方向能不能用。"""
    said, (lo, hi) = "历史太短,一次都跑不起来", test.gap
    if when:
        said = (f"回到 {'、'.join(f'{x:%m-%d}' for x in sorted(when))} 各跑一遍,看之后 30 天每货位每月卖多少:"
                f"高产格子里的新款 ${test.good.value:.2f}({test.good.n:,} 款次),其余新款 ${test.rest.value:.2f}({test.rest.n:,} 款次)。"
                + ("没有哪家店在同一个月里两组都有,没得比" if lo == -math.inf else
                   f"同一家店同一个月里比,前者多 ${lo:.2f} 到 ${hi:.2f}(95% 区间)".replace("$-", "-$")))
    return ("补货方向回测", said, f"前者明显更多,而且满 {lv.MIN_NEW} 款次", "通过" if test.way_ok else "不通过", "补货方向本周不用")


def _by_category(way: dict) -> list[tuple[str, lv.Cell]]:
    """输入:`directions()` 产物 → 输出:[(类目, 小计)],有方向的类目按每货位月销售额从高到低。"""
    xs = [(c[0], x) for c, x in way.items() if c[1] is None and x.way != lv.THIN]
    return sorted(xs, key=lambda cx: -cx[1].value)


def _worst_first(diag: dict) -> list[tuple[str, dict]]:
    """输入:{店: 诊断} → 输出:达成率从低到高,没填目标的排最后。"""
    return sorted(diag.items(), key=lambda x: (x[1]["达成率"] is None, x[1]["达成率"] or 0.0, x[0]))


def _cells(way: dict, table, live: list[dict]) -> list[dict]:
    """输入:补货方向 + 产出表 + 在架行 → 输出:`货位产出表.csv` 的行(`sr.refill` 直接吃它,与读回来的文件同一份)。"""
    fresh = Counter()
    for r in live:
        if lv.is_new(r):
            c = table.cell(r)
            fresh[c] += 1
            fresh[c[0], None] += 1
    order = sorted(way, key=lambda c: (-way[c[0], None].value, c[0], c[1] is not None, -way[c].value))
    return [{"亚马逊类目": c[0], "采购价(美元)": c[1] or "整个类目", "在架款数": x.listings, "近两个月新上": fresh[c],
             "近60天单数": x.orders, "每千款每月单数": round(x.rate * 1000, 1), "每货位月销售额(美元)": round(x.value, 3),
             "相当于全公司平均": round(x.rel, 2), "补货方向": x.way} for c in order for x in (way[c],)]


def _save_checks(out: Path, checks) -> None:
    """输入:目录 + 检查结果 → 输出:无,写 数据确认.csv。"""
    report_csv.write_to(out / "数据确认.csv", ["检查", "结果", "通过线", "状态", "不过时的影响"], checks)


def _two(days: tuple) -> str:
    """输入:一家店两份浏览量报表各是哪天的(近的, 远的),没到的是 None → 输出:在架逐款里那一格(摘要里点名只到一份的店也用它)。"""
    near, far = days
    return f"两份都有:截到 {near}、{far}" if near and far else f"只有近 30 天那份:截到 {near}" if near else f"只有 31~60 天前那份:截到 {far}"


def _write(out: Path, checks, metrics, diag, opens, by_store, rates, cells, live, ready, lost, seen_days) -> None:
    """输入:各步结果(最后一项 = {店: 两份浏览量报表各是哪天的})→ 输出:无,写 7 份 csv 到 `out`。"""
    save = lambda name, head, body: report_csv.write_to(out / name, head, body)      # noqa: E731
    blank = lambda v, n=2: "" if v is None else round(v, n)      # noqa: E731
    _save_checks(out, checks)

    factors = ["达成率", "上满率", "可卖天数率", "结构系数", "店铺系数", "公司产出÷所需"]
    acts = [*sr.REMOVE, sr.WAIT, lv.SOLD, lv.WATCH, lv.KEEP]
    gone, seen = Counter(x["store"] for x in lost), defaultdict(list)
    for r in live:
        if r["views"][0] is not None:
            seen[r["store"]].append(r["views"][0])
    save("店铺诊断.csv",
         ["店铺", "主要短板", "其余短板", "先做什么", *factors, "上个月店铺系数", "走势",
          "目标(美元/天)", "近30天日均(美元)", "前30天日均(美元)", "目标(单/天)", "近30天日均单", "近15天日均单", "单量达成率", "每单金额(美元)",
          "实际每货位月销售额", "目标所需每货位月销售额", "每款近30天浏览量", "近30天可卖天数", "停售日期(近60天)",
          "准时送达率(%)", "取消率(%)", "退款率(%)",
          "在架", "有效目标", "待上架", "空位", "计划下架数", "周目标补货量", "手里的高产货", "还缺几款高产货", *acts, "卖过但已不在架"],
         [[s, d["主要短板"], d["其余短板"], FIRST[d["主要短板"]] + _reach(d), *(blank(d[k], 3) for k in factors), blank(m["before"], 3), m["trend"],
           blank(m["target"]), round(m["gmv30"] / 30, 2), round(m["gmv_before"] / 30, 2), blank(m["goal"]),
           round(m["o30"] / 30, 2), round(m["o15"] / 15, 2), blank(_orders_rate(m), 3), round(m["gmv30"] / m["o30"], 2) if m["o30"] else "",
           round(d["实际每货位"], 3), blank(d["目标所需每货位"], 3), round(sum(seen[s]) / len(seen[s]), 2) if seen[s] else "",
           m["sell30"], m["stops"],
           *(blank(v) for v in rates.get(s, (None,) * 3)),
           m["online"], int(m["cap"]), o["waiting"], o["gap"], sum(by_store[s][a] for a in sr.REMOVE), o["fill"], o["have"], o["short"],
           *(by_store[s][a] for a in acts), gone[s]]
          for s, d in _worst_first(diag) for m, o in ((metrics[s], opens[s]),)])

    save("货位产出表.csv", list(cells[0]) if cells else [], [list(c.values()) for c in cells])

    two = {s: _two(days) for s, days in seen_days.items()}
    save("在架逐款.csv", ["店铺", "SKU", "ASIN", "处置", "依据", "近30天浏览量", "31~60天前浏览量", "浏览量报表(两份都有才判流量)", "沃尔玛库存",
                      "过季", *RANKED, EST, "亚马逊类目",
                      "采购价", "售价", "亚马逊排名", "上架日期", "上架天数", "可卖天数", "本店近60天单数", f"本店近{sr.SOLD_DAYS}天单数",
                      f"全店近{sr.SOLD_DAYS}天单数",
                      "成熟销量", "实物退货", "退货判定", "最新采集", "标题"],
         [[r["store"], r["sku"], r["asin"], r["act"], r["why"], *(blank(v) for v in r["views"]), two.get(r["store"], "没有,或者太旧"),
           blank(r["qty"], 0), r["season"] or "", *(v or "" for v in r["ranked"]), blank(r["est"], 3),
           r["cat"], blank(r["cost"]), blank(r["price"]), r["bsr"], r["listed"], r["age"], r["sell_days"], r["o60"], r["own"], r["sold"],
           r["mature"], r["returned"], sr.return_verdict(r["mature"], r["returned"]) if r["mature"] else "",
           r["scraped"], r["title"]] for r in live])

    save("高产候选.csv", ["ASIN", "归属店", "收不收得了", "补货方向", "每货位月销售额(美元)", f"近{sr.SOLD_DAYS}天单数", "亚马逊类目", "采购价",
                      "沃尔玛大类", "配送天数", "产品分", "最新采集"],
         [[x["asin"], x["store"], x["fit"], x["way"], round(x["value"], 3), x["sold"], x["cat"], blank(x["cost"]),
           x["walmart"], x["lead"], round(x["score"], 1), x["scraped"]] for x in ready])

    now, first = f"{datetime.now():%Y-%m-%d %H:%M}", {a: i for i, a in enumerate(sr.REMOVE)}
    plan = sorted((r for r in live if r["act"] in first),                     # 流量不好的照下架的先后写(`sr.poor_first`)
                  key=lambda r: (r["store"], first[r["act"]], sr.poor_first(r) if r["act"] == sr.UNSEEN else (r["est"] or 0.0, r["sku"])))
    save("retire_plan.csv", ["店铺", "SKU", "ASIN", "动作", "原因", "证据", "来源", "状态", "写入预览号", "写入时间", "更新时间"],
         [[r["store"], r["sku"], r["asin"], r["do"], REASON[r["act"]], r["why"],
           *(("周初已排队", "已写入") if r["act"] == sr.QUEUED else ("本周建议", "计划")), "", "", now] for r in plan])
    save("找回清单.csv", ["店铺", "SKU", "ASIN", "近90天单数", "近90天销售额(美元)", "最近成交", "谁下的", "原因", "下架日期",
                      "采购现在有货", "现在在哪家店在架", "分配现在能不能上", "能上给谁、不能卡在哪"],
         [[x["store"], x["sku"], x["asin"], x["orders"], x["money"], x["last"], x["who"], x["why"], x["at"],
           x["stock"], x["elsewhere"], "能" if x["again"] else "不能", x["how"]] for x in lost])
