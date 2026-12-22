"""store_review — 每周一次:确认数据 → 诊断每家店 → 估每个货位的产出 → 出补货方向和下架计划(只读)。

用法:
  python cli.py store_review                          # 参与分配的全部店,按此刻的状态(窗口截到今天 UTC 零点)
  python cli.py store_review -p out=<目录>             # 产出写到指定目录(选品技能传 <RUN>/analysis)
  python cli.py store_review -p as_of=2026-12-20      # 钉住截止日:只用那一天以前的事,复现旧结果用
  python cli.py store_review -p share=0.1             # 每店每周备选的低产款 = 在架数的一成(缺省 0.05)
  python cli.py store_review -p below=0.4             # 低产门槛:预计额不到高产新款的四成(缺省 0.5)

产出(缺省 <DATA_ROOT>/reports/store_review/,每次覆盖):
  数据确认.csv      每项检查的结果;「不通过」的店(或全部店)本周不判低产
  店铺诊断.csv      每店达成率拆成五个数、主要短板、还空着几个货位、各类处置的款数
  货位产出表.csv    类目 × 采购价带:每个货位每月大约卖多少,补货先补哪里就看它
  在架逐款.csv      每个在架款一行:预计月销售额、处置、依据、退货、是不是过季
  retire_plan.csv   本周下架计划(列 = 标准选品技能 B4);要执行仍走 retire_push 写飞书删除表。
                    「货位产出低」的先别写:空位和照下腾出的名额都放不下的高产款有几款,才写几行(技能 J5)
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
from services import alloc_survey as sv
from services import clear_sheet, dispositions, kpi, listing_value as lv, report_csv
from services import store_review as sr, store_targets, stores as stores_svc, textfmt

DANGEROUS = False

logger = logging.getLogger("workflows.store_review")

#: 限额表「上架限制」没填 = 不限(与 list_new._load_quota 同一缺省)
LIST_PER_DAY = 999
#: 每种短板先做什么
FIRST = {
    "停售过": "近 30 天整店停售过。先查清原因(账号、绩效、验证),避免再停",
    "没上满": "近 30 天平均在架不到有效目标的 85%。现在还空着的,本周补货按空位分给它;刚补满的,再看一个月",
    "名额被不可售的款占着": "商品上限把不可售的款也算在内。先删掉修不好的不可售款,才有地方补货",
    "货的结构偏低": "低产的类目占得多。高产款先分(技能 H2),低产备选有高产款补得上就换(技能 J5),一周一周换过来",
    "店铺自身偏弱": "同样的货在这家店卖得比别家少。先查浏览量、时效、倍率,单靠换货补不上差距",
    "店铺可能偏弱,单太少或刚补满,还不能确定": "再看一个月的单量",
    "目标与上限不匹配": "这么少的货位做不到这个目标。改目标,或者改上限",
    "没有单店短板": "这家店没有特别短的一项。差距在全公司:每个货位平均卖得比目标要的少",
}
REASON = {sr.QUEUED: "周初已排队", sr.OOS: "持续断货", sr.RETURNS: "高退货", lv.LOW: "货位产出低"}


def scope(cfg: dict, enabled, status: dict) -> tuple[dict, dict]:
    """输入:限额表 + 在营店 + `kpi.latest_store_status()` 产物 → 输出:({店: 目标与额度}, {店: 不算的原因})。

    有效目标 = min(单店最大在线数, 商品上限),任一为 0 或没填 = 不参与(标准选品技能 A2)。`by_dir` = 小的那个是
    商品上限,空位按目录总数算。没填目标销售额的照常参与,只是算不出达成率;店铺状态没拿到的也参与。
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
            take[s] = {"gmv": c.get("gmv") or None, "cap": min(most, limit), "by_dir": limit < most,
                       "list": c.get("daily_list") or LIST_PER_DAY,
                       "retire": c.get("daily_retire") or dispositions.DESTRUCTIVE_PER_STORE}
    return take, skip


def _params(params: dict) -> tuple[dict, date, float, float]:
    unknown = set(params) - {"execute", "dry_run", "as_of", "out", "share", "below"}
    if unknown:
        raise ValueError(f"store_review 不支持参数:{sorted(unknown)}")
    win = sv.sales_window(str(params.get("as_of", "")), 90)
    share, below = float(params.get("share", sr.SWAP_SHARE)), float(params.get("below", lv.BELOW))
    for name, v in (("share", share), ("below", below)):
        if not 0 < v <= 1:
            raise ValueError(f"-p {name}= 要在 0 到 1 之间,读到 {v}")
    return win, date.fromisoformat(win["day"]), share, below


