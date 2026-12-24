"""产品事件账本积木(catalog.product_events):SKU(=ASIN)一生的病历。

事件码唯一出处 = **本文件下方的常量与 EVENTS 集合**(2026-08-11 起是代码级
约束,不再只是 docstring 约定):record_many 对未登记的码直接抛错。
此前全仓散着字符串字面量,拼错不报错——账本是只追加的,消费方按精确字符串
过滤,一个拼错的码意味着那些事件**永远查不到**,而写入时一声不吭。
schema.sql / db_schema.md 里的清单只是导览,以这里为准(三处清单曾各漂各的:
maintenance_submitted、problem_categorized 发了大半个月都没登记)。

事件码(新增先在下方登记常量,再使用):
  item_appeared          catalog_sync 观测到新上架(店铺目录里首次/重新出现为新行)
  item_reappeared        曾标缺席(missing_since)后又被扫到
  item_missing           本轮全量扫未见(被删/被平台移除的观测事实)
  status_changed         published_status 变化(detail 含 old/new/官方原因)
  delete_submitted       提交 DELETE_ITEM(detail 含 feed_id/操作原因);来源
                         product_clear(飞书驱动)、problem_product_cleanup、
                         maintenance(采集永久偏移,detail.reason=variant_offset
                         ——维护类不入病历的唯一例外)——按 source 字段区分
  retire_submitted       product_clear 提交 RETIRE_ITEM
  maintenance_submitted  problem_product_cleanup 的**反补**提交(MP_MAINTENANCE
                         仅此来源入病历,见 receipt_in_ledger;"反补满 2 次
                         转删"的计数就数它,漏发 = 过期商品被无限反补)
  problem_categorized    problem_product_cleanup 的问题归类快照(13 类之一,
                         detail 含 category/name/reason;类别未变不重复记)
  match_submitted        match_listing 提交跟卖 MP_ITEM_MATCH(上架类=生死事件;
                         注意跟卖商品无 amz 侧身份,sku≠asin 是此类行的例外)
  list_submitted         list_new 提交上架 MP_ITEM(L2d 接线;回执
                         list_feed_{success|failed} 由 feed_track 白名单放行)
  {delete|retire|maintenance}_feed_{success|failed}
                         feed 终态的逐 SKU 回执(feed_track 写;success 是
                         沃尔玛的一面之词,删除以观测核验为准)
  delete_verified        观测核验:回执成功且商品确实从目录消失
  delete_not_effective   观测核验:回执成功但宽限期后商品仍在架(真实案例,
                         所有者实证)——告警,人工处置
  product_ingested       product_ingest 新 ASIN 首次入库(审核迁入批次 A 登记,
                         批次 B 接线写入;detail 建议含 source_id/slow_hash)
  audit_passed           product_audit 审核通过(批次 B 起写;detail 建议含
                         walmart_pt/audit_version/run_id)
  audit_rejected         product_audit 审核拒绝(批次 B 起写;detail 建议含
                         reason/rule_code/run_id)

原则:只追加永不改;回执与观测分开记,互相印证。

上架拦截口径(所有者 2026-08-12):**防呆=黑名单,不看删除史**——拦
"出现过侵权/审查等拉黑类别"的(catalog.asin_blacklist / brand_blacklist,
由 problem_categorized 时间线按最新类别投影),不拦"因产品问题删过"的
(可修复类删除后重上是正常经营)。product_risk 视图因此只是**风险档案
查询入口**(人工/AI SELECT),不是拦截条件;list_new 仅用其
unexplained_missing 标志做"疑似平台下架"的报警(不拦截)。

读侧视图(schema.sql 定义,人工/AI SELECT 入口,身份键一律
coalesce(asin, sku)):product_risk(全局风险档案,**含审核维度**)/
product_risk_store(店铺维度:"这个产品在哪些店被删过几次")/
status_changes(平台状态迁移与官方下架原因)/ feed_failures(五类 feed
的逐 SKU 失败回执)/ **audit_listing_conflicts**(审核结论 × 上架现状)。

⚠ **审核事件的 store 是 NULL**(审核不分店铺,一个 ASIN 一个结论),所以
audit_passed/audit_rejected 进得了全局 product_risk,却进不了
product_risk_store(那个视图 WHERE store IS NOT NULL)。要回答"哪个店里
哪些产品拒了还挂着",必须走 audit_listing_conflicts —— 它拿全局审核结论
JOIN 店铺维度的现状表。problem_scan 的"审核判拒仍在架"就是它的消费方。

这两个码 2026-08-14 前**零读者**:全库 119 万条事件写了没人看,而
"审核拒了但还在架"却要靠现拼 JOIN 回答。所有者定稿:接消费端而不是停写
——病历的价值本就是把审核结论、上架动作、平台观测串在一条时间线上。

审核接缝落地(2026-08-13 批次 A):入库/审核三码已登记(product_ingested /
audit_passed / audit_rejected),写入方 product_ingest 与 product_audit 在
批次 B 接线。登记先行不算休眠码——批次序列已定稿
(docs/audit_migration_plan.md 第十一节),写入方已在路上。

入账边界(所有者定稿 2026-08-07):病历只记**产品生死**(删除/停用/反补)
与观测事实。标题/价格/库存维护(含清库存)一律不进——清库存是店铺维度的
运营操作;此类操作的流水在 ops.feed_log/feed_items,现状在
catalog.walmart_items 快照,若引发平台下架等后果,由 catalog_sync 的
status_changed 观测自动入账(动作不记,生死后果必记)。
⚠ 「本系统不设店铺维度病历」这句 2026-08-30 被所有者推翻:店铺维度账本
已立(ops.store_events,见 services/store_events.py,TRO 封店预警需求)。
两本账分工不变:本表记产品生死,店铺账本记店铺状态迁移/风险波及/按轮汇总
的运营动作 —— 逐 SKU 维护流水仍然哪本都不进(在 ops.feed_items)。
"""

