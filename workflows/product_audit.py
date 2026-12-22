"""product_audit — 产品审核主流程(批次 C:全链含 LLM 层;危险,缺省即真跑)。

用法(2026-08-16 起**缺省即真跑**,空跑加 `--dry-run`;`--execute` 是兼容别名):
  python cli.py product_audit                       # 真跑:判定 + 落 runs/hits + 写结论
                                                    # ⚠ **缺省不限量**:候选谓词圈住多少判多少
  python cli.py product_audit --dry-run             # 空跑:判定照跑,不写 products 审核六列
                                                    # 拿不准规模先跑它,摘要会报"共 N 个"
  python cli.py product_audit -p limit=2000                # 要限量才给(不给 = 全判)
  python cli.py product_audit -p asins=B0A,B0B             # 指定 ASIN(无视现有结论强审)
  python cli.py product_audit -p asins=B0A,B0B -p refresh=1  # 点名新品:12 小时内没有快照的先同轮
                                                           # 补采→摄取→再审(刚采过的不重推,沿用
                                                           # 采集冷却);不与 from_sheet 混用;仍采
                                                           # 不回的逐个原因进摘要(前 30 个)
  python cli.py product_audit -p mode=backfill             # 补刷:只审无结论,历史结论直接采用
  python cli.py product_audit -p mode=pending              # 待定专刷:只重判 pending,无退避
  python cli.py product_audit -p mode=nonpass              # **非 pass 全量重判**(rejected+
                                                    # pending+未审):判定标准改了就整批用
                                                    # 新标准重认一次;分批加 -p limit=5000
  python cli.py product_audit -p rerule=phase0_forbidden_category
                                                    # 改了某条规则后**定点**重审被它拒过的
  python cli.py product_audit -p repts=1                   # 改了**飞书类目表**之后重审:
                                                    # 判据(准入状态/中国卖家可做/必需认证)
                                                    # 在我判过之后变过的那批 rejected;
                                                    # 变更由 risk_sync 落台账,不看版本号
  python cli.py product_audit -p stages=L0                 # 只跑 Phase0:纯查库零 LLM;
                                                    # 未命中的不落结论不盖版本(不"复活")
  python cli.py product_audit -p rerule=phase0_lark_blacklist_seller -p stages=L0
                                                    # 零 LLM 翻新黑名单历史行的标准姿势
  python cli.py product_audit -p mode=pass -p stages=L0
                                                    # 现役 pass 全量重过 L0(黑名单翻案);
                                                    # 未命中不退出候选 ⇒ **别给 limit**
                                                    # (给了就每轮重扫同一批前缀)
  python cli.py product_audit -p mode=online -p stages=L0
                                                    # **在架**行重过 L0(product_chain 每天
                                                    # 13:00 跑这一条;approved/pending/未审都扫,
                                                    # 只排 rejected,2026-10-14);翻成 rejected
                                                    # 的由紧随其后的 problem_scan 建删除建议
  python cli.py product_audit -p l3=off                    # 关 L3 语义层(省 LLM 配额)
  python cli.py product_audit -p l4=on                     # 开 L4 视觉(默认关,批复 #2)
  python cli.py product_audit -p l4=risk                   # 只看容易在图上出事的约两成
  python cli.py product_audit -p from_sheet=1              # 上架表驱动:审真待审的 + 回填审核六列
  python cli.py product_audit -p from_sheet=1 -p force=1   # 同上,但审核结果为空的**一律重判**
                                                    # (库里已有结论的也重判,不是回填);
                                                    # 已填结论的表行仍然不领。飞书类目表
                                                    # 改过之后翻存量走这条
  python cli.py product_audit -p from_sheet=1 -p limit=300     # 只判 300 个(缺省全判)
  python cli.py product_audit -p from_sheet=1 -p gap_wait=45   # 缺数据等采集最多 45 分钟
  python cli.py product_audit -p from_sheet=1 -p gap_wait=0    # 缺数据只推采集不等(采集侧病了时)

链路(2026-09-03 C 批瘦身后):领 catalog.products 待审行 → L0(六条硬拒
短路 + 一条 0 分软证据「品牌黑名单扫文案」,软的不终止)→
L1(实证→报错实证→哨兵→映射表→候选+rerank)→ L2(只剩 R1 类目准入)→
[L3 语义 → L4 视觉] → 类别映射 → 落 audit.audit_runs/audit_hits;真跑才写
products.audit_* 六列与审核事件(空跑用 --dry-run)。**TRO 品牌命中**同边:
L0 品牌文案扫描扫到的黑名单词里,来源标着 TRO 的那些在真跑时记进 ops.store_events
(源头一条 + 波及逐店,展开走 services/risk_trace),dry-run 一条不写。**`-p from_sheet=1` 时另把结论投影回上架表
审核六列**(标题/PT/审核结果/类别/具体内容/审核日期;2026-08-16 开闸,
并跑期"只落库不投影"的纪律到此结束;「类别」列 2026-09-02 三段分列后由本工作流
一并写,列位置一律由表头名定位,源码里没有写死的列字母)。

⚠ `from_sheet` **缺省不是强审**(要强审加 `-p force=1`,见下):
表里审核结果为空只说明表里没有结论,库里可能早就有。
已有结论的直接投影回表(零 LLM),只有 `_DEFAULT_CANDIDATE` 认定的真待审
(未审 / pending 过退避)才进判定引擎 —— 什么时候才重审见那条常量的注释。
投影按**整表对账**(2026-09-10):没领的行也逐行与库里比,「审核结果」与库不一致的
改写(表 pass / 库 pending 的行由此回到待审通道),见 `_project_to_sheet`。
领取口径含 **「审核结果」=pending**(2026-08-17):pending 是中间态不是结论,
写进那一格之后若不再领回来,那批就永久停在表上的 `pending`(见 `listing_sheet.audit_targets`)。

**缺数据 / 数据过旧同轮补采闭环**(所有者定稿 2026-08-17 同轮闭环:「产品审核不能
等下一次,要轮询等采完拿数据审核,下一次运行是第二天,时间很长,并且不审核,后面的
上架也做不了」;补采判据 2026-09-10 重定):
领到待审 ASIN 后先看**重审开关**(`-p force=1`):
  · 重审关(缺省):推「库里没有审核结论(未审/pending)且 12 小时内没有快照」的;
  · 重审开:推「12 小时内没有快照」的全部待审 ASIN(含库里已有结论的)。
不在库 / 有行无标题(采集降级)的行本来就没结论,自然在第一档;12 小时内采过的
(不分结局:not_found / blocked 也算采过)一律不重推 —— 这同时是失败重推的冷却期。
批次名 `audit_gap_<北京时间戳>`(2026-09-10 起按时间不按日界:手动跑过一次、表里
再换一批品,同日撞名会让新品一个都推不出去)→ **轮询等它采完**(缺省 60 分钟,
`-p gap_wait=N` 调,0=只推不等)→ **就地按批摄取**(批次端点,无锁)→ 采回来的
**这一轮就判掉**;没等到的:在库的用现有数据审,审不了的把真实原因写进表格
**「具体内容」列、「审核结果」留空**(留空才会被下轮重领)。
整段跑在候选查询**之前**,所以不需要第二遍判定循环。见 `_close_gap`。
> 历史:2026-08-19 曾复议「在库的待审行不做先刷新再审」(审核判的是"它是什么",
> 第一次就定性);2026-09-10 所有者改按新鲜度判 —— 上架表里的品在审核前没有任何
> 刷新路径(13:00 product_refresh 只推在架品),审核用的常是几个月前的快照。

dry-run 语义(计划 B4 定稿):判定照跑、runs/hits 照落,但不碰 products
审核六列、不发事件、不投影。⚠ 批次 C 起 dry-run **同样产生真实 LLM 调用与费用**
(L1 rerank / L3;L4 需显式 l4=on)——验收抽样时用 limit 控制成本。

补刷(mode=backfill,批复 #5"只补刷"):候选限 audit_status IS NULL;先查
audit.audit_runs 历史结论(谓词必须 stage_stopped_at IS DISTINCT FROM
'SHORTCUT'——204 万存量里有短路影子行;排序键 (verdict='reject') DESC
实现旧 reject 粘性),有历史者**直接采用**写审核六列+事件(detail 带
referenced_run_id,不写新 run——方案 A,不制造影子行),无历史者进正常判定。

pending 两来源(reason 区分):L1=类目解不出(候选/rerank 均无解);
L3=LLM 故障(10.2 单链:重试尽→pending 绝不默认放行)。均按每日退避重试。
`mode=pending` 是这条退避的人工旁路:判定逻辑刚改过时要立刻拿存量 pending
验证效果,等一天等的是自己。**不采用历史结论**(backfill=False)——pending
行要的是重判,拿旧 run 顶上等于把这次改动的效果盖掉。只手动跑,不进调度。
无标题产品跳过不审(采集降级,不够格判定;amz_source:103 先例)并计数。
seller 闸依赖 snapshots.buybox->>'buybox_seller_id'(契约外字段,可能恒缺)
——缺失计数在摘要亮出,恒缺说明卖家闸未生效,需向采集侧提契约扩展。

"""

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime

from api import scraper
from registry import db, resources
from services import amz_source, audit_l3, audit_pool, audit_reason, audit_rules, \
    audit_store, db_guard, kpi, \
    listing_sheet, policy_names, product_events, product_ingest, risk_trace, \
    scrape_batches, store_events, stores

DANGEROUS = True

logger = logging.getLogger("workflows.product_audit")

# 上架表取回来的 ASIN 长这样才算 ASIN(与 scrape_missing/product_refresh 同款)。
# 用途只有一个:列错位守卫 —— 见 run() 里 from_sheet 那段
_ASIN_RE = re.compile(r"^B[0-9A-Z]{9}$")

# 分段提交与进度播报的粒度(生产事故 2026-08-14:34 万行跑在同一个未提交
# 事务里 —— 外部查不到任何进度、Ctrl-C 全部回滚、长事务还挡住 vacuum)。
# 每 N 行提交一次 + 打一行进度,判定结果就变成"跑到哪算到哪"。
_COMMIT_EVERY = 500
# 两次进度日志之间至少隔这么久(秒)。按块报,块小时不刷屏、块大时不失联
_PROGRESS_MIN_SEC = 5.0

# 判定并发:线程等的是 HTTP 不是 CPU,所以远超核数是正常的;真正的天花板在
# LLM 侧(撞限流只会静默退避变慢,看 RETRY_STATS 判断)。
# 默认 128(所有者定稿 2026-08-17:「审核默认设置为 128,之前已经实测调大
# 并发是有效果的」)。此前默认 4 而上限 64 —— 不显式传 -p workers= 就只跑 4,
# "上限 64"看着高其实从没生效过。
# ⚠ 数字的出处在 registry(2026-09-02 B2):`audit_replay` 吃同一个并发口径,
# 各写一份的话调大一处不调另一处,而两边都不会报错。这里只是本模块别名。
_DEFAULT_WORKERS = resources.AUDIT_WORKERS_DEFAULT
_MAX_WORKERS = resources.AUDIT_WORKERS_MAX

# 落库批大小:并发调到 128 之后,主线程"逐行 savepoint + 逐行 INSERT"成了
# 新瓶颈,改成攒一批 executemany(见 audit_store.persist_runs)。
# 批太大则一次失败要退回逐行的代价也大,200 是速度与隔离代价的折中。
_PERSIST_BATCH = 200

# **此刻在架**的品命中这些规则码时只报数、不落结论。落结论的后果是连锁的:
# 在架品判拒 → problem_scan 建删除建议 → problem_product_cleanup 当天真删。新加
# 一条硬拒规则等于一次性清掉全部存量命中,这件事由所有者看过数再定,不随规则
# 上线自动发生。
# ⚠ 判据是「这个品在不在架」,**不是「哪个 mode」**:在架品从别的路也会被重判 ——
# 文案一变 product_ingest 就把 approved 翻回 pending,当晚 audit_sheet 领走;同一
# ASIN 又贴给另一家店、手动 mode=stale / pass 也一样。只护 mode=online 的话,它们
# 照样判拒、次日被删。
# 不在架的品照常判拒。在架品又要上到别的店时,由 list_new 的 PFAS 闸拦(粗口没有
# 对应的上架闸:4,238 件在架商品全文实测 0 命中,不值得再加一道)。
# 所有者定了要清存量 ⇒ 把码从这里删掉,下一轮 13:00 自动生效。
_LISTED_REPORT_ONLY = frozenset({"phase0_pfas_claim", "phase0_profanity"})

# 「此刻还挂在沃尔玛上」的唯一写法(p = catalog.products),mode=online 的候选与
# 上面那道豁免共用。口径与两条腿的理由见 `_pick_where` 的 online 段。
_LISTED_SQL = ("(EXISTS ("
               "SELECT 1 FROM catalog.walmart_items w "
               "WHERE w.sku = p.asin AND w.missing_since IS NULL) OR EXISTS ("
               "SELECT 1 FROM catalog.listing_sources ls "
               "JOIN catalog.walmart_items w "
               "ON w.store = ls.store AND w.sku = ls.sku "
               "WHERE ls.source_type = 'amz' AND ls.source_key = p.asin "
               "AND w.missing_since IS NULL))")

# ⚠ 行的**形状**(SELECT 列表 + 买盒卖家 LATERAL)在
# `services/audit_rules.PRODUCT_ROW_COLUMNS/_FROM` —— 回放工作流
# `audit_replay` 吃同一份(2026-09-02 B2)。这里只拼本链特有的
# WHERE / ORDER BY / LIMIT。
_CANDIDATE_TAIL = """
WHERE p.marketplace = %(marketplace)s AND ({where}){recent_guard}
  AND p.title IS NOT NULL AND p.title <> ''
ORDER BY p.audited_at NULLS FIRST, p.updated_at{limit_clause}
"""
# ⚠ `LIMIT` 是**可选段**(所有者定稿 2026-09-03:「审核这个脚本不应有默认设置的
# limit,需要限制的时候才手动带参数」)。不给 `-p limit=N` 时这一段整个不拼,
# 候选谓词圈住多少就判多少 —— 而不是拼一个 `LIMIT NULL` 让人去猜 PG 的语义。
_LIMIT_CLAUSE = "\nLIMIT %(limit)s"


def _candidate_sql(where: str, recent_guard: str, limit: int | None) -> str:
    """输入:候选谓词 + 复烧护栏 + 本轮上限(None = 不限量)→ 输出:完整候选 SQL。

    ⚠ **只 `format` 尾段**,共享前缀事后拼:`PRODUCT_ROW_COLUMNS/_FROM` 是
    `services/audit_rules` 的文本,哪天那边多一个 `{`(jsonb 字面量、格式串)
    就会把本工作流炸在 `KeyError`,而吃同一份文本的 `audit_replay` 一点事没有
    —— 这种耦合从两边的代码上都看不出来。format 面收窄到本文件自己的尾段,
    共享文本走纯拼接,谁也炸不到谁。
    """
    return ("SELECT " + audit_rules.PRODUCT_ROW_COLUMNS + "\n"
            + audit_rules.PRODUCT_ROW_FROM
            + _CANDIDATE_TAIL.format(
                where=where, recent_guard=recent_guard,
                limit_clause="" if limit is None else _LIMIT_CLAUSE))
# ↑ title 过滤挡两类:采集降级空标题行,以及 pt_backfill 的占位行(只有
#   asin+walmart_pt)。占位行若进候选,循环级跳过会让同一批空壳行每轮
#   霸占 LIMIT 名额 → 真候选饿死。注:asins= 点名的空壳行也被过滤,
#   会体现在"库中命中 N"的缺口提示里(空壳行没有可审内容,过滤是对的)

# dry-run 复烧护栏(评审 P1-1):dry-run 不动 audited_at,同一批候选会被
# 连续 dry-run 反复领走——L1 rerank/L4 不缓存,每轮全额重付 LLM 费用。
# runs 是 dry-run 也落的,拿它做 24h 排除;asins= 强审除外(点名就要审)
_RECENT_RUN_GUARD = """
 AND NOT EXISTS (
    SELECT 1 FROM audit.audit_runs r
    WHERE r.asin = p.asin AND r.created_at > now() - interval '24 hours')"""
# 排序契约:从未审过的(audited_at NULL)永远先于重试的 pending——
# 否则 pending 存量 ≥ limit 时新入库产品会被饿死(评审 P1-3)

# 历史结论(补刷用):SHORTCUT 排除 + reject 粘性排序键——
# (verdict='reject') DESC 把旧 history_shortcut 的"reject 查询先跑"压成一个
# 排序键,语义等价(spec_shortcut §3.4C),别当成可随手删的排序
_HISTORY_SQL = """
SELECT DISTINCT ON (asin) asin, run_id, verdict, score_final,
       walmart_product_type, l3_reason_category, stage_stopped_at, created_at,
       pt_source
FROM audit.audit_runs
WHERE asin = ANY(%s)
  AND verdict IN ('reject', 'pass')
  AND stage_stopped_at IS DISTINCT FROM 'SHORTCUT'
ORDER BY asin, (verdict = 'reject') DESC, created_at DESC
"""

# 有历史结论可采用(与 _HISTORY_SQL 同谓词:排除 SHORTCUT 影子行)
_HAS_HISTORY_SQL = """EXISTS (
    SELECT 1 FROM audit.audit_runs r
    WHERE r.asin = p.asin AND r.verdict IN ('reject', 'pass')
      AND r.stage_stopped_at IS DISTINCT FROM 'SHORTCUT')"""

