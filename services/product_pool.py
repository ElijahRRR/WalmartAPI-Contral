"""候选池:打分所需的全部取数,一处定义。

`alloc_products`(体检)与 `alloc_plan`(真分配)必须看到**逐字相同**的候选池
与逐字相同的分数 —— 体检说"可分配 27 万",分配实际只认 19 万,那份体检就是
假的。两边各写一遍 SQL 是这个项目反复栽跟头的地方(报告与回填的行口径、
两套 `_SQL_ONLINE`、重复的 `MAX_LEAD_DAYS`),所以取数与打分都只留这一份。

**只取数与打分,不做业务判断**:占用怎么排除、批量怎么切、分给谁,
全在调用方(见三条铁律第二条的同理:这里越界就会出现两套分配口径)。

**过季的在硬闸这一步就拦下**(2026-12-24;12-29 起看亚马逊排名,12-30 起也看季节日历):过了季、快到季末,现在先不上的款
(`season.held_back`)不打分、不分配。每周下架计划按同一套数据把过季的下掉(`store_review`),这里不拦的话,
刚腾出来的位置又分给它们。**拦的是选货这一步**:已经派了工、还没上架的不追回。
"""

import logging
from datetime import date

from services import amz_source, product_score as ps, season

logger = logging.getLogger("services.product_pool")

# 口径与 amz_source._SQL 同源(LATERAL 取最近一次采集,zip_verify='mismatch'
# 的观测不算);评分/评论从 raw 取 —— 契约字段表没登记,但 2026-08-15 P2
# 探针实测命中率 100%。
# `fulfillment` 就是渠道闸的产品侧(raw->>'is_fba'),**必须走这条 LATERAL**:
# 裸 JOIN latest_snapshot 会因 scrape_params 分组让一个 ASIN 出多行。
_SQL_POOL = """
SELECT p.asin, p.brand, p.slow ->> 'manufacturer', p.walmart_pt, r.category,
       s.price, s.shipping, s.stock_count, s.stock_state, s.delivery_days,
       s.raw ->> 'rating'        AS rating,
       s.raw ->> 'review_count'  AS reviews,
       s.raw ->> 'is_fba'        AS fulfillment
FROM catalog.products p
JOIN catalog.risk_product_types r ON r.product_type = p.walmart_pt
LEFT JOIN LATERAL (
    SELECT price, shipping, stock_count, stock_state, delivery_days, raw
    -- ⚠ 直接读 catalog.snapshots,不读 latest_snapshot 视图(2026-09-26 全仓慢查询排查):
    --   视图是全表 DISTINCT ON,LATERAL 每探一次都把该 ASIN 全部历史快照读出来排序;
    --   直接读走 snapshots_mkt_asin_scraped_idx,从最新往回摸到第一条非 mismatch 即停。
    --   结果逐行相同:mismatch 只看 scrape_params(视图的分组键),全体非 mismatch
    --   观测里最新那条必是它那一组的最新一条。
    FROM catalog.snapshots ls
    WHERE ls.marketplace = p.marketplace AND ls.asin = p.asin
      AND coalesce(ls.scrape_params ->> 'zip_verify', '') <> 'mismatch'
    ORDER BY ls.scraped_at DESC LIMIT 1
) s ON true
WHERE p.marketplace = 'US'
  AND p.audit_status = 'approved'
  AND p.title IS NOT NULL AND btrim(p.title) <> ''
  AND p.walmart_pt IS NOT NULL AND p.walmart_pt <> 'unknown'
  AND btrim(coalesce(r.category, '')) <> ''
"""

# 点名分配(口径 #19)的池口白名单:**在 SQL 里筛,不是拉全库再过滤**。
# 全库 LATERAL 取最近快照要跑几十万行,点名只有几十个 ASIN,筛在库里是几毫秒;
# 拉回来再过滤则每次点名都付一遍全库分配的取数成本。追加在 WHERE 末尾,
# 缺省路径(asins=None)的 SQL 逐字不变 —— 体检与全库分配看到的池子还是同一个。
_POOL_ASIN_FILTER = "  AND p.asin = ANY(%(asins)s)\n"

# 过审款的标题与类目链:过季的「词」从它来。另开一条,不往 _SQL_POOL 里加列
_SQL_TITLES = """
SELECT p.asin, p.title, p.browse_node_chain FROM catalog.products p
WHERE p.marketplace = 'US' AND p.audit_status = 'approved' AND btrim(coalesce(p.title, '')) <> ''
"""

# 窗口内销量与销售额:**按 asin 聚合**(A1.5 补的列,99.2% 行有值)。
# asin IS NULL 的行进不了这个维度 —— 它们只在店×SKU 维度起作用。
# ⚠ 金额是**毛额**(未扣退款):逐产品的退款只有 API 期算得出(§7.4e),
# 拿它当净额会与店铺侧的净额口径混淆。报告里必须标明"毛额"
_SQL_SALES = """
SELECT asin, sum(coalesce(qty, 0))::bigint AS units,
       sum(coalesce(product_amount, 0))::numeric AS gross
FROM orders.order_lines
WHERE asin IS NOT NULL
  AND order_date >= %(as_of)s::timestamptz - make_interval(days => %(days)s)
  AND order_date <  %(as_of)s::timestamptz
  AND coalesce(sale_status, '') <> 'Cancelled'
GROUP BY asin
"""

