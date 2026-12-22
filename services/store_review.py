"""店铺数据分析与下架计划的取数、归并、回测与处置(只读;消费方只有 `workflows/store_review`)。

输入→输出:连接 + 时间窗 → 每个在架款一行(身份、价格、可卖天数、各窗口单数),
数据确认、逐月回测、逐店计量、在架款的处置和「卖过但已不在架」清单。判"这个货位值不值"的
纯函数在 `services/listing_value`;口径的理由与验证数据见 `docs/store_review.md`。

五个口径,改之前先看文档:
  · **可卖天数**:在架的日子里扣掉整店停售(`stop_days`)和这一款中途下架、消失的日子(`_SQL_GAPS`)。
    零星缺一两天日报**不算停售**(没抓到 ≠ 没营业,与 `store_perf` 同向);
  · **离开货架的款也取**(后来消失或被下架的):只看还在架的,卖过的款掉得快,
    宠物、美妆这类会被低估成几乎不出单。离开的日子从事件账本里取;
  · **改过码的只算一款**:旧码行不取,上架日期、上下架记录都接着旧码的(`catalog.sku_aliases`)。
    新码还没进目录的(正在改)照旧按旧码算;
  · **正式跑看此刻**(`build(…, now=True)`):今天刚下架的不占货位,今天刚上架的占,今天卖出的也算卖过;
  · **回测只用那一天已经知道的事**(`build` 缺省):和正式跑走同一段代码,差的只有日期。
    类目、采购价、售价取的是现在的值(库里不留历史售价),这一点回测里没法还原。
"""

import math
import re
from collections import Counter, defaultdict
from datetime import date, timedelta, timezone

from services import kpi, listing_value as lv
from services import order_audit, sku_asin, store_absence, upc_pool

_CHUNK = 5000
TZ = "Asia/Shanghai"

#: 卖没卖过看这么多天的订单;离开货架不到这么多天的款还算进产出表
SOLD_DAYS, GONE_DAYS = 180, 60
#: 自检分别站在这么多天以前跑一遍,看之后 30 天
REPLAY_DAYS = (30, 60, 90)
#: 近这么多天卖过、现在不在架的进找回清单
LOST_DAYS = 90
#: 本店连续这么多天没有日报、这几天又一单都没有 → 按停售算(店停了,日报也取不到)
SILENT_RUN = 3
#: 为了能站在最早的那一天,订单与日报、离开货架的款各要多取这么远
_ORDER_BACK, _GONE_BACK = SOLD_DAYS + max(REPLAY_DAYS), GONE_DAYS + max(REPLAY_DAYS)

#: 连续缺货(所有者既有规则):至少这么多个采集日、首尾跨度满这么多天、最新一次仍缺货
OOS_DAYS, OOS_SPAN = 3, 7
#: 高退货(所有者既有规则):成熟销量满这么多件才判,退货率超过这个比例算高
RETURN_MIN_QTY, RETURN_MAX_RATE = 10, 0.30

# 有效观测:完整采集、邮编生效(与 alloc_survey / maintenance_intents 同一口径)
_VALID = ("coalesce(outcome, 'ok') = 'ok' "
          "AND coalesce(scrape_params ->> 'zip_verify', '') <> 'mismatch'")

# 不在架的行状态列已被清空(walmart_catalog.mark_missing),离开货架的日子只能从事件取:
# 最后一次从在售掉下来的时刻;掉下来之后又恢复过、再直接消失的,取消失的时刻(消失后又以不可售回来的,
# missing_since 已清空,取消失那条事件)。改码接上的新码没有「上架」事件,`sku_replaced` 就当它在售过
_SQL_ITEMS = f"""
WITH base AS (
    SELECT store, sku, product_name, nullif(price, 0)::float8 AS price, created_at, missing_since,
           (missing_since IS NULL AND published_status = 'PUBLISHED') IS TRUE AS online
    FROM catalog.walmart_items
    WHERE store = ANY(%(stores)s::text[])
      AND (missing_since IS NULL OR missing_since >= %(as_of)s::timestamptz - interval '{_GONE_BACK} days')
), ev AS (
    SELECT b.store, b.sku,
           max(e.occurred_at) FILTER (WHERE e.event = 'sku_replaced'
                                         OR coalesce(e.detail ->> 'new',
                                                     e.detail ->> 'published_status') = 'PUBLISHED') AS pub_at,
           max(e.occurred_at) FILTER (WHERE e.event = 'status_changed'
                                        AND e.detail ->> 'old' = 'PUBLISHED') AS off_at,
           max(e.occurred_at) FILTER (WHERE e.event = 'item_missing') AS miss_at
    FROM base b JOIN catalog.product_events e ON e.store = b.store AND e.sku = b.sku
    WHERE NOT b.online
      AND e.event IN ('item_appeared', 'item_reappeared', 'item_missing', 'status_changed', 'sku_replaced')
    GROUP BY 1, 2
), x AS (
    SELECT b.*, CASE WHEN b.online THEN NULL
                     WHEN ev.off_at >= coalesce(ev.pub_at, ev.off_at) THEN ev.off_at
                     WHEN ev.pub_at IS NOT NULL THEN coalesce(b.missing_since, ev.miss_at) END AS off_at
    FROM base b LEFT JOIN ev ON ev.store = b.store AND ev.sku = b.sku
)
SELECT x.store, x.sku, ls.source_key, x.product_name, x.price,
       least(x.created_at, o.created_at) AS listed_at, x.online, x.off_at
FROM x
LEFT JOIN catalog.listing_sources ls
       ON ls.store = x.store AND ls.sku = x.sku AND ls.source_type = 'amz'
LEFT JOIN catalog.sku_aliases a ON a.store = x.store AND a.sku = x.sku
LEFT JOIN catalog.walmart_items o ON o.store = a.store AND o.sku = a.alias_sku
WHERE (x.online OR x.off_at >= %(as_of)s::timestamptz - interval '{_GONE_BACK} days')
  AND NOT EXISTS (SELECT 1 FROM catalog.sku_aliases z
                  JOIN catalog.walmart_items n ON n.store = z.store AND n.sku = z.sku
                  WHERE z.store = x.store AND z.alias_sku = x.sku)
"""

