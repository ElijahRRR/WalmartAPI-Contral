"""店铺数据分析与下架计划的取数、归并、回测与处置(只读)。

输入→输出:连接 + 时间窗 → 每个在架款一行(身份、价格、可卖天数、各窗口单数),数据确认、逐月回测、
逐店计量、手里的高产货、在架款的处置(断货、高退货、过季、流量不好)和「卖过但已不在架」清单
(谁下的、哪天下的、分配现在能不能重新上;店铺停了、本周没参与的店里卖过的款也在里面)。
补什么货划算的纯函数在 `services/listing_value`,什么算过季(连同季节日历)在 `services/season`,浏览量从 `services/item_traffic`
来;口径的理由与验证数据见 `docs/store_review.md`。

消费方是 `workflows/store_review`。「什么算高产货」(`ahead`)和「候选落在哪一格」(`refill`)另有
`workflows/alloc_plan` 的 `-p yield_csv=` 与标准选品技能在用,别处不许再写一份。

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
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone

from registry import resources
from services import alloc_engine, alloc_survey, brand_key, claims, error_taxonomy, kpi, listing_value as lv
from services import item_traffic, order_audit, product_events as pe, product_pool, product_score, season, sku_asin
from services import store_absence, upc_pool, walmart_catalog

_CHUNK = 5000
TZ = "Asia/Shanghai"

#: 卖没卖过看这么多天的订单;离开货架不到这么多天的款还算进产出表
SOLD_DAYS, GONE_DAYS = 180, 60
#: 自检分别站在这么多天以前跑一遍,看之后 30 天
REPLAY_DAYS = (30, 60, 90)
#: 近这么多天卖过、现在不在架的进找回清单
LOST_DAYS = 90
#: 找回清单「谁下的」里的三种:目录行还在、我们没有删除记录的算沃尔玛下架;其中原因只写着结束日期已过的另起一类
#: (卖出以后一两天就被改了结束日期,本系统的删除和停用记录里都没有,谁改的还没查清);店铺或支付状态不正常、本周没参与的店里卖过的款
BY_WALMART, ENDED, STORE_OFF = "沃尔玛下架", "结束日期已过", "店铺停了"
#: 「店铺停了」的款里还挂在那家店的(目录行在、状态是在售):没被下架,原因后面写上这一句,下架日期空着
STILL_ON = "这一款在店里还挂着,没被下架"
#: 我们自己下的,「谁下的」按提交它的流程写:事件账本记的是流程的英文名,给人看要换成话(第三种 = 原来的码被沃尔玛锁了,
#: 系统退掉它、换一个码重新上);表里没有的流程写 `BY_OTHER`,不把英文名写进清单
BY_FLOW = {"product_clear": "删除表", "problem_product_cleanup": "系统删除链", "sku_locked_heal": "系统换码重上(原码被锁)"}
BY_OTHER = "系统的其他流程"
#: 找回清单「采购现在有货」三种:近 `FRESH_DAYS` 天采到过才说得上有货没货,更早的、没采到过的都算采集过期
IN_STOCK, NO_STOCK, STALE = "有货", "没货", "采集过期"
#: 近 30 天卖过的款,现在不在架的超过这个比例就在数据确认里提示(第一次真跑量到四成上下)
MAX_SOLD_GONE = 0.20
#: 一家店在架款里有库存的占比不到全公司的这么多倍就点名(第一次真跑全公司八成五,有两家店只有三成半、六成,模型一句没提);
#: 突然没单的店,日报里有库存的款数掉到原来的这么多倍以下,也写进那句话
LOW_STOCK = 0.85
#: 流量不好 = 近 60 天浏览不超过这么多次。近 60 天真正可卖不到 `SEEN_DAYS` 天的不判:店停着,没人看不赖货;
#: 沃尔玛库存是 0、又不是系统清的,或者扣掉库存是 0 的日子就不到这么多天的也不判(`_bare`)
POOR_VIEWS, SEEN_DAYS = 0, 45
#: 维护链把库存清零的原因码(`maintenance_intents.classify`、`store_limits.stock_for`)写给人看是什么;不在里面的多半是亚马逊缺货或不可售
ZEROED = {"lead_days": "配送超过本店上限", "below_min": "亚马逊只剩几件", "no_count": "亚马逊库存数没采到",
          "used_offer": "只剩二手或翻新的", "channel_mismatch": "配送渠道和本店不符"}
ZEROED_BY = "亚马逊缺货、不可售等"
#: 本店连续这么多天没有日报、这几天又一单都没有 → 按停售算(店停了,日报也取不到)
SILENT_RUN = 3
#: 在线的款里有库存的不到这个比例 → 库存清零,按停售算(限额表「库存特殊要求」填 0 就是这样;平常都在九成以上)
DRY_SHARE = 0.1
#: 日报的前台销售状态是不可售、沃尔玛报的单数是 0、前一份或后一份日报也是不可售 → 前台不可售,按停售算。
#: 要连着两份:单量小的店平常一天也就不到一单,单看一天 0 单会把一次读错的状态也扣掉
FRONT_OFF = "前台不可售"
#: 最近几天一单都没有,而照别的店的走势该有这么多单 → 突然没单(单看一家店,碰巧这样的约百分之一;18 家一起看,大约六次里有一次会点到一家正常的店)
SILENT_ORDERS = 5
#: 为了能站在最早的那一天,订单与日报、离开货架的款各要多取这么远
_ORDER_BACK, _GONE_BACK = SOLD_DAYS + max(REPLAY_DAYS), GONE_DAYS + max(REPLAY_DAYS)

#: 近这么多天采到过才算新
FRESH_DAYS = 14
#: 连续缺货(所有者既有规则):至少这么多个采集日、首尾跨度满这么多天、最新一次仍缺货
OOS_DAYS, OOS_SPAN = 3, 7
#: 「最新一次」要在近这么多天内采到,才说得上「仍缺货」(与自动删除链 `maintenance_intents._SQL_LONG_OOS` 同一条)
OOS_SEEN_DAYS = 3
#: 高退货(所有者既有规则):成熟销量满这么多件才判,退货率超过这个比例算高
RETURN_MIN_QTY, RETURN_MAX_RATE = 10, 0.30

#: 在架款的处置,从上往下命中第一条就停(`arrange`);哪条都没命中的是 `listing_value` 的卖过 / 观察 / 保留。
#: 过季、流量不好的下架原因也写这两个词,删除表和事件账本照抄,回头按它认(流量不好 `_SQL_TRIED`,过季 `season._gone`)
QUEUED, OOS, RETURNS, SEASON, UNSEEN, WAIT = "已排队", "断货", "高退货", season.NAME, "流量不好", "排到下周"
#: 这些处置进本周下架计划
REMOVE = (QUEUED, OOS, RETURNS, SEASON, UNSEEN)
#: 实际上架得有多快,看近这么多个整周(从截止日往回,七天一段;`pace`)。只给摘要「补货的三个数」看,不决定下多少
PACE_WEEKS = 8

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
# 右端 `until`:正式跑取到此刻(今天刚卖出的也算卖过),钉住截止日的只取到那一天。下面的采集、已排队同理
_SQL_ORDERS = f"""
SELECT o.store, coalesce(a.sku, o.sku) AS sku, o.asin, o.order_date,
       coalesce(o.product_amount, 0)::float8 AS amount, coalesce(o.po_id, o.order_line_id) AS po
FROM orders.order_lines o
LEFT JOIN catalog.sku_aliases a ON a.store = o.store AND a.alias_sku = o.sku
     AND EXISTS (SELECT 1 FROM catalog.walmart_items n WHERE n.store = a.store AND n.sku = a.sku)
WHERE o.order_date >= %(as_of)s::timestamptz - interval '{_ORDER_BACK} days'
  AND o.order_date <  %(until)s::timestamptz
  AND coalesce(o.sale_status, '') <> 'Cancelled'
"""

# 库存清零的那几天货还在架、店铺状态也正常,只是买不了。以前读到过库存的店才算:从没读到过的,日报也写 0。
# 前台不可售(`FRONT_OFF`)同理:店铺状态、在线数、库存都正常,前台却下不了单;单数没拿到的那天不算
_SQL_KPI = f"""
SELECT store, data_date, store_status,
       CASE WHEN items_online = 0 THEN '没有在架的款'
            WHEN items_in_stock < {DRY_SHARE} * items_online
                 AND bool_or(items_in_stock > 0 AND items_in_stock >= {DRY_SHARE} * items_online)
                     OVER (PARTITION BY store ORDER BY data_date) THEN '库存清零'
            WHEN sales_status = '{kpi.NOT_SELLING}' AND orders_count = 0
                 AND '{kpi.NOT_SELLING}' IN (lag(sales_status) OVER (PARTITION BY store ORDER BY data_date),
                                             lead(sales_status) OVER (PARTITION BY store ORDER BY data_date))
                 THEN '{FRONT_OFF}' ELSE '' END,
       orders_count, sales_status, items_in_stock, otd_rate::float8, cancel_rate::float8, refund_rate::float8
FROM ops.store_kpi_daily
WHERE store = ANY(%(stores)s::text[])
  AND data_date >= (%(as_of)s::timestamptz - interval '{_ORDER_BACK} days')::date
  AND data_date <  %(as_of)s::timestamptz::date
