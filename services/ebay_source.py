"""eBay 链读亚马逊货源数据的入口(只读;设计 §3.2、§7.2)。

沃尔玛侧代码只调用不修改,而它的「取最近一次观测」是嵌在自己的 SQL 里的
(按沃尔玛在线商品驱动),拿不出来单用。所以这里用**同一个口径**另写一条只读
查询:每个 ASIN 取最近一次采集,邮编校验对不上的观测不算(与
`services/amz_source` 的 `_SQL`、`services/maintenance_intents` 的取数逐条对应)。

判断「有货没货、是不是二手货源」不在这里做,调用方用沃尔玛侧现成的判据
(`maintenance_intents.classify` / `used_offer`)。
"""

from dataclasses import dataclass

from registry import db, ebay, resources
from services import amz_source


@dataclass(frozen=True)
class Observation:
    """一个 ASIN 的产品主档与最近一次观测。`scraped_at` 为 None = 从没采到过。"""
    asin: str
    audit_status: str | None
    browse_node_id: str | None
    scraped_at: object
    fresh: bool                      # 观测在 OBSERVATION_MAX_AGE_HOURS 之内
    outcome: str | None              # 采集结局(not_found = 亚马逊已下架)
    price: float | None
    shipping: float | None           # None = 没采到,不是免运费
    stock_count: int | None          # None = 没采到,不是 0
    stock_state: str | None
    stock_status: str | None         # 亚马逊在架状态原文
    offer_condition: str | None      # 购物车 offer 的品相(二手/翻新判据的输入)


_SQL = f"""
SELECT a.asin, p.audit_status, p.browse_node_id, s.scraped_at,
       coalesce(s.scraped_at >= now() - make_interval(hours => %(fresh_h)s::int), false) AS fresh,
       s.outcome, s.price, s.shipping, s.stock_count, s.stock_state,
       s.stock_status, s.offer_condition
FROM unnest(%(asins)s::text[]) AS a(asin)
LEFT JOIN catalog.products p ON p.marketplace = %(mkt)s AND p.asin = a.asin
LEFT JOIN LATERAL (
    SELECT scraped_at, outcome, price, shipping, stock_count, stock_state,
           raw ->> 'stock_status' AS stock_status,
           raw ->> '{resources.AMZ_OFFER_CONDITION_KEY}' AS offer_condition
    FROM catalog.snapshots l
    WHERE l.marketplace = %(mkt)s AND l.asin = a.asin
      AND coalesce(l.scrape_params ->> 'zip_verify', '') <> 'mismatch'
    ORDER BY l.scraped_at DESC
    LIMIT 1
) s ON true
"""


def observations(asins) -> dict[str, Observation]:
    """输入:ASIN 列表 → 输出:{asin: Observation}(每个都有一行;没采到过的 scraped_at 为 None)。"""
    want = sorted({str(a) for a in asins if a})
    if not want:
        return {}
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL, {"asins": want, "mkt": amz_source.MARKETPLACE,
                           "fresh_h": ebay.OBSERVATION_MAX_AGE_HOURS})
        rows = cur.fetchall()
    out = {}
    for (asin, audit, node, scraped_at, fresh, outcome, price, shipping, stock_count,
         stock_state, stock_status, offer_condition) in rows:
        out[asin] = Observation(
            asin=asin, audit_status=audit, browse_node_id=(str(node).strip() or None) if node else None,
            scraped_at=scraped_at, fresh=bool(fresh), outcome=outcome,
            price=float(price) if price is not None else None,
            shipping=float(shipping) if shipping is not None else None,
            stock_count=stock_count, stock_state=str(stock_state) if stock_state else None,
            stock_status=stock_status, offer_condition=offer_condition)
    return out