# 中途下过架的:从下来那一刻到下一次恢复在售(再没恢复过的到最后一条记录,之后归 `off_at` 管)。
# 改过码的接着旧码的记录看。窗口里第一条就是「回来了」的,说明在那以前一直不在售(后半段 UNION)。
# 不截到 as_of:截了的话,那天正好在下架、第二天才回来的,会被当成还在架
_SQL_GAPS = f"""
WITH p AS (
    SELECT store, sku, id, event, occurred_at, detail FROM catalog.product_events
    UNION ALL
    SELECT n.store, n.sku, o.id, o.event, o.occurred_at, o.detail
    FROM catalog.sku_aliases a
    JOIN catalog.walmart_items n ON n.store = a.store AND n.sku = a.sku
    JOIN catalog.product_events o ON o.store = a.store AND o.sku = a.alias_sku AND o.occurred_at < n.created_at
), l AS (
    SELECT *, coalesce(detail ->> 'new', detail ->> 'published_status') = 'PUBLISHED' AS live
    FROM p
    WHERE store = ANY(%(stores)s::text[])
      AND occurred_at >= %(as_of)s::timestamptz - interval '{_ORDER_BACK} days'
      AND event IN ('item_appeared', 'item_reappeared', 'status_changed', 'item_missing')
), e AS (
    SELECT store, sku, occurred_at AS off_at, live,
           coalesce(min(occurred_at) FILTER (WHERE live) OVER (w ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING),
                    max(occurred_at) OVER (PARTITION BY store, sku)) AS back_at,
           row_number() OVER w = 1 AND (event = 'item_reappeared' OR event = 'status_changed'
                                        AND detail ->> 'old' IS DISTINCT FROM 'PUBLISHED') AS was_off
    FROM l
    WINDOW w AS (PARTITION BY store, sku ORDER BY occurred_at, id)
)
SELECT store, sku, off_at, back_at FROM e
WHERE live IS NOT TRUE AND back_at - off_at >= interval '12 hours'
UNION ALL
SELECT e.store, e.sku, greatest(CASE WHEN w.created_at < e.off_at THEN w.created_at END,
                                %(as_of)s::timestamptz - interval '{_ORDER_BACK} days'), e.off_at
FROM e JOIN catalog.walmart_items w ON w.store = e.store AND w.sku = e.sku WHERE e.was_off
"""

# 全部店铺都取:"别的店卖过"也算卖过。改过码的归到新码(新码进了目录才算改完)。
# 右端:正式跑取到此刻(今天刚卖出的不能判低产),钉住截止日的只取到那一天
_SQL_ORDERS = f"""
SELECT o.store, coalesce(a.sku, o.sku) AS sku, o.asin, o.order_date,
       coalesce(o.product_amount, 0)::float8 AS amount
FROM orders.order_lines o
LEFT JOIN catalog.sku_aliases a ON a.store = o.store AND a.alias_sku = o.sku
     AND EXISTS (SELECT 1 FROM catalog.walmart_items n WHERE n.store = a.store AND n.sku = a.sku)
WHERE o.order_date >= %(as_of)s::timestamptz - interval '{_ORDER_BACK} days'
  AND o.order_date <  %(until)s::timestamptz
  AND coalesce(o.sale_status, '') <> 'Cancelled'
"""

_SQL_KPI = f"""
SELECT store, data_date, store_status, items_online = 0
FROM ops.store_kpi_daily
WHERE store = ANY(%(stores)s::text[])
  AND data_date >= (%(as_of)s::timestamptz - interval '{_ORDER_BACK} days')::date
  AND data_date <  %(as_of)s::timestamptz::date
"""

# 直接读 catalog.snapshots 从最新往回摸(理由见 alloc_survey._SQL_META)
_SQL_SNAPSHOT = f"""
SELECT t.asin, s.price::float8, s.stock_state, s.stock_count, s.scraped_at, s.rank_text
FROM unnest(%s::text[]) AS t(asin)
JOIN LATERAL (
    SELECT price, stock_state, stock_count, scraped_at, raw ->> 'best_sellers_rank' AS rank_text
    FROM catalog.snapshots
    WHERE marketplace = 'US' AND asin = t.asin AND {_VALID}
    ORDER BY scraped_at DESC LIMIT 1
) s ON true
"""