def run(params: dict) -> str:
    """输入:params(as_of/out/share/below)→ 输出:诊断与下架计划摘要,明细落 csv。"""
    win, as_of, share, below = _params(params)
    now = not params.get("as_of")
    out = Path(str(params.get("out") or paths.reports_dir() / "store_review")).expanduser()
    try:
        cfg, enabled, sheet = store_targets.load_targets(), stores_svc.enabled_names(), clear_sheet.read_rows()
    except Exception as e:                          # noqa: BLE001
        return f"⛔ 飞书读不到({e}):没有目标、在营店和删除表就出不了下架计划"

    with db.pg_conn() as conn:
        conn.read_only = True
        stores, skipped = scope(cfg, enabled, kpi.latest_store_status(conn))
        if not stores:
            return "⛔ 没有一家店同时满足在营、有效目标大于 0"
        raw = sr.load(conn, sorted(stores), win, now)

    rows = sr.build(raw, as_of, now)
    live = [r for r in rows if r["online"]]
    checks, stale, orders_ok = sr.confirm(raw, rows, sorted(stores), as_of)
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
              on=orders_ok and all(c[3] == "通过" for c in selfs))
    queued = {(s, k): (f"自动删除链已建议:{why}", do) for s, k, why, do in raw["queued"]}
    queued.update({(r["store"], r["sku"]): (f"删除表第 {r['rownum']} 行:{r['reason']}", r["action"] or "删除")
                   for r in sheet if r["result"] in clear_sheet.POLLABLE})
    opens = sr.openings(raw, live, stores)
    sr.arrange(live, queued, *sr.fixed_rules(raw), stores, opens, stale, share)
    mature = {asin: (sold, back) for asin, sold, back in raw["returns"]}
    for r in live:
        r["season"] = sr.off_season(r["title"], as_of) or ""
        r["mature"], r["returned"] = mature.get(r["asin"], (0, 0))
    metrics, avg = sr.measure(raw, rows, table, stores, as_of)
    diag = {s: lv.diagnose(m, avg) for s, m in metrics.items()}
    lost = sr.lost_items(raw, rows, as_of)

    acts, by_store = Counter(r["act"] for r in live), defaultdict(Counter)
    for r in live:
        by_store[r["store"]][r["act"]] += 1
    _write(out, checks, metrics, diag, opens, by_store, way, table, live, lost)

    sure = [a for a in sr.REMOVE if a != lv.LOW]
    done = sum(acts[a] for a in sure)
    head = f"本周下架计划({len(stores)} 家店,截止 {as_of}):照下 {done:,} 款"
    if done:
        head += "(" + "、".join(f"{REASON[a]} {acts[a]:,}" for a in sure if acts[a]) + ")"
    if acts[lv.LOW]:
        head += (f";低产备选 {acts[lv.LOW]:,} 款,有高产款补得上才换(另有 {acts[sr.WAIT]:,} 款排在以后几周,"
                 f"{acts[sr.CONTROL]:,} 款留作对照)")
    off = [c[0] for c in checks if c[3] == "不通过"]
    L = [f"⚠ {head};{'、'.join(off)}没过,影响见下" if off else f"✅ {head}"]
    L += ["", f"▍数据确认({sum(c[3] == '通过' for c in checks)}/{len(checks)} 项通过)"]
    L += [f"  · {c[3]}|{c[0]}:{c[1]}。{c[4]}" for c in checks if c[3] != "通过"]
    L += ["", _company(metrics, avg)]
    if good.n and rest.n:
        L.append(f"▍补货方向:近两个月上架的新款有 {rest.n / (good.n + rest.n):.0%} 不在高产格子里,"
                 f"每个货位每月卖 ${rest.value:.2f};高产格子里的卖 ${good.value:.2f}。类目从高到低:"
                 + " > ".join(c for c, _ in _by_category(way)))
    L.append(f"▍低产规则:{checks[-1][1]}")
    L += ["", "▍每家店差在哪(达成率 = 后面五个数相乘;照下 = 已排队、断货、高退货)"]
    L += textfmt.table(
        ["店铺", "达成率", "上满", "可卖天数", "结构", "店铺", "公司÷所需", "在架", "空位", "照下", "低产备选", "低产合计", "主要短板"],
        [[s, "没填目标" if d["达成率"] is None else f"{d['达成率']:.0%}", f"{d['上满率']:.2f}", f"{d['可卖天数率']:.2f}",
          f"{d['结构系数']:.2f}", f"{d['店铺系数']:.2f}", "-" if d["公司产出÷所需"] is None else f"{d['公司产出÷所需']:.2f}",
          f"{metrics[s]['online']:,}", f"{opens[s]:,}", f"{sum(by_store[s][a] for a in sure):,}", f"{by_store[s][lv.LOW]:,}",
          f"{sum(by_store[s][a] for a in (lv.LOW, sr.WAIT, sr.CONTROL)):,}",
          " " + d["主要短板"] + (f"(还有:{d['其余短板']})" if d["其余短板"] else "")]
         for s, d in _worst_first(diag)], align="<>>>>>>>>>>><")
    if lost:
        who = Counter(x["who"] for x in lost)
        L += ["", f"▍近 {sr.LOST_DAYS} 天卖过、现在不在架 {len(lost):,} 款(共卖过 ${sum(x['money'] for x in lost):,.0f}):"
              + "、".join(f"{k} {n:,}" for k, n in who.most_common())
              + f";其中采购有货、别的店也没在卖的 {sum(x['stock_ok'] and not x['elsewhere'] for x in lost):,} 款"]
    season = Counter(r["season"] for r in live if r["season"])
    if season:
        L.append("▍过季款还在架:" + "、".join(f"{k} {n:,}" for k, n in season.most_common()) + "(只标出来,没进下架计划)")
    need = done + sum(opens.values())
    L.append(f"▍UPC 池剩 {raw['upc_free']:,} 个,补满空位和照下腾出来的大约要 {need:,} 个"
             + (f",低产备选每换一款再加一个(最多 {acts[lv.LOW]:,} 个)" if acts[lv.LOW] else "")
             + (" ⚠ 不够" if raw["upc_free"] < need else ""))
    if skipped:
        L.append("▍没算的店:" + "、".join(f"{s}({why})" for s, why in skipped.items()))
    L += ["", f"▍明细 6 份 → {out}",
          "  要执行:所有者确认后用 retire_push 写飞书删除表。「货位产出低」的先别写:"
          "空位和照下腾出的名额都放不下的高产款有几款,才写几行"]
    return "\n".join(L)