# ⚠ **实证行的 PT 一个字都不许动**(生产事故 2026-08-14:首版用
# COALESCE(新PT, 旧值) 覆盖,把 pt_backfill 回填的 9 万条沃尔玛回执实证
# 换成了旧系统的判定结论,来源一并降级成 audit_llm,挖掘燃料从 16.8 万
# 腰斩到 7.7 万)。采用的是**我们自己旧系统的推断**,它压不过沃尔玛回执。
# 审核结论(status/reason)照写——那与 PT 来源无关。
_ADOPT_SQL = """
UPDATE catalog.products
SET audit_status = %(status)s, audit_reason = %(reason)s,
    audit_detail = %(detail)s,
    walmart_pt = CASE WHEN pt_source = 'walmart_confirmed' THEN walmart_pt
                      ELSE COALESCE(%(pt)s, walmart_pt) END,
    pt_source = CASE WHEN pt_source = 'walmart_confirmed' THEN pt_source
                     WHEN %(pt)s IS NULL THEN pt_source
                     ELSE %(pt_source)s END,
    audited_at = now(), audit_version = %(version)s
WHERE marketplace = %(marketplace)s AND asin = %(asin)s
"""


_KNOWN_PARAMS = {"asins", "limit", "mode", "force_rerun", "rerule",
                 "l3", "l4", "stages", "workers", "adopt_only", "from_sheet",
                 "gap_wait", "force", "repts", "active_days", "refresh"}
# cli 自己塞进 params 的键,不是人敲的 —— 白名单必须放行,否则每加一个
# cli 级开关就会把所有"宁炸不吞"的工作流一起炸掉(2026-08-16 `dry_run`
# 上线当天就是这么炸的:`--dry-run` 直接让 product_audit 起不来)
_CLI_INJECTED = {"execute", "dry_run"}
# mode 取值白名单:backfill=只补没审过的;pending=只重刷待定(无退避);
# pass=现役 pass 重过 L0;online=**在架**非 rejected 行重过 L0(链上那条);
# nonpass=非 pass 全量重判
_MODES = {"backfill", "pending", "pass", "online", "nonpass", "stale"}

# **什么才算"待审"**(所有者定稿的重审政策,唯一出处):
#   · 没结论(新品 / 从没审过)             → 审
#   · pending(L1 解不出类目 / L3 LLM 故障)→ 隔天重试一次
#   · approved / rejected                  → **不重审**。approved 只有在
#     `slow_hash` 变了(产品本身改了)时由 product_ingest 翻回 pending;
#     rejected 永不自动重审(45 天 TTL 那套已废除)
#   · 要整批重审只有一条路:`-p force_rerun=<规则版本>`(人工显式)
# 2026-08-24 起第三支:approved 而 audit_version 落后于当前判据版本的,
# **重审而不是投影**(所有者定稿:「就算 hash 没变,审核版本号变了也完整重审」,
# 且不进调度 —— 上架前的 from_sheet 走到这条谓词,要上架的品自然被新判据
# 重过一遍;平时手动 mode=stale 批量消化)。rejected 不在此列:沿用旧结论
# (reject 粘性),要翻案走 rerule/mode=nonpass。
_DEFAULT_CANDIDATE = (
    "(p.audit_status IS NULL OR (p.audit_status = 'pending' "
    "AND (p.audited_at IS NULL OR p.audited_at < now() - interval '1 day'))"
    " OR (p.audit_status = 'approved'"
    " AND p.audit_version IS DISTINCT FROM %(cand_ver)s))")


# 近 N 天有动销(2026-09-02 B2,所有者定稿 §六.8:「`mode=stale` 只跑近 90 天
# 有动销的一批」)。**口径与 `services/alloc_survey._SQL_SALES` 逐条对齐**,
# 那是全仓"动销"的唯一口径,不许在这里另立一套:
#   · 窗口打在 `order_date` 上(不是 status_date:那是状态变更时刻,退款/发货
#     都会把它推到今天,拿它算动销 = 把老单算成新单);
#   · 只排 `Cancelled`(取消的不算卖过),其余状态一律算 —— 未发货也是真需求;
#   · 用 **`asin` 列**,由 `order_asin_normalize` 按 `services/sku_asin` 规则补填。
#     `asin IS NULL` 的行自然不算动销(提不出源头码的少量残行),**绝不拿
#     `sku` 当 asin**:三段式订货号与纯数字 item id 直接等值永远查空,
#     表现是"这批产品全都没动销过",而且不报错(schema.sql:694-699 的原话)。
_ACTIVE_SALES = """
 AND EXISTS (SELECT 1 FROM orders.order_lines o
             WHERE o.asin = p.asin
               AND o.order_date >= now() - make_interval(days => %(active_days)s)
               AND coalesce(o.sale_status, '') <> 'Cancelled')"""

_ACTIVE_DAYS_DEFAULT = 90       # 所有者定稿 §六.8


def _active_days(params: dict) -> int:
    """输入:params → 输出:动销窗口天数(0 = 显式不过滤);非法值直接抛。

    只对 `mode=stale` 有意义(唯一的批量重审通道)。给别的 mode 传它一律炸
    —— 静默忽略的话人以为"这轮只判了有动销的",实际把 approved 存量整批
    重付了一遍 LLM,而摘要长得一模一样(与 `force` 那条同款纪律)。

    `0` 是**显式**的"不过滤":缺省 90 天,想跑全量得自己写出来。
    非整数 / 负数一律抛 —— `int("90天")` 抛的是 ValueError 没错,但错误信息
    说不出"这个参数是干什么的",而这条参数决定的是一轮要花多少钱。
    """
    raw = params.get("active_days")
    if raw is None or str(raw).strip() == "":
        return _ACTIVE_DAYS_DEFAULT
    if str(params.get("mode", "")).strip() != "stale":
        raise ValueError("-p active_days=N 只与 -p mode=stale 连用"
                         "(它筛的是版本重审的候选;别的通道各有自己的候选谓词)")
    try:
        days = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"active_days 要整数天数(收到 {raw!r});"
                         f"0 = 不按动销过滤") from None
    if days < 0:
        raise ValueError(f"active_days 不能为负(收到 {days});0 = 不按动销过滤")
    return days


def _pick_where(params: dict) -> tuple[str, dict]:
    """输入:params → 输出:(候选谓词 SQL, 绑定参数)。

    ⚠ **版本闸 = 天然分页**(机械只讲这一处,下面各分支只标"有/无"加本分支
    特有后果):带 `audit_version IS DISTINCT FROM <当前版本>` 的分支,真跑判过
    的行会盖上当前 `AUDIT_RULES_VERSION` 从而**自动退出候选集** —— limit 撞满
    就再跑一轮接着判剩下的,不会每轮从头扫同一批;而 dry-run 不写版本号
    ⇒ 候选集恒定,可重复抽样验证。
    没有版本闸的分支(mode=pass / mode=online:未命中不落结论、不盖版本、
    不退出候选)**别给 limit**,小批多轮只会每轮重扫同一批前缀。
    (2026-09-03 起缺省就是不限量,这两条通道不给参数即可;此前要写
    `-p limit=1000000` 才等价。)
    """
    unknown = set(params) - _KNOWN_PARAMS - _CLI_INJECTED
    if unknown:
        # 静默吞参数 = "全量重审跑完了"的假象(评审 P1-4),宁炸不吞
        raise ValueError(f"未识别参数 {sorted(unknown)}(可用:{sorted(_KNOWN_PARAMS)})")
    # 取值/搭配校验前置(与下面 `force` 那条同款纪律):`active_days` 只对
    # mode=stale 有意义,而它**不在** stale 分支里校验就等于"传错了静默忽略"
    # —— 人以为这轮只判了有动销的,实际把 approved 存量整批重付了一遍
    _active_days(params)
    if _forced_sheet(params) and not params.get("from_sheet"):
        # 宁炸不吞:`force` 只对 from_sheet 那条路有意义(别的通道要么本就强审、
        # 要么有自己的候选谓词)。静默忽略的话,人以为强审了、实际按缺省口径跑,
        # 摘要还长得一模一样 —— 与 `_pick_where` 顶上那条未识别参数同款纪律
        raise ValueError("-p force=1 只能与 -p from_sheet=1 连用;"
                         "点名强审用 -p asins=<逗号分隔>,"
                         "按规则翻案用 -p rerule=<规则码>")
    asins = [a.strip() for a in str(params.get("asins", "")).split(",")
             if a.strip()]
    if asins:
        if params.get("from_sheet") and not _forced_sheet(params):
            # ⚠ 上架表驱动**缺省不是强审**(所有者纠正 2026-08-16:「按我们的运行
            # 逻辑,不是应该直接从库里读取结果吗」)。审核结果为空只说明**表里**
            # 没有结论,不说明库里没有 —— 库里已有结论的直接投影回表(零 LLM),
            # 只有真待审的才进判定引擎。缺省当成强审的后果是每轮把已审过的几万个
            # ASIN 重判一遍:钱白花、慢得离谱,而且看不出哪里不对。
            # `-p force=1` 显式打开强审见 `_forced_sheet`。
            return f"p.asin = ANY(%(asins)s) AND {_DEFAULT_CANDIDATE}", \
                {"asins": asins,
                 "cand_ver": resources.AUDIT_RULES_VERSION}
        # 指定 ASIN = 无视现有结论强审(与旧仓 force_rerun 不同:这里没有
        # 运行时短路可绕,绕的是 audit_status 候选谓词)
        return "p.asin = ANY(%(asins)s)", {"asins": asins}
    fr = str(params.get("force_rerun", "")).strip()
    if fr:
        # 按版本批量重审(B7):audit_version 不等于目标版本的全部重审,
        # 含已 approved/rejected 的存量
        return "p.audit_version IS DISTINCT FROM %(force_rerun)s", \
            {"force_rerun": fr}
    if str(params.get("repts", "")).strip() == "1":
        # 按**判据变更**取候选(2026-08-21 加)。触发场景:所有者改了飞书类目表,
        # `risk_sync` 全量重灌 `walmart_pt_meta` 时把真变了的 PT 落进
        # `audit.pt_meta_change_log`,这里按"这个 PT 的判据在我判过之后变过"取。
        #
        # ⚠ **不看 `audit_version`**,这是它和 `rerule` / `mode=nonpass` 的根本
        # 区别,也是它存在的全部理由:那两条的版本谓词是天然分页,而**飞书数据
        # 变了不会递增仓库侧的规则版本号** —— 全量扫过一遍之后库里每条都盖着
        # 当前版本,两条通道双双归零(所有者 2026-08-21 实遇「共 0 个」)。
        #
        # ⚠ 用 `changed_at > p.audited_at` 而不是"最近一批变更":
        #  · 真跑判过的 `audited_at` 会推到变更之后,**自动退出候选**——天然分页
        #    照样有,只是锚在时间上不是版本上,而时间是数据变更自己带的;
        #  · 同一个 PT 被改过好几轮也只重判一次,不会每轮都从头扫;
        #  · `audited_at IS NULL` 的(压根没审过)不在这条通道里 —— 那是
        #    `mode=backfill` 的活,混进来会把"补刷"和"翻案"两件事的数搅在一起。
        return ("p.audit_status = 'rejected' AND p.audited_at IS NOT NULL"
                " AND EXISTS (SELECT 1 FROM audit.pt_meta_change_log c"
                "             WHERE c.walmart_product_type = p.walmart_pt"
                "               AND c.changed_at > p.audited_at)", {})
    rule = str(params.get("rerule", "")).strip()
    if rule:
        # 按**规则码**定点重审(2026-08-17 加):改了一条规则之后,要动的只有
        # "被这条规则拒过"的那批。此前唯一的批量通道是 force_rerun=<版本>,
        # 而版本一递增库里没有一条是新版本 ⇒ **全量**十几万条重审,为了几千条
        # 误杀烧掉全库的 LLM 钱。触发场景:裁决 A 摘掉 Phase0 四个大类
        # (礼品袋被判药品),要翻的就是 phase0_forbidden_category 拒过的那批。
        #
        # ⚠⚠ **锚在 catalog.products,不能锚在"最近一轮 audit_runs"**。
        # 首版就是锚最近一轮(verdict='reject' 且该轮有这条 hit),所有者第一次
        # dry-run 当场炸出问题:**dry-run 也落 runs/hits**,于是那 500 条的
        # "最近一轮"变成了本次 dry-run 的结果 —— 被救回来的 45 条新一轮判 pass、
        # 也不再带这条 hit,直接**掉出候选集**;而 dry-run 不写 products 审核六列,
        # 它们的 audit_status 还是 rejected。净效果:45 条产品被"验证"了一次就
        # 永久搁浅,任何通道都不会再捞它们,而且全程不报错。
        #
        # 现在的口径(每条都是为了让 dry-run 与真跑说同一件事):
        #  · `audit_status = 'rejected'` —— 要翻的是**现行结论**,而 dry-run 碰
        #    不到这一列,所以反复 dry-run 候选集恒定,可重复验证;
        #  · `audit_version IS DISTINCT FROM <当前版本>` —— **有天然分页**
        #    (机械见 _pick_where 头注;首版没有这条,真跑会原地打转);
        #  · `EXISTS` 任意一轮命中过该规则 —— 不是"最近一轮"。理由同上:最近
        #    一轮会被 dry-run 覆盖掉。代价是"早年被它拒、后来改判别的原因仍是
        #    rejected"的行也会进来,那批重判一次结论不变,只多花一轮 LLM。
        return ("p.audit_status = 'rejected'"
                " AND p.audit_version IS DISTINCT FROM %(rerule_ver)s"
                " AND EXISTS (SELECT 1 FROM audit.audit_runs r"
                "             JOIN audit.audit_hits h ON h.run_id = r.run_id"
                "             WHERE r.asin = p.asin"
                "               AND h.rule_code = %(rerule)s)",
                {"rerule": rule,
                 "rerule_ver": resources.AUDIT_RULES_VERSION})
    mode = str(params.get("mode", "")).strip()
    if mode and mode not in _MODES:
        # 与未识别参数同理:静默落回默认 = "补刷跑完了"的假象,宁炸不吞
        raise ValueError(f"未识别 mode={mode!r}(可用:{sorted(_MODES)})")
    if mode == "backfill":
        return "p.audit_status IS NULL", {}
    if mode == "pending":
        # 待定专刷:**无 1 天退避**——判定逻辑刚改过时要立刻拿存量 pending
        # 验证效果,等一天等的是自己。人工显式动作,不进任何定时调度
        return "p.audit_status = 'pending'", {}
    if mode == "nonpass":
        # **非 pass 全量重判**(所有者定稿 2026-08-21:「对于库里面非 pass 的,
        # 我全部重跑一次就可以了。以前 reject 的自然会用新的标准确认真实情况」)。
        # 判定标准整体改过之后(如 2026-08-20 类目判据收敛到 R1 白名单),按
        # rule_code 一条一条 rerule 既漏又重:漏的是"没被这条规则拒、但被别的
        # 规则误拒"的行,重的是同一批产品在多条 rerule 里反复出现。
        #
        # 口径 = `audit_status IS DISTINCT FROM 'approved'` —— 一次覆盖
        # rejected + pending + **NULL(从没审过)**,三种非 pass 状态全收。
        # ⚠ `IS DISTINCT FROM` 不是 `<>`:后者对 NULL 求值为 NULL,从没审过的
        # 会被整批漏掉,而且不报错。
        #
        # **有天然分页**(机械见 _pick_where 头注),而且不是可选项:本分支
        # 判完状态不变(rejected 判完还是 rejected ⇒ 不退出候选),没有版本闸
        # 就每轮都从头扫同一批 —— 这正是 mode=pass 那条注释记着的坑,
        # 不要在这里重犯。
        return ("p.audit_status IS DISTINCT FROM 'approved'"
                " AND p.audit_version IS DISTINCT FROM %(nonpass_ver)s",
                {"nonpass_ver": resources.AUDIT_RULES_VERSION})
    if mode == "stale":
        # **版本重审**(所有者定稿 2026-08-24):判据更新(AUDIT_RULES_VERSION
        # 提版)后,approved 的存量按新版本**全链**重审;rejected 沿用不重审
        # (reject 粘性,与双跑校准同口径)。这是 force_rerun=<版本> 砍掉贵的
        # 那半:那条 approved+rejected 全量,为几千条可能翻案的 pass 烧掉全库
        # rejected 的 LLM 钱(rerule 的注释记着这个痛)。
        #
        # 解决的问题是「判据更新了,产品审核结论滞后」:此前 approved 只有
        # slow_hash 变了才回炉,判据变了内容没变的永远不重审 —— 1183 个
        # 历史导入 approved 挂在"沃尔玛已下架"清单上就是这么来的
        # (audited_at 成批相同、audit_runs 无记录,L2/L3 从没碰过)。
        #
        # **有天然分页**(机械见 _pick_where 头注)。历史导入行版本旧/空,
        # `IS DISTINCT FROM` 全兜住,首次提版自然扫进。
        #
        # **近 N 天有动销**(2026-09-02 B2,所有者定稿 §六.8:「`mode=stale`
        # 只跑近 90 天有动销的一批,不再全量重付」)。全库 approved 几十万行
        # 全链重审 = 一笔谁也不想付两次的账;真正要紧的是**还在卖的那批**
        # 判据别过期。`active_days=0` 显式关掉这道闸(要跑全量得自己写出来)。
        # 口径见 `_ACTIVE_SALES`(与 alloc_survey 的动销口径同一条)。
        days = _active_days(params)
        where = ("p.audit_status = 'approved'"
                 " AND p.audit_version IS DISTINCT FROM %(stale_ver)s")
        extra = {"stale_ver": resources.AUDIT_RULES_VERSION}
        if days:
            where += _ACTIVE_SALES
            extra["active_days"] = days
        return where, extra
    if mode == "pass":
        # 现役 pass 全量重过 L0(所有者 2026-08-19:「对仓库里所有 pass 的
        # 产品重跑L0」)——黑名单是活的,拉黑常发生在放行**之后**,放行过的
        # 行不重扫就等于黑名单只管新品。只与 stages=L0 连用(run() 钉死):
        # 全链重审全部 pass = 重烧全库 LLM,要那么干请 force_rerun=<版本>。
        # ⚠ 本模式**没有天然分页**(机械见 _pick_where 头注):命中翻案
        # (status 变 rejected)会退出候选,但未命中不落结论不盖版本
        # (截断链没资格,#49 语义)、**不退出候选** —— 必须一轮扫完,
        # 所以**别给 limit**(缺省就是不限量;L0 纯查库,几十万行也就多几分钟)。
        return "p.audit_status = 'approved'", {}
    if mode == "online":
        # **在架**行重过 L0(所有者定稿 2026-08-22:接进 product_chain,
        # 排在 problem_scan 之前 —— 今天新拉黑的东西当天就能变成删除建议)。
        # 范围只看"此刻还挂在沃尔玛上",**不看是不是 pass**(所有者 2026-10-14:
        # 「此刻仍挂在沃尔玛目录上就需要扫,不一定 pass,因为有时产品有些变化,
        # 数据库会把该产品翻为 pending」—— product_ingest 在 slow_hash 变了时把
        # approved 翻回 pending,这批在架品此前整整漏在 L0 扫描面外;从没审过
        # (NULL)却在架的行同理)。此前这里是 `audit_status = 'approved'`。
        # **只排 rejected**:它已经是终判、下游 problem_scan 按 rejected_still_listed
        # 本就会建删除建议;而且它命中后 status 不变 ⇒ **永不退出候选**,每天
        # 重命中一次就重写一次 runs/hits/events,把账本灌成每日流水。
        # `IS DISTINCT FROM`(不是 `<>`):NULL 要进来,`<>` 对 NULL 求值为 NULL
        # 会整批漏掉且不报错(mode=nonpass 同款告诫)。
        # 下游 problem_scan 只认在架行(audit_listing_conflicts.rejected_still_listed),
        # 不在架的翻案/首判产不出任何动作 —— 白扫一遍还把 audit_runs 灌大。
        # 口径是 `missing_since IS NULL`(还在目录里),**不加**
        # published_status:UNPUBLISHED 的行也占着账号、也删得掉。
        # ⚠ 与 mode=pass 同样**没有天然分页**(机械见 _pick_where 头注),
        # 所以必须一轮扫完:**别给 limit**(2026-09-03 起缺省就是不限量;
        # 此前调度里写的是 `-p limit=1000000`)。给个小 limit 会让每天都从头
        # 扫同一批前缀,尾巴永远轮不到而且不报错。
        # 身份两条腿 OR,**不写成 coalesce**(conventions §九对本处的例外,
        # 理由是索引):这是对 products 每一行做的相关子查询,写成
        # coalesce(ls.source_key, w.sku) = p.asin 就用不上 walmart_items_sku_idx,
        # 几十万行候选退化成逐行全表扫(2026-08-14 视图挂死同一类事故)。
        # 第一条腿逐字保留今天的语义(走 walmart_items_sku_idx),第二条腿经
        # 登记簿(走 listing_sources_key_idx)**只覆盖新码** —— 存量 amz 行
        # source_key = sku,是第一条腿的子集,切换后才开始起作用。
        return f"p.audit_status IS DISTINCT FROM 'rejected' AND {_LISTED_SQL}", {}
    # 默认:新品 + pending 重试(退避 1 天:批次 B 的 pending 多为 PT 解不出,
    # 每小时重判只会无界追加 audit_runs,评审 P1-3)
    return _DEFAULT_CANDIDATE, {"cand_ver": resources.AUDIT_RULES_VERSION}