# 只对"最新一次缺货"的 ASIN 跑:最后一次有货之后,连续缺货了几个采集日、跨度几天
_SQL_OOS = f"""
WITH s AS (
    SELECT asin, scraped_at, (scraped_at AT TIME ZONE '{TZ}')::date AS d,
           coalesce(stock_state = 'in_stock' OR stock_count > 0, false) AS has_stock,
           coalesce(stock_state = 'out_of_stock' OR stock_count = 0, false) AS no_stock
    FROM catalog.snapshots
    WHERE marketplace = 'US' AND asin = ANY(%(asins)s::text[]) AND {_VALID}
      AND scraped_at >= %(as_of)s::timestamptz - interval '60 days'
), k AS (SELECT asin, max(scraped_at) AS at FROM s WHERE has_stock GROUP BY asin)
SELECT s.asin, count(DISTINCT s.d) AS days, max(s.d) - min(s.d) AS span
FROM s LEFT JOIN k ON k.asin = s.asin
WHERE s.no_stock AND (k.at IS NULL OR s.scraped_at > k.at)
GROUP BY s.asin
"""

# 统一退货率:下单满 30 天的订单,实物退货件数 ÷ 件数;留着不退的不算,历史导入的订单不算
_SQL_RETURNS = """
WITH o AS (
    SELECT order_line_id, asin, greatest(coalesce(qty, 1), 1) AS qty
    FROM orders.order_lines
    WHERE order_date >= %(as_of)s::timestamptz - interval '90 days'
      AND order_date <  %(as_of)s::timestamptz - interval '30 days'
      AND coalesce(sale_status, '') <> 'Cancelled' AND source IS NULL AND asin IS NOT NULL
), r AS (
    SELECT order_line_id, sum(coalesce(qty, refunded_qty, 1)) AS qty
    FROM orders.return_lines
    WHERE return_method IS DISTINCT FROM 'KEEP_ITEM' AND is_keep_it IS NOT TRUE
      AND order_line_id IN (SELECT order_line_id FROM o)
    GROUP BY order_line_id
)
SELECT o.asin, sum(o.qty)::int AS sold, sum(least(coalesce(r.qty, 0), o.qty))::int AS returned
FROM o LEFT JOIN r ON r.order_line_id = o.order_line_id
GROUP BY o.asin
"""

_SQL_QUEUED = """
SELECT store, sku, coalesce(nullif(reason, ''), category, source),
       CASE action WHEN 'retire' THEN '停用' ELSE '删除' END
FROM ops.dispositions
WHERE status IN ('suggested', 'executing') AND action IN ('delete', 'retire')
  AND store = ANY(%(stores)s::text[])
"""

# 卖过但已不在架的:现在什么状态、我们删过没有、删的理由
_SQL_LOST = """
WITH t AS (SELECT * FROM unnest(%(ls)s::text[], %(lk)s::text[]) AS t(store, sku)),
d AS (
    SELECT DISTINCT ON (d.store, d.sku) d.store, d.sku, d.executed_at AS at,
           coalesce(nullif(d.reason, ''), d.category, d.source) AS reason
    FROM ops.dispositions d JOIN t ON t.store = d.store AND t.sku = d.sku
    WHERE d.action IN ('delete', 'retire') AND d.executed_at >= %(as_of)s::timestamptz - interval '120 days'
    ORDER BY d.store, d.sku, d.executed_at DESC
), e AS (
    SELECT DISTINCT ON (e.store, e.sku) e.store, e.sku, e.occurred_at AS at, e.source,
           e.detail ->> 'reason' AS reason
    FROM catalog.product_events e JOIN t ON t.store = e.store AND t.sku = e.sku
    WHERE e.event IN ('delete_submitted', 'retire_submitted')
      AND e.occurred_at >= %(as_of)s::timestamptz - interval '120 days'
    ORDER BY e.store, e.sku, e.occurred_at DESC
)
SELECT t.store, t.sku, w.missing_since, w.published_status, left(w.unpublished_reasons, 200),
       d.at, left(coalesce(d.reason, e.reason), 200), e.at, e.source
FROM t
LEFT JOIN catalog.walmart_items w ON w.store = t.store AND w.sku = t.sku
LEFT JOIN d ON d.store = t.store AND d.sku = t.sku
LEFT JOIN e ON e.store = t.store AND e.sku = t.sku
"""

_SQL_SEEN = """
SELECT store, extract(epoch FROM now() - max(last_seen_at)) / 3600, count(*)
FROM catalog.walmart_items
WHERE store = ANY(%(stores)s::text[]) AND missing_since IS NULL GROUP BY store
"""

# 只补一家店的那种跑(-p store=)不算:别的店的订单还是旧的
_SQL_LAST_ORDER_SYNC = """
SELECT extract(epoch FROM now() - max(finished_at)) / 3600 FROM ops.runs
WHERE workflow = 'order_sync' AND status = 'success' AND params ->> 'store' IS NULL
"""


