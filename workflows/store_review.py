"""store_review — 每周一次:确认数据 → 诊断每家店 → 估每个货位的产出 → 出补货方向和下架计划(只读)。

用法:
  python cli.py store_review                          # 参与分配的全部店,按此刻的状态(窗口截到今天 UTC 零点)
  python cli.py store_review -p out=<目录>             # 产出写到指定目录(选品技能传 <RUN>/analysis)
  python cli.py store_review -p held_csv=held.csv     # 扣掉已派工、还没上架的(表头 店铺,ASIN[,状态],与 alloc_plan 同一份)
  python cli.py store_review -p as_of=2026-12-20      # 钉住截止日:只用那一天以前的事,复现旧结果用
  python cli.py store_review -p share=0.1             # 每店每周最多换掉在架数的一成(缺省 0.05)
  python cli.py store_review -p below=0.4             # 低产门槛:预计额不到高产新款的四成(缺省 0.5)

产出(缺省 <DATA_ROOT>/reports/store_review/,每次覆盖):
  数据确认.csv      每项检查的结果;「不通过」的店(或全部店)本周不判低产
  店铺诊断.csv      每店达成率拆成五个数、主要短板、走势、停售日期、还差几款高产货、各类处置的款数
  货位产出表.csv    类目 × 采购价带:每个货位每月大约卖多少,补货先补哪里就看它
  在架逐款.csv      每个在架款一行:预计月销售额、处置、依据、退货、是不是过季
  高产候选.csv      手里过审、还没上架的高产货:归属店是谁、收不收得了
  retire_plan.csv   本周下架计划(列 = 标准选品技能 B4);要执行仍走 retire_push 写飞书删除表
  找回清单.csv      近 90 天卖过、现在不在架的款:谁下的、为什么、采购现在有没有货

**只读**:数据库开只读事务,不写飞书、不调沃尔玛。口径、阈值的来历与验证数据见
`docs/store_review.md`;判"这个货位值不值"的模型在 `services/listing_value`。
"""

import logging
import math
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

from registry import db, paths
from services import alloc_sheet, alloc_survey as sv
from services import clear_sheet, dispositions, kpi, listing_value as lv, report_csv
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
    "货的结构偏低": "低产的类目占得多。新货先给它高产的;高产货补完空位还有富余的时候,再换掉几款低产的",
    "店铺自身偏弱": "同样的货在这家店卖得比别家少,上个月也是。先查浏览量、承诺送达天数、倍率,单靠换货补不上差距",
    "店铺近 30 天偏弱": "同样的货近 30 天在这家店卖得比别家少,上个月还不弱(或还没有数)。先看「走势」和「停售日期」,再查浏览量",
    "店铺可能偏弱,单太少或刚补满,还不能确定": "再看一个月的单量",
    "目标与上限不匹配": "这么少的货位做不到这个目标。改目标,或者改上限",
    "没有单店短板": "这家店没有特别短的一项。差距在全公司:每个货位平均卖得比目标要的少",
}
REASON = {sr.QUEUED: "周初已排队", sr.OOS: "持续断货", sr.RETURNS: "高退货", lv.LOW: sr.LOW_REASON}


def scope(cfg: dict, enabled, status: dict) -> tuple[dict, dict]:
    """输入:限额表 + 在营店 + `kpi.latest_store_status()` 产物 → 输出:({店: 目标与额度}, {店: 不算的原因})。

    `cap` 有效目标 = min(单店最大在线数, 商品上限),任一为 0 或没填 = 不参与(标准选品技能 A2)。
    没填目标的照常参与,只是算不出达成率;店铺状态没拿到的也参与。
    """
    take, skip = {}, {}
    for s in sorted(enabled):
        c = cfg.get(s) or {}
        most, limit = c.get("max_online") or 0, c.get("setup_limit") or 0
        if sv.is_excluded(s):
            skip[s] = "规划外"
        elif kpi.store_activity(status.get(s)) == "inactive":
            skip[s] = f"店铺状态 {status[s]}"
        elif not min(most, limit):
            skip[s] = "有效目标为 0 或没填"
        else:
            take[s] = {"gmv": c.get("gmv") or None, "orders": c.get("orders") or None,
                       "most": most, "limit": limit, "cap": min(most, limit),
                       "list": c.get("daily_list") or LIST_PER_DAY,
                       "retire": c.get("daily_retire") or dispositions.DESTRUCTIVE_PER_STORE,
                       **{k: c.get(k) for k in ("categories", "channel", "lead_limit")}}
    return take, skip


