"""feed_reject_backfill — 历史上架回执里「理由明确的拒绝」补进产品事件与黑名单(一次性)。

用法(**手动跑,不进调度**;缺省即真跑,先空跑看规模):
  python cli.py feed_reject_backfill --dry-run     # 判据照算、整段回滚,只报数
  python cli.py feed_reject_backfill               # 真跑

为什么要有这条(所有者 2026-12-22):上架被拒的理由从 2026-12-22 起由
`services/feed_track.record_rejects` 当场归类入账;在那之前只认三个写死的错误码,
其余政策拒 / 知产拒全部当普通失败,理由躺在 `ops.feed_item_errors` 里没人读 ——
这些品在别的店照样会被提交。本工作流把存量按**同一个函数**过一遍。

⚠ 连带后果(空跑摘要会报数):新进黑名单的 ASIN 若此刻还在别的店在架,第二天
13:00 的 product_chain 会按 ASIN 黑名单把它们判拒、建删除建议并执行;知产 / 品牌类
的拒绝还会把**整个品牌**放进品牌黑名单,同品牌没被点名的在架商品一样会被删 ——
这是黑名单既有的语义,不是本工作流另加的动作,所以动手前先看空跑报的两个数。
幂等:已有同 (feed_id, SKU) 归类事件的不再处理,重复跑补 0 条。
"""

import logging

from registry import db
from services import audit_phase0, error_taxonomy, feed_track, walmart_catalog

DANGEROUS = True        # 写黑名单 ⇒ 次日会触发在架同款的删除建议

logger = logging.getLogger("workflows.feed_reject_backfill")

_SQL_PICK = f"""
SELECT f.store, f.sku, f.feed_id, f.feed_type, f.workflow,
       coalesce(f.resolved_at, f.submitted_at) AS at,
       jsonb_agg(jsonb_build_object('code', e.code, 'field', e.field,
                                    'description', e.description)
                 ORDER BY e.seq) AS errs,
       {feed_track.FEED_REFUSED_SQL} AS refused
FROM ops.feed_items f
JOIN ops.feed_item_errors e ON e.feed_id = f.feed_id AND e.sku = f.sku
WHERE f.feed_type = 'MP_ITEM' AND f.status = 'failed'
  AND NOT EXISTS (
      SELECT 1 FROM catalog.product_events v
      WHERE v.store = f.store AND v.sku = f.sku
        AND v.event = 'problem_categorized'
        AND v.detail->>'feed_id' = f.feed_id)
GROUP BY f.store, f.sku, f.feed_id, f.feed_type, f.workflow, at, refused
ORDER BY at
"""


def run(params: dict) -> str:
    """输入:params(无业务参数)→ 输出:补账摘要(空跑整段回滚)。"""
    execute = bool(params.get("execute"))
    with db.pg_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(_SQL_PICK)
            got = [r for r in cur.fetchall() if feed_track.is_listing(r[3], r[4])]
        rows = [{"store": st, "sku": sku, "feed_id": fid, "errs": errs,
                 "occurred_at": at}
                for st, sku, fid, _ft, _wf, at, errs, refused in got if not refused]
        note, items, brands = feed_track.record_rejects(conn, rows)
        # 只数够格永久拉黑的:PT 选错这类理由明确、但不进黑名单的,波及不到在架
        n_asin, live, stores = walmart_catalog.count_on_sale(
            conn, [(it["store"], it["sku"]) for it in items
                   if error_taxonomy.is_permanent(it["category"],
                                                  it["unlisted_term"])])
        b_live, b_stores = walmart_catalog.count_brand_on_sale(
            conn, [k for b in brands if (k := audit_phase0.brand_gate_key(b))])
        if not execute:
            conn.rollback()
    head = "" if execute else "🧪 [DRY-RUN] 一行未写;真跑会是:"
    scope = f"历史上架失败回执 {len(rows)} 条"
    if len(got) > len(rows):
        scope += f"(另有整 feed 拒收 {len(got) - len(rows)} 条不算:一条报错摊给了全 feed)"
    if not items:
        return f"{head}{scope},没有理由明确而未入账的"
    lines = [f"{head}{scope} → {note}"]
    if live:
        lines.append(f"⚠ 够格拉黑的 {n_asin} 个 ASIN 此刻仍有 {live} 条在架"
                     f"(涉及 {stores} 家店):进黑名单后,下一轮 product_chain "
                     f"会建删除建议并执行")
    if b_live:
        lines.append(f"⚠ 新进品牌黑名单的 {len(brands)} 个品牌此刻共有 {b_live} 条在架"
                     f"(涉及 {b_stores} 家店),同样会被删除,含没被点名的商品:"
                     f"{'、'.join(brands[:30])}{'…' if len(brands) > 30 else ''}")
    return "\n".join(lines)