def load(conn, stores: list[str], win: dict, now: bool = False) -> dict:
    """输入:连接 + 店名 + `alloc_survey.sales_window()` 产物 + 是不是正式跑 → 输出:原始行(只取数,不判断)。"""
    p = {**win, "stores": stores, "until": "infinity" if now else win["as_of"]}
    with conn.cursor() as cur:
        def rows(sql, args=p):
            cur.execute(sql, args)
            return cur.fetchall()

        out = {"items": rows(_SQL_ITEMS), "gaps": rows(_SQL_GAPS), "orders": rows(_SQL_ORDERS),
               "kpi": [(s, d, kpi.store_activity(status) == "inactive" or bool(empty))
                       for s, d, status, empty in rows(_SQL_KPI)],
               "returns": rows(_SQL_RETURNS), "queued": rows(_SQL_QUEUED),
               "seen": {s: (hours, n) for s, hours, n in rows(_SQL_SEEN)}, "stale": set(store_absence.stale_stores(conn)),
               "order_sync": rows(_SQL_LAST_ORDER_SYNC, None)[0][0],
               "upc_free": upc_pool.pool_stats(conn).get("", 0), "snaps": [], "oos": []}
        online, day = {(i[0], i[1]) for i in out["items"] if i[6]}, date.fromisoformat(win["day"])
        lost = sorted({(o[0], o[1]) for o in out["orders"]
                       if o[0] in set(stores) and (day - _day(o[3])).days <= LOST_DAYS} - online)
        out["lost"] = rows(_SQL_LOST, {**p, "ls": [s for s, _ in lost], "lk": [k for _, k in lost]})
        asins = sorted({a for a in (sku_asin.pick_asin(i[2], i[1]) for i in out["items"]) if a}
                       | {o[2] for o in out["orders"] if o[2]})
        for i in range(0, len(asins), _CHUNK):
            out["snaps"] += rows(_SQL_SNAPSHOT, (asins[i:i + _CHUNK],))
        dry = [s[0] for s in out["snaps"] if no_stock(s[2], s[3])]
        for i in range(0, len(dry), _CHUNK):
            out["oos"] += rows(_SQL_OOS, {**win, "asins": dry[i:i + _CHUNK]})
    return out


def no_stock(state, count) -> bool:
    """输入:一次采集的库存状态与库存数 → 输出:是不是**确定**缺货(没采到不算)。"""
    return bool(order_audit.stock_block(stock_state=state)) or (state != "in_stock" and count == 0)


def parse_rank(text) -> tuple[int | None, str | None]:
    """输入:采集的排名原文(`#16,324 in Kitchen & Dining #341 in Food Container Sets`)
    → 输出:(大类排名, 大类名);没采到返回 (None, None)。取第一段,后面的是小类。"""
    m = re.search(r"([0-9][0-9,]*)\s+in\s+([^(#|;\n]+)", str(text or ""))
    if not m:
        return None, None
    return int(m.group(1).replace(",", "")), m.group(2).strip()


def _day(ts) -> date:
    """窗口右端是 UTC 零点(`sales_window`),日子一律按 UTC 切,与会话时区无关。"""
    if hasattr(ts, "tzinfo") and ts.tzinfo:
        ts = ts.astimezone(timezone.utc)
    return ts.date() if hasattr(ts, "date") else ts


def _opened(raw: dict) -> dict[str, date]:
    """输入:`load()` 产物 → 输出:{店: 第一款上架的日子}。"""
    out: dict[str, date] = {}
    for i in raw["items"]:
        out[i[0]] = min(out.get(i[0], date.max), _day(i[5]))
    return out


def stop_days(raw: dict, as_of: date, days: int = SOLD_DAYS) -> dict[str, set]:
    """输入:`load()` 产物 + 截止日 → 输出:{店: 近 N 天整店停售的日子}。

    日报状态不是 ACTIVE(空 = 没拿到,不算)或在线 0 款的日子,加上**别的店有日报、本店连续 `SILENT_RUN`
    份以上没有,这几天又一单都没有**的日子(店停了,日报也取不到)。零星缺的、本店第一份日报以前的都不算;
    第一款上架以前(含当天)在线 0 款是还没开始卖,不是停售。
    """
    known, sold = defaultdict(dict), {(o[0], _day(o[3])) for o in raw["orders"]}
    for store, d, stopped in raw["kpi"]:
        if d < as_of:
            known[store][d] = stopped
    ran = sorted({d for seen in known.values() for d in seen})        # 日报跑过的日子
    first, opened, out = as_of - timedelta(days=days), _opened(raw), {}
    for store, seen in known.items():
        off, run = {d for d, stopped in seen.items() if stopped}, []
        for d in [x for x in ran if x > min(seen)] + [None]:
            if d is not None and d not in seen:
                run.append(d)
                continue
            if len(run) >= SILENT_RUN and not any((store, x) in sold for x in run):
                off.update(run)
            run = []
        since = max(first - timedelta(days=1), opened.get(store, as_of))
        out[store] = {d for d in off if d > since}
    return {store: off for store, off in out.items() if off}