# 批量重审的"还剩多少"计数(与 _candidate_sql 同一 where,去掉 JOIN 与 LIMIT)
_RERULE_COUNT_SQL = """
SELECT count(*) FROM catalog.products p
WHERE p.marketplace = %(marketplace)s AND ({where})
  AND p.title IS NOT NULL AND p.title <> ''
"""


def _candidate_what(params: dict) -> tuple[str, str]:
    """输入:params → 输出:(这批候选是什么, 一个都没有时的提示)。

    只管**措辞**,不管取数 —— 分支与 `_pick_where` 一一对应(那边改了这边要跟着
    改;对不上的后果是摘要把这批说成另一批,不报错)。
    2026-09-03 从 run() 里三条分支的内联字面量抽出来:缺省不限量之后每条通道
    都要报总量,内联写法只覆盖了三条。
    """
    rule = str(params.get("rerule", "")).strip()
    mode = str(params.get("mode", "")).strip()
    asins = [a for a in str(params.get("asins", "")).split(",") if a.strip()]
    fr = str(params.get("force_rerun", "")).strip()
    if asins:
        return (f"点名重审 asins={len(asins)} 个(无视现有结论)",
                "点名的 ASIN 一个都不在库(或都没有标题)")
    if fr:
        return (f"按版本重审:audit_version 不等于 {fr} 的全部"
                f"(含已 approved/rejected 的存量)",
                f"一个都没有:这批已经全部盖着 {fr}")
    if str(params.get("repts", "")).strip() == "1":
        return ("按飞书类目表判据变更重审:该 PT 的判据在我判过之后变过的 rejected",
                "一个都没有:类目表没改过,或改的那些 PT 下没有判拒的行")
    if rule:
        return (f"定点重审 rerule={rule}:命中过该规则且**现结论仍是 "
                f"rejected**、且未按当前规则版本判过的",
                "一个都没有:规则码拼错?或这批已经全部按当前版本判过了")
    if mode == "backfill":
        return ("补刷:只审**还没有结论**的(有历史结论的直接采用)",
                "一个都没有:库里每一行都有结论了")
    if mode == "pending":
        return ("待定专刷:重判 pending(**无 1 天退避**)",
                "一个都没有:没有 pending 存量")
    if mode == "nonpass":
        return ("非 pass 全量重判:rejected + pending + 未审过、"
                "且未按当前规则版本判过的",
                "一个都没有:这批已经全部按当前版本判过了")
    if mode == "stale":
        # 首行必须点名动销口径(2026-09-02 B2):同一条命令带不带 `active_days`
        # 差的是一个数量级的候选量与账单,而摘要其余部分长得一模一样
        days = _active_days(params)
        scope = (f"、**近 {days} 天有动销**" if days
                 else "、**不限动销**(active_days=0,全量 approved)")
        return (f"版本重审:approved 且未按当前规则版本"
                f"({resources.AUDIT_RULES_VERSION})判过的{scope}"
                f"(rejected 沿用不重审)",
                "一个都没有:这批已全部按当前版本判过"
                + (f",或近 {days} 天没有动销" if days else ""))
    if mode == "pass":
        return ("现役 pass 全量重过 L0(黑名单翻案;**无天然分页**,别给 limit)",
                "一个都没有:库里没有 approved 的行")
    if mode == "online":
        return ("**在架**行重过 L0(approved/pending/未审都扫,只排 rejected;**无天然分页**,别给 limit)",
                "一个都没有:没有在架且非 rejected 的行")
    return ("缺省口径:未审 + pending 过 1 天退避 + approved 但判据版本过期的",
            "一个都没有:全库都按当前版本判过了")


def _batch_head(conn, what: str, where: str, extra: dict,
                limit: int | None, empty_hint: str) -> list[str]:
    """输入:连接 + 这批是什么 + 候选谓词 → 输出:摘要前言(总量/本轮/还剩)。

    没有这一行的话,摘要只会说"候选 200",而 200 正是 limit ——**看不出是刚好
    200 个还是撞了上限**(所有者 2026-08-17 用 rerule 首轮 dry-run 实遇;
    2026-08-21 用 mode=nonpass 又遇一次:「nonpass 的看不出来有多少个呢?」)。
    要跑几轮、要花多少钱,全靠这个总量,必须报出来。
    与 `_claim_from_sheet` 同款纪律。
    """
    with conn.cursor() as cur:
        cur.execute(_RERULE_COUNT_SQL.format(where=where),
                    {"marketplace": "US", **extra})
        total = int(cur.fetchone()[0])
    # ⚠ 这一句必须在**开始花钱之前**落进日志:摘要是 run() 末尾才拼的,
    # 不限量口径下(2026-09-03)它只能当事后账单。日志里这一行才是"来得及
    # Ctrl-C"的那个信号
    logger.warning("候选总量:%s,共 %d 个(本轮 %s)", what, total,
                   "不限量" if limit is None else f"limit={limit}")
    head = [f"{what},共 {total} 个"]
    if limit is None and total:
        # 不限量是缺省口径(2026-09-03),但**这一轮要花多少钱**得说出来:
        # 摘要只写"共 N 个"时,人还会按老习惯以为后面有个 500 挡着
        head.append(f"  本轮**不限量**(未给 -p limit):这 {total} 个全判 —— "
                    f"要分批就加 -p limit=N")
    elif limit is not None and total > limit:
        head.append(f"  ⚠ 本轮 limit={limit},**只判 {limit} 个,还剩 "
                    f"{total - limit} 个** —— 真跑一轮会给判过的盖上 "
                    f"{resources.AUDIT_RULES_VERSION},它们自动退出候选集,"
                    f"再跑一次接着判(或 -p limit=N 加大)")
    if not total:
        head.append(f"  ({empty_hint})")
    return head


# 一次从服务端游标取多少行(内存与往返次数的折中)。
# ⚠ 这个数**不是**判定批量,只影响内存驻留:每块判完就释放。
_STREAM_CHUNK = 2000


def _iter_candidates(sql: str, query_params: dict, chunk: int = _STREAM_CHUNK):
    """输入:候选 SQL + 参数 → 输出:逐块产出候选行 dict 的生成器。

    ⚠ **必须走服务端游标,而且必须另开一条连接**,两条都是踩出来的:

    ① psycopg3 的普通游标 `execute` 时把整个结果集拉进客户端内存,`fetchmany`
       只是从已经拉完的缓冲里切片 —— 省不了一个字节。78 万行带 title/五点/
       长描述,单行几 KB 就是几 GB(2026-08-21 生产实测:所有者跑
       `mode=nonpass -p limit=1000000`,机器内存崩了)。命名游标才是流式。
    ② 主连接在判定循环里每 `_COMMIT_EVERY` 条要 `commit()`,而 **COMMIT 会
       销毁服务端游标**。所以取数必须用独立连接,不然跑到第一个提交点就炸。
       这条连接只读,判完即关。
    """
    import uuid
    name = f"audit_cand_{uuid.uuid4().hex[:12]}"
    with db.pg_conn() as c:
        with c.cursor(name=name) as cur:
            cur.itersize = chunk
            cur.execute(sql, query_params)
            cols = [d[0] for d in cur.description]
            while True:
                batch = cur.fetchmany(chunk)
                if not batch:
                    return
                yield [dict(zip(cols, r)) for r in batch]


def _forced_sheet(params: dict) -> bool:
    """输入:params → 输出:上架表驱动这一轮要不要**强审**(`-p force=1`)。

    所有者 2026-08-21 提的口径:「对飞书上架表中需要审核的产品进行强制重审,
    **不是对表格中所有的**强制重审,而是其中**还没填写审核结果的**重审」。

    所以强审只改**库侧**的候选谓词(丢掉 `_DEFAULT_CANDIDATE`),**领任务的
    口径一个字不动** —— 仍然是 `listing_sheet.audit_targets()` 的「ASIN 有值
    且审核结果为空(或 pending)」。已经填了结论的行**不会**被这个开关捞回来。

    为什么需要它:`rerule` / `mode=nonpass` 的候选谓词都带
    `audit_version IS DISTINCT FROM <当前版本>`(天然分页)。全量扫过一遍之后
    库里每一条都盖着当前版本,两条通道双双归零 —— 而**飞书数据变了**
    (`risk_sync` 全量重灌 `walmart_pt_meta`,R1/R3 的判据整批换掉)并不会
    递增仓库侧的规则版本号。2026-08-21 所有者手改类目表后实遇:
    `-p rerule=cat_requires_cert_hard` 报「共 0 个」,没有任何一条现成通道
    能重判受影响的存量。这个开关是那种时候的出口。

    ⚠ **贵**:打开之后审核结果为空的每一行都进判定引擎(含库里早有结论的)。
    摘要里必须把"本来只判 N 条、现在判 N+M 条"写出来,别让人以为跟平时一样。
    ⚠ 量由 `limit` 说了算:**缺省不限量**(2026-09-03 定稿),给了 `-p limit=N`
    就真截断 —— 此前这里写的是"from_sheet 会把 limit 顶到 ASIN 总数、不截断",
    那正是被修掉的 bug(摘要说只判 N 个、实际全判),别照着它把那行改回去。
    """
    return str(params.get("force", "")).strip() == "1"


def _is_forced(params: dict, extra: dict) -> bool:
    """输入:params + _pick_where 产出的 extra → 输出:本轮算不算**强审**。

    只用来决定要不要挂 `_RECENT_RUN_GUARD`(dry-run 复烧护栏)。强审 = 人点名
    要审的,点了就得审,哪怕 24 小时内刚审过。三种:

    · `asins=` 点名 —— 但 **`from_sheet` 不算**:它也往 extra 塞 asins,走的却是
      默认候选谓词(审核结果为空 ≠ 库里没结论),该吃护栏。
    · `rerule=` 定点重审 —— 它翻的正是**刚刚被拒**的那批(改规则当天就要验),
      全在 24 小时内。吃了护栏的话 dry-run 稳定报"0 候选",紧跟着真跑翻出几千
      条,又是一次"dry-run 说没事、真跑吓一跳"(所有者 2026-08-16 被 from_sheet
      坑过一次,那次差异在回填行数,这次会差在候选数)。
    · `mode=pending` 待定专刷(2026-08-21 补)—— 它自述「**无 1 天退避**……
      判定逻辑刚改过时要立刻拿存量 pending 验证效果,等一天等的是自己」,
      而 24 小时 run 护栏让你等的**正是一天**:自述与实现直接打架。
      具体表现(所有者实遇):`-p mode=pending --dry-run` 抽 200 条看效果,
      **dry-run 也落 runs**,于是这 200 条接下来 24 小时被护栏挡在候选集外
      —— 紧跟着真跑处理的是另外 200 条,想"拿同一批验证完再真跑"做不到,
      而且每 dry-run 一次就把一批 pending 推迟一天,排空 16k 存量时尤其伤。
      它与 rerule 同类:人工显式动作、**不进任何定时调度**,吃护栏无收益。
    · `mode=nonpass` 非 pass 全量重判 —— 同上,而且它翻的多半就是刚被拒的那批;
      版本闸已经保证真跑不重判,护栏只会让 dry-run 抽样漂移。

    代价说清:强审下重复 dry-run 会重复烧 LLM —— 这是点名的固有代价,不是 bug。
    """
    if str(params.get("rerule", "")).strip():
        return True
    if str(params.get("mode", "")).strip() in ("pending", "nonpass"):
        return True
    return (_forced_sheet(params)
            or str(params.get("repts", "")).strip() == "1"
            or (bool(extra.get("asins")) and not params.get("from_sheet")))


# 采用历史结论时反查旧 run 的命中明细(所有者定稿 2026-08-19:「history_shortcut
# 的也需要输出旧结论」——"理由未留存"只是 runs 行的 l3_reason_category 为空,
# **audit_hits 里躺着当年真实的命中**,拿最重的那条把旧结论说出来)。
# penalty ASC = 最狠的排最前;同分取先落库的
_HIT_OF_RUN_SQL = """
SELECT DISTINCT ON (run_id) run_id, rule_code, detail
FROM audit.audit_hits
WHERE run_id = ANY(%s)
ORDER BY run_id, penalty ASC, hit_id ASC
"""


def _hits_of_runs(conn, run_ids: list) -> dict:
    """输入:run_id 列表 → 输出:{run_id: (rule_code, detail)}(分块防超大 ANY)。"""
    out: dict = {}
    for i in range(0, len(run_ids), 10_000):
        with conn.cursor() as cur:
            cur.execute(_HIT_OF_RUN_SQL, (run_ids[i:i + 10_000],))
            for rid, code, detail in cur.fetchall():
                out[rid] = (code, detail if isinstance(detail, dict) else {})
    return out


def _adopt_category(reason_cat, known) -> str | None:
    """输入:老 run 的 `l3_reason_category` + 类别枚举 → 输出:类别或 None。

    ⚠ 存量 `audit_runs` 里那一列装的是**旧语义**:`'none'`、小写的旧缩写名、
    `.title()` 变过形的自由值都有。三段分列后 `products.audit_reason` 只装
    类别枚举 —— 原样搬进去等于把旧世界的脏值洗进新列,而且不会报错。
    对不上就是**没有类别**(None):采用历史本来就不重判,编一个更糟。
    ⚠ 2026-09-03 C 批之后连**旧缩写名**也对不上了(`policy_names` 的旧名认领
    那一级随 `POLICY_LEGACY_NAMES` 退役):那批老行的类别留空 + 计数进摘要,
    等它们被重审时按新链写 —— 拿一张已经没人维护的历史映射猜一个更糟。
    """
    if not reason_cat:
        return None
    s = str(reason_cat).strip()
    if not s or s.lower() == "none":
        return None
    return policy_names.resolve(s, known)