def _params(params: dict) -> tuple[dict, date, float, float, dict | None]:
    """输入:params → 输出:(窗口, 截止日, 每周换货上限, 低产门槛, 已派工清单;没给 = None)。"""
    unknown = set(params) - {"execute", "dry_run", "as_of", "out", "share", "below", "held_csv"}
    if unknown:
        raise ValueError(f"store_review 不支持参数:{sorted(unknown)}")
    win = sv.sales_window(str(params.get("as_of", "")), 90)
    share, below = float(params.get("share", sr.SWAP_SHARE)), float(params.get("below", lv.BELOW))
    for name, v in (("share", share), ("below", below)):
        if not 0 < v <= 1:
            raise ValueError(f"-p {name}= 要在 0 到 1 之间,读到 {v}")
    held = alloc_sheet.read_held_pairs(params["held_csv"]) if "held_csv" in params else None      # 空值会报错
    return win, date.fromisoformat(win["day"]), share, below, held


def run(params: dict) -> str:
    """输入:params(as_of/out/share/below/held_csv)→ 输出:诊断与下架计划摘要,明细落 csv。"""
    win, as_of, share, below, held = _params(params)
    now = not params.get("as_of")
    out = Path(str(params.get("out") or paths.reports_dir() / "store_review")).expanduser()
    try:
        cfg, enabled, sheet = store_targets.load_targets(), stores_svc.enabled_names(), clear_sheet.read_rows()
    except Exception as e:                          # noqa: BLE001
        return f"⛔ 飞书读不到({e}):没有目标、在营店和删除表就出不了下架计划"

    with db.pg_conn() as conn:
        conn.read_only = True
        status = kpi.latest_store_status(conn)
        stores, skipped = scope(cfg, enabled, status)
        if not stores:
            return "⛔ 没有一家店同时满足在营、有效目标大于 0"
        selling = {s for s in enabled if kpi.store_activity(status.get(s)) != "inactive"}
        raw = sr.load(conn, sorted(stores), selling, win, now)
        listed = set(walmart_catalog.shelf(conn, [s for s in enabled if not sv.is_excluded(s)]))      # 暂停的店也算(同 alloc_plan)

    # ── 数据确认、产出表、补货方向 ────────────────────────────────────
    rows = sr.build(raw, as_of, now)
    live = [r for r in rows if r["online"]]
    checks, stale, usable = sr.confirm(raw, rows, sorted(stores), as_of)
    checks.insert(0, _who(stores, skipped))
    try:
        table, (good, rest) = lv.fit(rows), lv.new_yield(rows)
    except ValueError as e:
        _save_checks(out, checks)
        return (f"⛔ {e}。没过的检查:{'、'.join(c[0] for c in checks if c[3] != '通过') or '没有'}"
                f"(明细 → {out / '数据确认.csv'})")
    way = lv.directions(live, table)
    selfs = _self_checks(good, *sr.backtest(raw, as_of, below))
    checks += selfs
    lv.decide(live, table, way, lv.lookback(rows, table), good.value, below,
              on=usable and all(c[3] == "通过" for c in selfs))
    if selfs[1][3] != "通过":                        # 补货方向没过回测:这一周谁也不算高产格子
        for c in way.values():
            c.way = c.way if c.way == lv.THIN else lv.OFF
    cells = _cells(way, table, live)

    # ── 手里的高产货、下架计划 ──────────────────────────────────────────
    oos, bad = sr.fixed_rules(raw)
    with db.pg_conn() as conn:
        conn.read_only = True
        taken = listed | set(held or ()) | set(bad) | raw["swapped"]                                # 高退货的、刚换下来的不会再上
        ready = sr.stock(conn, stores, taken, raw["mine"], sr.refill(cells), as_of)
    have = Counter(x["store"] for x in ready if x["fit"] == sr.FITS)
    opens = sr.openings(raw, live, stores, held or {})
    queued = {(s, k): (f"自动删除链已建议:{why}", do) for s, k, why, do in raw["queued"]}
    queued.update({(r["store"], r["sku"]): (f"删除表第 {r['rownum']} 行:{r['reason']}", r["action"] or "删除")
                   for r in sheet if r["result"] in clear_sheet.POLLABLE})
    fill = sr.arrange(live, queued, oos, bad, stores, opens, have, stale, share)
    for s, o in opens.items():
        o.update(fill=fill[s], have=have[s], short=max(fill[s] - have[s], 0))
    mature = {asin: (sold, back) for asin, sold, back in raw["returns"]}
    for r in live:
        r["season"] = sr.off_season(r["title"], as_of) or ""
        r["mature"], r["returned"] = mature.get(r["asin"], (0, 0))

    # ── 每家店差在哪 ────────────────────────────────────────────────────
    metrics, avg = sr.measure(raw, rows, table, stores, as_of)
    before = sr.last_month(raw, stores, as_of)
    for s, m in metrics.items():
        m["before"] = before.get(s)
    diag = {s: lv.diagnose(m, avg) for s, m in metrics.items()}
    lost = sr.lost_items(raw, as_of)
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
        L.append(f"  · 截止日钉在 {as_of},但删除表、目录总数、UPC、手里的高产货只有此刻的数")
    if held is None:
        L.append("  · 没给 held_csv:派了工、还没上架的款没从空位里扣,也可能还算在手里的高产货里")
    L += ["", _company(metrics, avg)]
    L += _refill_lines(good, rest, way, table, live)
    L += _swap_lines(acts, ready, opens, checks[-1][1])
    L += ["", "▍每家店差在哪(销售额达成 = 后面五个数相乘;要补 = 空位 + 下架腾出来的,没算换低产的)"]
    L += textfmt.table(
        ["店铺", "销售额达成", "单量达成", "上满", "可卖天数", "结构", "店铺", "公司÷所需", "在架", "要补", "高产货", "下架", "换低产", "主要短板"],
        [[s, "没填目标" if d["达成率"] is None else f"{d['达成率']:.0%}", _per(_orders_rate(m), "没填目标"),
          f"{d['上满率']:.2f}", f"{d['可卖天数率']:.2f}", f"{d['结构系数']:.2f}", f"{d['店铺系数']:.2f}",
          "-" if d["公司产出÷所需"] is None else f"{d['公司产出÷所需']:.2f}", f"{m['online']:,}", f"{o['fill']:,}",
          f"{o['have']:,}", f"{sum(by_store[s][a] for a in sr.REMOVE):,}", f"{by_store[s][lv.LOW]:,}",
          " " + d["主要短板"] + (f"(还有:{d['其余短板']})" if d["其余短板"] else "")]
         for s, d in _worst_first(diag) for m, o in ((metrics[s], opens[s]),)], align="<>>>>>>>>>>>><")
    moved = [f"{s} {m['trend']}" for s, m in metrics.items() if m["trend"].startswith("在")]
    if moved:
        L.append("▍近 15 天的单量跟全公司走得不一样:" + "、".join(moved))
    if lost:
        who = Counter(x["who"] for x in lost)
        L += ["", f"▍近 {sr.LOST_DAYS} 天卖过、现在不在架 {len(lost):,} 款(共卖过 ${sum(x['money'] for x in lost):,.0f}):"
              + "、".join(f"{k} {n:,}" for k, n in who.most_common())
              + f";其中采购有货、别的店也没在卖的 {sum(x['stock_ok'] and not x['elsewhere'] for x in lost):,} 款"]
    season = Counter(r["season"] for r in live if r["season"])
    if season:
        L.append("▍过季款还在架:" + "、".join(f"{k} {n:,}" for k, n in season.most_common()) + "(只标出来,没进下架计划)")
    need = sum(fill.values()) + acts[lv.LOW]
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