def build(raw: dict, as_of: date, now: bool = False) -> list[dict]:
    """输入:`load()` 产物 + 站在哪一天 + 是不是正式跑 → 输出:`listing_value` 要的行
    (在架的 + 之前 60 天离开货架的)。

    比 `listing_value` 多几个键:`title` 标题、`bsr` 最新排名、`scraped` 最新采集日。窗口都是
    [那天 − N 天, 那天)。回测时那天以后上架的、成交的、下架的都当不知道;正式跑(`now`)在不在架按此刻,
    今天卖出的也算「卖过」。查不到哪天离开货架的不在里面(`confirm()` 报数)。
    """
    snaps, stops = {s[0]: s for s in raw["snaps"]}, stop_days(raw, as_of)
    lines, sold, away = defaultdict(list), Counter(), defaultdict(list)
    for store, sku, asin, at, amount in raw["orders"]:
        n = (as_of - _day(at)).days
        if 1 <= n <= SOLD_DAYS:
            lines[store, sku].append((n, amount))
        if n <= SOLD_DAYS and (n >= 1 or now):
            sold[asin or (store, sku)] += 1
    for store, sku, off_at, back_at in raw["gaps"]:
        if _day(off_at) < min(_day(back_at), as_of):
            away[store, sku].append((_day(off_at), _day(back_at)))

    out = []
    for store, sku, key, title, price, listed_at, on_now, off_at in raw["items"]:
        asin, start, gone = sku_asin.pick_asin(key, sku), _day(listed_at), away.get((store, sku), ())
        here = now and on_now
        online = here if now else on_now or _day(off_at) >= as_of
        end = as_of if online else min(_day(off_at), as_of)
        for x, y in gone:                                   # 那天正好在中途下架的那一段里
            if x < as_of <= y and not here:
                online, end = False, min(end, x)
        if (start >= as_of and not here) or (as_of - end).days > GONE_DAYS:
            continue
        off = stops.get(store, ())

        def sellable(days, start=start, end=end, off=off, gone=gone):
            a = max(start, as_of - timedelta(days=days))
            lost = {d for d in off if a <= d < end}
            for x, y in gone:
                lost.update(x + timedelta(days=i) for i in range((y - x).days) if a <= x + timedelta(days=i) < end)
            return max((end - a).days, 0) - len(lost)

        got, snap = lines.get((store, sku), ()), snaps.get(asin)
        rank, cat = parse_rank(snap[5]) if snap else (None, None)
        age = (as_of - start).days
        out.append({
            "store": store, "sku": sku, "asin": asin, "title": title or "", "online": online,
            "cat": cat, "bsr": rank, "price": price, "cost": snap[1] if snap else None,
            "scraped": _day(snap[4]) if snap else None, "listed": start, "age": age,
            "sell_days": sellable(age), "quiet": sellable(SOLD_DAYS), "d60": sellable(60), "d30": sellable(30),
            "o60": sum(n <= 60 for n, _ in got), "gmv60": sum(m for n, m in got if n <= 60),
            "o30": sum(n <= 30 for n, _ in got), "gmv30": sum(m for n, m in got if n <= 30),
            "o_prev": sum(n > 30 for n, _ in got), "sold": sold[asin] + sold[store, sku],
        })
    return out


def backtest(raw: dict, as_of: date, below: float = lv.BELOW) -> tuple[lv.Check, list[date]]:
    """输入:`load()` 产物 + 截止日 + 低产门槛 → 输出:(自检结果, 用上的那几天)。

    分别站在 30 / 60 / 90 天以前,只用当时知道的数据把整套规则跑一遍,看之后 30 天。
    那时候还没有订单、或在架太少跑不起来的那一次跳过。
    """
    check, used = lv.Check(), []
    for back in REPLAY_DAYS:
        then = as_of - timedelta(days=back)
        past = build(raw, then)
        if len(past) < lv.CAT_MIN:
            continue
        try:
            check.months += lv.replay(past, build(raw, then + timedelta(days=30)), below)
        except ValueError:                          # 那 60 天里一单都没有,产出表算不出来
            continue
        used.append(then)
    return check, used


def return_verdict(sold: int, returned: int) -> str:
    """输入:成熟销量 + 实物退货件数 → 输出:高退货 / 观察(件数不够,不判)/ 正常。

    判高退货只有这一处:本文件的下架、标准选品技能 D1 与 F1 的入选都调它。
    """
    if sold < RETURN_MIN_QTY:
        return "观察"
    return RETURNS if returned / sold > RETURN_MAX_RATE else "正常"


def fixed_rules(raw: dict) -> tuple[dict, dict]:
    """输入:`load()` 产物 → 输出:({ASIN: 断货依据}, {ASIN: 高退货依据})。两条都是既有规则。"""
    oos = {a: f"连续缺货 {d} 个采集日,跨度 {s} 天,最新仍缺货"
           for a, d, s in raw["oos"] if d >= OOS_DAYS and s >= OOS_SPAN}
    bad = {a: f"成熟销量 {n} 件,实物退货 {r} 件,退货率 {r / n:.0%}"
           for a, n, r in raw["returns"] if return_verdict(n, r) == RETURNS}
    return oos, bad