import json
import logging

from services import sku_asin

logger = logging.getLogger("services.product_events")

_FEED_KIND = {"DELETE_ITEM": "delete", "RETIRE_ITEM": "retire",
              "MP_MAINTENANCE": "maintenance", "MP_ITEM_MATCH": "match",
              "MP_ITEM": "list"}

# ── 事件码常量(唯一出处;新增先在此登记)──────────────────────────────────────
ITEM_APPEARED = "item_appeared"
ITEM_REAPPEARED = "item_reappeared"
ITEM_MISSING = "item_missing"
STATUS_CHANGED = "status_changed"
DELETE_SUBMITTED = "delete_submitted"
RETIRE_SUBMITTED = "retire_submitted"
MAINTENANCE_SUBMITTED = "maintenance_submitted"
MATCH_SUBMITTED = "match_submitted"
LIST_SUBMITTED = "list_submitted"
PROBLEM_CATEGORIZED = "problem_categorized"
DELETE_VERIFIED = "delete_verified"
DELETE_NOT_EFFECTIVE = "delete_not_effective"
PRODUCT_INGESTED = "product_ingested"
AUDIT_PASSED = "audit_passed"
AUDIT_REJECTED = "audit_rejected"
# 码级事件(SKU 改造批次 0a 登记;写入点是 services/sku_codec.abandon,批次 2 接线)。
# 提前登记零副作用:EVENTS 只是 record_many 的入参校验白名单,不登记就会在批次 2
# 当场抛 ValueError。detail 结构约定(**必须带 source_key** —— 不透明码在 asin
# 列里提不出来,list_new 的代际过滤读的是 detail->>'source_key'):
#   sku_abandoned:{old_sku, reason, source_type, source_key, burned_upcs}
#   sku_replaced :{old_sku, new_sku, reason, source_type, source_key, burned_upcs}
SKU_ABANDONED = "sku_abandoned"
SKU_REPLACED = "sku_replaced"
# 回执码具名常量:回执事件码由 `{kind}_feed_{status}` 派生(见下面 EVENTS 的
# 推导式),本身没有名字 —— SQL 里需要它时引用本常量,**不写字面量**:
# _FEED_KIND 一改取值,写字面量的那条 SQL 会静默返回空集(闸门形同虚设,
# 而且不报错)。RETIRE:list_new 的退役冷却闸 + sku_locked_heal;
# DELETE:本模块 _VERIFY_SQL 的删除核验起点(批次 3 还要再用一次)。
# 守门 tests/test_sku_guard.py 扫 services/ 与 workflows/ 下的 `_feed_success`
# 字面量,白名单只有本文件。
RETIRE_FEED_SUCCESS = f"{_FEED_KIND['RETIRE_ITEM']}_feed_success"
DELETE_FEED_SUCCESS = f"{_FEED_KIND['DELETE_ITEM']}_feed_success"
# 回执失败 = 那一次没删成 / 没停成(`services/store_review` 查「谁下架的」时要排除)
RETIRE_FEED_FAILED = f"{_FEED_KIND['RETIRE_ITEM']}_feed_failed"
DELETE_FEED_FAILED = f"{_FEED_KIND['DELETE_ITEM']}_feed_failed"