def _who(stores: dict, skipped: dict) -> tuple:
    """输入:参与的店 + 没算的店 → 输出:数据确认表里的第一行。"""
    blank = [s for s, c in stores.items() if not c["gmv"]]
    said = f"{len(stores)} 家;没算的:" + ("、".join(f"{s}({why})" for s, why in skipped.items()) or "没有")
    return ("参与的店", said + (f";没填目标销售额的:{'、'.join(blank)}" if blank else ""), "每家都填了目标销售额",
            "提示" if blank else "通过", "没填目标的店算不出达成率,其余照算")


def _company(metrics: dict, avg: float) -> str:
    """输入:各店计量 + 每货位月销售额 → 输出:全公司一行。没填目标的店不算进达成率。"""
    aimed, blank = [m for m in metrics.values() if m["target"]], sum(not m["target"] for m in metrics.values())
    said = f"▍全公司:近 30 天日均 ${sum(m['gmv30'] for m in metrics.values()) / 30:,.0f};每个货位每月卖 ${avg:.2f}"
    if not aimed:
        return said + "。没有一家店填了目标销售额"
    goal = sum(m["target"] for m in aimed)
    return (said + f"。目标日均 ${goal:,.0f},达成 {sum(m['gmv30'] for m in aimed) / 30 / goal:.0%},"
            f"每个货位每月要卖 ${goal * 30 / sum(m['cap'] for m in aimed):.2f}" + (f"({blank} 家没填目标,没算进来)" if blank else ""))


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
            ("补货方向回测", said[0], "前者明显更多", mark(c.way_ok), "货位产出表只供参考,全部店本周也不判低产"),
            ("低产规则回测", said[1], "低产款明显更少", mark(c.passed), "全部店本周不判低产")]