def refill(table: list[dict]):
    """输入:`货位产出表.csv` 的行 → 输出:函数 (排名原文, 采购价) → (补货方向, 每货位月销售额)。

    候选款还没上架,只能按类目和采购价找它落在哪一格。表里没有这个类目的看「其他类目」,这个类目里没有这个
    价带的看「整个类目」那一行;类目或采购价没采到的,方向是「数据太少」。标准选品技能分货、排先后都调它。
    """
    cells = {(r["亚马逊类目"], r["采购价(美元)"]): (r["补货方向"], float(r["每货位月销售额(美元)"])) for r in table}

    def look(rank_text, cost) -> tuple[str, float]:
        cat, whole = parse_rank(rank_text)[1], "整个类目"
        if cat is None or cost is None:
            return lv.THIN, 0.0
        cat = cat if (cat, whole) in cells else lv.OTHER
        return cells.get((cat, lv.price_band(cost))) or cells.get((cat, whole), (lv.THIN, 0.0))
    return look


# ── 数据确认 ────────────────────────────────────────────────────────────────

MAX_STALE_H = 36          # 目录、订单最近一次同步距现在不超过这么多小时
MIN_KPI_DAYS = 25         # 近 30 天至少这么多天有日报,停售天数才算得准(开店不满 30 天的按比例)
MAX_LOST = 0.20           # 近 60 天卖过、已不在架的款里,查不到哪天离开的比例
FRESH_DAYS, MIN_FRESH = 14, 0.80      # 在架款里近 14 天有有效采集的比例
MIN_FILLED = 0.85         # 在架款里类目、采购价、售价都齐的比例


def confirm(raw: dict, rows: list[dict], stores: list[str], as_of: date) -> tuple[list[tuple], set, bool]:
    """输入:`load()` 产物 + `build()` 的行 + 店名 → 输出:
    ([(检查, 结果, 通过线, 状态, 不过的影响)], 目录过期的店, 订单数据能不能用)。

    只有两种不过会挡下架:目录过期的店本周不判低产;订单没同步的话全部店都不判。
    其余是提示,影响的是数字准不准,不影响能不能用。目录过期 = 这一轮没跟上别的店
    (`store_absence.stale_stores`),或者所有店都太久没同步;一款都还没上架的店没有目录可过期。
    """
    names = lambda xs: "、".join(sorted(xs)) or "没有"      # noqa: E731
    mark = lambda ok, bad="提示": "通过" if ok else bad      # noqa: E731
    newest = min((hours for hours, _n in raw["seen"].values()), default=math.inf)
    stale = set(stores) & raw["stale"] if newest <= MAX_STALE_H else set(stores)
    sync = raw["order_sync"]
    orders_ok = sync is not None and sync <= MAX_STALE_H
    days = Counter(s for s, d, _x in raw["kpi"] if as_of - timedelta(days=30) <= d < as_of)
    opened = _opened(raw)
    thin = {s for s in stores
            if days[s] < MIN_KPI_DAYS * min((as_of - opened.get(s, as_of)).days, 30) / 30}
    stops, told = stop_days(raw, as_of, 60), {(s, d) for s, d, _x in raw["kpi"]}
    guess = sum((s, d) not in told for s, off in stops.items() for d in off)
    known = {(i[0], i[1]) for i in raw["items"]}
    online = {(i[0], i[1]) for i in raw["items"] if i[6]}
    gone = {(o[0], o[1]) for o in raw["orders"]
            if o[0] in set(stores) and 1 <= (as_of - _day(o[3])).days <= 60} - online
    lost = len(gone - known)
    back = len({(g[0], g[1]) for g in raw["gaps"] if _day(g[2]) < as_of and (as_of - _day(g[3])).days < 60} & online)
    live = [r for r in rows if r["online"]]
    share = lambda f: sum(map(f, live)) / len(live) if live else 0.0      # noqa: E731
    fresh = share(lambda r: r["scraped"] is not None and (as_of - r["scraped"]).days <= FRESH_DAYS)
    filled = share(lambda r: None not in (r["cat"], r["cost"], r["price"]))
    return [
        ("目录同步", f"过期的店:{names(stale)}", f"跟上最近一轮,且在 {MAX_STALE_H} 小时内", mark(not stale, "不通过"),
         "这些店本周不判低产,先跑 catalog_sync"),
        ("订单同步", "没有成功记录" if sync is None else f"{sync:.0f} 小时前", f"{MAX_STALE_H} 小时内",
         mark(orders_ok, "不通过"), "全部店本周不判低产,先跑 order_sync"),
        ("日报覆盖", f"近 30 天不足 {MIN_KPI_DAYS} 天的店:{names(thin)}", f"每店 {MIN_KPI_DAYS} 天以上(新店按比例)",
         mark(not thin), "这些店的停售天数可能不准"),
        ("整店停售", ("、".join(f"{s} {len(x)} 天" for s, x in sorted(stops.items(), key=lambda x: -len(x[1]))) or "没有")
         + (f"(其中 {guess} 天没有日报也没有订单,按停售算)" if guess else ""),
         "近 60 天没有", mark(not stops), "已从可卖天数里扣掉;先查停售原因"),
        ("离开货架的日子", f"近 60 天卖过、现在不在架的 {len(gone):,} 款里,{lost:,} 款查不到哪天离开;"
         f"中途下过架又回来的 {back:,} 款,那些日子没算可卖",
         f"查不到的不超过 {MAX_LOST:.0%}", mark(lost <= MAX_LOST * len(gone)),
         "查不到的没算进产出表,卖得快、掉得也快的类目会被低估;也没进回测,低产款的实测额会偏低几个百分点"),
        ("采集新鲜", f"{fresh:.0%} 的在架款近 {FRESH_DAYS} 天采到过", f"{MIN_FRESH:.0%} 以上", mark(fresh >= MIN_FRESH),
         "断货判定和价格会偏旧"),
        ("字段齐全", f"{filled:.0%} 的在架款类目、采购价、售价都有", f"{MIN_FILLED:.0%} 以上",
         mark(filled >= MIN_FILLED), "缺字段的款本周不判"),
    ], stale, orders_ok