# 合法事件码全集:上面的显式码 + 五类 feed 的 {kind}_feed_{success|failed} 回执。
# record_many 只认这个集合——宁可提交时炸,不要账本里静默多出一支没人查的分叉。
EVENTS = frozenset({
    ITEM_APPEARED, ITEM_REAPPEARED, ITEM_MISSING, STATUS_CHANGED,
    DELETE_SUBMITTED, RETIRE_SUBMITTED, MAINTENANCE_SUBMITTED,
    MATCH_SUBMITTED, LIST_SUBMITTED, PROBLEM_CATEGORIZED,
    DELETE_VERIFIED, DELETE_NOT_EFFECTIVE,
    PRODUCT_INGESTED, AUDIT_PASSED, AUDIT_REJECTED,
    SKU_ABANDONED, SKU_REPLACED,
} | {f"{k}_feed_{st}" for k in _FEED_KIND.values()
     for st in ("success", "failed")})

# 回执入账白名单:生死类恒记(删除/停用/跟卖上架);MP_MAINTENANCE 是
# 通用部分更新 feed,只有反补来源(登记制,未来 listing 反补在此登记)
# 才记,标题/到期日期等常规维护走同一 feedType 但不入病历
_RECEIPT_KINDS = {"delete", "retire", "match", "list"}
_MAINT_LEDGER_WORKFLOWS = {"problem_product_cleanup"}


def feed_kind(feed_type: str) -> str:
    return _FEED_KIND.get(feed_type, feed_type.lower())


#: 回执**永不**入账的提交来源(与 kind 无关的整条工作流级例外)。
#: sku_migrate(SKU 改造批次 3):改码的**事实**由观测定案(sku_replaced /
#: sku_abandoned 两条码级事件,services/sku_codec 记),不是沃尔玛回执。
#: 形态 A 走 MP_MAINTENANCE(kind=maintenance)本就不入账,形态 B 走 MP_ITEM
#: (kind=list)却是恒入账的 —— 不在这里挡,一换形态病历就多出一串
#: list_feed_success,把「上架」这条时间线与 product_risk.submit_times 一起
#: 灌水,而且**静默**。挡在 receipt_in_ledger 这个唯一收口点(唯一调用方
#: services/feed_track)两种形态就都覆盖了。
#: ⚠ 它不是 _MAINT_LEDGER_WORKFLOWS 的反面:那张表是"maintenance 里谁**要**
#: 入账"的登记制白名单,这张是"谁一律不入账",两张表的取值不许重叠。
_NEVER_LEDGER_WORKFLOWS = {"sku_migrate"}