def _refill_lines(good: lv.Rate, rest: lv.Rate, way: dict, table, live: list[dict]) -> list[str]:
    """输入:新款实测 + 补货方向(没过回测的已经改成「本周不用」)+ 产出表 + 在架行 → 输出:补货方向一段。"""
    if any(c.way == lv.OFF for c in way.values()):
        return ["▍补货方向:没过回测,本周不用。补货照旧按产品分排,货位产出表只供参考"]
    new = [way[table.cell(r)].way for r in live if lv.is_new(r)]
    if not (good.n and rest.n and new):
        return []
    return [f"▍补货方向:近两个月上架的 {len(new):,} 款里,{sum(w not in lv.GOOD for w in new) / len(new):.0%} 不在高产格子里。"
            f"高产格子里的新款每个货位每月卖 ${good.value:.2f},其余的卖 ${rest.value:.2f}。类目从高到低:"
            + " > ".join(c for c, _ in _by_category(way))]


def _swap_lines(acts: Counter, ready: list[dict], opens: dict, said: str) -> list[str]:
    """输入:处置计数 + 手里的高产货 + 各店空位与补货 + 低产规则回测的结论 → 输出:低产款换不换、为什么换这么多。"""
    low, fit = sum(acts[a] for a in (lv.LOW, sr.WAIT, sr.CONTROL)), Counter(x["fit"] for x in ready)
    lines = [f"▍在架:卖过 {acts[lv.SOLD]:,},还在观察 {acts[lv.WATCH]:,},低产 {low:,},其余保留。低产规则:{said}",
             f"▍手里的高产货 {len(ready):,} 款(过审、两周内采到过、还没上架;其中卖过的 {sum(x['sold'] > 0 for x in ready):,}):"
             + ("、".join(f"{why} {n:,}" for why, n in fit.most_common()) or "一款都没有")]
    lack = [(s, o["short"]) for s, o in opens.items() if o["short"]]
    lines.append(f"  本周要补 {sum(o['fill'] for o in opens.values()):,} 款,"
                 + (f"{len(lack)} 家店自己的高产货不够,一共还缺 {sum(n for _s, n in lack):,} 款"
                    f"(没有归属店的 {fit[sr.NO_OWNER]:,} 款能补上一部分)" if lack else "每家店手里的高产货都够"))
    away = Counter(x["store"] for x in ready if x["fit"] == sr.AWAY)
    if away:
        lines.append(f"  有 {sum(away.values()):,} 款的品牌占在不参与分配的店名下,谁也分不到:"
                     + "、".join(f"{s} {n:,}" for s, n in away.most_common())
                     + "。店已经终止的,放掉它占的品牌就能用上(store_release,要所有者点头);只是暂停的不要放")
    if low:
        spare = "、".join(s for s, o in opens.items() if o["have"] > o["fill"])
        lines.append((f"  低产款里本周换 {acts[lv.LOW]:,} 款,都是高产货补满空位以后还有富余的店;" if acts[lv.LOW]
                      else f"  低产款本周一款不换:{spare} 的高产货有富余,但不是还超着上限、本周的上下架额度不够,就是没有能换的低产款;" if spare
                      else "  低产款本周一款不换:没有哪家店的高产货补满空位以后还有富余;")
                     + f"{acts[sr.WAIT]:,} 款等货换,{acts[sr.CONTROL]:,} 款留作对照")
    return lines