def _by_category(way: dict) -> list[tuple[str, lv.Cell]]:
    """输入:`directions()` 产物 → 输出:[(类目, 小计)],有方向的类目按每货位月销售额从高到低。"""
    xs = [(c[0], x) for c, x in way.items() if c[1] is None and x.way != lv.THIN]
    return sorted(xs, key=lambda cx: -cx[1].value)


def _worst_first(diag: dict) -> list[tuple[str, dict]]:
    """输入:{店: 诊断} → 输出:达成率从低到高,没填目标的排最后。"""
    return sorted(diag.items(), key=lambda x: (x[1]["达成率"] is None, x[1]["达成率"] or 0.0, x[0]))


def _save_checks(out: Path, checks) -> None:
    """输入:目录 + 检查结果 → 输出:无,写 数据确认.csv。"""
    report_csv.write_to(out / "数据确认.csv", ["检查", "结果", "通过线", "状态", "不过时的影响"], checks)


def _write(out: Path, checks, metrics, diag, opens, by_store, way, table, live, lost) -> None:
    """输入:各步结果 → 输出:无,写 6 份 csv 到 `out`。"""
    save = lambda name, head, body: report_csv.write_to(out / name, head, body)      # noqa: E731
    blank = lambda v, n=2: "" if v is None else round(v, n)      # noqa: E731
    _save_checks(out, checks)

    factors = ["达成率", "上满率", "可卖天数率", "结构系数", "店铺系数", "公司产出÷所需"]
    acts = [sr.QUEUED, sr.OOS, sr.RETURNS, lv.LOW, sr.WAIT, sr.CONTROL, lv.SOLD, lv.WATCH, lv.KEEP]
    gone = Counter(x["store"] for x in lost)
    save("店铺诊断.csv", ["店铺", "主要短板", "其余短板", "先做什么", *factors, "目标(美元/天)", "近30天日均(美元)", "在架", "有效目标", "空位",
                      "近30天可卖天数", "实际每货位月销售额", "目标所需每货位月销售额", *acts, "卖过但已不在架"],
         [[s, d["主要短板"], d["其余短板"], FIRST[d["主要短板"]], *(blank(d[k], 3) for k in factors), blank(m["target"]),
           round(m["gmv30"] / 30, 2), m["online"], m["cap"], opens[s], m["sell30"], round(d["实际每货位"], 3),
           blank(d["目标所需每货位"], 3), *(by_store[s][a] for a in acts), gone[s]]
          for s, d in _worst_first(diag) for m in (metrics[s],)])

    fresh = Counter()
    for r in live:
        if lv.is_new(r):
            c = table.cell(r)
            fresh[c] += 1
            fresh[c[0], None] += 1
    order = sorted(way, key=lambda c: (-way[c[0], None].value, c[0], c[1] is not None, -way[c].value))
    save("货位产出表.csv", ["亚马逊类目", "采购价(美元)", "在架款数", "近两个月新上", "近60天单数", "每千款每月单数",
                       "每货位月销售额(美元)", "相当于全公司平均", "补货方向"],
         [[c[0], c[1] or "整个类目", x.listings, fresh[c], x.orders, round(x.rate * 1000, 1), round(x.value, 3),
           round(x.rel, 2), x.way] for c in order for x in (way[c],)])

    save("在架逐款.csv", ["店铺", "SKU", "ASIN", "处置", "依据", "预计月销售额(美元)", "相当于高产新款", "亚马逊类目", "采购价", "售价",
                      "亚马逊排名", "上架日期", "上架天数", "可卖天数", "本店近60天单数", f"全店近{sr.SOLD_DAYS}天单数",
                      "成熟销量", "实物退货", "退货判定", "最新采集", "过季", "标题"],
         [[r["store"], r["sku"], r["asin"], r["act"], r["why"], blank(r["est"], 3), blank(r["ratio"], 3), r["cat"],
           blank(r["cost"]), blank(r["price"]), r["bsr"], r["listed"], r["age"], r["sell_days"], r["o60"], r["sold"],
           r["mature"], r["returned"], sr.return_verdict(r["mature"], r["returned"]) if r["mature"] else "",
           r["scraped"], r["season"], r["title"]] for r in live])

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