# ── 逐店计量(喂给 listing_value.diagnose)──────────────────────────────────

def openings(raw: dict, live: list[dict], cfg: dict) -> dict[str, int]:
    """输入:取数产物 + 在架行 + {店: {cap, by_dir}} → 输出:{店: 还空着几个货位}。

    有效目标来自「商品上限」的店(`by_dir`)按目录总数算:沃尔玛把不可售的款也算在这个上限里。
    """
    online = Counter(r["store"] for r in live)
    return {s: max(int(c["cap"]) - (raw["seen"].get(s, (0, 0))[1] if c["by_dir"] else online[s]), 0)
            for s, c in cfg.items()}


def measure(raw: dict, rows: list[dict], table, cfg: dict, as_of: date) -> tuple[dict, float]:
    """输入:取数产物 + 行 + 产出表 + {店: {gmv, cap, by_dir}} → 输出:({店: 诊断要的计量}, 全公司每货位月销售额)。

    销售额按店算,货位数按近 30 天每款真正可卖的天数加起来,两边都含已经不在架的款;
    `online` 是现在在架的款数,只用来显示。
    """
    money, square, online = Counter(), Counter(), Counter()
    slots, young, priced, worth = Counter(), Counter(), Counter(), Counter()
    for store, _sku, _asin, at, amount in raw["orders"]:
        if 1 <= (as_of - _day(at)).days <= 30:
            money[store] += amount
            square[store] += amount * amount
    for r in rows:
        s, mon = r["store"], r["d30"] / 30
        online[s] += r["online"]
        slots[s] += mon
        young[s] += mon if r["age"] < lv.SETTLE_AGE else 0.0
        if r["price"] is not None:
            priced[s] += mon
            worth[s] += table.orders(r) * r["price"] * mon
    sales, total, all_priced = sum(money[s] for s in cfg), sum(slots[s] for s in cfg), sum(priced.values())
    avg = sales / total if total else 0.0
    mean = sum(worth.values()) / all_priced if all_priced else 0.0
    ticket = sum(square[s] for s in cfg) / sales if sales else 0.0        # 一单大约多少钱,大单占得重
    stops, out = stop_days(raw, as_of, 30), {}
    for s, c in cfg.items():
        mix = worth[s] / priced[s] / mean if priced[s] and mean else 0.0
        hope = avg * slots[s] * mix                                       # 店铺系数是 1 的话该卖多少
        full = raw["seen"].get(s, (0, 0))[1] >= lv.WEAK * c["cap"]
        out[s] = {"target": c["gmv"], "cap": c["cap"], "online": online[s], "slots": slots[s], "gmv30": money[s],
                  "sell30": 30 - len(stops.get(s, ())), "mix": mix, "spread": (ticket / hope) ** 0.5 if hope else 1.0,
                  "young": young[s] / slots[s] if slots[s] else 0.0, "blocked": c["by_dir"] and full}
    return out, avg


# ── 处置:从上往下,命中第一条就停 ─────────────────────────────────────────

QUEUED, OOS, RETURNS, WAIT, CONTROL = "已排队", "断货", "高退货", "等名额", "对照"
#: 这些处置进本周下架计划
REMOVE = (QUEUED, OOS, RETURNS, lv.LOW)
#: 每店每周按在架数的这个比例备选低产款。它不是删除比例上限,是一周的计划最多列这么多:真正下多少,
#: 看本周有多少高产款是空位放不下的(标准选品技能 J5)。那样的货比备选还多,就用 `-p share=` 调大
SWAP_SHARE = 0.05