def _self_checks(bench: lv.Rate, c: lv.Check, when: list[date]) -> list[tuple]:
    """输入:本周基准(高产格子里的新款近 30 天)+ 回测结果 + 用上的那几天 → 输出:数据确认表里的三行。

    基准样本、补货方向回测、低产规则回测,**三行都通过本周才判低产**;低产规则那一行在最后。
    """
    good, rest, low, old = (c.total(x) for x in ("good", "rest", "low", "old"))

    def more(a, b, word):
        lo, hi = c.gap(a, b)
        if lo == -math.inf:
            return "没有哪家店在同一个月里两组都有,没得比"
        return f"同一家店同一个月里比,{word} ${lo:.2f} 到 ${hi:.2f}(95% 区间)".replace("$-", "-$")

    said = ["历史太短,一次都跑不起来"] * 2
    if when:
        said = [f"回到 {'、'.join(f'{x:%m-%d}' for x in sorted(when))} 各跑一遍,看之后 30 天每货位每月卖多少:"
                f"高产格子里的新款 ${good.value:.2f}({good.n:,} 款次),其余新款 ${rest.value:.2f}({rest.n:,} 款次)。"
                + more("good", "rest", "前者多"),
                f"判低产的 {low.n:,} 款次之后 30 天每货位每月卖 ${low.value:.2f}。" + more("good", "low", "比高产新款少")
                if low.n else "没判出低产的款,没得比"]
        if old.n:
            said[1] += f";其中当时已经满 60 天的 {old.n:,} 款次卖 ${old.value:.2f}"
            if c.gap("good", "old")[0] <= 0:
                said[1] += ",和高产新款分不出高低"
        if 0 < low.n < lv.MIN_CHECK:
            said[1] += f";不到 {lv.MIN_CHECK} 款次,不下结论"
    mark = lambda ok: "通过" if ok else "不通过"      # noqa: E731
    return [("基准样本", f"高产格子里的新款近 30 天有 {bench.n:,} 款、{bench.orders:,} 单",
             f"{lv.BENCH_LISTINGS} 款、{lv.BENCH_ORDERS} 单以上",
             mark(bench.n >= lv.BENCH_LISTINGS and bench.orders >= lv.BENCH_ORDERS), "拿来比的数不准,全部店本周不判低产"),
            ("补货方向回测", said[0], "前者明显更多", mark(c.way_ok), "补货方向本周不用,全部店本周也不判低产"),
            ("低产规则回测", said[1], "低产款明显更少", mark(c.passed), "全部店本周不判低产")]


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
    acts = [sr.QUEUED, sr.OOS, sr.RETURNS, lv.LOW, sr.WAIT, sr.CONTROL, lv.SOLD, lv.WATCH, lv.KEEP]
    gone = Counter(x["store"] for x in lost)
    save("店铺诊断.csv",
         ["店铺", "主要短板", "其余短板", "先做什么", *factors, "上个月店铺系数", "走势",
          "目标(美元/天)", "近30天日均(美元)", "前30天日均(美元)", "目标(单/天)", "近30天日均单", "近15天日均单", "单量达成率", "每单金额(美元)",
          "实际每货位月销售额", "目标所需每货位月销售额", "近30天可卖天数", "停售日期(近60天)",
          "准时送达率(%)", "取消率(%)", "退款率(%)",
          "在架", "有效目标", "待上架", "空位", "计划下架数", "周目标补货量", "要补", "手里的高产货", "还缺几款高产货", *acts, "卖过但已不在架"],
         [[s, d["主要短板"], d["其余短板"], FIRST[d["主要短板"]], *(blank(d[k], 3) for k in factors), blank(m["before"], 3), m["trend"],
           blank(m["target"]), round(m["gmv30"] / 30, 2), round(m["gmv_before"] / 30, 2), blank(m["goal"]),
           round(m["o30"] / 30, 2), round(m["o15"] / 15, 2), blank(_orders_rate(m), 3), round(m["gmv30"] / m["o30"], 2) if m["o30"] else "",
           round(d["实际每货位"], 3), blank(d["目标所需每货位"], 3), m["sell30"], m["stops"],
           *(blank(v) for v in rates.get(s, (None,) * 3)),
           m["online"], int(m["cap"]), o["waiting"], o["gap"], sum(by_store[s][a] for a in sr.REMOVE), o["fill"] + by_store[s][lv.LOW],
           o["fill"], o["have"], o["short"],
           *(by_store[s][a] for a in acts), gone[s]]
          for s, d in _worst_first(diag) for m, o in ((metrics[s], opens[s]),)])

    save("货位产出表.csv", list(cells[0]) if cells else [], [list(c.values()) for c in cells])

    save("在架逐款.csv", ["店铺", "SKU", "ASIN", "处置", "依据", "预计月销售额(美元)", "相当于高产新款", "亚马逊类目", "采购价", "售价",
                      "亚马逊排名", "上架日期", "上架天数", "可卖天数", "本店近60天单数", f"全店近{sr.SOLD_DAYS}天单数",
                      "成熟销量", "实物退货", "退货判定", "最新采集", "过季", "标题"],
         [[r["store"], r["sku"], r["asin"], r["act"], r["why"], blank(r["est"], 3), blank(r["ratio"], 3), r["cat"],
           blank(r["cost"]), blank(r["price"]), r["bsr"], r["listed"], r["age"], r["sell_days"], r["o60"], r["sold"],
           r["mature"], r["returned"], sr.return_verdict(r["mature"], r["returned"]) if r["mature"] else "",
           r["scraped"], r["season"], r["title"]] for r in live])

    save("高产候选.csv", ["ASIN", "归属店", "收不收得了", "补货方向", "每货位月销售额(美元)", f"近{sr.SOLD_DAYS}天单数", "亚马逊类目", "采购价",
                      "沃尔玛大类", "配送天数", "产品分", "最新采集"],
         [[x["asin"], x["store"], x["fit"], x["way"], round(x["value"], 3), x["sold"], x["cat"], blank(x["cost"]),
           x["walmart"], x["lead"], round(x["score"], 1), x["scraped"]] for x in ready])

    now, first = f"{datetime.now():%Y-%m-%d %H:%M}", {a: i for i, a in enumerate(sr.REMOVE)}
    plan = sorted((r for r in live if r["act"] in first),
                  key=lambda r: (r["store"], first[r["act"]], r["ratio"] or 0.0, r["sku"]))
    save("retire_plan.csv", ["店铺", "SKU", "ASIN", "动作", "原因", "证据", "来源", "状态", "写入预览号", "写入时间", "更新时间"],
         [[r["store"], r["sku"], r["asin"], r["do"], REASON[r["act"]], r["why"],
           *(("周初已排队", "已写入") if r["act"] == sr.QUEUED else ("本周建议", "计划")), "", "", now] for r in plan])
    save("找回清单.csv", ["店铺", "SKU", "ASIN", "近90天单数", "近90天销售额(美元)", "最近成交", "谁下的", "原因", "下架日期",
                      "采购现在有货", "现在在哪家店在架"],
         [[x["store"], x["sku"], x["asin"], x["orders"], x["money"], x["last"], x["who"], x["why"], x["at"],
           "是" if x["stock_ok"] else "否或没采到", x["elsewhere"]] for x in lost])