ORDER BY data_date
"""

# 直接读 catalog.snapshots 从最新往回摸(理由见 alloc_survey._SQL_META)
_SQL_SNAPSHOT = f"""
SELECT t.asin, s.price::float8, s.stock_state, s.stock_count, s.scraped_at, s.rank_text
FROM unnest(%(asins)s::text[]) AS t(asin)
JOIN LATERAL (
    SELECT price, stock_state, stock_count, scraped_at, raw ->> '{resources.AMZ_RANK_KEY}' AS rank_text
    FROM catalog.snapshots
    WHERE marketplace = 'US' AND asin = t.asin AND {season.VALID} AND scraped_at < %(until)s::timestamptz
    ORDER BY scraped_at DESC LIMIT 1
) s ON true
"""

# 只对"最新一次缺货、而且是近几天采到的"ASIN 跑:最后一次有货之后,连续缺货了几个采集日、跨度几天
_SQL_OOS = f"""
WITH s AS (
    SELECT asin, scraped_at, (scraped_at AT TIME ZONE '{TZ}')::date AS d,
           {season.IN_STOCK} AS has_stock,
           coalesce(stock_state = 'out_of_stock' OR stock_count = 0, false) AS no_stock
    FROM catalog.snapshots
    WHERE marketplace = 'US' AND asin = ANY(%(asins)s::text[]) AND {season.VALID}
      AND scraped_at >= %(as_of)s::timestamptz - interval '60 days' AND scraped_at < %(until)s::timestamptz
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

# 正式跑看现在还挂着的;钉住截止日的看那天还没落定的(后来才落定的也算)。同一款删除、停用都有的取删除
_SQL_QUEUED = """
SELECT store, sku, coalesce(nullif(reason, ''), category, source),
       CASE action WHEN 'retire' THEN '停用' ELSE '删除' END
FROM ops.dispositions
WHERE action IN ('delete', 'retire') AND store = ANY(%(stores)s::text[])
  AND suggested_at < %(until)s::timestamptz
  AND CASE WHEN %(until)s::timestamptz = 'infinity' THEN status IN ('suggested', 'executing')
           ELSE settled_at IS NULL OR settled_at >= %(until)s::timestamptz END
ORDER BY action = 'delete', store, sku
"""

# 卖过但已不在架的:现在什么状态、我们删过没有、删的理由。没删成的不算:处置记录判了没生效的,
# 和提交以后又记了「没生效」「回执失败」的(自动删除链每执行一次,两边都会留一条)。
# 不可售原因取全文:认「结束日期已过」要逐句看(`_left`),截到 200 字的话后半句认不出来;写进清单时再截
_SQL_LOST = f"""
WITH t AS (SELECT * FROM unnest(%(ls)s::text[], %(lk)s::text[]) AS t(store, sku)),
d AS (
    SELECT DISTINCT ON (d.store, d.sku) d.store, d.sku, d.executed_at AS at,
           coalesce(nullif(d.reason, ''), d.category, d.source) AS reason
    FROM ops.dispositions d JOIN t ON t.store = d.store AND t.sku = d.sku
    WHERE d.action IN ('delete', 'retire') AND d.executed_at >= %(as_of)s::timestamptz - interval '120 days'
      AND d.status <> 'ineffective'
    ORDER BY d.store, d.sku, d.executed_at DESC
), e AS (
    SELECT DISTINCT ON (e.store, e.sku) e.store, e.sku, e.occurred_at AS at, e.source,
           e.detail ->> 'reason' AS reason
    FROM catalog.product_events e JOIN t ON t.store = e.store AND t.sku = e.sku
    WHERE e.event IN ('{pe.DELETE_SUBMITTED}', '{pe.RETIRE_SUBMITTED}')
      AND e.occurred_at >= %(as_of)s::timestamptz - interval '120 days'
      AND NOT EXISTS (SELECT 1 FROM catalog.product_events f
                      WHERE f.store = e.store AND f.sku = e.sku AND f.occurred_at >= e.occurred_at
                        AND f.event IN ('{pe.DELETE_NOT_EFFECTIVE}', '{pe.DELETE_FEED_FAILED}',
                                        '{pe.RETIRE_FEED_FAILED}'))
    ORDER BY e.store, e.sku, e.occurred_at DESC
)
SELECT t.store, t.sku, w.product_name, w.missing_since, w.published_status, w.unpublished_reasons,
       d.at, left(coalesce(d.reason, e.reason), 200), e.at, e.source
FROM t
LEFT JOIN catalog.walmart_items w ON w.store = t.store AND w.sku = t.sku
LEFT JOIN d ON d.store = t.store AND d.sku = t.sku
LEFT JOIN e ON e.store = t.store AND e.sku = t.sku
"""

# 目录里有哪几款(不可售的也算):商品上限按它数;归属店目录里已经有的派不了工(`alloc_push` 会拦),不算手里的货
_SQL_BOOK = """
SELECT w.store, w.sku, ls.source_key FROM catalog.walmart_items w
LEFT JOIN catalog.listing_sources ls ON ls.store = w.store AND ls.sku = w.sku AND ls.source_type = 'amz'
WHERE w.store = ANY(%(stores)s::text[]) AND w.missing_since IS NULL
"""

# 在架的款此刻的沃尔玛库存(没读到是 NULL,不当 0)。只有此刻的数。在架逐款的「沃尔玛库存」一列、数据确认里每家店
# 有库存的占多少(`_stocked`)、库存是 0 的不判流量(`_bare`),都从这一份来
_SQL_QTY = """
SELECT store, sku, avail_qty FROM catalog.walmart_items
WHERE store = ANY(%(stores)s::text[]) AND missing_since IS NULL AND published_status = 'PUBLISHED'
"""

# 近 60 天里沃尔玛库存是 0 的是哪几段日子,从维护链改库存的记录里数:改成 0 那一刻起,到下一次改那一刻止(还没改回来的到截止日);
# 改之前已经是 0、可是没留下什么时候变成 0 的,从再上一次改库存那一刻起,再上一次也没有就从窗口开头起。
# 为什么要数:店里一批货先放着不卖、后来再放开,放开那天库存已经不是 0 了,可是那 60 天里谁也买不了,只看此刻的库存会把它们当成
# 没人看的下掉。判了「没生效」的记录只信它改之前是多少,不信它改成了多少:放开卖的那一条常常因为目录三天没扫到、扫得太早被判
# 没生效,库存其实改了。配了维护仓库的店那个数只是那个仓的,没生效的整条不看。改过码的接着旧码的。不经维护链改的库存这里看不见。
# 钉住截止日的跑也看截止日以后的记录:拿来比的库存是此刻的,后来才放开的也要认得出
_SQL_EMPTY = """
WITH l AS (
    SELECT d.store, coalesce(a.sku, d.sku) AS sku, d.id, d.executed_at AS at, d.detail ->> 'old' = '0' AS was,
           d.detail ->> 'new' = '0' AND d.status <> 'ineffective' AS empty
    FROM ops.dispositions d LEFT JOIN catalog.sku_aliases a ON a.store = d.store AND a.alias_sku = d.sku
    WHERE d.action = 'inventory' AND d.store = ANY(%(stores)s::text[])
      AND d.executed_at >= %(as_of)s::timestamptz - interval '60 days'
      AND (d.status <> 'ineffective' OR d.detail ->> 'ship_node' IS NULL)
), s AS (
    SELECT store, sku, at, was, empty, lag(at) OVER w AS since, lag(empty) OVER w AS known,
           coalesce(lead(at) OVER w, %(as_of)s::timestamptz) AS till
    FROM l WINDOW w AS (PARTITION BY store, sku ORDER BY at, id)
)
SELECT store, sku, at, till FROM s WHERE empty AND till > at
UNION ALL
SELECT store, sku, coalesce(since, %(as_of)s::timestamptz - interval '60 days'), at FROM s WHERE was AND known IS NOT TRUE
"""

# 在架、此刻库存是 0 的款里,库存是维护链清零的:最近一次改库存的记录就是改成 0,为的是这款货卖不了(原因码)。整店清零
# (限额表「库存特殊要求」填 0)是所有者自己定的,不在里面;没有记录的也不在:那是别的地方设成 0 的。改成 0 判了没生效的照算:
# 此刻就是 0,它其实生效了。最近一次是要改回有货的(没提交成的也算)不在里面:系统正要卖它。原因码取 `sources` 里维护链此刻的
# 那一格:`category` 是头一次建议时的,后来换了原因也不改。改过码的接着旧码的(换码时库存照带,新码上没有记录)
_SQL_ZEROED = """
SELECT store, sku, code FROM (
    SELECT DISTINCT ON (w.store, w.sku) w.store, w.sku, d.detail ->> 'new' = '0' AS empty,
           coalesce(nullif(d.sources -> 'maint' ->> 'code', ''), nullif(d.category, ''), '?') AS code
    FROM ops.dispositions d
    LEFT JOIN catalog.sku_aliases a ON a.store = d.store AND a.alias_sku = d.sku
    JOIN catalog.walmart_items w ON w.store = d.store AND w.sku = coalesce(a.sku, d.sku)
    WHERE d.action = 'inventory' AND d.store = ANY(%(stores)s::text[]) AND d.status <> 'withdrawn'
      AND (d.status <> 'ineffective' OR d.detail ->> 'new' = '0')
      AND w.missing_since IS NULL AND w.avail_qty <= 0
    ORDER BY w.store, w.sku, coalesce(d.executed_at, d.suggested_at) DESC, d.id DESC
) x WHERE empty AND code <> 'stockzero'
"""

# 近 90 天按「流量不好」下过的:不满 90 天不再选回来(标准选品技能 D3),也不算手里的货
_SQL_TRIED = f"""
SELECT DISTINCT coalesce(asin, sku) FROM catalog.product_events
WHERE event IN ('{pe.DELETE_SUBMITTED}', '{pe.RETIRE_SUBMITTED}') AND starts_with(detail ->> 'reason', '{UNSEEN}')
  AND occurred_at >= %(as_of)s::timestamptz - interval '{LOST_DAYS} days'
"""

# 亚马逊标题与类目链:过季的「词」从它来。候选池(`product_pool`)拦过季看的也是它,两边不一样的话,刚当过季下掉的又会分出去
_SQL_GOODS = """
SELECT asin, title, browse_node_chain FROM catalog.products
WHERE marketplace = 'US' AND asin = ANY(%(asins)s::text[]) AND btrim(title) <> ''
"""

# 只补一家店的那种跑(-p store=)不算:别的店的订单还是旧的
_SQL_LAST_ORDER_SYNC = """
SELECT extract(epoch FROM now() - max(finished_at)) / 3600 FROM ops.runs
WHERE workflow = 'order_sync' AND status = 'success' AND params ->> 'store' IS NULL
"""


def load(conn, stores: list[str], selling, win: dict, now: bool = False, stopped: dict | None = None) -> dict:
    """输入:连接 + 参与的店 + 现在能卖的全部店(含规划外、有效目标 0 的)+ `alloc_survey.sales_window()` 产物
    + 是不是正式跑 + {店铺或支付状态不正常、本周没参与的店: 原因}(它们近 `LOST_DAYS` 天卖过的款也进找回清单)
    → 输出:原始行(只取数,不判断)。`tide` 是那一天能用的排名与退潮词,连同季节日历(`season.load`)。
    浏览量三样:`seen_to` 两份都齐的店看到哪一天(判流量不好只认它)、`views` 每款两格、`seen_days` 每家店两份各是哪天的
    (只到一份的店也在,没到的是 None)。`qty` = {(店, SKU): 在架款此刻的沃尔玛库存,没读到 = None};`empty` = 近 60 天里库存是 0 的
    日子 [(店, SKU, 从, 到)];`zeroed` = {(店, SKU): 原因码}:此刻库存是 0、是维护链因为卖不了清的。"""
    p = {**win, "stores": stores, "until": "infinity" if now else win["as_of"]}
    with conn.cursor() as cur:
        def rows(sql, args=p):
            cur.execute(sql, args)
            return cur.fetchall()

        days, book, qty = rows(_SQL_KPI), rows(_SQL_BOOK), {(s, k): n for s, k, n in rows(_SQL_QTY)}
        out = {"items": rows(_SQL_ITEMS), "gaps": rows(_SQL_GAPS), "orders": rows(_SQL_ORDERS),
               "kpi": [(s, d, f"店铺状态 {status}" if kpi.store_activity(status) == "inactive" else why)
                       for s, d, status, why, *_ in days],                                   # 第三项 = 为什么算停售,没停是空串
               "reported": {(s, d): (n, front or "") for s, d, _status, _why, n, front, *_ in days},      # 单数、前台销售状态
               "in_stock": {(s, d): k for s, d, _status, _why, _n, _front, k, *_ in days},           # 日报里有库存的款数
               "rates": {s: tuple(rates) for s, _d, _status, _why, _n, _front, _k, *rates in days},      # 日期靠后的盖掉靠前的
               "qty": qty, "empty": rows(_SQL_EMPTY), "zeroed": {(s, k): code for s, k, code in rows(_SQL_ZEROED)},
               "stocked": _stocked(qty), "stopped": dict(stopped or {}),
               "returns": rows(_SQL_RETURNS), "queued": rows(_SQL_QUEUED), "book": Counter(b[0] for b in book),
               "mine": {(s, sku_asin.pick_asin(key, sku)) for s, sku, key in book},
               "stale": set(store_absence.lagging_stores(conn, MAX_STALE_H)), "shelf": walmart_catalog.shelf(conn, selling),
               "order_sync": rows(_SQL_LAST_ORDER_SYNC, None)[0][0], "tried": {a for a, in rows(_SQL_TRIED)},
               "upc_free": upc_pool.pool_stats(conn).get("", 0), "snaps": [], "oos": [], "goods": {}}
        online, day = {(i[0], i[1]) for i in out["items"] if i[6]}, date.fromisoformat(win["day"])
        out["seen_to"], out["views"], out["seen_days"] = item_traffic.read(conn, stores, day)
        ours = set(stores) | set(out["stopped"])                      # 停了的店不取在架款:卖过的都进清单,不管还在不在架
        lost = sorted({(o[0], o[1]) for o in out["orders"] if o[0] in ours and (day - _day(o[3])).days <= LOST_DAYS} - online)
        out["lost"] = rows(_SQL_LOST, {**p, "ls": [s for s, _ in lost], "lk": [k for _, k in lost]})
        asins = sorted({a for a in (sku_asin.pick_asin(i[2], i[1]) for i in out["items"]) if a}
                       | {o[2] for o in out["orders"] if o[2]})
        for i in range(0, len(asins), _CHUNK):
            out["snaps"] += rows(_SQL_SNAPSHOT, {**p, "asins": asins[i:i + _CHUNK]})
            out["goods"].update({a: (title, chain) for a, title, chain in rows(_SQL_GOODS, {"asins": asins[i:i + _CHUNK]})})
        dry = [s[0] for s in out["snaps"] if no_stock(s[2], s[3]) and (day - _day(s[4])).days <= OOS_SEEN_DAYS]
        for i in range(0, len(dry), _CHUNK):
            out["oos"] += rows(_SQL_OOS, {**p, "asins": dry[i:i + _CHUNK]})
    out["tide"], lost = season.load(conn, day, asins), set(lost)
    season.recall(conn, out["tide"], day, {o[2] or sku_asin.pick_asin(None, o[1]) for o in out["orders"] if (o[0], o[1]) in lost})
    return out


def _stocked(qty: dict) -> dict[str, tuple]:
    """输入:{(店, SKU): 在架款的沃尔玛库存,没读到 = None} → 输出:{店: (有库存的, 库存是 0 的, 没读到库存的) 各几款}。"""
    out: dict[str, list] = {}
    for (store, _sku), n in qty.items():
        out.setdefault(store, [0, 0, 0])[2 if n is None else int(n <= 0)] += 1
    return {store: tuple(x) for store, x in out.items()}


def no_stock(state, count) -> bool:
    """输入:一次采集的库存状态与库存数 → 输出:是不是**确定**缺货(没采到不算)。"""
    return bool(order_audit.stock_block(stock_state=state)) or (state != "in_stock" and count == 0)


def _day(ts) -> date:
    """窗口右端是 UTC 零点(`sales_window`),日子一律按 UTC 切,与会话时区无关。"""
    if hasattr(ts, "tzinfo") and ts.tzinfo:
        ts = ts.astimezone(timezone.utc)
    return ts.date() if hasattr(ts, "date") else ts


def spans(days) -> str:
    """输入:一组日子 → 输出:连着的并成一段,如 `12-04~12-14、12-17`;一天都没有 = 空串。"""
    out: list[list[date]] = []
    for d in sorted(days):
        if out and (d - out[-1][1]).days == 1:
            out[-1][1] = d
        else:
            out.append([d, d])
    return "、".join(f"{a:%m-%d}" + (f"~{b:%m-%d}" if b != a else "") for a, b in out)


def _opened(raw: dict) -> dict[str, date]:
    """输入:`load()` 产物 → 输出:{店: 第一款上架的日子}。"""
    out: dict[str, date] = {}
    for i in raw["items"]:
        out[i[0]] = min(out.get(i[0], date.max), _day(i[5]))
    return out


def stop_days(raw: dict, as_of: date, days: int = SOLD_DAYS) -> dict[str, set]:
    """输入:`load()` 产物 + 截止日 → 输出:{店: 近 N 天整店停售的日子}。

    日报状态不是 ACTIVE(空 = 没拿到,不算)、在线 0 款、库存清零(`DRY_SHARE`)、前台不可售(`FRONT_OFF`)的日子,加上**别的店有日报、本店连续
    `SILENT_RUN` 份以上没有,这几天又一单都没有**的日子(店停了,日报也取不到)。零星缺的、本店第一份日报以前的都不算;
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


def silent(raw: dict, stores, as_of: date) -> dict[str, str]:
    """输入:`load()` 产物 + 参与的店 + 截止日 → 输出:{突然没单的店: 最后一单在哪天、之后本该有几单}。

    最后一单以后一单都没有,而别的店照常出单(只跟两天内还有单的店比),按这家店之前 30 个能卖的日子占的份额该有 `SILENT_ORDERS` 单以上。
    店铺状态和在架数都看不出来,多半是出了事(前台买不了、限流、送达天数变长);货的好坏在这几天里判不了,要先查。
    已经认出停售的日子(连同前后各一天)、开店以前的日子不算在里面。日报的单数是直接问沃尔玛的,用它分清「真没单」和「没进订单库」。
    日报里有库存的款数在最后一单以后掉到原来的 `LOW_STOCK` 倍以下的,句子里带上前后两个数:货还挂着、库存没了,也是一单都没有。
    """
    known, stops, opened, per, out = set(stores), stop_days(raw, as_of, _ORDER_BACK), _opened(raw), defaultdict(dict), {}
    for store, _sku, _asin, ts, _amount, po in raw["orders"]:
        if store in known and _day(ts) <= as_of:
            per[store][po] = ts                                       # 一张单多行只算一次
    last = {store: max(pos.values()) for store, pos in per.items()}
    end = max(last.values(), default=None)
    going = [(store, ts) for store, pos in per.items() if end - last[store] < timedelta(days=2) for ts in pos.values()]
    for store, mine in sorted(per.items()):
        # 停售是从前一天的某一刻开始的,最新一份日报还停着的今天也没在卖:停售日连同前后各一天都不看
        off = {d + timedelta(days=n) for d in stops.get(store, ()) for n in (-1, 0, 1)}
        since, left = last[store], 30
        while left and _day(since) > opened.get(store, as_of):        # 往回数 30 个能卖的日子,最远到开店那天,份额才不会算小
            since -= timedelta(days=1)
            left -= _day(since) not in off
        others = [ts for s, ts in going if s != store and _day(ts) not in off]
        base, after = sum(since < ts <= last[store] for ts in others), sum(ts > last[store] for ts in others)
        want = sum(ts > since and _day(ts) not in off for ts in mine.values()) / base * after if base else 0.0
        if want < SILENT_ORDERS:
            continue
        # 日报的一天是北京时间前一天 6:30 到当天 6:30,整段都在最后一单以后的才看
        days = [d for s, d in sorted(raw["reported"]) if s == store]
        late = {d for d in days if last[store] <= datetime.combine(
            d - timedelta(days=1), time(kpi.WINDOW_END_HOUR, kpi.WINDOW_END_MINUTE), kpi.CN_TZ)}
        told = [raw["reported"][store, d] for d in days if d in late]
        counts, front = [n for n, _f in told if n is not None], next((f for _n, f in reversed(told) if f), "")
        said = (f";日报却有 {sum(counts)} 单,不是都取消了就是没进订单库" if sum(counts)
                else ";日报直接问沃尔玛,也是 0 单" if counts else ";还没有能对的日报,也可能是订单没取到")
        had, has = ([k for d in days if (d in late) == after and (k := raw["in_stock"].get((store, d))) is not None]
                    for after in (False, True))                     # 最后一单以前、以后,日报里有库存的款数
        dry = f";日报里有库存的款从 {had[-1]:,} 款掉到 {has[-1]:,} 款" if had and has and has[-1] < LOW_STOCK * had[-1] else ""
        gap = (end - last[store]) / timedelta(days=1)
        lasted = f"{gap:.0f} 天" if gap >= 1 else f"{gap * 24:.0f} 小时"
        out[store] = (f"最后一单在 {last[store].astimezone(kpi.CN_TZ):%m-%d},之后 {lasted}一单都没有(照别的店的走势该有 {want:.0f} 单"
                      + said + (f";前台{front}" if front else "") + dry + ")")
    return out


def build(raw: dict, as_of: date, now: bool = False) -> list[dict]:
    """输入:`load()` 产物 + 站在哪一天 + 是不是正式跑 → 输出:`listing_value` 要的行
    (在架的 + 之前 60 天离开货架的)。

    比 `listing_value` 多几个键:`title` 标题(亚马逊的,没采到过的用沃尔玛的)、`node` 亚马逊类目链、`bsr` 最新排名、
    `scraped` 最新采集日、`last` 最近一次有店卖出它是哪天(取到的订单里都算,
    不只近 `SOLD_DAYS` 天:季后卖没卖过要往回看到那一季过完)。窗口都是 [那天 − N 天, 那天)。回测时那天以后上架的、
    成交的、下架的都当不知道;正式跑(`now`)在不在架按此刻,今天卖出的也算「卖过」。查不到哪天离开货架的不在里面
    (`confirm()` 报数)。`own` 只数本店这个 SKU 在 `quiet` 那 `SOLD_DAYS` 天窗口里的单(`sold` 把别的店的也算上,
    不能拿来配本店的可卖天数;单款的预计月销售额用的是 `own`)。`qty` 是此刻的沃尔玛库存(没读到 = None),`zeroed` 是维护链
    因为卖不了清的零(原因码,不是 = 空串),`empty` 是 `d60` 那些天里库存是 0 的有几天(整店停售、中途下架的那几天已经不在 `d60`
    里了,不重复数):可卖天数不扣它,只有判流量不好的时候看(`_bare`)。
    """
    snaps, stops = {s[0]: s for s in raw["snaps"]}, stop_days(raw, as_of)
    lines, sold, away, last = defaultdict(list), Counter(), defaultdict(list), {}
    for store, sku, asin, at, amount, _po in raw["orders"]:
        n = (as_of - _day(at)).days
        if 1 <= n <= SOLD_DAYS:
            lines[store, sku].append((n, amount))
        if n >= 1 or now:
            key = asin or (store, sku)
            sold[key], last[key] = sold[key] + (n <= SOLD_DAYS), max(last.get(key, date.min), _day(at))
    for store, sku, off_at, back_at in raw["gaps"]:
        if _day(off_at) < min(_day(back_at), as_of):
            away[store, sku].append((_day(off_at), _day(back_at)))
    dry = defaultdict(list)
    for store, sku, x, y in raw["empty"]:
        dry[store, sku].append((_day(x), _day(y)))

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

        empty = dry.get((store, sku), ())

        got, snap, sales = lines.get((store, sku), ()), snaps.get(asin), [last[k] for k in (asin, (store, sku)) if k in last]
        title, node = raw["goods"].get(asin) or (title, None)
        rank, cat = season.parse_rank(snap[5]) if snap else (None, None)
        age = (as_of - start).days
        out.append({
            "store": store, "sku": sku, "asin": asin, "title": title or "", "node": node, "online": online,
            "cat": cat, "bsr": rank, "price": price, "cost": snap[1] if snap else None,
            "scraped": _day(snap[4]) if snap else None, "listed": start, "age": age,
            "sell_days": sellable(age), "quiet": sellable(SOLD_DAYS), "d60": sellable(60), "d30": sellable(30),
            "o60": sum(n <= 60 for n, _ in got), "gmv60": sum(m for n, m in got if n <= 60),
            "o30": sum(n <= 30 for n, _ in got), "gmv30": sum(m for n, m in got if n <= 30), "own": len(got),
            "sold": sold[asin] + sold[store, sku], "last": max(sales, default=None),
            "qty": raw["qty"].get((store, sku)), "zeroed": raw["zeroed"].get((store, sku), ""),
            "empty": sellable(60) - sellable(60, gone=[*gone, *empty]),
        })
    return out


def backtest(raw: dict, as_of: date) -> tuple[lv.Check, list[date]]:
    """输入:`load()` 产物 + 截止日 → 输出:(补货方向的自检结果, 用上的那几天)。

    分别站在 30 / 60 / 90 天以前,只用当时知道的数据算一遍补货方向,看之后 30 天。
    那时候还没有订单、或在架太少跑不起来的那一次跳过。
    """
    check, used = lv.Check(), []
    for back in REPLAY_DAYS:
        then = as_of - timedelta(days=back)
        past = build(raw, then)
        if len(past) < lv.CAT_MIN:
            continue
        try:
            check.months += lv.replay(past, build(raw, then + timedelta(days=30)))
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


# ── 补什么货 ────────────────────────────────────────────────────────────────

def refill(table: list[dict]):
    """输入:`货位产出表.csv` 的行 → 输出:函数 (排名原文, 采购价) → (补货方向, 每货位月销售额)。

    候选款还没上架,只能按类目和采购价找它落在哪一格。表里没有这个类目的看「其他类目」;这个类目里没有这个
    价带、或那一格数据太少的,看「整个类目」那一行;类目或采购价没采到的,方向是「数据太少」。
    排名原文 = 最新有效采集 raw 里的 `resources.AMZ_RANK_KEY`,采购价 = 同一条采集的 `price`(不是落地价)。
    采购价给数字或数字文本都行,空和 NaN 算没采到,别的文本报错(那是拿错了列)。
    """
    cells = {(r["亚马逊类目"], r["采购价(美元)"]): (r["补货方向"], float(r["每货位月销售额(美元)"])) for r in table}

    def look(rank_text, cost) -> tuple[str, float]:
        cat, whole = season.parse_rank(rank_text)[1], "整个类目"
        cost = None if cost is None or cost == "" else float(cost)
        if cat is None or cost is None or math.isnan(cost):
            return lv.THIN, 0.0
        cat = cat if (cat, whole) in cells else lv.OTHER
        hit = cells.get((cat, lv.price_band(cost)))
        return hit if hit and hit[0] != lv.THIN else cells.get((cat, whole), (lv.THIN, 0.0))
    return look


# 标题、类目链与近 180 天单数、最近一单(所有店)
_SQL_SOLD = f"""
SELECT p.asin, p.title, p.browse_node_chain, count(DISTINCT coalesce(o.po_id, o.order_line_id)), max(o.order_date)::date
FROM catalog.products p
LEFT JOIN orders.order_lines o ON o.asin = p.asin AND o.order_date >= now() - interval '{SOLD_DAYS} days'
     AND coalesce(o.sale_status, '') <> 'Cancelled'
WHERE p.marketplace = 'US' AND p.asin = ANY(%(asins)s::text[])
GROUP BY p.asin, p.title, p.browse_node_chain
"""

# 过审、近两周采到过。用 LATERAL + LIMIT 1:逐个 ASIN 从最新往回摸,不扫整张快照表(理由见 alloc_survey._SQL_META)
_SQL_READY = f"""
SELECT p.asin FROM catalog.products p
CROSS JOIN LATERAL (
    SELECT 1 FROM catalog.snapshots
    WHERE marketplace = 'US' AND asin = p.asin AND {season.VALID} AND scraped_at >= now() - interval '{FRESH_DAYS} days'
    ORDER BY scraped_at DESC LIMIT 1
) s
WHERE p.marketplace = 'US' AND p.audit_status = 'approved'
"""


def ahead(conn, asins, look, today: date, tide: season.Tide | None = None) -> dict[str, dict]:
    """输入:连接 + 还没上架的 ASIN + `refill()` 产物 + 今天 + 排名与退潮词(不给就现取)
    → 输出:{ASIN: {first, late, held, way, value, sold, cat, cost, scraped}}。

    **什么算高产货只有这一处**(`first`):近 `SOLD_DAYS` 天有哪家店卖过,或者所在格子的补货方向是「照常」「多补」;
    过了季、到了季末,现在先不上的款(`season.held_back`)都不算,`late` 标出本来算、被这道闸拦下的,`held` 是拦在哪个名下
    (过季 / 季末,`season.Off.label`;没被拦的是空串)。`value` 每货位月销售额、`sold` 卖过几单。都按此刻的数据,一次都没采到过的方向是「数据太少」。
    """
    asins, known, snaps = sorted(set(asins)), {}, {}
    with conn.cursor() as cur:
        for i in range(0, len(asins), _CHUNK):
            p = {"asins": asins[i:i + _CHUNK], "until": "infinity"}
            cur.execute(_SQL_SOLD, p)
            known.update({a: x for a, *x in cur.fetchall()})
            cur.execute(_SQL_SNAPSHOT, p)
            snaps.update({s[0]: s for s in cur.fetchall()})
    late = season.held_back(conn, tide or season.load(conn, today), today, {a: tuple(x[:2]) for a, x in known.items()})
    out = {}
    for a in asins:
        _title, _node, sold, _last = known.get(a, (None, None, 0, None))
        _a, cost, _state, _count, at, text = snaps.get(a) or (a, None, None, None, None, None)
        way, value = look(text, cost)
        good = sold > 0 or way in lv.GOOD
        out[a] = {"first": good and a not in late, "late": good and a in late,
                  "held": late[a].label if good and a in late else "", "way": way, "value": value, "sold": sold,
                  "cat": season.parse_rank(text)[1], "cost": cost, "scraped": _day(at) if at else None}
    return out


#: 本来算高产货、被过季闸拦下的,没进手里的原因写什么(`stock` 的 `dropped`;键 = `ahead` 的 `held`)。季末的还没过季,另写
HELD_AS = {season.NAME: f"{season.NAME},先不上", season.SOON: f"{season.SOON},先不上"}
NO_OWNER, AWAY, HERE, FITS = "没有归属店", "归属店不参与分配", "归属店目录里已经有(不可售)", "收得了"
#: 没进手里的高产货是哪一步没过(找回清单「现在能不能重新上」照写):没过审或近两周没采到(`_SQL_READY`)、不算高产货(`ahead`)、
#: 候选池不收(`product_pool` 的准入条件:沃尔玛类目没对上)、候选池硬闸(`product_score.gate`,写它自己的归类名)
NOT_READY, NOT_GOOD, NO_TYPE, GATE = "没过审,或者近两周没采到", "没查到卖过的记录,所在的格子也不高产", "沃尔玛类目没对上,进不了候选池", "候选池硬闸:"


def stock(conn, cfg: dict, taken, mine, look, today: date, tide: season.Tide | None = None, late: list | None = None,
          dropped: dict | None = None) -> list[dict]:
    """输入:连接 + {参与的店: 目标与额度} + 不会再上的 ASIN(已在架、已派工……)+ {(店, ASIN): 目录里已经有的,不可售的也算}
    + `refill()` 产物 + 今天 + 排名与退潮词(给 `load()` 取的那一份:在架的和手里的按同一周的排名判)
    (+ 收集器:本来算高产货、被过季闸拦下的 ASIN 填进去,摘要要数出来)
    (+ 收集器 `dropped`:过审、近两周采到过、不在 `taken` 里,可是没进手里的 {ASIN: 哪一步没过};找回清单拿它说「为什么现在上不了」)
    → 输出:手里的高产货,一款一行:过审、近 `FRESH_DAYS` 天采到过、过得了硬闸、还没上架的。**卖过的不看格子**:近 `SOLD_DAYS` 天
    有店卖过的,落在哪一格都算(`ahead`)。

    比 `ahead()` 多几个键:`store` 归属店(品牌归谁,没有品牌归属的看这一款占在哪家店;可能是不参与分配的店)、`fit` 归属店收不收得了、
    `walmart` 沃尔玛大类、`lead` 配送天数、`score` 产品分。**归属、类目、货期、渠道四道闸和发牌同一份**:
    把归属店当成"上一版分到的店"交给 `alloc_engine.keep_previous`,留得下的就是收得了的。归属店目录里已经有的(`mine`)
    收不了:码还活着,`alloc_push` 不会再派。
    """
    with conn.cursor() as cur:
        cur.execute(_SQL_READY)
        ready = {a for a, in cur.fetchall()} - set(taken)
    seen = ahead(conn, ready, look, today, tide)
    good = {a: x for a, x in seen.items() if x["first"]}
    if late is not None:
        late.extend(sorted(a for a, x in seen.items() if x["late"]))
    win, gated = alloc_survey.sales_window(days=product_score.SALES_WINDOW_DAYS), {}
    goods, _n = product_pool.score_all(product_pool.load(conn, win, asins=sorted(good)), gated) if good else ([], {})
    if dropped is not None:
        kept = {c["asin"] for c in goods}
        dropped.update({a: HELD_AS[x["held"]] if x["late"] else NOT_GOOD if not x["first"]
                        else GATE + gated[a].split("(")[0] if a in gated else NO_TYPE for a, x in seen.items() if a not in kept})
    brands, held = claims.load_active(conn, claims.BRAND), claims.load_active(conn, claims.PRODUCT)
    home = {c["asin"]: brands.get(brand_key.brand_key(c["brand"], c["manufacturer"])) or held.get(c["asin"]) for c in goods}
    stores = {s: {**{k: c[k] for k in ("categories", "channel", "lead_limit")}, "quota": len(goods), "room": len(goods)}
              for s, c in cfg.items()}
    got = alloc_engine.keep_previous(goods, stores, {a: s for a, s in home.items() if s}, brands, held)
    out = []
    for c in goods:
        a = c["asin"]
        why = (NO_OWNER if not home[a] else AWAY if home[a] not in stores else HERE if (home[a], a) in mine
               else got["lost"][a][1].replace("上版去向店", "归属店") if a in got["lost"] else FITS)
        out.append({**good[a], "asin": a, "store": home[a] or "", "fit": why, "walmart": c["category"],
                    "lead": c["lead"], "score": c["score"]})
    out.sort(key=lambda x: (x["store"], x["fit"] != FITS, not x["sold"], -x["value"], x["asin"]))
    return out


# ── 数据确认 ────────────────────────────────────────────────────────────────

MAX_STALE_H = 36          # 目录、订单最近一次同步距现在不超过这么多小时
MIN_KPI_DAYS = 25         # 近 30 天至少这么多天有日报,停售天数才算得准(开店不满 30 天的按比例)
MAX_LOST = 0.20           # 近 60 天卖过、已不在架的款里,查不到哪天离开的比例
MIN_FRESH = 0.80          # 在架款里近 `FRESH_DAYS` 天有有效采集的比例
MIN_FILLED = 0.85         # 在架款里类目、采购价、售价都齐的比例
MIN_RANKED = 0.05         # 采到过的在架款里认得出类目的不到这个比例:不是没采到,是排名字段读不到了
MIN_WEEKLY = 0.50         # 在架款里上周或上上周有排名的比例(缺货的那几天不收排名,到不了十成)


def orders_ok(raw: dict) -> bool:
    """输入:`load()` 产物 → 输出:订单够不够新(`MAX_STALE_H` 小时内同步过)。不够新 = 看不出最近卖没卖过:流量不好、过季本周都不判。"""
    return raw["order_sync"] is not None and raw["order_sync"] <= MAX_STALE_H


def confirm(raw: dict, rows: list[dict], stores: list[str], as_of: date) -> tuple[list[tuple], set]:
    """输入:`load()` 产物 + `build()` 的行 + 店名 → 输出:
    ([(检查, 结果, 通过线, 状态, 不过的影响)], 本周不判流量的店)。

    **按店挡的只有「流量不好」这一类**:目录过期的、没有新浏览量的、突然没单的店(多半被暂停了,没人看不赖货)本周不判;
    订单没同步的话全部店都不判,过季也不判(`orders_ok`;刚卖出过的会被当成没人买)。过季看每周收的亚马逊排名:没收到上一周或上上周的,
    全部店本周不判过季(`season.Tide.fresh`);季节日历用不了的话,上架闸没按日历拦、在架的也没按日历下,排名大跌的照判
    (`_calendar_check`)。断货、高退货各有各的依据,照下。排名字段读不到,坏的是产出表和补货方向。
    其余是提示,影响的是数字准不准,不影响能不能用。「卖过的款还在不在架」「有库存的在架款」两行只是说给人听的:
    不挡哪一类下架,**也不往「本周不判流量的店」里加店**。
    目录过期 = `store_absence.lagging_stores`;一款都还没上架的店没有目录可过期。
    """
    names = lambda xs: "、".join(sorted(xs)) or "没有"      # noqa: E731
    mark = lambda ok, bad="提示": "通过" if ok else bad      # noqa: E731
    stale = set(stores) & raw["stale"]
    sync, sold_known = raw["order_sync"], orders_ok(raw)
    days = Counter(s for s, d, _x in raw["kpi"] if as_of - timedelta(days=30) <= d < as_of)
    opened = _opened(raw)
    thin = {s for s in stores
            if days[s] < MIN_KPI_DAYS * min((as_of - opened.get(s, as_of)).days, 30) / 30}
    stops, quiet, told = stop_days(raw, as_of, 60), silent(raw, stores, as_of), {(s, d): x for s, d, x in raw["kpi"]}
    why = lambda s, off: "、".join(sorted({told.get((s, d), "没有日报也没有订单") for d in off}))      # noqa: E731
    known = {(i[0], i[1]) for i in raw["items"]}
    online = {(i[0], i[1]) for i in raw["items"] if i[6]}
    gone = {(o[0], o[1]) for o in raw["orders"]
            if o[0] in set(stores) and 1 <= (as_of - _day(o[3])).days <= 60} - online
    lost = len(gone - known)
    back = len({(g[0], g[1]) for g in raw["gaps"] if _day(g[2]) < as_of and (as_of - _day(g[3])).days < 60} & online)
    live = [r for r in rows if r["online"]]
    blind = {r["store"] for r in live if r["sell_days"] >= lv.MIN_SELL_DAYS} - set(raw["seen_to"])      # 新开的店一款都还判不了
    half = blind & set(raw["seen_days"])                                                            # 两份里只到了一份的
    share = lambda f: sum(map(f, live)) / len(live) if live else 0.0      # noqa: E731
    fresh = share(lambda r: r["scraped"] is not None and (as_of - r["scraped"]).days <= FRESH_DAYS)
    filled = share(lambda r: None not in (r["cat"], r["cost"], r["price"]))
    seen = [r for r in live if r["scraped"]]
    ranked = not seen or sum(r["cat"] is not None for r in seen) >= MIN_RANKED * len(seen)
    dry = {s[0] for s in raw["snaps"] if no_stock(s[2], s[3]) and (as_of - _day(s[4])).days > OOS_SEEN_DAYS}
    dry = sum(r["asin"] in dry for r in live)
    tide = raw["tide"]
    return [
        ("目录同步", f"过期的店:{names(stale)}", f"跟上最近一轮,且在 {MAX_STALE_H} 小时内", mark(not stale, "不通过"),
         "这些店本周不判流量,先跑 catalog_sync"),
        ("订单同步", "没有成功记录" if sync is None else f"{sync:.0f} 小时前", f"{MAX_STALE_H} 小时内",
         mark(sold_known, "不通过"), "看不出最近卖没卖过:全部店本周不判流量,也不判过季,先跑 order_sync"),
        ("浏览量", f"没有近 60 天浏览量的店:{names(blind)}" + (f"(其中只到了一份的:{names(half)};两份都齐才判)" if half else ""),
         f"每店两份都有,而且看到 {item_traffic.FRESH_DAYS} 天以内(新店不看)",
         mark(not blind, "不通过"), "这些店本周不判流量,先跑 traffic_sync(只到一份的,有的那份照样写进在架逐款)"),
        _ranks_check(tide, share(lambda r: r["asin"] in tide.own), as_of), _calendar_check(tide, as_of),
        ("日报覆盖", f"近 30 天不足 {MIN_KPI_DAYS} 天的店:{names(thin)}", f"每店 {MIN_KPI_DAYS} 天以上(新店按比例)",
         mark(not thin), "这些店的停售天数可能不准"),
        ("突然没单", "、".join(f"{s} {x}" for s, x in quiet.items()) or "没有", "没有", mark(not quiet),
         "这些店本周不判流量;过季照判,可是没单的这几天卖没卖过看不出来,这几家店过季的款确认前先看一眼标题。店铺状态看不出来:先看 KPI 看板里这几天的销售状态和有库存款数,再查承诺送达天数、后台有没有限制"),
        ("整店停售", "、".join(f"{s} {len(x)} 天({spans(x)},{why(s, x)})"
                           for s, x in sorted(stops.items(), key=lambda x: -len(x[1]))) or "没有",
         "近 60 天没有", mark(not stops), "已从可卖天数里扣掉;先查停售原因"),
        ("离开货架的日子", f"近 60 天卖过、现在不在架的 {len(gone):,} 款里,{lost:,} 款查不到哪天离开;"
         f"中途下过架又回来的 {back:,} 款,那些日子没算可卖",
         f"查不到的不超过 {MAX_LOST:.0%}", mark(lost <= MAX_LOST * len(gone)),
         "查不到的没算进产出表,卖得快、掉得也快的类目会被低估"),
        _sold_check(raw, set(stores), online, as_of), _stocked_check(raw, set(stores)),
        ("采集新鲜", f"{fresh:.0%} 的在架款近 {FRESH_DAYS} 天采到过"
         + (f";{dry:,} 款最后一次采到时缺货,但那次在 {OOS_SEEN_DAYS} 天以前,没算断货" if dry else ""),
         f"{MIN_FRESH:.0%} 以上", mark(fresh >= MIN_FRESH), "断货判定和价格会偏旧"),
        ("字段齐全", f"{filled:.0%} 的在架款类目、采购价、售价都有"
         + ("" if ranked else f";采到过的款几乎都认不出类目,多半是排名字段 {resources.AMZ_RANK_KEY} 改了名"),
         f"{MIN_FILLED:.0%} 以上", mark(filled >= MIN_FILLED, "提示" if ranked else "不通过"),
         "缺字段的款落不进产出表的格子" if ranked else "产出表分不出类目,补货方向本周用不了,先查采集字段"),
    ], stale | blind | set(quiet) if sold_known else set(stores)


def _sold_check(raw: dict, stores: set, online: set, as_of: date) -> tuple:
    """输入:取数产物 + 参与的店 + 现在在架的 (店, SKU) + 截止日 → 输出:数据确认里「卖过的款还在不在架」那一行。

    近 30 天卖过的 (店, SKU) 里现在不在架的占多少、其中多少是「结束日期已过」(`_left`,和找回清单同一个认法),占比最高的三家店。
    只提示:逐款在找回清单里。
    """
    sold = {(o[0], o[1]) for o in raw["orders"] if o[0] in stores and 1 <= (as_of - _day(o[3])).days <= 30}
    off = sold - online
    ended = sum(_left(x)[0] == ENDED for x in raw["lost"] if (x[0], x[1]) in off)
    had, lost = Counter(s for s, _k in sold), Counter(s for s, _k in off)
    worst = sorted(lost, key=lambda s: (-lost[s] / had[s], s))[:3]
    said = (f"近 30 天卖过的 {len(sold):,} 款里,{len(off):,} 款({len(off) / len(sold):.0%})现在不在架,其中 {ended:,} 款是{ENDED}"
            + (";占比最高的店:" + "、".join(f"{s} {lost[s] / had[s]:.0%}({had[s]:,} 款里 {lost[s]:,} 款)" for s in worst) if worst else "")
            if sold else "近 30 天没有卖出过")
    return ("卖过的款还在不在架", said, f"不在架的不超过 {MAX_SOLD_GONE:.0%}", "通过" if len(off) <= MAX_SOLD_GONE * len(sold) else "提示",
            "卖过的款最好卖,不在架就是在丢单:逐款看找回清单(谁下的、哪天下的、现在能不能重新上)")


def _stocked_check(raw: dict, stores: set) -> tuple:
    """输入:取数产物 + 参与的店 → 输出:数据确认里「有库存的在架款」那一行。

    每家店在架的款里库存大于 0 的占多少(没读到库存的不算进占比,只报款数);不到全公司的 `LOW_STOCK` 倍的店点名。
    货挂着、库存是 0 的买不了:店铺状态、在架数都看不出来。只提示。
    通过线写「全公司占比的几倍」,连同这一周算出来是百分之几:只写一个百分数,读的人会当成「低于它就点名」的死线。
    被点名的店不一定多半买不了(全公司八成五的那一周,六成三的店也点名),所以影响只说「有不少」。
    """
    seen = {s: (have, have + none) for s, (have, none, _blank) in raw["stocked"].items() if s in stores and have + none}
    blank = sum(x[2] for s, x in raw["stocked"].items() if s in stores)
    line, effect = f"每家店不低于全公司占比的 {LOW_STOCK} 倍", "这些店有不少在架的款库存是 0、买不了,单量上不来不全赖货。自己有意设成 0 的不用管;不是的话先查它的库存为什么是 0(限额表的库存要求、库存同步)"
    if not seen:
        return ("有库存的在架款", "在架款的库存一款都没读到", line, "提示", "看不出哪家店的货其实买不了,先查库存同步")
    share = sum(have for have, _n in seen.values()) / sum(n for _have, n in seen.values())
    low = sorted((have / n, s) for s, (have, n) in seen.items() if have / n < LOW_STOCK * share)
    said = (f"全公司 {share:.0%} 的在架款有库存" + (f"({blank:,} 款没读到库存,没算)" if blank else "")
            + (";偏低的店:" + "、".join(f"{s} {v:.0%}" for v, s in low) if low else ""))
    return ("有库存的在架款", said, f"{line}(本周是 {LOW_STOCK * share:.0%})", "提示" if low else "通过", effect)


def _ranks_check(tide: season.Tide, weekly: float, as_of: date) -> tuple:
    """输入:排名与退潮词 + 在架款里上周或上上周有排名的比例 + 截止日 → 输出:数据确认里「亚马逊排名」那一行。

    没收到上一周或上上周、或者一个大类的排名线都算不出来:不通过,本周谁也不判过季。有排名的在架款不到 `MIN_WEEKLY`:
    提示,没有排名的款判不了排名大跌那一条(按季节日历的照判)。
    """
    line = f"收到上一周或上上周,{MIN_WEEKLY:.0%} 以上的在架款有排名"
    if tide.gap(as_of):
        return ("亚马逊排名", tide.gap(as_of).removeprefix("亚马逊排名"), line, "不通过", "全部店本周不判过季,先跑 season_sync")
    said = f"收到 {tide.week:%m-%d} 那一周,{weekly:.0%} 的在架款那一周或前一周有排名"
    if not tide.tops:
        return ("亚马逊排名", said + f";没有哪个大类常采的货够 {season.MIN_GOODS} 款,前一成的排名线算不出来", line, "不通过",
                "全部店本周判不了过季,先查采集和 season_sync 的摘要")
    return ("亚马逊排名", said, line, "通过" if weekly >= MIN_WEEKLY else "提示", "没有排名的在架款本周判不了排名大跌那一条,按季节日历的照判")


def _calendar_check(tide: season.Tide, as_of: date) -> tuple:
    """输入:排名与退潮词(带着季节日历)+ 截止日 → 输出:数据确认里「季节日历」那一行。

    文件没有、读不出来、有一处写错:不通过,上架闸不按日历拦,在架的按日历那一条也一款都不判(`season.Tide.ended`)。
    用得了、可是有词说不准或者结束日旧了:提示。
    """
    line = f"读得出来,每个词都有 {season.YEARS} 年以上的结束日,最新的不早于 {season.OLD} 周以前"
    if why := tide.lack():
        return ("季节日历", f"用不了:{why}", line, "不通过",
                "季末的、按往年已经过季的候选都没按日历拦;在架的按季节日历那一条这一趟也没判;"
                "排名大跌那一条照判,可是季节还没过的货没有日历护着,确认下架以前先看标题。把日历放好再跑")
    phases, old = tide.seasons(as_of), tide.dated(as_of)
    said = f"{len(tide.marks)} 个词:" + "、".join(f"{x} {len(phases[x])} 个" for x in (season.IN_SEASON, season.CLOSING, season.OUT, season.UNSURE)
                                              if x in phases)
    if old:
        said += f";{len(old)} 个词的结束日旧了,最旧的停在 {min(m.last for m in old):%Y-%m-%d}"
    return ("季节日历", said, line, "提示" if old or season.UNSURE in phases else "通过",
            "说不准的词不拦也不下;日子旧的词是照更早的年份推的,越推越不准:重新导出搜索词排名,把去年那一季的结束日补进日历")


# ── 逐店计量(喂给 listing_value.diagnose)──────────────────────────────────

def openings(raw: dict, live: list[dict], cfg: dict, held: dict) -> dict[str, dict]:
    """输入:取数产物 + 在架行 + {店: {most, limit}} + 已派工的 {ASIN: [(店, 状态)]}(`alloc_sheet.read_held_pairs`)
    → 输出:{店: {gap, most, limit, waiting}}。

    两个上限各算各的,`gap` 取小的(负数 = 已经超出):`most` = 单店最大在线数 − 在架 − `waiting`(派了工、还没上架的);
    `limit` = 商品上限 − 目录总数(沃尔玛把不可售的款也算在内)− 派了工、还没进目录的。
    """
    online = Counter(r["store"] for r in live)
    todo = [(s, a) for a, pairs in held.items() for s, _state in pairs if s not in raw["shelf"].get(a, ())]
    waiting, absent = Counter(s for s, _a in todo), Counter(x[0] for x in todo if x not in raw["mine"])
    out = {}
    for s, c in cfg.items():
        most = int(c["most"]) - online[s] - waiting[s]
        limit = int(c["limit"]) - raw["book"].get(s, 0) - absent[s]
        out[s] = {"gap": min(most, limit), "most": most, "limit": limit, "waiting": waiting[s]}
    return out


def measure(raw: dict, rows: list[dict], table, cfg: dict, as_of: date) -> tuple[dict, float]:
    """输入:取数产物 + 行 + 产出表 + {店: {gmv, orders, most, limit, cap}}
    → 输出:({店: 诊断要的计量}, 全公司每货位月销售额)。

    销售额按店算,货位数按近 30 天每款真正可卖的天数加起来,两边都含已经不在架的款;
    `online` 是现在在架的款数,只用来显示。单数按订单号数:一张单里买了两款算一单。
    """
    money, square, online, before = Counter(), Counter(), Counter(), Counter()
    slots, young, priced, worth = Counter(), Counter(), Counter(), Counter()
    pos = defaultdict(set)                                                # (店, 第几段) -> 订单号
    for store, _sku, _asin, at, amount, po in raw["orders"]:
        n = (as_of - _day(at)).days
        if not 1 <= n <= 60:
            continue
        pos[store, 0 if n <= 15 else 1 if n <= 30 else 2].add(po)
        if n > 30:
            before[store] += amount
            continue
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
    near, far = (sum(len(pos[s, k]) for s in cfg for k in ks) for ks in ((0,), (1, 2)))
    stops, quiet, opened, out = stop_days(raw, as_of, 60), silent(raw, cfg, as_of), _opened(raw), {}
    for s, c in cfg.items():
        mix = worth[s] / priced[s] / mean if priced[s] and mean else 0.0
        hope = avg * slots[s] * mix                                       # 店铺系数是 1 的话该卖多少
        book, off = raw["book"].get(s, 0), stops.get(s, set())
        d15, d30 = (sum((as_of - d).days <= n for d in off) for n in (15, 30))
        a, b = near * (15 - d15) / 15, far * (45 - len(off) + d15) / 45   # 公司的走势,照这家店能卖的天数折算
        settled = (as_of - opened.get(s, as_of)).days >= 60               # 开店不满 60 天,之前那 45 天没卖满,没得比
        n15, n30 = len(pos[s, 0]), len(pos[s, 0] | pos[s, 1])
        out[s] = {"target": c["gmv"], "goal": c["orders"], "cap": c["cap"], "online": online[s], "slots": slots[s],
                  "gmv30": money[s], "gmv_before": before[s], "o30": n30, "o_before": len(pos[s, 2]), "o15": n15,
                  "sell30": 30 - d30, "mix": mix, "spread": (ticket / hope) ** 0.5 if hope else 1.0,
                  "young": young[s] / slots[s] if slots[s] else 0.0, "stops": spans(off), "before": None,
                  "silent": s in quiet,
                  "trend": quiet.get(s) or (lv.trend(n15, len(pos[s, 1] | pos[s, 2]), a / (a + b) if a + b else 1.0)
                                            if settled else "开店不满 60 天,看不出"),
                  "blocked": c["limit"] - book < c["most"] - online[s] and book >= lv.WEAK * c["limit"]}
    return out, avg


def last_month(raw: dict, cfg: dict, as_of: date) -> dict[str, float]:
    """输入:取数产物 + {店: 目标与额度} + 截止日 → 输出:{店: 上一个 30 天的店铺系数};那时还没有订单或没在架的店不在里面。"""
    then = as_of - timedelta(days=30)
    past = build(raw, then)
    try:
        metrics, avg = measure(raw, past, lv.fit(past), cfg, then)
    except ValueError:
        return {}
    return {s: lv.diagnose(m, avg)["店铺系数"] for s, m in metrics.items() if m["slots"]}


# ── 处置:从上往下,命中第一条就停 ─────────────────────────────────────────

def pace(rows: list[dict]) -> dict[str, Counter]:
    """输入:`build()` 的行(离开货架的也在)→ 输出:{店: {往回第几个整周(0 = 截止日前 7 天): 那一周新上架几款}},只数近 `PACE_WEEKS` 周。

    按系统第一次看到这一款的日子数(`age`)。实际上架得有多快只有这一处,摘要「补货的三个数」用它;下架下多少不看它
    (流量不好的判出来的全下,见 `arrange`)。近 `PACE_WEEKS` 周一款都没上过的店不在里面。
    """
    out: dict[str, Counter] = {}
    for r in rows:
        if 1 <= r["age"] <= 7 * PACE_WEEKS:
            out.setdefault(r["store"], Counter())[(r["age"] - 1) // 7] += 1
    return out


def poor_first(r: dict) -> tuple:
    """输入:一款流量不好的行 → 输出:排先后的键:看的人少的先下;一样的,真正可卖得久的先下(给的机会最多,还是没人看)。

    **不看预计月销售额**(2026-12-29 改):按它排是便宜的先下,而 10 美元以下的款占在架的 26%、却出了 55% 的单。
    """
    return sum(r["views"]), -r["sell_days"], r["sku"]


def _bare(r: dict) -> str:
    """输入:一行(`build` 的)→ 输出:没人看是不是因为买不了、这一周不该判流量:是的话写哪一种,不是 = 空串。

    库存是 0 的前台买不了,没人看不赖货。三种不判:① 库存是 0、不是维护链清的(店里自己设的、整店清零的);② 没读到库存的
    (不知道买不买得了);③ 此刻有库存、可是近 60 天里扣掉库存是 0 的日子就不到 `SEEN_DAYS` 天的:刚放开卖的,那 60 天的浏览量
    说明不了什么。**维护链因为卖不了清的零照判**(`zeroed`:配送超过本店上限、亚马逊只剩几件之类):亚马逊那头算有货,
    断货那一类管不到,不判的话没有哪一类会下它,位置一直占着。
    """
    if r["qty"] is None:
        return "没读到沃尔玛库存"
    if r["qty"] <= 0:
        return "" if r["zeroed"] else "沃尔玛库存是 0、不是系统清的"
    return f"近 60 天里有 {r['empty']} 天沃尔玛库存是 0" if r["d60"] - r["empty"] < SEEN_DAYS else ""


def arrange(rows: list[dict], queued: dict, oos: dict, returns: dict, views: dict, limits: dict, opens: dict,
            today: date, skip=(), poor: int = POOR_VIEWS, tide: season.Tide | None = None) -> dict[str, int]:
    """输入:`listing_value.judge` 判过的在架行 + 已排队 {(店, SKU): (依据, 动作)} + 断货 / 高退货 {ASIN: 依据}
    + 浏览量 {(店, SKU): (近 30 天, 再往前 30 天)} + {店: {retire}}(每日下架额度)+ `openings()` 产物
    + 今天 + 本周不判流量的店 + 近 60 天浏览不超过几次算流量不好 + 排名与退潮词(`load()` 产物里的 `tide`;不给 = 不判过季)
    → 输出:{店: 本周要补几款}(本周该下的都下完以后空着几个位置;还超着上限的是 0);每行写回 `act`、`why`、`do`(停用 / 删除)、
    `season`、`spared`、`cal`、`views`、`hit`(过季、流量不好命中了哪一类,排到下周的也写)和 `bare`(没人看、可是买不了所以没判的写原因,其余是空串)。`spared` = 带退潮词或季节词、可是没算
    过季的原因(都不带的是 None)。`cal` = 带季节词(日历上的词)的款,季节日历那一条单独问一遍的结果(`season.Tide.ended`;
    不带的是 None),不管那一行写的是什么原因:只给摘要数数。

    过季 = `season.Tide.judge` 两条规则命中一条:① 排名大跌:自己的排名大跌、同词的货过半也在同一阵大跌、掉出了本大类前一成、掉下来以后没有店卖出过(近 14 天卖出的本周先留,大跌满 14 天以后还卖出过的当普通货),
    最新一次采到的排名也没有回来,按日历它那一季也不是还没过;
    ② 按季节日历:标题认得准是季节货,带的季节词按往年都已经过季,离下一季又能上还有一个季度以上,近 14 天和那一季过完以后都没有店卖出过,不在本大类前一成。
    流量不好 = 可卖满 60 天、近 180 天没有店卖出过(`listing_value.KEEP`),近 60 天浏览又不超过 `poor` 次。
    两份浏览量缺一份、或者报表里是空白的不判;沃尔玛库存是 0 又不是系统清的、没读到库存的、近 60 天有库存的日子不到 `SEEN_DAYS` 天的也不判(`_bare`),留着,依据里写明。

    一周的下架额度(每日下架额度 × 7)先给前三类,再给过季(排名掉得多的先下;② 那一条的没有「掉」,排在后面,预计卖得少的先下),剩下的给流量不好的(`poor_first`:没人看的先下,
    一样的下可卖得久的)。**流量不好的判出来的全下,不管补不补得上**(所有者 2026-12-30 定;此前是补得上才下):和过季一样只受
    这一周的下架额度管,上架额度、UPC 池、实际上架的快慢、手里的货都不看。腾出来的位置本周补不补得上只在摘要里说
    (`workflows/store_review` 补货的三个数和 UPC 那一行),不回头压下架。没有每店比例上限(所有者早先定过)。
    没轮到的标「排到下周」(依据里写「本周额度不够」),下周重新算。
    """
    used, deleted, lines = Counter(), Counter(), {SEASON: defaultdict(list), UNSEEN: defaultdict(list)}
    tide = tide or season.Tide()
    for r in rows:
        store, key = r["store"], (r["store"], r["sku"])
        r["do"], r["hit"], r["bare"], r["views"] = "删除", "", "", views.get(key, (None, None))
        facts = r["asin"], r["title"], r["node"], today, r["last"], r["bsr"], r["cat"]
        got = tide.judge(*facts)
        r["season"], r["spared"] = (got, None) if isinstance(got, season.Off) else (None, got)
        r["cal"] = tide.ended(r["asin"], r["title"], today, r["last"], r["bsr"], r["cat"])
        if key in queued:
            r["act"], (r["why"], r["do"]) = QUEUED, queued[key]
        elif hit := next(((act, d[r["asin"]]) for act, d in ((OOS, oos), (RETURNS, returns)) if r["asin"] in d), None):
            r["act"], r["why"] = hit
        elif r["season"]:
            r["hit"], r["why"] = SEASON, str(r["season"])
        elif (r["verdict"] == lv.KEEP and r["d60"] >= SEEN_DAYS and store not in skip and None not in r["views"]
              and sum(r["views"]) <= poor):
            if bare := _bare(r):
                r["act"], r["bare"], r["why"] = r["verdict"], bare, f"没人看,可是{bare},不判流量;{r['why']}"
            else:
                shut = f"沃尔玛库存被系统清零({ZEROED.get(r['zeroed'], ZEROED_BY)});" if r["qty"] <= 0 else ""
                r["hit"], r["why"] = UNSEEN, f"近 60 天浏览 {sum(r['views'])} 次;{shut}{r['why']}"
        else:
            r["act"] = r["verdict"]
        if r["hit"]:
            lines[r["hit"]][store].append(r)
        elif r["act"] in REMOVE:
            used[store] += 1
            deleted[store] += r["do"] == "删除"

    first = ((SEASON, lambda r: (-r["season"].drop, r["est"] or 0.0, r["sku"])), (UNSEEN, poor_first))
    fill = {}
    for s, o in opens.items():
        for what, order in first:                                             # 过季的先用这一周剩下的下架额度,再轮到流量不好的
            xs = sorted(lines[what][s], key=order)
            n = max(min(len(xs), 7 * limits[s]["retire"] - used[s]), 0)
            for i, r in enumerate(xs):                                        # 排在前面的 n 款本周下,其余排到下周
                r["act"], r["why"] = (what, r["why"]) if i < n else (WAIT, f"{what}({r['why']}),本周额度不够")
            used[s], deleted[s] = used[s] + n, deleted[s] + n
        fill[s] = max(min(o["most"] + used[s], o["limit"] + deleted[s]), 0)      # 都下完以后空几个位置;还超着上限的不用补
    return fill


#: 浏览量分几档看卖得怎么样(不超过几次)
BANDS = ((0, "0 次"), (2, "1~2 次"), (9, "3~9 次"), (29, "10~29 次"), (math.inf, "30 次以上"))


def by_views(rows: list[dict], views: dict) -> tuple[dict[str, lv.Rate], int]:
    """输入:`build()` 的行(离开货架的也在)+ 浏览量 → 输出:({31~60 天前的浏览量: 之后 30 天的实测}, 后来离开货架、
    报表里又没有的款数)。

    看的在前、买的在后,才说得上「没人看的是不是真的卖不动」;`poor` 定几次合适就看它。离开货架的也要算进来:没人看又没卖出的
    每周都在下掉,只看还在架的,「0 次」那一档剩下的都是卖出过的,会显得没人看也好卖。
    **只用得上远的那份**:近的那份还没到的店照样算进来(`traffic_sync` 先要远的那份,就是为了它);远的那份没到的店整家不看,
    它离开货架的款也不算「报表里没有」。
    """
    out, lost = {name: lv.Rate() for _top, name in BANDS}, 0
    known = {store for (store, _sku), seen in views.items() if seen[1] is not None}      # 有远的那份的店
    for r in rows:
        if r["store"] not in known or r["d60"] - r["d30"] < SEEN_DAYS - 30 or not r["d30"]:      # 前一个月没卖满半个月的,看的人少不说明问题
            continue
        seen = views.get((r["store"], r["sku"]), (None, None))[1]
        if seen is None:
            lost += not r["online"]
        else:
            out[next(name for top, name in BANDS if seen <= top)].add(r["gmv30"], r["d30"], r["o30"])
    return {name: x for name, x in out.items() if x.n}, lost


def _left(row: tuple) -> tuple[str, str, object]:
    """输入:`_SQL_LOST` 的一行 → 输出:(谁下的, 原因, 记录上是哪天;没有记录 = None)。

    有处置记录 = 系统删除链;只有提交事件 = 提交它的那条流程(`BY_FLOW`,表里没有的写 `BY_OTHER`:英文流程名不写给人看);
    目录行还在、两样都没有 = 沃尔玛下架,其中不可售原因**只**写着结束日期已过的是 `ENDED`(认法只有 `error_taxonomy` 一处:
    主码是 EXPIRED = 每一句都是它);行已经消失、又没有删除记录的是「没有删除记录」。
    """
    _store, _sku, _name, missing, status, unpub, d_at, d_why, e_at, e_src = row
    if d_at:
        return BY_FLOW["problem_product_cleanup"], d_why, d_at      # 处置记录都是它执行的(破坏动作只有这一个出口)
    if e_at:
        return BY_FLOW.get(e_src, BY_OTHER), d_why, e_at
    if missing is None and status is not None:
        ended = error_taxonomy.classify_reasons(error_taxonomy.split_reasons(unpub)).code == "EXPIRED"
        return ENDED if ended else BY_WALMART, unpub or status, None
    return "没有删除记录", "", missing


def lost_items(raw: dict, as_of: date, late: list | None = None, ready: list | None = None, why: dict | None = None) -> list[dict]:
    """输入:取数产物(+ 收集器)(+ `stock()` 产物 + {ASIN: 为什么不算手里的货})→ 输出:近 90 天(`LOST_DAYS`)卖过、现在不在架的
    (店, SKU),按销售额从高到低;过了季、现在再上先不上的款(`season.Tide.late`)不算,找回来也卖不了。`late` 给了就把这样没算进来的
    (店, SKU, 过季 / 季末) 填进去,摘要要分开数出来。

    `who` 是谁下的:系统删除链(有处置记录)/ 删除表、系统换码重上、系统的其他流程(只有提交事件,`BY_FLOW`)/ 沃尔玛下架 /
    结束日期已过 / 没有删除记录(`_left`);店铺或支付状态不正常、本周没参与的店(`raw["stopped"]`)里卖过的款不管目录里什么样,
    都是「店铺停了」,原因写那家店停在哪个状态;其中还挂在那家店里的(`on`:目录行在、状态是在售)没被下架,原因后面写明
    `STILL_ON`,下架日期空着,摘要另数;
    `at` 下架日期:我们删的写执行那天,其余的写离开货架那一刻(`_SQL_ITEMS` 算的那一个,和产出表同一份;查不到 = None);
    `stock` 采购现在有没有货(`IN_STOCK` / `NO_STOCK` / `STALE`):要近 `FRESH_DAYS` 天采到过才算数,一两个月前的「有货」说明不了现在;
    `elsewhere` 是这个 ASIN 现在还在哪家店在架(我们自己的店,规划外的也算,不用再找回);
    `again` `how` 分配现在能不能重新上、为什么:**和发牌同一道闸**,就看它在不在手里的高产货里(`ready`)、归属店收不收得了
    (收得了、没有归属店的能上);不在里面的写 `why` 给的原因,`why` 里也没有的就是没过审或近两周没采到。没给 `ready` = 没问,
    `again` 是 None。
    """
    snaps, hand = {s[0]: s for s in raw["snaps"]}, {x["asin"]: x for x in ready or ()}
    gone = {(i[0], i[1]): i[7] for i in raw["items"] if not i[6]}
    sold = defaultdict(lambda: [0, 0.0, None, None])
    for store, sku, asin, at, amount, _po in raw["orders"]:
        if (as_of - _day(at)).days > LOST_DAYS:
            continue
        s = sold[store, sku]
        s[0] += 1
        s[1] += amount
        s[2] = max(s[2] or _day(at), _day(at))
        s[3] = s[3] or asin or sku_asin.pick_asin(None, sku)
    out = []
    for row in raw["lost"]:
        store, sku, name = row[:3]
        n, money, last, asin = sold[store, sku]
        snap = snaps.get(asin)
        if off := raw["tide"].late(asin, *(raw["goods"].get(asin) or (name, None)), as_of,
                                   *season.parse_rank(snap[5] if snap else None), _day(snap[4]) if snap and snap[4] else None):
            if late is not None:
                late.append((store, sku, off.label))
            continue
        (who, said, at), on = _left(row), store in raw["stopped"] and row[3] is None and row[4] == "PUBLISHED"
        if store in raw["stopped"]:
            who, said, at = STORE_OFF, raw["stopped"][store] + (f";{STILL_ON}" if on else ""), None if on else at
        at, got = at or gone.get((store, sku)), hand.get(asin)
        fresh, fit = bool(snap) and (as_of - _day(snap[4])).days <= FRESH_DAYS, got["fit"] if got else None
        out.append({"store": store, "sku": sku, "asin": asin, "orders": n, "money": round(money, 2),
                    "last": last, "who": who, "why": (said or "")[:200], "at": _day(at) if at else None, "on": on,
                    "stock": STALE if not fresh else NO_STOCK if no_stock(snap[2], snap[3]) else IN_STOCK,
                    "elsewhere": "、".join(sorted(raw["shelf"].get(asin, ()))),
                    "again": None if ready is None else fit in (FITS, NO_OWNER),
                    "how": "" if ready is None else (why or {}).get(asin, NOT_READY if asin else "认不出是哪一款") if not got
                    else f"归属店 {got['store']} {FITS}" if fit == FITS else f"{NO_OWNER},发牌时分给收得了的店" if fit == NO_OWNER else fit})
    out.sort(key=lambda x: (-x["money"], x["store"], x["sku"]))
    return out