def arrange(rows: list[dict], queued: dict, oos: dict, returns: dict, limits: dict, opens: dict,
            stale=(), share: float = SWAP_SHARE) -> None:
    """输入:判完产出的在架行 + 已排队 {(店, SKU): (依据, 动作)} + 断货 / 高退货 {ASIN: 依据}
    + {店: {retire, list}}(每日下架额度、每日上架额度)+ `openings()` 产物
    → 输出:无,每行写回 `act`、`why` 与 `do`(停用 / 删除)。

    低产款按预计额从低到高占备选名额,名额外的标「等名额」。名额取三个数里最小的:在架数 × `share`;
    一周下架额度减前三类;一周上架额度减现有空位、再减前三类 —— 上架额度先够填空位,才谈换货。
    每 `listing_value.HOLD_OUT` 款随机留一款作对照(由 SKU 定,每周都一样)。
    """
    used, live, low = Counter(), Counter(), defaultdict(list)
    for r in rows:
        key, r["do"] = (r["store"], r["sku"]), "删除"
        live[r["store"]] += 1
        hit = next(((act, d[r["asin"]]) for act, d in ((OOS, oos), (RETURNS, returns)) if r["asin"] in d), None)
        if key in queued:
            r["act"], (r["why"], r["do"]) = QUEUED, queued[key]
            used[r["store"]] += 1
        elif hit:
            r["act"], r["why"] = hit
            used[r["store"]] += 1
        elif r["verdict"] != lv.LOW:
            r["act"] = r["verdict"]
        elif r["store"] in stale:
            r["act"], r["why"] = lv.WATCH, "预计产出偏低,但本店目录不是最新的,先不动"
        elif lv.held_out(r):
            r["act"] = CONTROL
        else:
            low[r["store"]].append(r)
    for store, xs in low.items():
        c = limits[store]
        room = min(7 * c["retire"], 7 * c["list"] - opens[store]) - used[store]
        room = min(room, math.ceil(share * live[store]))
        xs.sort(key=lambda r: (r["ratio"], r["sku"]))
        for i, r in enumerate(xs):
            r["act"] = lv.LOW if i < room else WAIT


def lost_items(raw: dict, rows: list[dict], as_of: date) -> list[dict]:
    """输入:取数产物 + 行 → 输出:近 90 天(`LOST_DAYS`)卖过、现在不在架的(店, SKU),按销售额从高到低。

    `who` 是谁下的:系统删除链(有处置记录)/ 删除表 / 沃尔玛下架 / 没有删除记录;
    `stock_ok` 要近 `FRESH_DAYS` 天采到过才算数:一两个月前的「有货」说明不了现在;
    `elsewhere` 是这个 ASIN 现在还在哪家店在架(我们自己的店,不用再找回)。
    """
    snaps = {s[0]: s for s in raw["snaps"]}
    where = defaultdict(set)
    for r in rows:
        if r["online"] and r["asin"]:
            where[r["asin"]].add(r["store"])
    sold = defaultdict(lambda: [0, 0.0, None, None])
    for store, sku, asin, at, amount in raw["orders"]:
        if (as_of - _day(at)).days > LOST_DAYS:
            continue
        s = sold[store, sku]
        s[0] += 1
        s[1] += amount
        s[2] = max(s[2] or _day(at), _day(at))
        s[3] = s[3] or asin or sku_asin.pick_asin(None, sku)
    out = []
    for store, sku, missing, status, unpub, d_at, d_why, e_at, e_src in raw["lost"]:
        n, money, last, asin = sold[store, sku]
        if d_at:
            who, why, at = "系统删除链", d_why, d_at
        elif e_at:
            who, why, at = "删除表" if e_src == "product_clear" else e_src, d_why, e_at
        elif missing is None and status is not None:
            who, why, at = "沃尔玛下架", unpub or status, None
        else:
            who, why, at = "没有删除记录", "", missing
        snap = snaps.get(asin)
        fresh = bool(snap) and (as_of - _day(snap[4])).days <= FRESH_DAYS
        out.append({"store": store, "sku": sku, "asin": asin, "orders": n, "money": round(money, 2),
                    "last": last, "who": who, "why": why or "", "at": _day(at) if at else None,
                    "stock_ok": fresh and not no_stock(snap[2], snap[3]),
                    "elsewhere": "、".join(sorted(where.get(asin, ())))})
    out.sort(key=lambda x: (-x["money"], x["store"], x["sku"]))
    return out


#: 节日款:标题认得出是哪个节日,而今天不在它的销售期里(月日区间,首尾都算)
HOLIDAYS = (
    ("圣诞", r"christmas|xmas|santa claus|advent calendar|nativity|\bgrinch\b", (9, 1), (12, 20)),
    ("万圣节", r"halloween|trick or treat|jack.o.lantern", (8, 1), (10, 28)),
    ("感恩节", r"thanksgiving", (9, 15), (11, 24)),
    ("情人节", r"valentine", (12, 26), (2, 12)),
    ("圣帕特里克节", r"st\.? patrick|shamrock", (1, 15), (3, 15)),
    ("复活节", r"\beaster\b", (1, 20), (4, 10)),
    ("独立日", r"4th of july|fourth of july|independence day", (4, 15), (7, 2)),
)


def off_season(title: str, today: date) -> str | None:
    """输入:标题 + 日期 → 输出:已过季(或还没到季)的节日名;不是节日款、或正在季内返回 None。

    一个标题同时写了几个节日(「万圣节/圣诞通用」)的,只要有一个在季内就不算过季。
    """
    t, md, hit = title.lower(), (today.month, today.day), None
    for name, pattern, a, b in HOLIDAYS:
        if re.search(pattern, t):
            if (a <= md <= b) if a <= b else (md >= a or md <= b):
                return None
            hit = hit or name
    return hit