def receipt_in_ledger(kind: str, workflow: str | None) -> bool:
    """输入:feed 业务类别 + 提交来源工作流 → 输出:该回执是否进病历。

    维护事件入账定稿(所有者 2026-08-07):改价/改库存/改标题/清库存的
    回执不进 product_events(流水已在 ops.feed_items);delete/retire 恒进;
    maintenance 仅反补来源进(反补计数依赖其提交/回执链)。

    工作流级例外(SKU 改造批次 3,O7):`_NEVER_LEDGER_WORKFLOWS` 里的来源
    **两种 feed 形态都不入账** —— 改码不是上架也不是维护,它的事实由观测定案。
    既有工作流名一个都不命中这张表 ⇒ 改码前逐字节零行为变化。
    """
    if (workflow or "") in _NEVER_LEDGER_WORKFLOWS:
        return False
    if kind in _RECEIPT_KINDS:
        return True
    return kind == "maintenance" and (workflow or "") in _MAINT_LEDGER_WORKFLOWS


def record_many(conn, rows: list[dict]) -> int:
    """输入:连接 + 事件行 [{sku, store, event, source, error_code?, detail?,
    occurred_at?}] → 输出:写入数。detail 自动 JSON 序列化。

    occurred_at 只给**历史导入**用(把旧库的 run_ts 原样带进时间线);
    实时链路一律不传,吃列默认值 now()——实时事件自带发生时刻,倒填时间戳
    只会让"账本只追加"的时序性变得不可信。"""
    if not rows:
        return 0
    # 未登记的码直接拒收:账本只追加、消费方按精确字符串过滤,拼错的码
    # 写进去就是一支永远没人查的分叉,而且不报错。fail loud 是唯一解。
    bad = sorted({r["event"] for r in rows} - EVENTS)
    if bad:
        raise ValueError(f"未登记的事件码 {bad}:先在 services/product_events.py "
                         f"的常量与 EVENTS 登记,再使用(唯一出处纪律)")
    # asin 两条路:带 store 的走登记簿(切码后唯一通路);store 为空的**平台级
    # 事件**没有店维度可查(登记簿主键是 (store, sku)),保持形态提取 —— 它们的
    # sku 本来就是 asin,extract_asin 恒等返回。平台级来源共四处:
    #   services/product_ingest.py(product_ingested)
    #   services/audit_store.py event_row(audit_passed/rejected)
    #   workflows/product_audit.py(audit_backfill 补采)
    #   workflows/audit_history_fold.py(**直插 SQL,绕过本函数**,asin 列直填)
    # ⚠ cleanup_history_import **带 store**(services/cleanup_history.py),
    #   走登记簿腿,不在平台级之列。两条路都提不出存 NULL,消费方 coalesce(asin, sku)。
    asin_of = sku_asin.resolve_many(
        conn, [(r["store"], r["sku"]) for r in rows if r.get("store")])
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO catalog.product_events "
            "(sku, asin, store, event, source, error_code, detail, occurred_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, coalesce(%s, now()))",
            [(r["sku"],
              (asin_of.get((r["store"], r["sku"])) if r.get("store")
               else sku_asin.extract_asin(r["sku"])),
              r.get("store"), r["event"],
              r["source"], r.get("error_code"),
              json.dumps(r["detail"], ensure_ascii=False, default=str)
              if r.get("detail") is not None else None,
              r.get("occurred_at"))
             for r in rows])
    return len(rows)