# 全历史销量/销售额(**不进打分**,只给报告看)。两年订单已入库,其中
# `source='历史数据'` 那批只有下单时间/店铺/PO/SKU/品名/数量/金额 —— 数量与
# 金额是有的,所以这个维度对历史期同样成立(退款不成立,见上)
_SQL_SALES_ALL = """
SELECT asin, sum(coalesce(qty, 0))::bigint AS units,
       sum(coalesce(product_amount, 0))::numeric AS gross,
       min(order_date)::date AS first_sold, max(order_date)::date AS last_sold
FROM orders.order_lines
WHERE asin IS NOT NULL AND coalesce(sale_status, '') <> 'Cancelled'
GROUP BY asin
"""

# 退货率的分母只能是**同期 API 行**:历史导入行没有退款数据,拿它们当分母
# 会把退货率系统性稀释(§7.4e)。所以这里显式只算 source IS NULL 的行
_SQL_REFUND = """
WITH o AS (
    SELECT asin, order_line_id, coalesce(qty, 0) AS qty
    FROM orders.order_lines
    WHERE asin IS NOT NULL AND source IS NULL
      AND order_date >= %(as_of)s::timestamptz - make_interval(days => %(days)s)
      AND order_date <  %(as_of)s::timestamptz
      AND coalesce(sale_status, '') <> 'Cancelled'
), r AS (
    SELECT order_line_id, sum(coalesce(refunded_qty, 0)) AS rq
    FROM orders.return_lines
    WHERE order_line_id IN (SELECT order_line_id FROM o)
    GROUP BY order_line_id
)
SELECT o.asin, sum(o.qty)::bigint AS sold,
       sum(coalesce(r.rq, 0))::bigint AS returned
FROM o LEFT JOIN r ON r.order_line_id = o.order_line_id
GROUP BY o.asin
"""

# ⚠ `missing_times` 必须一起查:`risk_penalty` 要用它判「消失够不够 3 次」,
# 漏这一列等于该项永不扣分(0 >= 3 恒假),而且**不会报错**
_SQL_RISK = """
SELECT asin, delete_times, unexplained_missing, missing_times, audit_reject_times
FROM catalog.product_risk
WHERE delete_times > 0 OR unexplained_missing OR audit_reject_times > 0
"""


def load(conn, win: dict, asins: list | None = None) -> dict:
    """输入:连接 + 销量窗口(+ 点名 ASIN 白名单)→ 输出:{pool, season, season_err, sales, gross, refund, risk, risk_err}。

    `season` = {ASIN: 为什么现在先不上},按窗口右端那天判(`_late`);`season_err` = 这道闸拦得不对的话是哪里不对
    (`season.Tide.gate`,整句;None = 没毛病)。排名不够新的时候闸照旧用记得的退潮词拦,只是那以后才过季的货拦不住;
    一条前一成的排名线都算不出来的时候,排名再好的候选也拦着;季节日历用不了的时候,带季节词的候选没按日历拦:都**必须让人看见**。

    `product_risk` 读不到只降级(黑历史罚分全为 0)并把错误回传 —— 视图缺了
    不该拖垮整条分配链,但**必须让人看见**,否则"这批怎么没人扣分"查不出来。

    `asins` 给了就只取这些 ASIN 的池行(点名分配,口径 #19);**准入条件
    一条不少**(美站 / 已审核 / 有标题 / PT 已映射 / 大类可解析)—— 点名的品
    不在池里,调用方要自己回库查是哪一条把它挡在池外。销量/退货/黑历史三份
    维度照旧按窗口聚合(它们是按 ASIN 的字典,多取的键只是没人查)。
    """
    with conn.cursor() as cur:
        if asins is None:
            cur.execute(_SQL_POOL)
        else:
            cur.execute(_SQL_POOL + _POOL_ASIN_FILTER, {"asins": list(asins)})
        pool = cur.fetchall()
        late, season_err = _late(conn, date.fromisoformat(win["as_of"][:10]), asins)
        cur.execute(_SQL_SALES, win)
        rows = cur.fetchall()
        sales = {a: int(u) for a, u, _g in rows}
        gross = {a: float(g or 0) for a, _u, g in rows}
        cur.execute(_SQL_REFUND, win)
        refund = {a: (int(s), int(r)) for a, s, r in cur.fetchall()}
        try:
            cur.execute(_SQL_RISK)
            risk = {a: {"delete_times": d, "unexplained_missing": um,
                        "missing_times": mt, "audit_reject_times": ar}
                    for a, d, um, mt, ar in cur.fetchall()}
        except Exception as e:                  # noqa: BLE001
            conn.rollback()
            risk, risk_err = {}, str(e).strip().splitlines()[0]
        else:
            risk_err = None
    return {"pool": pool, "season": late, "season_err": season_err, "sales": sales, "gross": gross, "refund": refund,
            "risk": risk, "risk_err": risk_err}