def _adopt_history(conn, asins: list[str], execute: bool,
                   known=frozenset()) -> tuple[int, set, int]:
    """输入:候选 ASIN 列表(+ 类别枚举)→ 输出:(采用数, 已采用 ASIN 集,
    类别解析不到的条数)。

    方案 A(spec_shortcut §1.6,待所有者追认):历史结论直接写审核六列+事件,
    不写新 run。读库失败让异常冒泡整轮停——静默按"无历史"重审会把
    rejected 产品翻出来(spec_shortcut §6.1)。
    """
    if not asins:
        return 0, set(), 0
    with conn.cursor() as cur:
        cur.execute(_HISTORY_SQL, (asins,))
        rows = cur.fetchall()
    # 判拒的行都去 hits 反查旧命中:三段分列后**具体内容**那一列要它
    # (2026-09-02 B1 之前只在 runs 行没留理由时才查,那时两样东西挤一列)
    need_hits = [r[1] for r in rows if r[2] == "reject"]
    old_hits = _hits_of_runs(conn, need_hits) if need_hits else {}
    adopted = set()
    events = []
    adopt_rows = []
    cat_unresolved = 0
    for (asin, run_id, verdict, _score, pt, reason_cat, stage, created,
         src) in rows:
        adopted.add(asin)
        if not execute:
            continue
        status = "approved" if verdict == "pass" else "rejected"
        if verdict == "reject":
            # 三段分列(2026-09-02 B1):类别取 runs 行留档的
            # `l3_reason_category`(老行可能是旧拼写甚至 NULL —— 历史就是
            # 这样,采用不改写历史);具体内容反查 hits 把旧结论说出来,
            # 连 hits 都没有(极老的孤儿 run)才落"理由未留存"。
            # ⚠ 别把"历史结论(阶段 X)…"那句写进类别列:那一列从此只装枚举
            reason = _adopt_category(reason_cat, known)
            if reason_cat and reason is None:
                cat_unresolved += 1      # 老值对不上枚举 ⇒ 类别留空(见摘要)
            hit = old_hits.get(run_id)
            if hit:
                detail = (f"历史结论(阶段 {stage or '未知'}):"
                          f"{audit_reason.explain_hit(hit[0], hit[1])}")
            else:
                detail = f"历史结论(阶段 {stage or '未知'},理由未留存)"
        else:
            reason = detail = None
        adopt_rows.append({
            "status": status,
            "reason": reason,
            "detail": detail,
            "pt": (pt if pt and not pt.startswith("(") else None),
            # 旧结论的 PT 来源照搬 runs 记录;非实证一律记 audit_llm
            # (来历不明的 PT 不当实证——它会被 catmap_mine 投票放大)
            "pt_source": ("walmart_confirmed"
                          if src in ("walmart_confirmed",
                                     "historical_confirmed")
                          else "audit_llm"),
            "version": resources.AUDIT_RULES_VERSION,
            "marketplace": "US", "asin": asin,
        })
        code = (product_events.AUDIT_PASSED if verdict == "pass"
                else product_events.AUDIT_REJECTED)
        events.append({"sku": asin, "event": code, "source": "audit_backfill",
                       "detail": {"referenced_run_id": run_id,
                                  "original_created_at":
                                      created.isoformat() if created else "",
                                  "audit_version":
                                      resources.AUDIT_RULES_VERSION}})
    if execute and adopt_rows:
        # 批量:86 万条采用逐行往返要几十分钟,executemany 一次搞定
        with conn.cursor() as cur:
            cur.executemany(_ADOPT_SQL, adopt_rows)
    if execute and events:
        product_events.record_many(conn, events)
    return len(adopted), adopted, cat_unresolved


_SQL_VERDICT = """
SELECT asin, title, walmart_pt, audit_status, audit_reason, audited_at,
       audit_detail
FROM catalog.products
WHERE marketplace = 'US' AND asin = ANY(%s)
"""


_SQL_SHEET_STATE = """
SELECT CASE WHEN audit_status = 'approved'
             AND audit_version IS DISTINCT FROM %s THEN '版本过期'
       ELSE coalesce(audit_status, '未审') END AS st, count(*)
FROM catalog.products
WHERE marketplace = 'US' AND asin = ANY(%s)
GROUP BY 1
"""


def _claim_from_sheet(limit: int | None, force: bool = False) -> tuple[list[dict], list[str], list[str]]:
    """输入:本轮 limit → 输出:(上架表待审行, 交给候选谓词的 ASIN, 摘要前言)。

    所有者定稿 2026-08-16:「审核直接读取上架表的 ASIN 与审核结果两列
    (结果为空就审核)」。实现上**走 asins= 那条既有路径** —— 审核引擎只有
    一条实现,这里只是换了个领任务的地方(与 problem_scan/maintenance_scan
    那种"决策与执行分家"同理)。

    ⚠ **ASIN 列表不在这里截断**(所有者纠正 2026-08-16:「不是应该直接从库里
    读取结果吗」)。审核结果为空 ≠ 库里没结论:整批交给 `_DEFAULT_CANDIDATE` 谓词,
    已有结论的**根本不进候选**(零 LLM,靠 `_project_to_sheet` 把库里的结论
    投影回表),`LIMIT` 只限制**真要判的**那部分。
    先截断的话已审过的会占满名额,每轮都在重判老货,新品永远排不上。

    一行都没有时 ASIN 列表为空,前言里是那句说明(调用方直接返回它)。
    """
    rows = listing_sheet.audit_targets()
    want = sorted({r["asin"] for r in rows})
    if not want:
        return [], [], [
            "上架表:没有待审行(ASIN 有值且审核结果为空的一行都没有)。"
            "⚠ **清空「审核结果」不是重审入口**:清空只是让这行重新被领,而结论以库为准,"
            "库里已有结论的会被原样投影回来(见下方 from_sheet 非强审那条注释)。"
            "真要重审走 `-p asins=<逗号分隔>`(点名强审)或 "
            "`-p rerule=<规则码>`(改了某条规则后定点翻案)"]
    bad = [a for a in want if not _ASIN_RE.match(a)][:5]
    if bad:
        # ⚠ 列错位的唯一征兆。表头再被调一次而 registry 的列元组没跟着改,
        # 这里拿到的就是店铺名/标题,而审核会照样跑完、照样回填,只是全都
        # 判"库里没有" —— 看起来像"这批产品还没采集",查半天查不到根因。
        # 宁炸不吞:在动库之前就停下,并说清怀疑的是列序
        raise ValueError(
            f"上架表取到的 ASIN 不像 ASIN(样例 {bad});"
            f"多半是表头列序变了而 registry.resources.LISTING_SHEET.columns "
            f"没跟着改(现登记:{resources.LISTING_SHEET.columns[:3]}…)")
    head = [f"上架表审核结果为空 {len(want)} 个 ASIN"
            f"({len(rows)} 行,同 ASIN 多店铺算多行)"]
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_SHEET_STATE,
                    (resources.AUDIT_RULES_VERSION, want))
        st = {k: int(n) for k, n in cur.fetchall()}
    absent = len(want) - sum(st.values())        # 库里压根没有这个 ASIN
    done = st.get("approved", 0) + st.get("rejected", 0)
    todo = st.get("未审", 0) + st.get("pending", 0) + st.get("版本过期", 0)
    # 这三个数是"为什么这轮还在审"的全部答案,必须在摘要里(只写日志的话
    # 飞书通知看着像"审完了")
    head.append(
        f"  库里已有结论 {done}(过 {st.get('approved', 0)}/拒 "
        f"{st.get('rejected', 0)})→ "
        + ("⚡ **force=1:连同它们一起重判**(不是回填)" if force
           else "**直接回填,不重审**")
        + f";待审 {todo}(未审 {st.get('未审', 0)}/待定 "
        f"{st.get('pending', 0)}/判据提版重审 {st.get('版本过期', 0)})"
        # ⚠ 这个数是**补采之前**的快照(补采跑在它后面)。别写成"本轮审不了"
        # —— 同轮闭环正是为了把它们救回来,救回来多少看下面那段
        + (f";⚠ 不在库 {absent}(补采前口径,见下方补采段:"
           f"推采集 → 等采完 → 摄取,救回来的本轮就审)" if absent else ""))
    if force:
        # ⚠ 这一行是**成本告知**,不是装饰。缺省口径只判 todo 条,强审要判
        # todo+done 条,差的就是 done 那部分实打实的 LLM 钱。不写出来的话
        # 摘要看着和平时一模一样,人不会意识到这轮贵了几倍
        head.append(
            f"  ⚡ **强审(-p force=1)**:本轮进判定引擎 {done + todo} 个 ASIN"
            f"(缺省口径只判 {todo} 个,多出的 {done} 个是库里已有结论、"
            f"被这个开关重新打开的)—— **LLM 花费按 {done + todo} 算**。"
            f"⚠ 领任务口径没变:仍然只领 **审核结果为空或 pending** 的行,"
            f"已有结论的表行一行都不会被捞回来")
    elif limit is None:
        if todo:
            # 与下面 `todo > limit` 那支同款:日志里这一行才是花钱前看得见的
            logger.warning("上架表待审 %d 个 ASIN,本轮**不限量**", todo)
            head.append(f"  本轮**不限量**(未给 -p limit):这 {todo} 个待审"
                        f"**全判**(补采救回来的还会加进来)—— 要分批加 -p limit=N")
    elif todo > limit:
        logger.warning("上架表待审 %d 个 ASIN,本轮 limit=%d", todo, limit)
        head.append(f"  ⚠ 本轮 limit={limit},**只判 {limit} 个,还剩 "
                    f"{todo - limit} 个**待审;再跑一次接着判"
                    f"(或 -p limit=N 加大)")
    return rows, want, head


def _project_to_sheet(sheet_rows: list[dict], execute: bool) -> str:
    """输入:本轮领的上架表行 → 输出:回填摘要一行。写审核六列
    (标题/PT/审核结果/类别/具体内容/审核日期;列由表头名定位,不认字母)。

    所有者定稿 2026-08-16。⚠ 三条:

    · **「审核结果」写 "pass" 不是 "approved"** —— `list_new` 的领任务闸判的是
      `audit_result.lower() == "pass"`。写别的那行永远上不去,而且不报错。
      映射收在 `listing_sheet.AUDIT_RESULT_CN`。
    · **库里没有的 ASIN 一行都不写**(「审核结果」留空)。写个 pending 会让人以为审过了;
      留空则下轮自动重领,而且 `list_new` 只认 pass,留空绝不会误上架。
      摘要里点名有多少行卡在这。
    · 同一个 ASIN 可能在表里有**多行**(不同店铺),按 ASIN 回填到每一行。

    **整表对账**(2026-09-10):本轮领的行照旧全写;没领的行(表上已有结论)也逐行
    与库里比,「审核结果」与库不一致的**改写**。没有这一步的话,上架链刷新时
    slow_hash 一变、库里 approved 翻回 pending,表上仍写着 pass —— 审核只领 E 空
    或 pending 的行,上架只认库里的 approved,这行从此没有任何调度再碰它
    (2026-09-09 链路核对实证)。改写后 E 变 pending,下轮自然重领、重判、再投影。
    表有结论而库里没有(人工填的)的行不动,只在摘要点名:要审就把那格清空。

    回填失败只告警不失败:结论已经落 PG 了(products 审核六列 + audit_runs),
    飞书只是人机界面 —— 与订单中心那条同款纪律。
    """
    try:
        claimed = {r["asin"] for r in sheet_rows}
        # 整表窄读(只到「审核结果」那一列,与 audit_targets 同款,离 10MB 上限远)
        all_rows = [r for r in listing_sheet.read_rows(upto="audit_result")
                    if r.get("asin")]
        asins = sorted({r["asin"] for r in all_rows} | claimed)
        with db.pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(_SQL_VERDICT, (asins,))
                got = {r[0]: r for r in cur.fetchall()}
            # 三段输出分列(2026-09-02 B1 落地):「审核结果」= 判定结果、
            # 「类别」= `products.audit_reason`(**政策类别**枚举,
            # pass/pending 为空)、「具体内容」= `products.audit_detail`。
            # ⚠ 「具体内容」的**老行兜底**:B1 之前的结论没有 audit_detail 列值,
            #   照旧按命中规则渲染成人话(`explain_hits`,不带「[政策:X]」
            #   尾巴)。不兜底的话,存量几十万行在表上会一夜变成空白 ——
            #   看起来像"审核把理由弄丢了"。老行被重审时自然写上新格式。
            # ⚠ 「具体内容」为什么非要**人话**(2026-08-16 定稿的老账,分列后
            #   仍然成立):`products.audit_reason` 装的是沃尔玛政策表的类目名,
            #   而其中 `General-Use Products` 是"以上全不中"的兜底 —— 单把它
            #   摆在一把锤子、一个土豆压泥器上时人只会一头雾水。真正的原因在
            #   命中的规则里,所以类别归类别列,人话归「具体内容」。
            # 先定要写哪些行,再只为这些行查命中明细(整表几千个 ASIN 不必全查)
            to_write, absent, manual, reconciled = [], 0, 0, 0
            # 本轮领的行:库里有结论就写(与 2026-08-16 起的行为逐字相同)
            for r in sheet_rows:
                row = got.get(r["asin"])
                if not row or not row[3]:       # 库里没有 / 还没结论 → 留空
                    absent += 1
                    continue
                to_write.append((r["rownum"], r["asin"]))
            # 没领的行(表上已有结论):与库里对账,只改写不一致的
            done = {rn for rn, _ in to_write}
            for r in all_rows:
                if r["rownum"] in done or r["asin"] in claimed:
                    continue
                row = got.get(r["asin"])
                if not row or not row[3]:
                    manual += 1                 # 表有结论、库没有:人工填的,不动
                    continue
                shown = (r.get("audit_result") or "").strip().lower()
                want_val = listing_sheet.AUDIT_RESULT_CN.get(row[3], row[3])
                if shown == want_val.lower():
                    continue
                to_write.append((r["rownum"], r["asin"]))
                reconciled += 1
            reasons = audit_store.reject_reasons(
                conn, sorted({a for _, a in to_write}))

        def _six(asin: str, row) -> list:
            _, title, pt, status, reason, at, detail = row
            why = detail or ""
            if not why and status == "rejected":     # 老行:按命中规则渲染
                why = audit_reason.explain_hits(reasons.get(asin, []))
            elif not why and status == "pending":    # 老行:待定原因在类别列里
                why = reason or ""
            return [title or "", pt or "",
                    listing_sheet.AUDIT_RESULT_CN.get(status, status),
                    (reason or "") if status == "rejected" else "",
                    why[:500],
                    at.strftime("%Y-%m-%d") if at else ""]

        updates = [(rn, _six(a, got[a])) for rn, a in to_write]
        listing_sheet.write_audit_cols(updates, execute)
        # dry-run 必须说出真跑会写多少行:所有者 2026-08-16 实遇 dry-run 6 秒、
        # 真跑写了几万行,差异全在这一步而摘要当时只说"回填 0 行"
        out = (f"上架表{'回填' if execute else '**将**回填'} {len(updates)} 行审核六列"
               f"(标题/PT/审核结果/类别/具体内容/审核日期;本轮领的 "
               f"{len(updates) - reconciled} 行 + 整表对账改写 {reconciled} 行)"
               f"{'' if execute else ';dry-run 一格未写'}")
        if reconciled:
            out += (f";⚠ 对账改写的 {reconciled} 行是表上结论与库不一致的"
                    f"(如表 pass / 库 pending:改成 pending 后下轮重领重判)")
        if absent:
            out += (f";⚠ {absent} 行库里没有结论,**「审核结果」留空**"
                    f"(下轮自动重领;没数据的那些见下方补采段,已推采集)")
        if manual:
            out += (f";{manual} 行表上有结论、库里没有(人工填的):不领不审不上架,"
                    f"要审就把「审核结果」清空")
        return out
    except Exception as e:                                      # noqa: BLE001
        logger.warning("上架表回填失败(结论已在 PG,不影响本轮): %s", e)
        return (f"⚠ 上架表回填失败:{e}"
                f"(结论已在 catalog.products;重跑 "
                f"`python cli.py product_audit -p from_sheet=1` 补写)")


# 缺数据 / 数据过旧自动补采(所有者定稿 2026-08-17 同轮闭环;补采判据与批次命名
# 2026-09-10 重定)。前缀独立成一档,这样 check_open 圈自己的批次不会碰到
# listing_gap_/scrape_missing 的
_GAP_PREFIX = "audit_gap_"
_GAP_CHUNK = 5000          # 单批上限(表驱动的缺口通常几十个,这是护栏不是常态)
_GAP_TIMEOUT_H = 24        # 超过一天没采完就标 timeout(下一轮按新鲜度判据重推)
#: 「N 小时内有快照」就不重推(所有者定稿 2026-09-10)。**常量与判据只在
#: `services/amz_source` 出生**(上架链刷新同一口径),这里只是取个短名。
_FRESH_HOURS = amz_source.SNAPSHOT_FRESH_HOURS
#: 库里算"有结论"的状态。pending 是中间态不是结论(2026-08-17 定稿),未审 = NULL。
_CONCLUDED = frozenset({"approved", "rejected"})
# 等采集多久(分钟)。所有者 2026-09-10 定稿上限调到 60(此前 20):采集侧对可重试
# 类型走 cap=3 + 最多 2 轮自动重试(间隔 5 分钟),20 分钟常常等不到第二轮。
# ⚠ 时间账要算清:审核 18:10 起跑,上架 20:00 起跑,**锁按工作流名各一把**,审核
# 拖过 20:00 不会让上架退 3 —— 上架照常起跑,把还没判完的行按「审核未过:未审」
# 跳过、次日续(list_new.load_verdicts)。等待上限吃掉多少、判定还要多久,摘要要报;
# 待审量大的日子要么给 -p limit=N,要么把上架往后挪。
_GAP_WAIT_MIN = 60

# 采集结局的人话(catalog.snapshots.outcome,契约扩展字段;不在表里的原样透出)
_OUTCOME_CN = {
    "not_found": "商品页不存在或已下架",
    "blocked": "被亚马逊拦截",
    "parse_failed": "页面解析失败",
    "stale": "采集器判为过期数据",
}

