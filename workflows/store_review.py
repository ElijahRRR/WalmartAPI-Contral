"""store_review — 每周一次:确认数据 → 诊断每家店 → 挑出该下的货 → 出下架计划和补货方向(只读)。

用法:
  python cli.py store_review                          # 参与分配的全部店,按此刻的状态(窗口截到今天 UTC 零点)
                                                      # 参与 = 在营、店铺状态和支付状态都是 ACTIVE、有效目标大于 0
  python cli.py store_review -p out=<目录>             # 产出写到指定目录(选品技能传 <RUN>/analysis)
  python cli.py store_review -p held_csv=held.csv     # 扣掉已派工、还没上架的(表头 店铺,ASIN[,状态],与 alloc_plan 同一份)
  python cli.py store_review -p as_of=2026-12-20      # 钉住截止日:只用那一天以前的事,复现旧结果用
  python cli.py store_review -p views=2               # 近 60 天浏览不超过 2 次就算流量不好(缺省 0 次)

**先跑 traffic_sync**(每家店近 60 天的浏览量,要一个多小时):浏览量看到 8 天以前的不用,「流量不好」这一类整类不判。
**也先跑 season_sync**(把采集到的亚马逊排名按周收好,几分钟):没收到上一周或上上周的,「过季」这一类整类不判。

产出(缺省 <DATA_ROOT>/reports/store_review/,每次覆盖):
  数据确认.csv      每项检查的结果,和不通过会影响什么
  店铺诊断.csv      每店达成率拆成五个数、主要短板、走势、停售日期、浏览量、还差几款高产货、各类处置的款数
  货位产出表.csv    类目 × 采购价带:每个货位每月大约卖多少,补货先补哪里就看它
  在架逐款.csv      每个在架款一行:处置、依据、浏览量、过季的依据、退货、预计月销售额
  高产候选.csv      手里过审、还没上架的高产货:归属店是谁、收不收得了
  retire_plan.csv   本周下架计划:已排队、断货、高退货、过季、流量不好(列 = 标准选品技能 B4);
                    要执行仍走 retire_push 写飞书删除表
  找回清单.csv      近 90 天卖过、现在不在架的款:谁下的、为什么、采购现在有没有货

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

#: 限额表「上架限制」没填 = 不限(与 list_new._load_quota 同一缺省)
LIST_PER_DAY = 999
#: 每种短板先做什么
FIRST = {
    "突然没单": "最近几天一单都没有,照别的店的走势不该这样(见「走势」)。先看 KPI 看板里这几天的销售状态和有库存款数,再查承诺送达天数、后台有没有限制",
    "停售过": "近 30 天整店停售过。先查清原因(商品违规、绩效、账号验证),避免再停",
    "没上满": "近 30 天平均在架不到有效目标的 85%。现在还空着的,本周补货按空位分给它;刚补满的,再看一个月",
    "名额被不可售的款占着": "商品上限把不可售的款也算在内。先删掉修不好的不可售款,才有地方补货",
    "货的结构偏低": "低产的类目占得多。空位和下架腾出来的位置,先给它补高产的类目",
    "店铺自身偏弱": "同样的货在这家店卖得比别家少,上个月也是。先看「每款近30天浏览量」是不是也比别家少,再查承诺送达天数、倍率,单靠换货补不上差距",
    "店铺近 30 天偏弱": "同样的货近 30 天在这家店卖得比别家少,上个月还不弱(或还没有数)。先看「走势」和「停售日期」,再看「每款近30天浏览量」",
    "店铺可能偏弱,单太少或刚补满,还不能确定": "再看一个月的单量",
    "目标与上限不匹配": "这么少的货位做不到这个目标。改目标,或者改上限",
    "没有单店短板": "这家店没有特别短的一项。差距在全公司:每个货位平均卖得比目标要的少",
}
#: 摘要里过季的款按带的词分,列几个词
SEASON_TERMS = 6
#: 下架计划「原因」一列写什么
REASON = {sr.QUEUED: "周初已排队", sr.OOS: "持续断货", sr.RETURNS: "高退货", sr.SEASON: sr.SEASON, sr.UNSEEN: sr.UNSEEN}


def scope(cfg: dict, enabled, status: dict) -> tuple[dict, dict]:
    """输入:限额表 + 在营店 + `kpi.latest_status()` 产物 → 输出:({店: 目标与额度}, {店: 不算的原因})。

    店铺状态和支付状态都要 ACTIVE(标准选品技能 A1,判断在 `kpi.off_sale`);`cap` 有效目标 = min(单店最大在线数,
    商品上限),任一为 0 或没填 = 不参与(A2)。没填目标的照常参与,只是算不出达成率;两个状态没拿到的也参与。
    """
    take, skip = {}, {}
    for s in sorted(enabled):
        c = cfg.get(s) or {}
        most, limit = c.get("max_online") or 0, c.get("setup_limit") or 0
        off = kpi.off_sale(*status.get(s, ("", "")))
        if sv.is_excluded(s):
            skip[s] = "规划外"
        elif off:
            skip[s] = off
        elif not min(most, limit):
            skip[s] = "有效目标为 0 或没填"
        else:
            take[s] = {"gmv": c.get("gmv") or None, "orders": c.get("orders") or None,
                       "most": most, "limit": limit, "cap": min(most, limit),
                       "list": int(c.get("daily_list") or LIST_PER_DAY),
                       "retire": int(c.get("daily_retire") or dispositions.DESTRUCTIVE_PER_STORE),
                       **{k: c.get(k) for k in ("categories", "channel", "lead_limit")}}
    return take, skip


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
        stores, skipped = scope(cfg, enabled, status)
        if not stores:
            return "⛔ 没有一家店同时满足在营、店铺状态和支付状态正常、有效目标大于 0"
        selling = {s for s in enabled if not kpi.off_sale(*status.get(s, ("", "")))}
        raw = sr.load(conn, sorted(stores), selling, win, now)
        listed = set(walmart_catalog.shelf(conn, [s for s in enabled if not sv.is_excluded(s)]))      # 暂停的店也算(同 alloc_plan)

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
    fill = sr.arrange(live, queued, oos, bad, raw["views"], stores, opens, as_of, skip, poor, raw["tide"])
    with db.pg_conn() as conn:
        conn.read_only = True
        taken = listed | set(held or ()) | set(bad) | raw["tried"]            # 高退货的、刚因为没人看下掉的不会再上
        gated = []                                                            # 本来算高产货、被过季闸拦下的
        ready = sr.stock(conn, stores, taken, raw["mine"], sr.refill(cells), as_of, raw["tide"], gated)
    have = Counter(x["store"] for x in ready if x["fit"] == sr.FITS)
    for s, o in opens.items():
        o.update(fill=fill[s], have=have[s], short=max(fill[s] - have[s], 0))
    mature = {asin: (sold, back) for asin, sold, back in raw["returns"]}
    for r in live:
        r["mature"], r["returned"] = mature.get(r["asin"], (0, 0))

    # ── 每家店差在哪 ────────────────────────────────────────────────────
    metrics, avg = sr.measure(raw, rows, table, stores, as_of)
    before = sr.last_month(raw, stores, as_of)
    for s, m in metrics.items():
        m["before"] = before.get(s)
    diag = {s: lv.diagnose(m, avg) for s, m in metrics.items()}
    lost_late = []                                                            # 卖过、不在架,可是过了季没列进找回清单的
    lost = sr.lost_items(raw, as_of, lost_late)
    acts, by_store = Counter(r["act"] for r in live), defaultdict(Counter)
    for r in live:
        by_store[r["store"]][r["act"]] += 1
    _write(out, checks, metrics, diag, opens, by_store, raw["rates"], cells, live, ready, lost)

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
        L.append(f"  · 截止日钉在 {as_of},但删除表、目录总数、UPC、手里的高产货只有此刻的数,浏览量只留着最近一次取的")
    if held is None:
        L.append("  · 没给 held_csv:派了工、还没上架的款没从空位里扣,也可能还算在手里的高产货里")
    L += ["", _company(metrics, avg)]
    L += _season_lines(live, raw["tide"], as_of)
    L += _traffic_lines(rows, raw, skip, poor, now)
    L.append(f"▍在架的其余款:卖过 {acts[lv.SOLD]:,},还在观察(可卖不满 {lv.MIN_SELL_DAYS} 天){acts[lv.WATCH]:,},保留 {acts[lv.KEEP]:,}")
    L += _refill_lines(test, way, table, live)
    L += _stock_lines(ready, opens, len(gated))
    L += ["", "▍每家店差在哪(销售额达成 = 后面五个数相乘;要补 = 空位 + 下架腾出来的)"]
    L += textfmt.table(
        ["店铺", "销售额达成", "单量达成", "上满", "可卖天数", "结构", "店铺", "公司÷所需", "在架", "下架", "过季", "流量不好", "要补", "主要短板"],
        [[s, "没填目标" if d["达成率"] is None else f"{d['达成率']:.0%}", _per(_orders_rate(m), "没填目标"),
          f"{d['上满率']:.2f}", f"{d['可卖天数率']:.2f}", f"{d['结构系数']:.2f}", f"{d['店铺系数']:.2f}",
          "-" if d["公司产出÷所需"] is None else f"{d['公司产出÷所需']:.2f}", f"{m['online']:,}",
          *(f"{n:,}" for n in (sum(by_store[s][a] for a in sr.REMOVE), by_store[s][sr.SEASON], by_store[s][sr.UNSEEN], o["fill"])),
          " " + d["主要短板"] + (f"(还有:{d['其余短板']})" if d["其余短板"] else "")]
         for s, d in _worst_first(diag) for m, o in ((metrics[s], opens[s]),)], align="<>>>>>>>>>>>><")
    moved = [f"{s} {m['trend']}" for s, m in metrics.items() if m["trend"].startswith("在")]
    if moved:
        L.append("▍近 15 天的单量跟全公司走得不一样:" + "、".join(moved))
    if lost or lost_late:
        who = Counter(x["who"] for x in lost)
        L += ["", f"▍近 {sr.LOST_DAYS} 天卖过、现在不在架 {len(lost):,} 款(共卖过 ${sum(x['money'] for x in lost):,.0f};"
              f"另有 {len(lost_late):,} 款过了季,没算进来):"
              + "、".join(f"{k} {n:,}" for k, n in who.most_common())
              + f";其中采购有货、别的店也没在卖的 {sum(x['stock_ok'] and not x['elsewhere'] for x in lost):,} 款"]
    need = sum(fill.values())
    L.append(f"▍UPC 池剩 {raw['upc_free']:,} 个,补满空位和下架腾出来的大约要 {need:,} 个"
             + (" ⚠ 不够" if raw["upc_free"] < need else ""))
    if skipped:
        L.append("▍没算的店:" + "、".join(f"{s}({why})" for s, why in skipped.items()))
    L += ["", f"▍明细 7 份 → {out}",
          "  要执行:所有者确认后,把 retire_plan.csv 里状态是「计划」的行用 retire_push 写进飞书删除表"]
    return "\n".join(L)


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


def _season_lines(live: list[dict], tide, as_of: date) -> list[str]:
    """输入:处置完的在架行 + 排名与退潮词 + 截止日 → 输出:过季的一共多少、带的是哪些词、本周下多少;
    带退潮词可是没算过季的各是什么原因;对照(不带退潮词的款里,自己那三条碰巧都满足的占多少);哪些词快到线了、还没过半。"""
    if tide.gap(as_of):
        return [f"▍过季:本周不判({tide.gap(as_of)},先跑 season_sync)"]
    if not tide.tops:
        return [f"▍过季:本周判不了(排名收到 {tide.week:%m-%d} 那一周,可是各大类前一成的排名线算不出来,见数据确认)"]
    names = Counter(r["season"].name for r in live if r["hit"] == sr.SEASON)
    base = f"排名收到 {tide.week:%m-%d} 那一周,全部货里 {tide.down / max(tide.goods, 1):.1%} 的排名比近一个季度掉了 {season.FALL} 倍以上"
    top = names.most_common(SEASON_TERMS)
    said = "、".join(f"「{k}」{n:,}" for k, n in top) + (f",其余 {len(names) - len(top)} 个词 {sum(names.values()) - sum(n for _k, n in top):,}"
                                                         if len(names) > len(top) else "")
    lines = [f"▍过季 {sum(names.values()):,} 款({base};按带的词分:{said}):{_later(live, sr.SEASON)}" if names
             else f"▍过季:没有({base})"]
    spared = Counter(r["spared"] for r in live if r.get("spared"))
    if spared:
        lines.append(f"  带退潮词、没算过季的在架款 {sum(spared.values()):,} 款:" + "、".join(f"{k} {n:,}" for k, n in spared.most_common()))
    plain = [r for r in live if not r.get("season") and not r.get("spared")]
    if plain:
        stray = sum(tide.alone(r["asin"], as_of, r["last"]) is None for r in plain)
        lines.append(f"  对照:不带退潮词的在架款 {len(plain):,} 款里,{stray:,} 款({stray / len(plain):.1%})自己的排名也大跌、掉出了前一成、"
                     "掉下来以后没卖出过;带退潮词的常年货被错判的机会拿这个比例估")
    near = sorted(tide.near.items(), key=lambda x: (-x[1][1] / x[1][0], x[0]))[:SEASON_TERMS]
    if near:
        lines.append("  快到线的词(带这个词的货要过半大跌才算退潮):"
                     + "、".join(f"「{season.Off(t, n, k).name}」{n:,} 款里 {k / n:.0%}" for t, (n, k) in near))
    return lines


def _traffic_lines(rows: list[dict], raw: dict, skip: set, poor: int, now: bool) -> list[str]:
    """输入:处置完的行 + 取数产物 + 不判流量的店 + 门槛 + 是不是正式跑 → 输出:流量不好的下多少、没判的有多少、浏览量说不说明问题。"""
    if not raw["seen_to"]:
        return ["▍流量不好:没有近 60 天的浏览量,一款没判。" + ("先跑 traffic_sync(要一个多小时)再重跑本命令" if now else "那时候的没有留着")]
    live = [r for r in rows if r["online"]]
    hit, kept = sum(r["hit"] == sr.UNSEEN for r in live), [r for r in live if r["act"] == lv.KEEP]
    lines = [f"▍流量不好 {hit:,} 款(可卖满 {lv.MIN_SELL_DAYS} 天、近 {sr.SOLD_DAYS} 天没有店卖出过、近 60 天浏览不超过 {poor} 次;"
             f"浏览量看到 {min(raw['seen_to'].values()):%m-%d}):{_later(live, sr.UNSEEN)}" + ("(本周的额度补得上才下)" if hit else "")]
    if blank := sum(None in r["views"] and r["store"] not in skip for r in kept):
        lines.append(f"  另有 {blank:,} 款也一直没卖过,但两张报表里至少一张没有它的浏览量,没判")
    if dull := Counter(r["store"] for r in kept if None not in r["views"] and sum(r["views"]) <= poor):
        lines.append(f"  另有 {sum(dull.values()):,} 款也没人看,没判:{'、'.join(f'{s} {n:,}' for s, n in dull.most_common())}"
                     f"(这家店没过上面的检查,或者近 60 天停着、可卖不到 {sr.SEEN_DAYS} 天)")
    bands, lost = sr.by_views(rows, raw["views"])
    if bands:
        lines.append("  浏览量说不说明问题:按 31~60 天前的浏览量分档,之后 30 天每千款卖出 "
                     + "、".join(f"{name}的 {x.orders / x.months * 1000:.1f} 单({x.n:,} 款)" for name, x in bands.items())
                     + (f"。后来下掉的有 {lost:,} 款报表里没有,没算进来:下掉的多半没人看,「0 次」那一档会偏高" if lost else ""))
    return lines


def _refill_lines(test: lv.Check, way: dict, table, live: list[dict]) -> list[str]:
    """输入:补货方向的回测 + 补货方向 + 产出表 + 在架行 → 输出:补货方向一段。"""
    if not test.way_ok:
        return ["▍补货方向:没过回测,本周不用。补货照旧按产品分排,货位产出表只供参考"]
    new = [way[table.cell(r)].way for r in live if lv.is_new(r)]
    said = (f"近两个月上架的 {len(new):,} 款里,{sum(w not in lv.GOOD for w in new) / len(new):.0%} 不在高产格子里。" if new else "")
    return [f"▍补货方向:{said}回测里高产格子的新款每个货位每月卖 ${test.good.value:.2f},其余的 ${test.rest.value:.2f}。类目从高到低:"
            + " > ".join(c for c, _ in _by_category(way))]


def _stock_lines(ready: list[dict], opens: dict, gated: int = 0) -> list[str]:
    """输入:手里的高产货 + 各店空位与补货 + 被过季闸拦下的款数 → 输出:要补多少、手里的高产货够不够、有多少分不出去。"""
    fit = Counter(x["fit"] for x in ready)
    lines = [f"▍手里的高产货 {len(ready):,} 款(过审、两周内采到过、还没上架;其中卖过的 {sum(x['sold'] > 0 for x in ready):,}):"
             + ("、".join(f"{why} {n:,}" for why, n in fit.most_common()) or "一款都没有")
             + (f"。另有 {gated:,} 款被过季闸拦下,没算在里面" if gated else "")]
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


def _write(out: Path, checks, metrics, diag, opens, by_store, rates, cells, live, ready, lost) -> None:
    """输入:各步结果 → 输出:无,写 7 份 csv 到 `out`。"""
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
         [[s, d["主要短板"], d["其余短板"], FIRST[d["主要短板"]], *(blank(d[k], 3) for k in factors), blank(m["before"], 3), m["trend"],
           blank(m["target"]), round(m["gmv30"] / 30, 2), round(m["gmv_before"] / 30, 2), blank(m["goal"]),
           round(m["o30"] / 30, 2), round(m["o15"] / 15, 2), blank(_orders_rate(m), 3), round(m["gmv30"] / m["o30"], 2) if m["o30"] else "",
           round(d["实际每货位"], 3), blank(d["目标所需每货位"], 3), round(sum(seen[s]) / len(seen[s]), 2) if seen[s] else "",
           m["sell30"], m["stops"],
           *(blank(v) for v in rates.get(s, (None,) * 3)),
           m["online"], int(m["cap"]), o["waiting"], o["gap"], sum(by_store[s][a] for a in sr.REMOVE), o["fill"], o["have"], o["short"],
           *(by_store[s][a] for a in acts), gone[s]]
          for s, d in _worst_first(diag) for m, o in ((metrics[s], opens[s]),)])

    save("货位产出表.csv", list(cells[0]) if cells else [], [list(c.values()) for c in cells])

    save("在架逐款.csv", ["店铺", "SKU", "ASIN", "处置", "依据", "近30天浏览量", "31~60天前浏览量", "过季", "预计月销售额(美元)", "亚马逊类目",
                      "采购价", "售价", "亚马逊排名", "上架日期", "上架天数", "可卖天数", "本店近60天单数", f"全店近{sr.SOLD_DAYS}天单数",
                      "成熟销量", "实物退货", "退货判定", "最新采集", "标题"],
         [[r["store"], r["sku"], r["asin"], r["act"], r["why"], *(blank(v) for v in r["views"]), r["season"] or "", blank(r["est"], 3),
           r["cat"], blank(r["cost"]), blank(r["price"]), r["bsr"], r["listed"], r["age"], r["sell_days"], r["o60"], r["sold"],
           r["mature"], r["returned"], sr.return_verdict(r["mature"], r["returned"]) if r["mature"] else "",
           r["scraped"], r["title"]] for r in live])

    save("高产候选.csv", ["ASIN", "归属店", "收不收得了", "补货方向", "每货位月销售额(美元)", f"近{sr.SOLD_DAYS}天单数", "亚马逊类目", "采购价",
                      "沃尔玛大类", "配送天数", "产品分", "最新采集"],
         [[x["asin"], x["store"], x["fit"], x["way"], round(x["value"], 3), x["sold"], x["cat"], blank(x["cost"]),
           x["walmart"], x["lead"], round(x["score"], 1), x["scraped"]] for x in ready])

    now, first = f"{datetime.now():%Y-%m-%d %H:%M}", {a: i for i, a in enumerate(sr.REMOVE)}
    plan = sorted((r for r in live if r["act"] in first),
                  key=lambda r: (r["store"], first[r["act"]], r["est"] or 0.0, r["sku"]))
    save("retire_plan.csv", ["店铺", "SKU", "ASIN", "动作", "原因", "证据", "来源", "状态", "写入预览号", "写入时间", "更新时间"],
         [[r["store"], r["sku"], r["asin"], r["do"], REASON[r["act"]], r["why"],
           *(("周初已排队", "已写入") if r["act"] == sr.QUEUED else ("本周建议", "计划")), "", "", now] for r in plan])
    save("找回清单.csv", ["店铺", "SKU", "ASIN", "近90天单数", "近90天销售额(美元)", "最近成交", "谁下的", "原因", "下架日期",
                      "采购现在有货", "现在在哪家店在架"],
         [[x["store"], x["sku"], x["asin"], x["orders"], x["money"], x["last"], x["who"], x["why"], x["at"],
           "是" if x["stock_ok"] else "否或没采到", x["elsewhere"]] for x in lost])