def _late(conn, today: date, asins: list | None) -> tuple[dict[str, str], str | None]:
    """输入:连接 + 今天 + 点名 ASIN 白名单 → 输出:({ASIN: 硬闸原因}, 这道闸拦得不对的话是哪里不对):过了季、快到季末,现在先不上的过审款。

    标题逐款过一遍退潮词和季节日历(`season.Tide.term`、`season.Tide.closed`,都先粗筛),只把带退潮词的、当过季下掉过的、日历要拦的
    那些交给 `season.held_back`。原因括号前面是归类名:过季,或者快到季末(这一季还没过完的不叫过季,`season.Off.label`)。
    """
    tide = season.load(conn, today)
    if not (tide.terms or tide.gone or tide.marks):
        return {}, tide.gate(today)
    with conn.cursor(name="pool_titles") as cur:
        cur.execute(_SQL_TITLES + ("" if asins is None else _POOL_ASIN_FILTER), None if asins is None else {"asins": list(asins)})
        maybe = {a: (title, chain) for a, title, chain in cur
                 if a in tide.gone or tide.term(title, chain) or tide.closed(title, today)}
    late = season.held_back(conn, tide, today, maybe)
    return {a: f"{off.label}({off.kind},先不上)" for a, off in late.items()}, tide.gate(today)


def lifetime_sales(conn) -> dict:
    """输入:连接 → 输出:{asin: {units, gross, first_sold, last_sold}}(全历史)。

    **不进打分**,只给报告看 —— 分数用的是窗口内销量(§7.6),拿全历史当信号
    会让一个三年前卖得好、现在没人要的品一直高分。单独一个函数就是为了让
    "它不参与打分"这件事在调用处也看得见。
    """
    with conn.cursor() as cur:
        cur.execute(_SQL_SALES_ALL)
        return {a: {"units": int(u), "gross": float(g or 0),
                    "first_sold": f, "last_sold": l}
                for a, u, g, f, l in cur.fetchall()}


def norm_channel(fulfillment) -> str | None:
    """输入:快照里的 is_fba 原文 → 输出:FBA / FBM,认不出归 None(**不猜**)。

    渠道闸的产品侧只有这一个归一口:打分产物与点名分配表的「配送方式」列
    都从这里出,两处各写一遍 upper+白名单迟早分叉。
    """
    from services import store_targets           # 只为 CHANNELS 白名单,避免循环
    ch = (fulfillment or "").strip().upper() or None
    return ch if ch in store_targets.CHANNELS else None


def score_all(data: dict, gated_by_asin: dict | None = None) -> tuple[list, dict]:
    """输入:`load()` 产物(+ 可选的逐 ASIN 淘汰原因收集器)→ 输出:(打过分的候选 list, 硬闸淘汰计数)。

    每个元素:{asin, brand, manufacturer, pt, category, channel, score,
              base, bonus, penalty, why, missing, sales, rating, reviews, lead}
    `channel` 已归一到 FBA/FBM;认不出的值归 None(**不猜**,由调用方决定
    是丢是留 —— 猜错等于把 FBM 的货分给 FBA 店)。
    `gated_by_asin` 给了就把每个被硬闸挡下的 ASIN 的**完整原因**填进去
    (点名分配要逐行写「未分配原因」;计数那份只留括号前的归类名)。
    """
    out, gated = [], {}
    for (asin, brand, manuf, pt, cat, price, shipping, stock, stock_state,
         lead, rating, reviews, ful) in data["pool"]:
        row = {"price": float(price) if price is not None else None,
               "shipping": float(shipping) if shipping is not None else None,
               "stock": stock, "stock_state": stock_state}
        why = ps.gate(row, amz_source.MIN_INVENTORY, amz_source.IN_STOCK_QTY) or data.get("season", {}).get(asin)
        if why:
            k = why.split("(")[0]
            gated[k] = gated.get(k, 0) + 1
            if gated_by_asin is not None:
                gated_by_asin[asin] = why
            continue
        sold, ret = data["refund"].get(asin, (0, 0))
        r = ps.score({"sales": data["sales"].get(asin),
                      # ⚠ 销售额必须一起传:`norm_sales` 的权重大头在它身上,
                      # 漏了这个键会静默退化成"只按件数打分"(不会报错)
                      "gross": data.get("gross", {}).get(asin),
                      "rating": rating, "reviews": reviews, "lead": lead,
                      "refund": (ret / sold if sold else None)},
                     data["risk"].get(asin))
        out.append({"asin": asin, "brand": brand, "manufacturer": manuf,
                    "pt": pt, "category": cat,
                    "price": row["price"], "shipping": row["shipping"],
                    "gross": data.get("gross", {}).get(asin),
                    "channel": norm_channel(ful),
                    "score": r["score"], "base": r["base"], "bonus": r["bonus"],
                    "penalty": r["penalty"], "why": r["why"],
                    "missing": r["missing"], "sales": data["sales"].get(asin),
                    "rating": rating, "reviews": reviews, "lead": lead})
    return out, gated