# 每个待审 ASIN 在库里的身份现状:在不在库 / 有没有标题 / 有没有结论。
# 最近一次快照那一腿走 `amz_source.latest_seen`(新鲜判据唯一出处)。
_SQL_GAP_PRODUCTS = """
SELECT w.asin,
       p.asin IS NOT NULL               AS in_db,
       coalesce(p.title, '') <> ''      AS has_title,
       p.audit_status
FROM unnest(%(asins)s::text[]) AS w(asin)
LEFT JOIN catalog.products p
       ON p.marketplace = 'US' AND p.asin = w.asin
"""


@dataclass(frozen=True)
class _GapRow:
    """一个待审 ASIN 在库里的现状(`_SQL_GAP_STATE` 一行)。"""
    in_db: bool
    has_title: bool
    status: str | None
    last_seen: object          # timestamptz;库里没有快照时 None
    outcome: str | None
    fresh: bool                # 最近一次快照在 _FRESH_HOURS 内

    @property
    def broken(self) -> bool:
        """审不了:库里压根没有,或有行但没标题(采集降级)。"""
        return not self.in_db or not self.has_title

    @property
    def concluded(self) -> bool:
        return self.status in _CONCLUDED


def _gap_state(want: list[str]) -> dict[str, _GapRow]:
    """输入:待审 ASIN → 输出:{asin: _GapRow}(每个都有一行;查不到的按不在库算)。

    两腿:身份现状查 `catalog.products`;最近一次快照走 `amz_source.latest_seen`
    (先查身份再查快照,测试夹具按这个次序喂数)。
    """
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_GAP_PRODUCTS, {"asins": list(want)})
        rows = cur.fetchall()
    seen = amz_source.latest_seen(want)
    out: dict[str, _GapRow] = {}
    for r in rows:
        s = seen.get(r[0]) or amz_source.Seen(None, None, False)
        out[r[0]] = _GapRow(bool(r[1]), bool(r[2]), r[3],
                            s.scraped_at, s.outcome, bool(s.fresh))
    for a in want:
        s = seen.get(a) or amz_source.Seen(None, None, False)
        out.setdefault(a, _GapRow(False, False, None, s.scraped_at, s.outcome,
                                  bool(s.fresh)))
    return out


def _fmt_seen(ts) -> str:
    """输入:timestamptz → 输出:北京时间 `MM-DD HH:MM`(不是时间就原样)。"""
    try:
        return ts.astimezone(kpi.CN_TZ).strftime("%m-%d %H:%M")
    except Exception:                                           # noqa: BLE001
        return str(ts)


@dataclass
class _GapPlan:
    """本轮补采计划(`_plan_gap` 产出)。"""
    push: list[str]            # 要推采集的
    hold: dict[str, str]       # 审不了、但新鲜期内刚采过而不重推的:asin → 理由
    n_broken: int = 0          # push 里审不了的(不在库 / 无标题)
    n_absent: int = 0          # push 里不在库的
    n_stale: int = 0           # push 里在库有标题、只是快照过旧的
    n_concluded: int = 0       # push 里库里已有结论的(只有重审开才会有)


def _plan_gap(state: dict[str, _GapRow], force: bool,
              hold_next: str = "下轮再看") -> _GapPlan:
    """输入:库里现状 + 重审开关(+ hold 行的下一步)→ 输出:推谁、扣谁(所有者定稿 2026-09-10)。

    · 重审关(缺省):推「没有结论(未审/pending)且 N 小时内没有快照」的;
    · 重审开(`-p force=1`):推「N 小时内没有快照」的全部待审 ASIN(含已有结论的)。
    不在库 / 无标题的行本来就没结论,自然落在第一档;N 小时内采过的一律不推 ——
    审不了又不推的进 `hold`,理由要写到表格里(不然表现是"卡着没人管")。
    有结论却审不了的行(极少)重审关时不推:它有结论,投影回表就行。
    """
    plan = _GapPlan([], {})
    for asin in sorted(state):
        r = state[asin]
        if r.fresh:
            if r.broken and not r.concluded:
                cn = _OUTCOME_CN.get(r.outcome or "")
                plan.hold[asin] = (
                    f"{_FRESH_HOURS} 小时内已采过(结局 {r.outcome or 'ok'}"
                    f"{',' + cn if cn else ''},{_fmt_seen(r.last_seen)}),"
                    f"本轮不重推,{hold_next}")
            continue
        if r.concluded and not force:
            continue
        plan.push.append(asin)
        if r.broken:
            plan.n_broken += 1
            if not r.in_db:
                plan.n_absent += 1
        else:
            plan.n_stale += 1
        if r.concluded:
            plan.n_concluded += 1
    return plan


def _push_gap(gap: list[str], stamp: str, out: list[str],
              fail_note: str = "表格照样写原因,下轮重推"
              ) -> tuple[list[tuple[str, object]], dict[str, str]]:
    """输入:要推的 ASIN + 时间戳(+ 推送失败的括注)→ 输出:([(批次名, batch_id)], {推送失败的 asin: 错误})。

    批次名 `audit_gap_<北京时间戳>`(2026-09-10 起;此前按日界):同一天再跑不会撞名。
    日界命名的病:手动跑过一次、表里再换一批品,新品撞名 409 被"沿用既有批次",
    一个都推不出去,表格却写"已推采集"(所有者 2026-09-10 实遇)。防重不靠名字,
    靠 `_plan_gap` 的新鲜度判据(N 小时内采过的根本不进 push)。
    409 分支留着:POST 网络超时后重发、上一次其实成功了,采集侧返 409 + 那个
    batch_id(api/scraper 的安全重试语义),接着等它就对。
    单批推送失败不连坐其余批次;失败的 ASIN 原样返回,理由要落到表格。
    """
    sent: list[tuple[str, object]] = []
    failed: dict[str, str] = {}
    for i in range(0, len(gap), _GAP_CHUNK):
        chunk = gap[i:i + _GAP_CHUNK]
        name = (f"{_GAP_PREFIX}{stamp}" if len(gap) <= _GAP_CHUNK
                else f"{_GAP_PREFIX}{stamp}-{i // _GAP_CHUNK + 1:02d}")
        try:
            res = scraper.submit_batch(name, chunk)
            bid = res.get("batch_id")
            scrape_batches.record(name, bid, len(chunk), "pushed",
                                  f"inserted={res.get('inserted')}")
            sent.append((name, bid))
            out.append(f"  已推采集 {name}:{len(chunk)} 个"
                       f"(inserted={res.get('inserted')})"
                       + ("" if scrape_batches.prioritize(name, bid)
                          else ",⚠ 插队没成功(按常规优先级采,可能等不到)"))
        except scraper.BatchExistsError as e:
            scrape_batches.record(name, e.batch_id, len(chunk), "pushed",
                                  "撞名 409:上一次推送其实成功了,沿用")
            sent.append((name, e.batch_id))
            scrape_batches.prioritize(name, e.batch_id)
            out.append(f"  {name}:采集侧已有同名批次 {e.batch_id}"
                       f"(上一次推送其实成功了),接着等它")
        except Exception as e:                                  # noqa: BLE001
            logger.exception("补采批次 %s 推送失败", name)
            scrape_batches.record(name, None, len(chunk), "failed",
                                  str(e)[:200])
            for a in chunk:
                failed[a] = str(e)[:120]
            out.append(f"  ❌ {name} 推送失败:{e}({fail_note})")
    return sent, failed


def _ingest_batches(names: list[str]) -> str:
    """输入:本轮推的批次名 → 输出:按批摄取摘要。

    2026-08-19 起走采集侧批次端点(`export_batch_records`,契约 §4.11):
    只拉**自己这批**的事件,批内游标每次从 0 拉到底,不碰全局游标、
    **不需要 product_ingest 的锁**——此前是借锁抽全库到当刻头部,与
    product_chain / order_chain 的抽水互相排队。幂等靠 snapshots.source_id,
    与全局泵重复摄取无害。没拉到底的批次摘要里点名,那部分退回下轮审。
    """
    _, note = product_ingest.pump_batches(scraper, db, names)
    return note


def _gap_reasons(sent: list[tuple[str, object]]) -> dict[str, str]:
    """输入:[(批次名, batch_id)] → 输出:{asin: 采集侧 error_type 的人话}。

    所有者定稿 2026-08-17:「有可能有些产品没有采集到或者怎么样,需要把理由
    记录到表格中」。**理由要真的是理由** —— 采集侧的 `error_type` 封闭集
    (`scrape_batches.ERROR_TYPES`)才说得出"验证码"和"页面解析不出"的区别,
    而这两者运营该做的事完全不同(前者换时段能好,后者要去看链接还在不在)。
    统一写"未采集"等于把十一种成因压成一句废话。

    拉不到明细返回空字典,调用方退回泛化措辞 —— 不编。
    """
    out: dict[str, str] = {}
    for name, bid in sent:
        if not bid:
            continue
        try:
            _, by_asin = scrape_batches.pull_failures(name, bid)
        except Exception as e:                                  # noqa: BLE001
            logger.warning("拉批次 %s 失败明细失败(理由退回泛化): %s", name, e)
            continue
        for asin, et in by_asin.items():
            out[asin] = f"{et}({scrape_batches.ERROR_TYPES.get(et, '未登记类型')})"
    return out


def _close_gap(want: list[str], sheet_rows: list[dict], execute: bool,
               wait_min: int, force: bool = False) -> list[str]:
    """输入:待审 ASIN + 待审行 + 真跑? + 等采集分钟 + 重审开关 → 输出:摘要行。

    **同轮闭环**(所有者定稿 2026-08-17):「产品审核不能等下一次,要轮询等采完
    拿数据审核,下一次运行是第二天,时间很长,并且不审核,后面的上架也做不了」。

    所以这一段必须跑在**判定之前** —— 采回来的产品这一刻就进了
    `catalog.products`,主候选查询照常把它们捞起来判掉,不需要第二遍判定循环。
    (首版把它放在判定之后,只推不等 ⇒ 采回来要等第二天 18:10 才审、20:00 才上,
    整条上架链每引进一批新品就白等一天。)

    **推谁**(所有者定稿 2026-09-10,见 `_plan_gap`):领到待审 ASIN 后先看重审开关 ——
    重审关:推「库里没有结论且 N 小时内没有快照」的;重审开:推「N 小时内没有快照」
    的全部。不在库 / 无标题的行没结论,自然在第一档;N 小时内采过的一律不推。
    > 历史:2026-08-19 曾复议「在库待审行不做先刷新再审」(审核判的是"它是什么",
    > 第一次就定性);2026-09-10 所有者改按新鲜度判 —— 上架表里的品在审核前没有
    > 任何刷新路径(13:00 product_refresh 只推在架品),审核用的常是几个月前的快照。

    五步:

      ① 推(批次名 `audit_gap_<北京时间戳>`,不按日界;见 `_push_gap`)+ 插队。
      ② **轮询等它采完**(`wait_settled`)。超时不是失败:已采到的照常进增量流。
      ③ **就地按批摄取**(批次端点,见 `_ingest_batches`;不需要锁)——
         批次 completed **不等于**我们库里有数据,中间还隔着一次导出。
         少这一步的话等了半天照样"库里没有",而且看起来像采集侧没干活。
      ④ 复查谁回来了、谁还审不了;审不了的把**真实原因**写进表格「具体内容」列
         (`_explain_still`:推送失败 > 本轮采回的结局 > 采集侧失败明细 > 新鲜期内
         没推 > 推了没等到);「审核结果」一个字不动(`write_audit_notes` 头注说了为什么)。
         在库有标题、只是没刷到的:用现有数据审,摘要点名数量。
      ⑤ **落定台账**(`check_open`)。

    ⚠ ⑤ 为什么在最后、而不是开头报"上一批"(所有者 2026-08-17 质疑:「我都已经
    是当时轮询了,不应该还存在上一批吧」—— 对,而且首版把它放开头是个真 bug):
    `wait_settled` **故意不碰台账**(见它的头注:台账落定归 check_open)。所以
    每一轮成功跑完都会把自己这批留在 `ops.scrape_batches` 的 `pushed` 上,
    而开头那次 check_open 看到的就是**昨天自己没关的那笔** —— 于是天天报一条
    "上一批 ✅ 采完",看着像有积压,其实只是自己的台账迟了一天关。
    放到最后:同一轮里推的、等的、关的是同一批,台账当轮闭合,正常情况下
    第二天开头没有任何遗留。

    **真正还会有遗留的三种情况**(这时 ⑤ 会报出来,而且**该报**):
    等采集超时(那批还在采集侧跑)、`gap_wait=0`(只推不等)、
    本轮中途炸了/被打断(推出去了但没等到)。台账 24 小时没关会被标 timeout。

    `wait_min=0` = 只推不等(退回跨轮形态)。采集侧病了、或者人只想让它把队排上
    时用;摘要里会明说这一轮不等。

    **插队**(`scrape_batches.prioritize`,判据就是"本侧在等这批采集")。
    这是时间账逼出来的:审核 18:10 起跑,而 `product_refresh` 13:00 推的十几万个
    任务这时很可能还在排。不插队的话那几十分钟几乎注定等不到 —— 同轮闭环写了
    但从不生效,而且表现是"每天都超时",看着像采集侧慢。插队失败只告警
    (best-effort),摘要里点明"可能等不到"。

    全程 best-effort:采集侧挂了不该把审核链拖下水(库里已有数据的那些照常判)。
    但**每一种失败都要出现在摘要里** —— 静默跳过就退回原来那个"永远空着而且
    没人知道为什么"的坑。
    """
    if not want:
        return []
    out: list[str] = []
    state = _gap_state(want)
    # 没有表行 = `-p asins= -p refresh=1` 点名刷新(唯一传空 sheet_rows 的入口):
    # 没有「具体内容」列可写,也没有"下轮"会自动领它 —— 下一步只能是人重跑本命令
    plan = _plan_gap(state, force,
                     hold_next=(f"{_FRESH_HOURS} 小时后再跑本命令" if not sheet_rows
                                else "下轮再看"))
    if plan.push or plan.hold:
        _run_gap_round(want, state, plan, force, sheet_rows, execute, wait_min,
                       out)
    # ⑤ 台账落定:**本轮没推也要跑**。没推只说明今天没新批次,
    #    不说明没有遗留(上一轮超时/gap_wait=0/中途被打断的那批还挂着)——
    #    只在有缺口时才关台账的话,那笔遗留会一直挂到有下一次缺口
    out += _settle_ledger(execute)
    return out


def _settle_ledger(execute: bool) -> list[str]:
    """输入:是否真跑 → 输出:台账落定摘要(没有在途批次则空,不出空节)。

    `check_open` 会顺手把已采完的标 completed、超 24 小时的标 timeout,并拉失败
    明细落 `ops.scrape_failures`。放在整段最后,所以正常情况下它关掉的就是
    **本轮自己推的那批** —— 不会隔一天再报一次(首版放开头就是那个毛病)。
    """
    if not execute:
        return []               # 查在途会改台账状态,dry-run 不碰
    try:
        lines = scrape_batches.check_open(_GAP_PREFIX, _GAP_TIMEOUT_H)
    except Exception as e:                                      # noqa: BLE001
        logger.warning("补采台账落定失败(不影响本轮): %s", e)
        return [f"  ⚠ 补采台账落定失败:{e}"]
    if lines == ["无在途采集批次"]:
        return []
    return ["补采批次台账:"] + lines


def _came_back(before: _GapRow, after: _GapRow) -> bool:
    """输入:推送前后的现状 → 输出:本轮有没有采回新快照(不分结局)。"""
    return (after.last_seen is not None
            and (before.last_seen is None or after.last_seen > before.last_seen))