def diff_catalog(old: dict, new_rows: list[dict], store: str,
                 source: str = "catalog_sync",
                 replaced: dict | None = None) -> list[dict]:
    """输入:旧状态 {sku: (published_status, missing_since)} + 本轮行 + 店铺
    (+ 在途改码的 {新码: 旧码})→ 输出:状态迁移事件列表(纯函数,便于测试)。

    - 旧表没有 → item_appeared
    - 旧表标缺席又出现 → item_reappeared
    - published_status 变化 → status_changed(detail 含官方 unpublished 原因,
      这就是"平台把它下架了、为什么"的观测记录)

    ⚠ **改码的新码第一次被观测到时不记 item_appeared**(SKU 改造批次 3,O1)。
    `replaced` 由调用方从登记簿取(services/listing_sources.replacement_map,
    纯函数自己不查库);缺省 None ⇒ 与改码前逐字节相同的行为。
    为什么必须抑制:新码在这张表里是新行,而 `prev is None` 的字面含义是"这个店
    多了一个品" —— 记下去就是**一次没有重上架事实的假代际**,而
    workflows/problem_scan._SQL_STUBBORN 正是拿"最新事件是不是 item_appeared/
    item_reappeared"决定要不要清掉上一代的 delete_not_effective:假代际一记,
    已实证「删除未生效」的顽固件就静默丢掉双 feed 加压,回到每天删一次删不掉的
    循环;catalog.product_risk.listed_times 同时被灌水。
    为什么**只抑制、不在这里补记 sku_replaced**:改码的身份事件由
    services/sku_codec 一处出生 —— 一次改码固定留**两条** sku_replaced(旧码
    一条,abandon 记;新码一条,settle_replacement 记),而 settle 的定案证据
    正是"新码在架且旧码缺席",必然发生在本函数观测到新码**之后**。在这里再记
    一条只会变成同一次改码的第三条事件(product_risk.sku_replaced_times 的
    口径当场作废),且回滚时它还是条假事件。分工因此写死:
    **观测侧只做抑制,身份事件归 sku_codec**(mark_missing 的 item_missing
    抑制是同一条纪律的另一半)。
    """
    events = []
    replaced = replaced or {}
    for r in new_rows:
        sku = r.get("sku")
        if not sku:
            continue
        prev = old.get(sku)
        new_st = r.get("published_status")
        if prev is None:
            if sku in replaced:
                logger.info("改码新码 %s/%s 首次被观测到(替换 %s):不记 "
                            "item_appeared —— 身份事件由 sku_codec 记",
                            store, sku, replaced[sku])
                continue
            events.append({"sku": sku, "store": store, "event": ITEM_APPEARED,
                           "source": source,
                           "detail": {"published_status": new_st}})
            continue
        prev_st, prev_missing = prev
        if prev_missing is not None:
            # 复现只记 reappeared(detail 已含新状态);缺席行状态列已被清空,
            # 再比对必然"变化",叠记 status_changed(old=None)是噪音
            events.append({"sku": sku, "store": store,
                           "event": ITEM_REAPPEARED, "source": source,
                           "detail": {"published_status": new_st}})
            continue
        if new_st != prev_st:
            events.append({"sku": sku, "store": store,
                           "event": STATUS_CHANGED, "source": source,
                           "detail": {"old": prev_st, "new": new_st,
                                      "reasons": r.get("unpublished_reasons")}})
    return events


#: 事件码一律由常量拼进来(B2-32):写字面量的话 _FEED_KIND 一改取值,
#: 这条 SQL 会静默返回空集 —— 删除核验从此不产出任何判定,而且不报错。
#: 「这个 SKU 在沃尔玛那边已经不在了」的**唯一观测口径**(w = catalog.walmart_items
#: 的别名;LEFT JOIN 取不到行也算):目录里没有 / 标了缺席 / 生命周期 RETIRED。
#: 删除核验(下面 _VERIFY_SQL)与实际结果(services/feed_effect)共用这一份 ——
#: 两处各写一条 CASE,迟早一处认 RETIRED、一处不认。
GONE_SQL = ("(w.sku IS NULL OR w.missing_since IS NOT NULL"
            " OR w.lifecycle_status = 'RETIRED')")

