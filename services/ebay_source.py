"""eBay 链读亚马逊货源数据的入口(只读;设计 §3.2、§7.2)。

沃尔玛侧代码只调用不修改,而它的「取最近一次观测」是嵌在自己的 SQL 里的
(按沃尔玛在线商品驱动),拿不出来单用。所以这里用**同一个口径**另写一条只读
查询:每个 ASIN 取最近一次采集,邮编校验对不上的观测不算(与
`services/amz_source` 的 `_SQL`、`services/maintenance_intents` 的取数逐条对应)。

「货源现在能不能卖」只有一个出处 `stock_verdict`(三态:能卖 / 不能卖 / 这次没读出来):
上架判「能不能上」(`sellable`,没读出来算不能上)、同步判「放 5 件、改 0 件还是不动」
都问它。判据是沃尔玛侧定过稿的那一份(`maintenance_intents.classify`,只传货源侧的
信号)加库存门槛(`amz_source.MIN_INVENTORY`),eBay 不另写一套。

⚠ 与沃尔玛侧**有意不同**的一处:沃尔玛的维护链对「没采到数量」写 0
(`store_limits.stock_for` 的 no_count,所有者 2026-09-25 定稿);eBay 的设计 §7.2 写明
「读不到不是无货」——所以这里把「没读出来」单列一态,同步遇到它**不动**,不清零。
"""

from dataclasses import dataclass

from registry import db, ebay, resources
from services import amz_source, maintenance_intents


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


def stock_verdict(o: Observation) -> tuple[bool | None, str]:
    """输入:一次观测 → 输出:(True 能卖 / False 不能卖 / None 这次没读出来, 原因)。

    **没读出来**(None)的两种:最近一次采集没成功(被拦截、解析失败、超时等 —— 这种快照
    也会落库,但字段是空的);页面采到了,却连有没有货都看不出来。两种都不是「无货」。
    **不能卖**(False)要有正面证据:亚马逊已下架、货源是二手/翻新、不可售、无购物车、
    缺货(`maintenance_intents.classify` 命中任何一档),或亚马逊可见库存低于门槛。
    有货但没采到具体数量时按沃尔玛侧同一个保守量算(`amz_source.IN_STOCK_QTY`)。
    ⚠ 调用方要先判观测新不新鲜:这里只回答「按这次观测看」。
    """
    outcome = str(o.outcome or "").strip().lower()
    if outcome and outcome not in (ebay.SCRAPE_OK, ebay.SCRAPE_GONE):
        return None, f"亚马逊最近一次采集没成功(结局 {outcome})"
    action, _code, text = maintenance_intents.classify(
        outcome=o.outcome, stock_status=o.stock_status, stock_state=o.stock_state,
        offer_condition=o.offer_condition)
    if action:
        return False, f"亚马逊货源现在不能卖:{text}"
    stock = o.stock_count
    if stock is None and str(o.stock_state or "") == "in_stock":
        stock = amz_source.IN_STOCK_QTY
    if stock is None:
        return None, "亚马逊库存未知"
    if stock < amz_source.MIN_INVENTORY:
        return False, f"亚马逊库存不足 {amz_source.MIN_INVENTORY}"
    return True, ""


def sellable(o: Observation) -> tuple[bool, str]:
    """输入:一次观测 → 输出:(货源现在能不能卖, 不能卖的原因)。给上架用。

    `stock_verdict` 的二态版:没读出来也算不能上(未知不当有货)。
    """
    verdict, why = stock_verdict(o)
    return verdict is True, why