def _run_gap_round(want: list[str], state: dict[str, _GapRow], plan: _GapPlan,
                   force: bool, sheet_rows: list[dict], execute: bool,
                   wait_min: int, out: list[str]) -> None:
    """输入:本轮计划 + 上下文 → 输出:无(摘要写进 out)。见 `_close_gap` 头注。"""
    stamp = datetime.now(kpi.CN_TZ).strftime("%Y%m%dT%H%M%S")
    # 点名刷新(sheet_rows 为空,见 `_close_gap`):措辞不能照搬上架表那套
    named = not sheet_rows
    nxt = "采完后重跑本命令" if named else None
    head = (f"⚠ 审不了 {plan.n_broken} 个 ASIN(不在库 {plan.n_absent} / "
            f"无标题 {plan.n_broken - plan.n_absent}),待审但快照过旧 {plan.n_stale} 个"
            f" → 推采集 {len(plan.push)} 个({_FRESH_HOURS} 小时内没有快照的)"
            + (f";⚡ 点名刷新(-p refresh=1):含库里已有结论的 {plan.n_concluded} 个"
               if force and named else
               f";⚡ 重审开(-p force=1):含库里已有结论的 {plan.n_concluded} 个"
               if force else ";重审关:库里已有结论的不推"))
    if plan.hold:
        head += (f";另有 {len(plan.hold)} 个审不了但 {_FRESH_HOURS} 小时内刚采过,"
                 f"不重推({'原因见下' if named else '理由写表'})")
    out.append(head)
    broken_push = {a for a in plan.push if state[a].broken}
    if not plan.push:
        # 只有 hold:什么都不推,只把"为什么不推"写进表
        _note_gap(sheet_rows, set(plan.hold),
                  {a for a in plan.hold if not state[a].in_db},
                  dict(plan.hold), stamp, execute, out)
        return
    if not execute:
        out.append(f"  真跑时会推采集批次 {_GAP_PREFIX}{stamp}、等它采完"
                   f"(最多 {wait_min} 分钟)、就地按批摄取,**采回来的这一轮就审掉**;"
                   + ("审不了又没等到的逐个报原因" if named else
                      "审不了又没等到的把理由写进表格「具体内容」列(dry-run 一格未写)"))
        reasons = {a: f"将推采集 {_GAP_PREFIX}{stamp}(dry-run,未推)"
                   for a in broken_push}
        reasons.update(plan.hold)
        _note_gap(sheet_rows, broken_push | set(plan.hold),
                  {a for a in broken_push | set(plan.hold) if not state[a].in_db},
                  reasons, stamp, execute, out)
        return

    sent, push_failed = _push_gap(
        plan.push, stamp, out,
        fail_note="原因见下,重跑本命令重推" if named else "表格照样写原因,下轮重推")
    if not sent:
        out.append("  一个批次都没推成:审不了的这些行本轮判不了,"
                   + ("原因见下" if named else "理由照写"))
    elif wait_min <= 0:
        out.append("  gap_wait=0:只推不等,"
                   + (f"审不了的这批本次判不了(采回来在 {', '.join(n for n, _ in sent)},"
                      f"采完后重跑本命令再审)" if named else
                      f"审不了的这批退回下轮审(采回来在 {', '.join(n for n, _ in sent)},"
                      f"下一轮自动捞起)"))
    else:
        line, stuck = scrape_batches.wait_settled([n for n, _ in sent],
                                                  wait_min)
        out.append(f"  {line}")
        if stuck:
            out.append(f"  ⚠ {stuck} 个批次超时仍在跑:审不了的"
                       + ("本次判不了(采完后重跑本命令)," if named else "退回下轮审,")
                       + "在库的用现有数据审(已采到的下面就摄进来)")
        out.append(f"  {_ingest_batches([n for n, _ in sent])}")

    # ④ 复查:摄取之后谁回来了、谁还审不了。**必须重查库** —— 拿推送前那份
    #    写理由的话,刚采回来的那些会被误报成"未采集",而它们其实这一轮就要被判掉
    after = _gap_state(want)
    back = {a for a in plan.push if _came_back(state[a], after[a])}
    rescued = [a for a in broken_push if not after[a].broken]
    if rescued:
        out.append(f"  ✅ 补采回来 {len(rescued)} 个,**本轮就审**(已进候选)")
    if plan.n_stale:
        refreshed = sum(1 for a in plan.push
                        if not state[a].broken and a in back)
        out.append(f"  🔄 快照过旧的 {plan.n_stale} 个:刷新到 {refreshed} 个"
                   f",没等到的 {plan.n_stale - refreshed} 个用现有数据审")
    still = {a for a in want if after[a].broken and not after[a].concluded}
    if still:
        out.append(f"  ⚠ 仍缺 {len(still)} 个:" + ("逐个原因见下,采回来后重跑本命令" if named
                                                  else "理由写进表格「具体内容」列,下轮重试"))
    reasons = _explain_still(still, plan, state, after, sent, push_failed,
                             wait_min, nxt=nxt)
    _note_gap(sheet_rows, still, {a for a in still if not after[a].in_db},
              reasons, stamp, execute, out)


def _explain_still(still: set, plan: _GapPlan, before: dict[str, _GapRow],
                   after: dict[str, _GapRow], sent: list[tuple[str, object]],
                   push_failed: dict[str, str], wait_min: int,
                   nxt: str | None = None) -> dict[str, str]:
    """输入:仍审不了的 ASIN + 本轮上下文(+ 下一步怎么办)→ 输出:{asin: 一句真话}。

    `nxt` 不给 = 上架表模式的原措辞(下轮重试 / 下轮再看);点名刷新给「采完后重跑本命令」。

    优先级:推送失败 > 新鲜期内没推 > 本轮采回来的结局(not_found 等)> 采集侧
    失败明细(error_type)> 推了没等到。此前四种失败都写"已推采集但本轮没等到":
    推送根本没成、采回来是 404、批次在采集侧消失,运营看到的都是"在排队"。
    """
    by_batch = _gap_reasons(sent) if still else {}
    pushed = set(plan.push)
    out: dict[str, str] = {}
    for a in still:
        b, r = before[a], after[a]
        if a in push_failed:
            out[a] = f"推送采集失败:{push_failed[a]}"
        elif a in plan.hold:
            out[a] = plan.hold[a]
        elif _came_back(b, r) and r.outcome not in (None, "ok"):
            out[a] = (f"本轮采到但结局 {r.outcome}"
                      f"({_OUTCOME_CN.get(r.outcome, '未登记结局')})")
        elif _came_back(b, r):
            out[a] = "本轮采到了但没有标题(页面结构变了或被拦)"
        elif a in by_batch:
            out[a] = f"采集失败:{by_batch[a]}"
        elif a in pushed and wait_min <= 0:
            out[a] = f"已推采集(gap_wait=0 只推不等),{nxt or '下轮重试'}"
        elif a in pushed:
            out[a] = f"已推采集但等了 {wait_min} 分钟没等到,{nxt or '下轮重试'}"
        else:
            out[a] = f"本轮没推(不在推送范围),{nxt or '下轮再看'}"
    return out


def _note_gap(sheet_rows: list[dict], still: set, absent: set,
              reasons: dict[str, str], stamp: str, execute: bool,
              out: list[str]) -> None:
    """输入:待审行 + 仍缺集合 + 理由 → 输出:无(写「具体内容」列,摘要进 out)。

    ⚠ **只写「具体内容」,「审核结果」一个字不动**。「审核结果」一有值这行就不再被
    `audit_targets` 领走,
    往里写个"未采集"就等于这行从此退出审核通道 —— 采回来了也没人再审它,
    而表面上"表里写着原因呢"。
    """
    if not still:
        return
    if not sheet_rows:
        # 点名刷新(refresh=1):没有表行可写,原因直接进摘要 —— 写给空表等于算完就扔
        for a in sorted(still)[:30]:
            why = ("未采集(库里没有这个 ASIN)" if a in absent
                   else "采集降级(采到了但没有标题)")
            out.append(f"    · {a}:{why};{reasons.get(a) or '原因未知'}")
        if len(still) > 30:
            out.append(f"    …另有 {len(still) - 30} 个")
        return
    notes = []
    for r in sheet_rows:
        if r["asin"] not in still:
            continue
        why = ("未采集(库里没有这个 ASIN)" if r["asin"] in absent
               else "采集降级(采到了但没有标题)")
        det = reasons.get(r["asin"]) or "原因未知,下轮重试"
        notes.append((r["rownum"], f"{why};{det}({stamp[:8]})"))
    try:
        n = listing_sheet.write_audit_notes(notes, execute)
        out.append(f"  表格「具体内容」列{'已写' if execute else '**将**写'} "
                   f"{n if execute else len(notes)} 行原因"
                   f"(**「审核结果」留空**,下轮照样重新领取)")
    except Exception as e:                                      # noqa: BLE001
        logger.warning("缺数据原因回写失败(不影响本轮): %s", e)
        out.append(f"  ⚠ 原因回写飞书失败:{e}(采集已推,下轮重试回写)")



# 连接余量钳制已抽到 services/db_guard(list_new 的 LLM 出参期共用同一护栏);
# 这里留同名别名:调用点、docstring 指路、tests 里按名字钉住的断言全都不动。
_cap_by_connections = db_guard.cap_workers


# ── TRO 品牌命中接线(2026-08-30)────────────────────────────────────────────
#
# 判定链本来就在扫黑名单品牌(L2 R4),而黑名单里有两万余个来源标着「TRO品牌」
# 的牌子 —— 也就是说"我们上过一个 TRO 品牌的货"这件事,每天都在审核链里被算
# 出来又被丢掉。这一段只做一件事:把算出来的东西记进店铺事件账本,并调
# services/risk_trace 展开"同品牌还散在哪几家店"。
#
# 两条纪律:
#   ① **先写 ops.dedupe 再写事件**,rowcount==1 才继续。事件表是只追加的账本,
#      重复行不可撤;去重键先落库则并发/重跑都只有一个赢家(同 blacklist 的
#      brand_asin 三件套先例)。
#   ② **绝不放进 _flush 的事务**。_flush 一炸整批回滚(它就是这么设计的),
#      TRO 行跟着没了却已经占着 dedupe 键 = 永久静默漏报。写在循环的主事务上,
#      随 _COMMIT_EVERY 的 commit 一起落定。
_TRO_SCOPE = "audit:tro_brand"        # 源头事件去重:一个品牌一辈子报一次
_TRO_EXPAND_SCOPE = "audit:tro_expand"  # 波及展开去重:整品牌一次,**不按店**
_TRO_ASIN_CAP = 10                    # 波及 detail 里最多带几个 ASIN(够溯源即可)
_TRO_EVIDENCE_CAP = 200               # l3_evidence 截断长度(LLM 自由文本)

_TRO_CLAIM_SQL = """
INSERT INTO ops.dedupe (scope, key, meta)
VALUES (%(scope)s::text, %(key)s::text, %(meta)s::jsonb)
ON CONFLICT DO NOTHING
"""


def _tro_claim(conn, scope: str, key: str, meta: dict) -> bool:
    """输入:连接 + 去重域 + 键 + 备注 → 输出:这一轮是不是**第一个**拿到它的。

    False = 别人(或上一轮)已经报过,本次什么都不该写。
    """
    with conn.cursor() as cur:
        cur.execute(_TRO_CLAIM_SQL, {
            "scope": scope, "key": key,
            "meta": json.dumps(meta, ensure_ascii=False, default=str)})
        return bool(cur.rowcount)


def _tro_l3_evidence(outcome, brand: str) -> str | None:
    """输入:判定结果 + r4 键 → 输出:L3 对该词的简短理由(没有则 None)。"""
    # 字段名随 L3 输出三段化改名(2026-09-02 B1):blacklist_brand_verdict
    # → brand_verdicts;口径不变(与 audit_store.tro_hits 读的是同一个属性)
    for v in (getattr(outcome.l3, "brand_verdicts", None) or ()):
        if isinstance(v, dict) and \
                str(v.get("brand") or "").strip().lower() == brand:
            ev = str(v.get("evidence") or "").strip()
            return ev[:_TRO_EVIDENCE_CAP] or None
    return None


def _tro_expand(conn, brand: str, state: dict) -> int:
    """输入:连接 + r4 键 + 本轮状态 → 输出:写下的波及行数。

    在册店集合(`stores.registered_names`)要敲飞书,所以**整轮只取一次**并缓存
    在 state 里;取不到时按 `registered=None` 展开(risk_trace 只算 a+b 两条件)
    并在每行 detail 标 `registered_unchecked` —— 少了"店还在不在册"这一条,
    still_listed 可能把死店的冻结行算成在架,看的人得知道自己拿到的不是终判。
    """
    if "registered" not in state:
        try:
            state["registered"] = stores.registered_names()
        except Exception as e:                                  # noqa: BLE001
            logger.warning("TRO 波及展开取不到在册店集合(按未校验展开):%s: %s",
                           e.__class__.__name__, e)
            state["registered"] = None
    registered = state["registered"]
    _bkey, _asins, hit = risk_trace.stores_of_brand(conn, brand,
                                                    registered=registered)
    rows = []
    for store, rec in hit.items():
        detail = {"brand": brand, "evidence": rec["evidence"],
                  "still_listed": rec["still_listed"],
                  "asins": rec["asins"][:_TRO_ASIN_CAP],
                  "asin_total": len(rec["asins"])}
        if registered is None:
            detail["registered_unchecked"] = True
        rows.append({"store": store, "event": store_events.TRO_BRAND_EXPOSURE,
                     "severity": "mid", "source": "product_audit",
                     "detail": detail})
    if rows:
        store_events.record_many(conn, rows)
    return len(rows)


def _tro_hook(conn, outcome, ctx, state: dict) -> None:
    """输入:主线程连接 + 一条判定结果 + 上下文 + 本轮状态 → 输出:无(就地落库计数)。

    state 累加四个数给摘要:`brands`(本轮命中的 TRO 品牌)/ `new`(其中首报的,
    = dedupe rowcount)/ `expo`(波及行数)/ `unjudged`(嫌疑未判的品牌)。

    ⚠ **不带 run_id**:run_id 要等 `_flush` 攒够一批落 audit_runs 才有,而本钩子
    刻意跑在那之外(见上面纪律 ②)。溯源靠 detail.first_asin —— 拿它去
    audit.audit_runs 按 asin 查最近一轮,信息一条不少。
    """
    res = audit_store.tro_hits(outcome, ctx.r4_source,
                               resources.TRO_BRAND_SOURCE_PREFIX)
    if not res["confirmed"] and not res["unjudged"]:
        return
    for brand in res["confirmed"]:
        state["brands"].add(brand)
        src = res["sources"].get(brand)
        if _tro_claim(conn, _TRO_SCOPE, brand,
                      {"asin": outcome.asin, "judged": True}):
            state["new"] += 1
            store_events.record_many(conn, [{
                "store": None, "event": store_events.TRO_BRAND_HIT,
                "severity": "high", "source": "product_audit",
                "detail": {"brand": brand, "source": src,
                           "first_asin": outcome.asin, "judged": True,
                           "l3_evidence": _tro_l3_evidence(outcome, brand)}}])
        # 展开**独立占键**:同一个品牌可能先以"未判"身份报过(那时不展开),
        # 后来才被 L3 确认 —— 此时源头事件被上面的键挡下是对的(一个品牌一条
        # 源头),但波及展开还一次都没做过,不能跟着被挡掉。
        if _tro_claim(conn, _TRO_EXPAND_SCOPE, brand, {"asin": outcome.asin}):
            state["expo"] += _tro_expand(conn, brand, state)
    for brand in res["unjudged"]:
        state["unjudged_brands"].add(brand)
        if _tro_claim(conn, _TRO_SCOPE, brand,
                      {"asin": outcome.asin, "judged": False}):
            store_events.record_many(conn, [{
                "store": None, "event": store_events.TRO_BRAND_HIT,
                "severity": "mid", "source": "product_audit",
                "detail": {"brand": brand, "source": res["sources"].get(brand),
                           "first_asin": outcome.asin, "judged": False,
                           "reason": res["reason"]}}])
    # 展开不做:没判定就展开 = 拿一个可能是通用英文词的"品牌"去标一批店


@dataclass
class Opts:
    """一轮 run() 的入参定案(值域与四条互斥校验都在 _parse_opts 里做完)。"""
    execute: bool
    limit: int | None          # None = 不限量(缺省);给了才截断
    backfill: bool
    adopt_only: bool
    run_l3: bool
    run_l4: bool
    only_l0: bool
    workers: int
    conn_note: str = ""       # 连接余量钳制的说明(_cap_by_connections 回填)
    l4_risk: bool = False     # l4=risk:只看 audit_l4.needs_vision 挑出来的那部分


def _parse_opts(params: dict) -> Opts:
    """输入:params → 输出:Opts;四条互斥校验与值域校验都在这一处。

    ⚠ **未识别参数/未识别 mode 的闸不在这里**,在 `_pick_where` —— 它挡的是
    "静默吞参数"(评审 P1-4),与候选谓词同处一地,别顺手挪过来。
    """
    execute = bool(params.get("execute"))
    # ⚠ **缺省不限量**(所有者定稿 2026-09-03)。此前缺省 500,而 `from_sheet`
    # 那条路又把它顶成 ASIN 总数(见 run() 里删掉的那行),于是摘要写着
    # "只判 500 个"、实际把待审的全判了 —— 限流是假的、提示是错的、调度 note
    # 里"存量大时加 -p limit=N"的建议也不生效。现在口径只有一条:
    # **不给就不限量,给了就真截断**(哪条通道都一样)。
    raw_limit = str(params.get("limit", "")).strip()
    limit = None
    if raw_limit:
        try:
            limit = int(raw_limit)
        except ValueError:
            # 裸 int() 的 "invalid literal for int()" 不提 limit 也不给出路
            raise ValueError(f"limit 要正整数,给的是 {raw_limit!r};"
                             f"**不给就是不限量**") from None
        if limit <= 0:
            # 宁炸不吞:limit=0 当"不限量"讲会让人以为限住了,恰好反着
            raise ValueError("limit 必须是正整数;**不给就是不限量**"
                             "(要空跑看规模用 --dry-run)")
    backfill = str(params.get("mode", "")).strip() == "backfill"
    adopt_only = str(params.get("adopt_only", "")).strip() == "1"
    if adopt_only and not backfill:
        raise ValueError("adopt_only=1 只在 mode=backfill 下有意义"
                         "(它采用的是 audit_runs 里的历史结论)")
    # L3 默认开(旧仓 run_l3 默认 True);L4 默认关(批复 #2,显式 l4=on)
    run_l3 = str(params.get("l3", "")).strip().lower() != "off"
    l4 = str(params.get("l4", "")).strip().lower()
    if l4 not in ("", "off", "on", "risk"):
        raise ValueError(f"l4 只支持 on / risk / off(收到 {l4!r})")
    run_l4, l4_risk = l4 in ("on", "risk"), l4 == "risk"
    # stages=L0:只跑 Phase0,纯查库零 LLM(所有者 2026-08-18)。
    # 命中 → 正常 reject 落库;未命中 → 不落结论不盖版本(见 audit_one)。
    # 值域先只放 L0 —— L1 起每一层都可能要 LLM,"指定到哪层"再扩时
    # 必须逐层想清楚"没走完的行算什么",不预开口子。
    stages = str(params.get("stages", "")).strip().upper()
    if stages not in ("", "L0"):
        raise ValueError(f"stages 只支持 L0(收到 {stages!r});"
                         f"L3/L4 已有独立开关 -p l3=off / -p l4=on")
    only_l0 = stages == "L0"
    if str(params.get("mode", "")).strip() in ("pass", "online") and not only_l0:
        # pass/online 重扫只准走零 LLM 的 L0(黑名单翻案场景);全链重审全部
        # pass = 重烧全库 LLM,真要做请用 force_rerun=<版本> 显式来。
        # online 那条还挂在 product_chain 上天天跑,更不能让它打 LLM
        raise ValueError("mode=pass / mode=online 只与 stages=L0 连用"
                         "(加 -p stages=L0;全链重审请用 force_rerun)")
    if str(params.get("mode", "")).strip() == "stale" and only_l0:
        # 方向与上面相反:版本重审必须全链 —— L0 未命中不落结论不盖版本,
        # 候选永不退出,每轮从头扫同一批而且不报错(mode=pass 那条坑的镜像)
        raise ValueError("mode=stale 不与 stages=L0 连用:版本重审必须全链,"
                         "否则未命中的行不盖版本号,候选集永不收敛")
    # 判定并发(旧仓 10 worker 常驻先例):worker 只做判定(LLM+只读+幂等
    # 缓存写,各自 autocommit 连接),落库仍归主线程单连接(savepoint 语义不变)
    want_workers = max(1, int(params.get("workers", _DEFAULT_WORKERS)))
    workers = min(want_workers, _MAX_WORKERS)
    if workers != want_workers:
        # 静默钳制 = 拿着错的数做并发决策(生产实测 2026-08-14:所有者用
        # workers=32 测吞吐,实际跑的是 16 而输出只字未提)
        logger.warning("workers=%d 超上限,实际用 %d(I/O 密集,上限由 LLM "
                       "侧承受力定,不是本机核数)", want_workers, workers)
    return Opts(execute=execute, limit=limit, backfill=backfill,
                adopt_only=adopt_only, run_l3=run_l3,
                run_l4=run_l4, only_l0=only_l0, workers=workers,
                l4_risk=l4_risk)