_VERIFY_SQL = f"""
WITH last_ok AS (
    SELECT DISTINCT ON (store, sku) store, sku, occurred_at
    FROM catalog.product_events
    WHERE event = '{DELETE_FEED_SUCCESS}'
    ORDER BY store, sku, occurred_at DESC),
open_ok AS (
    SELECT l.* FROM last_ok l
    WHERE NOT EXISTS (
        SELECT 1 FROM catalog.product_events v
        WHERE v.store = l.store AND v.sku = l.sku
          AND v.event IN ('{DELETE_VERIFIED}', '{DELETE_NOT_EFFECTIVE}')
          AND v.occurred_at >= l.occurred_at))
SELECT o.store, o.sku,
       CASE WHEN {GONE_SQL} THEN 'gone'
            WHEN w.last_seen_at > o.occurred_at + make_interval(hours => %s)
                 THEN 'still'
            ELSE 'wait' END AS verdict
FROM open_ok o
LEFT JOIN catalog.walmart_items w ON w.store = o.store AND w.sku = o.sku
"""


def verify_deletions(conn, grace_hours: float | None = None
                     ) -> tuple[int, int, list[tuple[str, str]]]:
    """输入:连接(+ 宽限小时数)→ 输出:(核验生效数, 未生效数, 生效的 (店, SKU) 列表)。

    删除核验(不信回执,信观测):delete_feed_success 之后,
    - 商品从目录消失/标缺席/RETIRED → delete_verified;
    - 宽限期后 catalog_sync 仍扫到它在架 → delete_not_effective + 告警
      (回执说成了但后台没删,所有者实证的真实故障模式);
    - 还没等到下一轮扫描 → 保持待核验,不落判。

    宽限缺省 = 删除的落定期限(feed_track.FEED_DEADLINE_MINUTES,官方「最长 72 小时
    从 Catalog 消失」;2026-09-25 从 48 小时对齐 —— 所有者定稿「期限按官方值」,
    实际结果 services/feed_effect 判删除未生效用的也是这个期限,两处不许各说各的)。
    只影响"未生效"那一支,"已不在 ⇒ 生效 ⇒ 弃码点 1"不受影响。

    第三元 = 本次判定为 gone 的 (店, SKU),与写进账本的 delete_verified 行
    **一一对应**,交给调用方(workflows/catalog_sync)去弃码(弃码点 1)。
    ⚠ 本模块**不 import sku_codec**:sku_codec 要写产品事件(sku_abandoned),
    反过来再 import 就是循环;而且账本的职责是记录事实,弃码是决策,决策由
    workflow 层组合(铁律 1 的方向 workflows → services)。返名单而不是让
    catalog_sync 另写一条同样的 SQL 去捞 —— 那是第二份判据,迟早与这份漂开。
    """
    if grace_hours is None:
        # 函数内导入:feed_track 在模块级 import 本模块(回执事件),反过来就是循环
        from services import feed_track
        grace_hours = feed_track.deadline_hours("DELETE_ITEM")
    with conn.cursor() as cur:
        cur.execute(_VERIFY_SQL, (int(grace_hours),))
        rows = cur.fetchall()
    events = []
    gone_pairs: list[tuple[str, str]] = []
    gone = still = 0
    for store, sku, verdict in rows:
        if verdict == "gone":
            gone += 1
            gone_pairs.append((store, sku))
            events.append({"sku": sku, "store": store, "event": DELETE_VERIFIED,
                           "source": "catalog_sync"})
        elif verdict == "still":
            still += 1
            events.append({"sku": sku, "store": store,
                           "event": DELETE_NOT_EFFECTIVE,
                           "source": "catalog_sync"})
    if still:
        logger.warning("删除核验:%d 个 SKU 回执成功但仍在架(delete_not_effective),"
                       "样本=%s,请人工处置",
                       still, [(s, k) for s, k, v in rows if v == "still"][:5])
    record_many(conn, events)
    return gone, still, gone_pairs