@dataclass
class Counts:
    """一轮判定的全部计数(摘要读这一个容器,不摊 20 个散量)。"""
    verdicts: dict          # pass/reject/pending 三态(判定循环就地累加的那本)
    cand_n: int             # 从候选流里取到的行数
    todo_n: int             # **进了判定**的行数 —— 卖家缺失那行的分母
    l0_untouched: int       # stages=L0 未命中、保持原结论的行
    adopted_n: int
    no_title: int
    seller_missing: int
    row_errors: int
    asked_asins: int        # -p asins= 点名的个数(0 = 没点名)
    warmup_n: int = 0       # 首条串行预热的条数(0/1;规格 §3.9,见 audit_pool)
    # TRO 命中(2026-08-30;dry-run 恒 0 —— 那一路根本不跑,见 _tro_hook 调用点)
    tro_n: int = 0          # 本轮命中的 TRO 品牌数(含早就报过的)
    tro_new: int = 0        # 其中**首报**的(dedupe rowcount==1),真落了源头事件
    tro_expo: int = 0       # 波及行数(逐店一行)
    tro_unjudged: int = 0   # 嫌疑但拿不到 L3 判定的品牌数
    tro_errors: int = 0     # 接线本身失败的次数(兜底触发必须见人)
    # 在架品「只报数不落结论」的 (规则码, ASIN),见 _LISTED_REPORT_ONLY
    listed_report: list = field(default_factory=list)


def _report_only(conn, asin: str, outcome) -> str | None:
    """输入:连接 + ASIN + 判定结果 → 输出:只该报数的规则码(该落结论返回 None)。

    命中了 `_LISTED_REPORT_ONLY` 才查库,其余行零开销。
    """
    codes = [h.rule_code for h in outcome.all_hits]
    if not codes or codes[0] not in _LISTED_REPORT_ONLY:
        return None
    with conn.cursor() as cur:
        cur.execute(f"SELECT {_LISTED_SQL} FROM (SELECT %s::text AS asin) p", (asin,))
        return codes[0] if cur.fetchone()[0] else None


def _summary(opts: Opts, counts: Counts, stage_stats: dict, l1s: dict,
             l4_fail: dict, pending_total: int,
             sheet_head: list[str]) -> list[str]:
    """输入:一轮的入参与计数 → 输出:摘要行(纯拼装,零 I/O)。

    ⚠ 这些字样逐字进飞书通知(cli.py 发的就是 run() 的返回值),
    每一行都是某次事故/复盘留下的可见性,改字面量前先想清楚谁在读它。
    """
    judged = sum(counts.verdicts.values())
    lines = list(sheet_head)        # 上架表领任务的口径放最前(含"还剩多少没审")
    lines += [f"product_audit({resources.AUDIT_RULES_VERSION}"
              f"{',补刷' if opts.backfill else ''}"
              f"{',只跑L0' if opts.only_l0 else ''}"
              f"{',L3关' if not opts.run_l3 and not opts.only_l0 else ''}"
              f"{(',L4只看高风险' if opts.l4_risk else ',L4开') if opts.run_l4 else ''}):"
              f"候选 {counts.cand_n},判定 {judged}"
              f"(过 {counts.verdicts['pass']}/拒 {counts.verdicts['reject']}"
              f"/待定 {counts.verdicts['pending']})"]
    if opts.only_l0:
        lines.append(
            f"stages=L0:Phase0 未命中 {counts.l0_untouched} 个**保持原状态**"
            f"(approved 仍 approved、pending/未审仍无结论;不落 runs、不盖版本,"
            f"仍在候选集 —— 要终局请补全链重审)")
    if counts.listed_report:
        # 逐规则报数 + 点名几个,给所有者定"存量要不要清";每轮都报 = 没清就一直在
        by: dict[str, list[str]] = {}
        for code, asin in counts.listed_report:
            by.setdefault(code, []).append(asin)
        for code, asins in sorted(by.items()):
            lines.append(
                f"⚠ 在架命中「{audit_reason.explain_hit(code, {})}」{len(asins)} 个,"
                f"**只报数、未判拒、不会删除**(新规则,存量由所有者定):"
                f"{','.join(asins[:10])}{'…' if len(asins) > 10 else ''}")
    if l1s.get("llm_called", 0) or l1s.get("no_candidate", 0):
        lines.append(f"L1 rerank:调用 {l1s['llm_called']}"
                     f"(失败 {l1s.get('llm_failed', 0)}/坏 JSON {l1s.get('bad_json', 0)}),"
                     f"unknown→待定 {l1s.get('unknown', 0)},"
                     f"字典回落 {l1s.get('dict_fallback', 0)},"
                     f"无候选→待定 {l1s.get('no_candidate', 0)},"
                     f"低置信采纳 {l1s.get('conf_low', 0)}")
        # 候选路归因:哪一路把最终 PT 送进来的(新加的祖先/字典两路是否有用)
        picked = {k[len("picked_"):]: v for k, v in l1s.items()
                  if k.startswith("picked_") and v}
        if picked:
            lines.append("  选中候选来自:" + " / ".join(
                f"{k} {v}" for k, v in sorted(picked.items(),
                                              key=lambda kv: -kv[1])))
        opened = {k: v for k, v in l1s.items()
                  if k.startswith("open_") and v}
        if opened:
            lines.append("  零参考两阶段:" + " / ".join(
                f"{k} {v}" for k, v in sorted(opened.items())))
        if l1s.get("unknown_retry_called", 0):
            called = l1s["unknown_retry_called"]
            saved = l1s.get("unknown_retry_saved", 0)
            lines.append(f"  候选都不合适的二次机会:重判 {called},救回 {saved}"
                         f"({called - saved} 条换开放候选面仍解不出 → 待定)")
    # token / 成本(2026-08-21):跑完才想知道"这一轮花了多少"就晚了 ——
    # usage 只在响应里存在一次,不当场记就永远没了
    from services import llm_cost as _cost
    from api import llm as _llm2
    lines.extend(_cost.summarize(_llm2.USAGE_STATS, items=judged))
    # 限流观测:退避是静默的,不亮出来就只能靠耗时反推"是不是加并发没用"
    retries = {k: v for k, v in _llm2.RETRY_STATS.items() if v}
    # 只有 http_429 才叫撞限流:other=网络/解析抖动、5xx=对端故障,三者
    # 处置完全不同(生产实测 2026-08-14:19 次 other 被这行说成"已撞限流",
    # 把所有者引向了错误的结论——降并发对网络抖动毫无用处)
    if retries.get("http_429"):
        tail = (",LLM 退避 " + " / ".join(f"{k} {v}" for k, v
                                          in sorted(retries.items()))
                + " ⚠ **已撞限流**,再加并发只会更慢")
    elif retries:
        tail = (",LLM 退避 " + " / ".join(f"{k} {v}" for k, v
                                          in sorted(retries.items()))
                + "(无 429 = 没撞限流;other/5xx 是网络抖动与对端故障,"
                  "降并发解决不了)")
    else:
        tail = ",LLM 零退避(未撞限流,可继续加并发)"
    lines.append(f"并发 {opts.workers}{tail}")
    if counts.warmup_n:
        # 预热是**省钱动作**,不亮出来就没人知道它有没有真的发生(它唯一的
        # 表现是"这一轮的缓存命中率高一点",而那个数本身就在波动)
        lines.append(f"前缀预热 {counts.warmup_n} 条(第一条串行判完再开池:"
                     f"并发起跑会让前一批同时未命中 DeepSeek 前缀缓存,"
                     f"单条未命中约是命中价的十几倍)")
    if opts.conn_note:
        # 钳制/查不到余量都必须进摘要 —— 只写日志的话表现是"并发调了没效果"
        lines.append(opts.conn_note)
    # 2026-08-20:seed/LLM 的 excluded 三个计数键随 excluded 链下线,L1 硬拦
    # 现在只剩出版物一条(类目能不能做已全部归 L2 R1 白名单)
    if l1s.get("publication_forbidden", 0):
        lines.append(f"L1 硬拦:出版物 {l1s.get('publication_forbidden', 0)}")
    if stage_stats["L3_ran"]:
        lines.append(f"L3 语义:判 {stage_stats['L3_ran']}"
                     f"(拒 {stage_stats['L3_reject']}/"
                     f"LLM 故障待定 {stage_stats['L3_pending']})")
    # 政策表里有这一行、却没有可喂的全文 ⇒ S4 里没有它的原文,而 S2 候选里有
    # 它的名字:LLM 选得到一个引不出条款的类别。不报错、不红,只有这个数看得见
    if stage_stats.get("L3_policy_no_full_text"):
        names = stage_stats.get("L3_policy_no_full_text_names") or []
        lines.append(f"⚠ L3 政策全文缺失 {stage_stats['L3_policy_no_full_text']} 篇"
                     + (f"(条目:{'、'.join(names)})" if names else "")
                     + " —— 这几类在 S2 候选里有名字、S4 里没有原文,"
                       "LLM 选得到却引不出条款(补 full_policy:policy_sync)")
    # LLM 答出的类别名对不上枚举 ⇒ 整条转 pending(不猜类别)。零星几条是
    # 模型抽风,成批出现 = 提示词/政策表出了问题,不是单品的事
    if stage_stats.get("L3_bad_policy"):
        lines.append(f"⚠ L3 类别对不上枚举 {stage_stats['L3_bad_policy']} 条 → "
                     f"pending 待人工(不降级猜类别;详见日志)")
    # 采用历史时老结论的类别对不上枚举 ⇒ 类别列留空(具体内容照旧写)。
    # 存量老值是旧语义(`none` / 小写旧缩写名 / `.title()` 变形),原样搬进
    # 收窄后的类别列 = 把旧世界的脏值洗进新列,而且不会报错
    if stage_stats.get("adopt_cat_unresolved"):
        lines.append(f"⚠ 历史结论类别不可解析 {stage_stats['adopt_cat_unresolved']} 条"
                     f" —— 类别列留空(老值是旧语义/旧拼写;重审时自然写上新值)")
    # 判拒却没有类别 = 代码 bug 信号(硬拒规则没自报 `category`,或 L3 那条
    # 路没走到)。**不兜底**:落 NULL + 计数,别编一个政策名出来
    if stage_stats.get("reason_missing"):
        lines.append(f"⚠ 判拒但没有类别 {stage_stats['reason_missing']} 条 "
                     f"—— 类别列写 NULL(规则没自报 category?详见日志 warning)")
    # TRO:非零才打印(notify_fmt 规矩 2 —— 例外计数为 0 是噪声)。
    # 这三个数不是同一件事:命中 = 本轮认出几个 TRO 品牌;首报 = 其中几个是
    # 头一回见(真落了源头事件);波及 = 展开出几家店(一个品牌能扇出好几家)
    if counts.tro_n:
        lines.append(f"🚨 TRO 品牌命中 {counts.tro_n}"
                     f"(首报 {counts.tro_new},波及 {counts.tro_expo} 店)")
    if counts.tro_unjudged:
        lines.append(f"⚠ TRO 嫌疑未判 {counts.tro_unjudged}"
                     f"(L2判死/LLM故障/超10词,已入账未展开)")
    if counts.tro_errors:
        lines.append(f"⚠ TRO 接线失败 {counts.tro_errors} 次(详见日志;"
                     f"判定与落库不受影响,漏掉的下轮同品牌再来会补上)")
    if stage_stats["L4_ran"]:
        lines.append(f"L4 视觉:判 {stage_stats['L4_ran']}"
                     f"(拒 {stage_stats['L4_reject']})")
    if l4_fail:
        # 层死与层净必须长得不一样(评审 P1-2):故障回落 pass 逐码亮出
        detail = ", ".join(f"{k}×{v}" for k, v in sorted(l4_fail.items()))
        lines.append(f"⚠ L4 故障回落 pass:{detail}"
                     f"(全故障=层未生效,先查 ARK_API_KEY/取图)")
    if counts.row_errors:
        lines.append(f"⚠ 单行失败跳过 {counts.row_errors}(savepoint 隔离,详见日志)")
    if counts.asked_asins and counts.cand_n < counts.asked_asins:
        lines.append(f"⚠ 指定 ASIN {counts.asked_asins} 个,"
                     f"库中命中 {counts.cand_n}——缺的 "
                     f"{counts.asked_asins - counts.cand_n} 个不在 catalog.products")
    if counts.adopted_n:
        lines.append(f"历史结论采用 {counts.adopted_n}(不写新 run,detail 指回原 run_id)")
    if counts.no_title:
        lines.append(f"无标题跳过 {counts.no_title}(采集降级,不够格判定)")
    if counts.seller_missing:
        # ⚠ 分母是**进了判定的行数**不是 judged。2026-08-21 生产实见
        # 「卖家字段缺失 97331/10147」—— 分子比分母还大:stages=L0 下 judged
        # 只数 Phase0 命中的那一小撮,而卖家缺失数的是全部候选行。
        # 这一列量的是"卖家闸对多大面积失效",那是**候选面**的属性。
        lines.append(f"⚠ 卖家字段缺失 {counts.seller_missing}/{counts.todo_n}"
                     f"(buybox_seller_id 契约外字段;恒缺=卖家闸未生效,需契约扩展)")
    lines.append(f"全库 pending 存量 {pending_total}")
    return lines


def run(params: dict) -> str:
    """输入:params(asins/limit/mode/execute/from_sheet)→ 输出:判定统计摘要。"""
    opts = _parse_opts(params)
    opts.workers, opts.conn_note = _cap_by_connections(opts.workers)
    # 中段判定主体与 _to_todo/_judge/_flush 三层闭包沿用这些名字:本次拆解只
    # 搬走两头(参数解析进 _parse_opts、摘要拼装进 _summary),主体一字未动
    execute, limit, backfill, adopt_only = (opts.execute, opts.limit,
                                            opts.backfill, opts.adopt_only)
    run_l3, run_l4, only_l0, workers = (opts.run_l3, opts.run_l4,
                                        opts.only_l0, opts.workers)
    # ── 上架表驱动(所有者定稿 2026-08-16;领任务在 _claim_from_sheet)──────
    sheet_rows: list[dict] = []
    sheet_head: list[str] = []
    sheet_want: list[str] = []
    if str(params.get("refresh", "0")) == "1":
        # 点名新品尚未入库时复用同轮补采闭环，不必先派到上架表。
        # 这样审核/占用可以在正式上架派工之前完成。
        from services import sku_asin
        explicit = sorted({a.strip().upper() for a in str(params.get("asins", "")).split(",") if a.strip()})
        if params.get("from_sheet") or not explicit or any(
                not sku_asin.is_standard_asin(a) for a in explicit):
            raise ValueError("refresh=1 只接受明确有效的 asins，不能与 from_sheet 混用")
        # 先验证所有参数，避免拼错参数却已经推送采集。
        _pick_where(params)
        sheet_head += _close_gap(explicit, [], execute,
                                  int(params.get("gap_wait", _GAP_WAIT_MIN)),
                                  force=True)
        params = {**params, "asins": ",".join(explicit)}
    if params.get("from_sheet"):
        sheet_rows, sheet_want, sheet_head = _claim_from_sheet(
            limit, force=_forced_sheet(params))
        if not sheet_want:
            return sheet_head[0]
        # ⚠ 补采闭环必须在**候选查询之前**(所有者定稿 2026-08-17:「产品审核
        # 不能等下一次,要轮询等采完拿数据审核」)。跑在这里,采回来的产品
        # 这一刻已经在 catalog.products 里,下面的候选查询照常把它们捞起来判掉
        # —— 不需要第二遍判定循环,也不用等到第二天
        sheet_head += _close_gap(sheet_want, sheet_rows, execute,
                                 int(params.get("gap_wait",
                                                _GAP_WAIT_MIN)),
                                 force=_forced_sheet(params))
        params = {**params, "asins": ",".join(sheet_want)}

    where, extra = _pick_where(params)
    if adopt_only:
        # 只采用模式下**只挑有历史结论的行**:否则候选按 audited_at NULLS
        # FIRST 取前 N,没历史的那批不会被消耗、每轮都排在前面重复捞
        # (生产实测 2026-08-14:采用率 122k→88k→65k→47k→34k→25k 一路塌,
        #  第 6 轮 20 万候选里 17.5 万是上轮已确认无历史的行)
        where = f"({where}) AND {_HAS_HISTORY_SQL}"
    if (limit is not None and not params.get("from_sheet")
            and len(extra.get("asins", ())) > limit):
        # 评审 I-6 当年的病是"传 600 只审 500 **且无提示**"。当时的药是把 limit
        # 顶成 ASIN 个数,但 `from_sheet` 也走 asins= 这条路(它交的是整张表的
        # 待审 ASIN,不是人点名的),于是那剂药把上架表这条路的 limit 一并废了。
        # 缺省不限量之后病根没了:不给 limit 就全判;给了就是人自己要截断 ——
        # 补回当年缺的那半句"提示"即可,不再偷偷改人给的数。
        sheet_head.append(
            f"⚠ 点名 {len(extra['asins'])} 个 ASIN,但 -p limit={limit} "
            f"只判 {limit} 个(按 audited_at 最旧的先判);要全判就别给 limit")

    with db.pg_conn() as conn:
        ctx = audit_rules.load_context(conn)
        query_params = {"marketplace": "US", **extra}
        if limit is not None:
            query_params["limit"] = limit
        # 复烧护栏只在 dry-run 生效:execute 写 audited_at 天然推进;
        # dry-run 后紧跟的 --execute 也不能被自己刚落的 runs 拦掉
        guard = "" if (execute or _is_forced(params, extra)) \
            else _RECENT_RUN_GUARD
        if not params.get("from_sheet"):
            # ⚠ **每条通道都报**(2026-09-03 补):此前只有 rerule/nonpass/stale
            # 三条报总量,而缺省不限量之后,恰恰是不报的那几条(缺省口径、
            # backfill、pending、force_rerun、repts)一轮就能把整个积压判完 ——
            # 「共 N 个」是花钱前唯一能看见的规模。from_sheet 不走这里:
            # `_claim_from_sheet` 自己按上架表口径报过了(再报一次是同一件事
            # 说两遍,而且两个数还不一样)。
            what_, hint_ = _candidate_what(params)
            sheet_head = _batch_head(conn, what_, where, extra, limit,
                                     hint_) + sheet_head
        # 候选**流式取**,不再 fetchall(2026-08-21 生产 OOM 后改;见
        # `_iter_candidates` 头注)。行只在自己那一块的判定期间驻留内存。
        cand_sql = _candidate_sql(where, guard, limit)
        chunks = _iter_candidates(cand_sql, query_params)
        # 采用历史时把老 `l3_reason_category` 对回枚举用的那份集合 ——
        # 与判定链同源(`ctx.known_policies` + 两条非政策类别),不另查一次库
        adopt_known = audit_l3.policy_enum(ctx.known_policies)

        if adopt_only:
            # 只采用不判定(所有者 2026-08-14:先零成本把有历史结论的扫完,
            # 再单独安排要真判的那批)。86 万可采用 vs 33 万要真判,混在
            # 一起跑等于为了采用而顺带付 33 万次 LLM
            # ⚠ 逐块采用:`_adopt_history` 是按 asin 独立的,分块与整批等价,
            #   而整批意味着把 86 万个 asin 塞进一个 `= ANY(%s)`(又一处 OOM)
            cand_n = adopted_n = cat_unresolved = 0
            for chunk in chunks:
                cand_n += len(chunk)
                n, _, bad_cat = _adopt_history(
                    conn, [r["asin"] for r in chunk], execute,
                    known=adopt_known)
                adopted_n += n
                cat_unresolved += bad_cat
            # ⚠ 前言得带上:否则「点名 600 个但 limit=100」那句提示在这条路上
            # 被整个吞掉 —— 正是评审 I-6 抱怨的形状("传 600 只审 500 且无提示"),
            # 只是搬到了零 LLM 这一侧
            return "\n".join(sheet_head + [
                    f"product_audit(仅采用历史,零 LLM):候选 {cand_n} → "
                    f"采用 {adopted_n}"
                    + ("" if execute else "(dry-run:未写库)")
                    + f";其余 {cand_n - adopted_n} 条无历史,需另跑判定"
                    + (f";⚠ 历史结论类别不可解析 {cat_unresolved}"
                       f"(老值是旧语义/旧拼写,类别列留空,具体内容照旧写)"
                       if cat_unresolved else "")])

        counts = {"pass": 0, "reject": 0, "pending": 0}
        no_title = seller_missing = 0
        stage_stats = {"L3_ran": 0, "L3_reject": 0, "L3_pending": 0,
                       "L4_ran": 0, "L4_reject": 0, "adopt_cat_unresolved": 0}
        l4_fail: dict = {}           # rule_code → 次数(评审 P1-2:层死≠层净)
        audit_rules.audit_l1_llm.reset_stats()   # 本轮 rerank 计数从零起
        audit_l3.reset_stats()                   # L3 坏类别的计数同样
        audit_reason.reset_stats()               # 判拒无类别的计数同样
        from api import llm as _llm
        _llm.reset_retry_stats()                 # 退避计数同样每轮从零
        _llm.reset_usage_stats()                 # token 记账同样每轮从零
        events = []
        # TRO 接线的本轮状态(见 _tro_hook):registered 键**惰性**加进来,
        # 一轮最多敲一次飞书;没有 TRO 命中时永远不敲
        tro = {"brands": set(), "unjudged_brands": set(),
               "new": 0, "expo": 0, "errors": 0}
        row_errors, consec_errors = 0, 0
        l0_untouched = 0
        listed_report: list[tuple[str, str]] = []
        warmup_n = 0                 # 首条串行预热(整轮最多一次,见 audit_pool)
        done_n = 0
        cand_n = 0                   # 累计取到的候选行数(摘要报它,取代 len(rows))
        todo_n = 0                   # 累计**进了判定**的行数(≠ 落结论数,见下)
        adopted_n = 0
        t0 = time.monotonic()
        last_t, last_cand = t0, 0    # 窗口速率的锚点

        def _to_todo(chunk: list) -> list:
            """输入:一块候选行 → 输出:[(asin, ProductInfo)](并累计三个计数)。

            与原来那个一次性 for 循环逐字同语义,只是按块调用 —— 行对象
            出了这一块就没人引用,可以被回收(OOM 修复的另一半)。
            """
            nonlocal no_title, seller_missing, adopted_n
            out = []
            adopted: set = set()
            if backfill:
                n, adopted, bad_cat = _adopt_history(
                    conn, [r["asin"] for r in chunk], execute,
                    known=adopt_known)
                adopted_n += n
                stage_stats["adopt_cat_unresolved"] += bad_cat
            for row in chunk:
                if row["asin"] in adopted:
                    continue
                if not row.get("title"):
                    no_title += 1    # 采集降级无标题:不够格判定,跳过不写结论
                    continue
                if not row.get("seller_id"):
                    seller_missing += 1  # 卖家闸未生效面(契约外字段,摘要必亮)
                out.append((row["asin"],
                            audit_rules.product_info_from_row(row)))
            return out

        # 判定并发:worker 各领一条 autocommit 连接跑 audit_one(LLM 秒级,
        # 是墙钟大头);结果按完成序回主线程,落库/计数全在主线程单连接上
        # (savepoint 语义与串行版完全一致)。连错 ≥5 = 系统性故障,炸停
        import queue as _queue
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from contextlib import ExitStack

        with ExitStack() as stack:
            pool: _queue.SimpleQueue = _queue.SimpleQueue()
            for _ in range(workers):
                pool.put(stack.enter_context(db.pg_conn(autocommit=True)))

            def _judge(product):
                c = pool.get()
                try:
                    return audit_rules.audit_one(product, ctx, c,
                                                 run_l3=run_l3, run_l4=run_l4,
                                                 l4_risk=opts.l4_risk,
                                                 only_l0=only_l0)
                finally:
                    pool.put(c)

            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs: dict = {}
                # 落库缓冲:判定并发调到 128 之后,主线程"逐行 savepoint +
                # 逐行 INSERT"就是新的瓶颈(所有者定稿 2026-08-17:批量落库)。
                # 攒够 _PERSIST_BATCH 一次 executemany 落 runs+hits。
                buf: list = []

                def _flush(force: bool = False) -> int:
                    """输入:是否强制 → 输出:本次落库失败的行数(已计数的不算)。

                    ⚠ 批量一炸整批回滚,而里面多半只有一行是脏的 —— 已付费的
                    LLM 结果不能陪葬。所以 except 后对这一批**改走逐行**,
                    坏行单独隔离,好行照落:好路径拿批量的速度,坏路径保住
                    「一行落库报错不炸整批」那条评审结论。
                    """
                    nonlocal buf
                    if not buf or (not force and len(buf) < _PERSIST_BATCH):
                        return 0
                    batch, buf = buf, []
                    try:
                        with conn.transaction():
                            ids = audit_store.persist_runs(conn, batch)
                            if execute:
                                for rid, oc in zip(ids, batch):
                                    audit_store.write_conclusion(conn, oc)
                                    ev = audit_store.event_row(oc, rid)
                                    if ev:
                                        events.append(ev)
                        return 0
                    except Exception as e:              # noqa: BLE001
                        logger.warning("批量落库失败(%d 行),改逐行隔离:%s",
                                       len(batch), e)
                    bad = 0
                    for oc in batch:
                        try:
                            with conn.transaction():
                                rid = audit_store.persist_run(conn, oc)
                                if execute:
                                    audit_store.write_conclusion(conn, oc)
                                    ev = audit_store.event_row(oc, rid)
                                    if ev:
                                        events.append(ev)
                        except Exception as e2:         # noqa: BLE001
                            bad += 1
                            logger.error("单行审核落库失败 asin=%s:%s",
                                         oc.asin, e2)
                    return bad

                for chunk in chunks:
                    cand_n += len(chunk)
                    todo = _to_todo(chunk)
                    # ⚠ **一块一提交**,不是一次把 78 万个 future 全丢进去
                    #   (2026-08-21 生产 OOM 的另一半:每个 future 吊着入参,
                    #   完成后还吊着 AuditOutcome,78 万份同时在内存里)。
                    #   线程池与连接池仍是整轮共用一套 —— 分块的是"在飞的量",
                    #   不是并发度,吞吐不受影响。
                    todo_n += len(todo)
                    # 首条串行预热(2026-09-02 B2,规格 §3.9):L3 开且候选 >1
                    # 时,第一条**同步**判完再开池 —— 128 并发起跑会让前一批
                    # 同时未命中 DeepSeek 的前缀缓存,一批全按未命中价付。
                    # 整轮只预热一次(`warmup_n` 非零之后不再预热)。
                    futs, warmed = audit_pool.submit_chunk(
                        ex, todo, _judge,
                        warm=(not warmup_n) and run_l3 and not only_l0)
                    warmup_n += warmed
                    for fut in as_completed(futs):
                        asin = futs[fut]
                        try:
                            outcome = fut.result()
                            if outcome is None:     # stages=L0 未命中:保持原结论
                                l0_untouched += 1
                                consec_errors = 0
                                continue
                            if (code := _report_only(conn, asin, outcome)):
                                listed_report.append((code, asin))
                                consec_errors = 0
                                continue
                            buf.append(outcome)
                            bad = _flush()
                            if bad:
                                row_errors += bad
                        except Exception as e:  # noqa: BLE001 —— 单行隔离,计数亮出
                            row_errors += 1
                            consec_errors += 1
                            logger.error("单行审核失败 asin=%s:%s", asin, e)
                            if consec_errors >= 5:
                                for f in futs:
                                    f.cancel()
                                raise RuntimeError(
                                    f"连续 {consec_errors} 行失败(共 {row_errors}),"
                                    f"疑似系统性故障,停批。最后错误:{e}") from e
                            continue
                        consec_errors = 0
                        done_n += 1
                        if done_n % _COMMIT_EVERY == 0:
                            # 分段落定:此刻之前判的都已持久,中断只丢最后一段
                            # ⚠ 先把缓冲冲干净再 commit —— 缓冲里还压着没落库的行时
                            # 提交,那句"都已持久"就是谎话(它们要等下一批才落)
                            row_errors += _flush(force=True)
                            conn.commit()
                            if events:
                                product_events.record_many(conn, events)
                                conn.commit()
                                events = []
                            # 进度日志不在这儿 —— 它按**块**报(见 chunk 末尾)。
                            # 这里只管持久化:两件事混在一行的后果是 stages=L0
                            # 那种"绝大多数行不落结论"的模式几乎不打日志
                        if outcome.l3 is not None:
                            stage_stats["L3_ran"] += 1
                            if outcome.l3.verdict == "reject":
                                stage_stats["L3_reject"] += 1
                            elif outcome.l3.verdict == "pending":
                                stage_stats["L3_pending"] += 1
                        # TRO 品牌命中入账(与 product_events 同边:dry-run 不写
                        # 事件 —— 见摘要末行「事件未写」)。整段包一层 except:
                        # 78 万行的审核不该因为风险侧的附加动作整轮停,但**失败
                        # 计数进摘要**(兜底静默常态化 = 主路径坏了没人知道)
                        if execute:
                            try:
                                _tro_hook(conn, outcome, ctx, tro)
                            except Exception as e:              # noqa: BLE001
                                tro["errors"] += 1
                                logger.error("TRO 接线失败 asin=%s:%s",
                                             outcome.asin, e)
                        if outcome.l4 is not None:
                            stage_stats["L4_ran"] += 1
                            if outcome.l4.verdict == "reject":
                                stage_stats["L4_reject"] += 1
                            for h in outcome.l4.hits:
                                if h.penalty == 0 and h.rule_code.startswith("l4_"):
                                    l4_fail[h.rule_code] = \
                                        l4_fail.get(h.rule_code, 0) + 1
                        counts[outcome.verdict] += 1
                    # 一块判完报一次进度。三个数各说各的,别混:
                    #   已取   = 从候选流里拉了多少行(进度)
                    #   落结论 = 其中多少条真写了结论(stages=L0 只有命中的算)
                    #   速率   = **本段**已取 ÷ 本段耗时
                    # ⚠ 2026-08-21 所有者质疑「这个速度显示和进度是准确的吗」——
                    #   不准。原式是 `done_n ÷ (now - t0)`:分子只数落了结论的,
                    #   分母含启动装配那 80 多秒,于是 L0 模式下报 75 条/秒而实际
                    #   吞吐 4,900 条/秒(差 65 倍),而且数字单调爬升
                    #   (启动开销被摊薄),看着像"越跑越快"其实什么都不是。
                    now = time.monotonic()
                    if now - last_t >= _PROGRESS_MIN_SEC:
                        rate = (cand_n - last_cand) / max(now - last_t, 1e-6)
                        logger.info("进度 已取 %d(落结论 %d),%.0f 条/秒",
                                    cand_n, done_n, rate)
                        last_t, last_cand = now, cand_n

                # 收尾冲刷:最后不满一批的那些也要落库,漏了就是"判了没存"
                row_errors += _flush(force=True)
        if execute and events:
            product_events.record_many(conn, events)

        # pending 可见性(一致性审查 3.5):只报总量——audited_at 是"审核动作
        # 时刻"不是"进入 pending 时刻",拿它算龄期两种来源口径相反(评审 P1-3/
        # I-3);诚实的龄期需要 pending_since 列,批次 C 随 L1 一并定
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM catalog.products "
                        "WHERE marketplace = 'US' AND audit_status = 'pending'")
            (pending_total,) = cur.fetchone()

    l1s = audit_rules.audit_l1_llm.STATS
    # L3 侧两个"判据悄悄变窄"的计数走 stage_stats 这条既有通道(L3 的数都在
    # 里面);判拒无类别的计数在 audit_reason(理由映射零兜底的 bug 信号)
    # ⚠ 缺全文读的是**构建期状态**不是 STATS:提示词一个进程只构造一次,而
    #   STATS 每轮清零 —— 读计数的话第二轮起永远报 0,而缺失一直都在
    missing = audit_l3.missing_full_text()
    stage_stats["L3_policy_no_full_text"] = len(missing)
    stage_stats["L3_policy_no_full_text_names"] = list(missing)
    stage_stats["L3_bad_policy"] = audit_l3.STATS.get("llm_bad_policy", 0)
    stage_stats["reason_missing"] = audit_reason.STATS.get("reason_missing", 0)
    tally = Counts(verdicts=counts, cand_n=cand_n, todo_n=todo_n,
                   l0_untouched=l0_untouched, listed_report=listed_report,
                   adopted_n=adopted_n,
                   warmup_n=warmup_n,
                   no_title=no_title, seller_missing=seller_missing,
                   row_errors=row_errors,
                   asked_asins=len(extra.get("asins", ())),
                   tro_n=len(tro["brands"]), tro_new=tro["new"],
                   tro_expo=tro["expo"],
                   tro_unjudged=len(tro["unjudged_brands"]),
                   tro_errors=tro["errors"])
    lines = _summary(opts, tally, stage_stats, l1s, l4_fail,
                     pending_total, sheet_head)
    if sheet_rows:
        # ⚠ 投影必须在补采**之后**跑(它在 _close_gap 之前就跑了的话,
        # 这一轮刚补采回来、刚判出结论的那些行还写不进表格)
        lines.append(_project_to_sheet(sheet_rows, execute))
    if not execute:
        lines.append("(dry-run:runs/hits 已落,products 审核六列与事件"
                     "(含 TRO 品牌命中)未写)")
    return "\n".join(lines)
