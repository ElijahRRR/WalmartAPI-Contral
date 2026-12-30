"""alloc_plan — 产品分配方案(§七)。**危险:缺省即真跑,空跑用 `--dry-run`。**

用法:
  python cli.py alloc_plan --dry-run             # 只出方案表,不落占用
  python cli.py alloc_plan                       # 各店按自己的容量与缺口分满 + 落占用
  python cli.py alloc_plan -p batch=3000         # 安全阀:总量封顶,等比缩配额
  python cli.py alloc_plan -p as_of=2026-08-16   # 钉住销量窗口右端
  python cli.py alloc_plan -p from_sheet=1 --dry-run   # 点名分配:只分「产品分配表」里的 ASIN
  python cli.py alloc_plan -p from_sheet=1             # 同上,落占用 + 逐行回写表格
  python cli.py alloc_plan -p from_sheet=1 -p cutoff=30  # 点名模式临时加一条淘汰线(缺省不设)
  python cli.py alloc_plan -p from_csv=plan.csv --dry-run  # 定向清单(表头 店铺,ASIN):只校验硬闸
  python cli.py alloc_plan -p from_csv=plan.csv            # 同上,落品牌 + 产品占用(不写上架表)
  python cli.py alloc_plan -p pool_csv=pool.csv -p quota_csv=quota.csv --dry-run
                              # 限定候选池(表头 ASIN)+ 覆盖每店配额(表头 店铺,配额):**只出预览**
  python cli.py alloc_plan -p pool_csv=pool.csv -p quota_csv=quota.csv -p held_csv=held.csv --dry-run
                              # 再剔掉已待上架 / 在途的「店 + ASIN」(表头 店铺,ASIN[,状态])
  python cli.py alloc_plan -p pool_csv=pool.csv -p quota_csv=quota.csv -p keep_csv=prev.csv --dry-run
                              # 上一版分配(表头 店铺,ASIN)仍成立的原样沿用,只补各店剩下的差额
  python cli.py alloc_plan -p pool_csv=pool.csv -p quota_csv=quota.csv -p yield_csv=货位产出表.csv --dry-run
                              # 高产货先排(表是 store_review 出的),其余再按产品分补位

把候选池打分、组队、切批、发牌,产出**分配方案表**。真跑只多做一件事:
把方案里的品牌与 ASIN 落成占用(`catalog.claims`)。上架表另说 —— 分配是
计划层,不受 list_new 日配额闸约束。

## 三个口径,读方案表之前先看懂

· **一张牌 = 一个品牌组**,不是一个产品(品牌排他 ⇒ 整组去一家店)。
  所以"发出 N 组"和"占了 M 个货位"是两个数,M 才是你在架上看到的。
· **配额不从一个人为总数里切**(所有者定稿 2026-08-16:"这个限制我甚至就
  认为不应该有")。每家店自己算:`min(剩余容量, 缺口 ÷ 单品日产出)` ——
  上限 3500、在线 2200 就是 1300 个位置,缺口要 1500 也只能上 1300。
  本轮可分 = 各店之和。`-p batch=` 只是想小步试跑时的安全阀。
· **定向流不是另一条流水线,就是同一副牌里"只有一家店能要"的牌**。
  它带着 `store` 进牌堆,`alloc_engine._gate` 的归属闸认它,记账只有一处。
  ⚠ 分成两个阶段的实测后果(同日):两边各有一套配额与容量记账,谁也不知道
  对方吃了多少 —— 定向流一口吃光批量、容量闸各判各的双双超容。
  定向流的类目**按件筛**而非整组淘汰(§7.3)。
· **切候选再分层,不是整池分层**:候选池 50 万、可分才 3 万,整池分层等于
  让层内上限把货摊到第 8 层去,慢 20 倍、未发清单 27 万行,而**发出去的还是
  那批 top 货**。实测切 `可分×1.5` 与整池逐字同结果(§7.4b)。

**只写占用,不碰沃尔玛。** 上架由 list_new 按自己的节奏执行。

## 限定池预览(`-p pool_csv=` / `quota_csv=` / `held_csv=` / `keep_csv=` / `yield_csv=`,2026-11-19 标准选品流程)

同一个引擎、同一套闸、同一份方案表,只换这几样输入,**只许 dry-run**(真落占用
走 `-p from_csv=` 定向清单,那条路逐行过硬闸、整批成败):

· `pool_csv`  —— 候选池只取清单里的 ASIN(池口在 SQL 里筛,与点名分配同一个
  `product_pool.load(asins=…)`);与点名分配一样**缺省不设淘汰线**、发牌序按
  缺口(`by_gap`),`-p cutoff=` 才临时加线。不在池的按原因计数报出来。
  ⚠ **清单里有「不在库 / 未审核」的 ASIN 就整份拒绝、不出方案**(2026-11-26):
  这两类是流程没走完,不是被淘汰;照出方案等于跳过审核、把它们静默丢掉。
· `quota_csv` —— 每店配额(同时作为本轮容量)用清单里的数,不再用
  `min(剩余容量, 缺口 ÷ 单品日产出)`。清单里没有的店、配额 0 的店本轮不参与;
  清单里写了正配额却不在分配范围(未启用 / 规划外 /「单店最大在线数」0 或未填)
  的店直接报错 —— 静默丢掉会让人以为那家店分到了。

· `held_csv`  —— (2026-12-01,须与 `pool_csv` 连用)清单里的「店 + ASIN」已经在
  上架表里待上架、或上架在途(「状态」列写 待上架 / 在途,空 = 待上架;口径由
  调用方按自己的缺口公式算好,配额里扣掉的就是这一份)。这些 ASIN **发牌前**
  就剔掉:不剔的话它会回占用店再占一个配额,等于同一件货占两个位;剔掉后配额
  由同一池里排在后面的款补上。清单里不在池里的行不碍事,只有表头的空清单合法。

· `keep_csv`  —— (2026-12-05,须与 `pool_csv` 连用)**上一版预览的分配**(表头
  `店铺,ASIN`,一个 ASIN 一行)。发牌之前先逐件核对:去向店还在范围且有余量、
  品牌没有归别的店、产品没被别的店占位、类目 / 货期 / 渠道仍过那家店的闸 ——
  都成立就**原样留下**(流别「沿用上版」),各店只拿「配额 − 沿用件数」去发牌。
  不成立的回牌堆照常参与发牌,逐款表「沿用情况」列写明失效原因。
  存在的理由:限定池预览每次都把整个池重发一遍,池子一长大,同一件货这一版在
  A 店、下一版去了 B 店;W49 实跑里只剩一家店差 85 款,之后五版新增一万多个
  候选,缺口却在 80~121 之间来回(那家店一版之间移出 1,051 款、移入 1,042 款)。
  沿用之后,上一版分到的货只会因为**今天的事实变了**才离开原店,新候选只用来
  补差额。判据唯一出处 `alloc_engine.keep_previous`(与发牌同一个 `_blocker`)。
  ⚠ 给了它,方案表只含**这次新分的**;完整的本版分配看逐款表。

· `yield_csv` —— (2026-12-22,须与 `pool_csv` 连用)`store_review` 写的 `货位产出表.csv`。给了它,**高产货先占
  位置**:近 180 天有店卖过的、或落在补货方向「照常」「多补」格子里的,整体排在其余的前面,前后两截里面仍按
  产品分。闸、配额、品牌排他、轮转一条不变,变的只有排队次序(沿用上版时也按这个次序占配额)。存在的理由:产品分
  看评分、销量、货期,看不出一个货位每月能卖多少钱;W51 只按产品分排,过审的高产货有三分之二没排上,位置给了低产的。
  判据唯一出处 `store_review.ahead`。

**过季的不分**(2026-12-24;12-29 起看亚马逊排名,12-30 起也看季节日历):刚过季的款在硬闸那一步就拦下,原因写
「过季(带「christmas tree」的 1,000 款里 70% 的排名比近一个季度掉了 3 倍以上;这一类刚过季,先不上)」,不管哪种分配都
一样。标题开头带季节词的,从往年旺季结束前四周起先不上,到下一季开卖前八周放行:这一季还没过完的原因写
「快到季末(…,先不上)」,过完了的写「过季(…,先不上)」。拦的是选货这一步,已经派了工、还没上架的不追回。
判据唯一出处 `services/season`(`Tide.late`);排名周表要先由 `season_sync` 收好:一周都没收过的时候排名这道闸不拦,
收旧了的时候只拦得住记得的那些词,一条前一成的排名线都算不出来的那一周排名再好的候选也拦着;季节日历没有、读不出来的
时候,带季节词的候选没按日历拦。四种情况摘要里都有一行「⚠ 过季闸」点名(`season.Tide.gate`)。

**逐款表 `alloc_限定池逐款.csv`**(2026-12-01):给了 `pool_csv` 就多出这一张,清单里
**每个 ASIN 恰好一行**,不抽样、不截断(方案表只有分到的,未入选表的排队只写
头部)。列:结局 / 去向店 / 流别 / 原因类别 / 原因 / 品牌 / 品牌键 / 品牌归属店 /
产品占用店 / 类目 / 渠道 / 配送天数 / 落地价 / 产品分 / 上版去向店 / 沿用情况(这两列只有给了 `keep_csv` 才有值)/ 先排 / 补货方向 /
每货位月销售额 / 近 180 天单数(这四列只有给了 `yield_csv` 才有值)。「原因类别」是固定词表
(`CAT_*` 常量),按它筛就是每一类卡住的完整名单:

  不在候选池 · 硬闸 · 低于淘汰线 · 已在架 · 已待上架或在途 · 没有店的条件容得下
  类目不符 · 货期不符 · 渠道不符 · 配额已满 · 容量已满 · 没有店可接货
  归属店不在范围 · 归属店无缺口 · 归属店配额已满 · 归属店过不了闸 · 产品占用冲突

  归属店那四类处置完全不同,所以分开:**不在范围** = 品牌占用店未启用 / 规划外 /
  限额表不接货,等店恢复或由所有者释放;**无缺口** = 占用店在范围内但本轮配额 0
  (或容量已满),它腾位后自然进来;**配额已满** = 占用店有配额,被排在前面的款
  填满了;**产品占用冲突** = 这个 ASIN 被 A 占位而所在品牌组归 B,先对账。
  「类目不符 / 货期不符」同时覆盖"没有任何店收"和"归属店不收这一件",原因列
  写明是哪家店。给了 `quota_csv` 时容量就是配额,「容量已满」并入「配额已满」。
  归因与点名分配共用 `_pre_deal` / `_post_deal`(同一个 ASIN 不会有两个说法)。

除 `pool_csv` 外都可单独省略(`held_csv` / `keep_csv` / `yield_csv` 须与它连用)。存在的理由:标准选品的缺口公式(有效目标 = min(单店最大在线数,
商品上限),扣有效待上架)与本工作流的配额口径不同,预览必须用前者;在仓外
重组引擎就是第二套分配实现(conventions §六 双轨禁止)。

## 点名分配(`-p from_sheet=1`,口径 #19,所有者定稿 2026-09-17)

同一个引擎、同一套闸,只换候选池:不拉全库,只取飞书「产品分配表」ASIN 列
点名的品(池口在 SQL 里筛)。结局逐行回写表格的 16 个机器列(所有者只填
ASIN);「店铺」已填的行重跑跳过。与全库分配的差别只有三处,见 `_run_sheet`。
"""

import logging
import math
from collections import Counter
from datetime import date

from registry import db, resources
from services import alloc_engine as ae
from services import alloc_groups, alloc_sheet, alloc_survey as sv
from services import brand_key, claims, product_pool, product_score as ps
from services import report_csv
from services import store_events as se
from services import store_perf, store_review, store_targets, stores as stores_svc
from services import textfmt, walmart_catalog

DANGEROUS = True

logger = logging.getLogger("workflows.alloc_plan")

SOURCE = "alloc_plan"
#: 点名模式落占用的 source:与全库分配分开记,台账上一眼看得出这条占用是
#: 所有者点名来的还是引擎从全库挑的(store_release / claim_audit 都按 source 报)。
SOURCE_SHEET = "alloc_plan_sheet"

#: 产品分配表「流别」列只写这三个值(所有者定稿 2026-09-17),细节全在
#: 「未分配原因」列 —— 表上筛「流别 ≠ 未分配」就是要动手上架的那批。
FLOW_FREE, FLOW_DIRECTED, FLOW_NONE = "自由流", "定向流", "未分配"
#: 限定池预览 `-p keep_csv=` 才会出现的第四个流别:上一版分配今天仍然成立,原样留下
FLOW_KEPT = "沿用上版"

#: 限定池逐款表「原因类别」列的取值(2026-12-01,所有者:「拿着具体名单核对
#: 几万款到底卡在哪里」)。**类别是给人筛选 / 透视用的枚举**,细节在「原因」列;
#: 新增一类要同步 docs/allocation_plan.md 与选品技能 H3。归属店那四类必须分开:
#: 处置完全不同 —— 不在范围要等店恢复或释放品牌,无缺口等它腾位,配额已满下一轮
#: 自然轮到,占用冲突要人去对两条占用。
CAT_ABSENT, CAT_GATE, CAT_CUTOFF = "不在候选池", "硬闸", "低于淘汰线"
CAT_LISTED, CAT_REACH = "已在架", "没有店的条件容得下"
CAT_HELD = "已待上架或在途"
CAT_CATEGORY, CAT_LEAD, CAT_CHANNEL = "类目不符", "货期不符", "渠道不符"
CAT_QUOTA, CAT_ROOM, CAT_NO_STORE = "配额已满", "容量已满", "没有店可接货"
CAT_OWNER_OUT, CAT_OWNER_NO_GAP = "归属店不在范围", "归属店无缺口"
CAT_OWNER_FULL, CAT_CLAIM_CLASH = "归属店配额已满", "产品占用冲突"
CAT_OWNER_BLOCKED = "归属店过不了闸"
#: 自由流未发出原因 → 类别。⚠ `no_room` 在给了 quota_csv 时要改记「配额已满」
#: (`_post_deal` 的 `room_is_quota`):quota_csv 把配额同时当容量用(见
#: `_override_quota`),引擎报的"容量塞不下"实际就是配额填满了 —— 照搬引擎的
#: 标签会把人送去"下架腾位"
_UNPLACED_CAT = {ae.NO_CATEGORY: CAT_CATEGORY, ae.NO_LEAD: CAT_LEAD,
                 ae.NO_CHANNEL: CAT_CHANNEL, ae.NO_BRAND: CAT_OWNER_BLOCKED,
                 ae.NO_ROOM: CAT_ROOM, ae.NO_QUOTA: CAT_QUOTA,
                 ae.NO_STORE: CAT_NO_STORE}
#: keep_csv 才有的定向流淘汰原因:占用店有配额,被**沿用的上一版分配**填满了。
#: 引擎只看得见"余量 0"并报成容量已满 / 不接货(处置是"下架腾位"),`run` 在
#: 报告前把这些行改记成这一条 —— 这家店有缺口、只是满了,什么都不用改
DIR_OUT_KEPT_FULL = "占用店配额已被沿用款填满"
#: 定向流淘汰原因(`alloc_engine._prep_directed` 的字面量)→ 类别
_DIR_OUT_CAT = {"占用店容量已满": CAT_OWNER_NO_GAP, "占用店本批不接货": CAT_OWNER_NO_GAP,
                "占用店类目不符": CAT_CATEGORY, "占用店货期不符": CAT_LEAD,
                "占用店渠道不符": CAT_CHANNEL, DIR_OUT_KEPT_FULL: CAT_OWNER_FULL}

# 认识的 -p 参数;不认识的**宁炸不吞**(与 product_audit 同款纪律)。
# 这条闸是点名分配带来的:`-p from_sheet=1` 打错一个字(fromsheet / from_sheets),
# 静默吞掉就退化成**全库分配并真落几千条占用**,而占用撤不回。
_KNOWN_PARAMS = {"batch", "days", "sales_days", "as_of", "export",
                 "from_sheet", "cutoff", "from_csv", "pool_csv", "quota_csv",
                 "held_csv", "keep_csv", "yield_csv"}
# 定向清单(from_csv)不出方案表、不打分、不切批:这些参数在那条路上不起作用,
# 带上了就炸 —— 静默忽略等于让人以为"窗口钉住了 / 导出了 / 封顶了"
_CSV_EXCLUSIVE = ("from_sheet", "batch", "cutoff", "days", "sales_days",
                  "as_of", "export", "pool_csv", "quota_csv", "held_csv",
                  "keep_csv", "yield_csv")
# 限定池预览的五个参数(只出预览,见模块头注「限定池预览」)
_PREVIEW_KEYS = ("pool_csv", "quota_csv", "held_csv", "keep_csv", "yield_csv")
# 限定池里「流程没走完」的两类原因(`_why_absent` 原因文本的前缀):没采进库、
# 没有审核结论(含 pending)。有一个就不出预览 —— 见 run() 里的拦截注释
_UNREADY = ("不在库", "未审核")
# cli 自己塞进 params 的键,不是人敲的(product_audit 那边 2026-08-16 `dry_run`
# 上线当天就炸过一次:白名单漏放行 cli 级开关,整条工作流起不来)
_CLI_INJECTED = {"execute", "dry_run"}

# ⚠ `HEADROOM`(候选切口倍数 1.5)2026-08-22 **删掉了**。它有两个毛病:
#   · **单位错配** —— `cut = int(total_q * HEADROOM)` 里 total_q 的单位是
#     货位(产品),却拿去切**组**的列表。平均一组 k 件,牌堆实际装了约
#     1.5×k×total_q 件货,比标称多出 k 倍,而报告还写着"切口 N 组(×1.5)";
#   · **留余量这件事本身**已由"一轮不够就取下一个 N"取代(所有者 2026-08-22),
#     那是按实际缺口续取,比拍一个倍数准。

# 未入选表里,自由流"排队中"最多写多少组(按组分降序取头部)。
# 全写会把这张表撑到十万行;一组不写则"我那个高分品怎么没分出去"两张表里
# 都查不到 —— 头部是所有者真正会翻的那一段。
QUEUE_SAMPLE = 2000

# 归不到五品类的那一桶在画像里的名字 —— 直接用 registry 的常量,不另起一个。
# 2026-08-22 之前这里自造了「(不归五品类)」,而所有者管它叫「其他」并且要
# 能填进限额表:同一个桶两个名字,报告说的和表里填的对不上。
NOT_SUPER = resources.SUPER_OTHER

# 当前在线数(容量闸的分子)。⚠ 口径与 `alloc_stores._SQL_ONLINE_NOW`、
# KPI 表的 items_online 逐字一致(不筛 lifecycle)—— 三处必须同源,否则
# "剩余容量"在三张表里是三个数
_SQL_ONLINE_NOW = """
SELECT store, count(*) AS n
FROM catalog.walmart_items
WHERE missing_since IS NULL AND published_status = 'PUBLISHED'
GROUP BY store
"""


def _pct(n, d):
    return f"{n / d:.1%}" if d else "—"


def _pending_delist(conn, cfg, registered) -> dict:
    """输入:连接 + 配置 + 在册店 → 输出:{店: 待下架件数}(容量预支,§7.4f)。

    所有者是**一边下架一边上架**的:不预支的话,一家马上要空出 300 个货位的店
    会被算成"满了",这一批一件都分不进去。待下架 = 类目不符 ∪ 渠道不符
    (两份清单同源于 `alloc_survey` 的共享谓词,去重后按店计数)。
    ⚠ 预支**只影响配额**,不放宽容量硬闸 —— 硬闸走 `room_now`。
    """
    # 只要装载口的公共骨架(PT→大类 + 在线行 + meta),`need` 一项都不点名:
    # 本件不看 pool/signal/status/sales,更不要 order_stores。
    # 必须带渠道:`offends_channel` 判不了的话预支只剩类目那一半,且不报错
    rows = sv.load_rows(conn, with_channel=True).rows
    slot = sv.claimable(rows, registered)
    out: Counter = Counter()
    for r in slot:
        # 去重:一行同时踩两道闸也只空出一个货位。不去重会把 room 高估
        if sv.offends_category(r, cfg) or sv.offends_channel(r, cfg):
            out[r["store"]] += 1
    return dict(out)


def _listed_asins(conn, registered) -> set:
    """输入:连接 + 在册店名 → 输出:**已经在架**的 ASIN 集合(规划内店)。

    ★ 候选池排除的是「已上架」,**不是「已占位」**(所有者定稿 2026-08-16:
    「已占位和已上架是两回事…分配即占位」)。占位了但没上架的货,下一轮
    照样要出现在方案表里 —— 否则方案表就成了增量,上一轮定下、还没执行的
    上架指令**从表上消失了**,而那恰恰是所有者要照着做的东西。
    ⚠ 规划外店(谭总系)的在架行不算:它们退出分配体系,不占任何品牌与产品,
    同一个 ASIN 在那边在架不妨碍规划内的店上它(§六)。
    """
    return set(_listed_where(conn, registered))


def _listed_where(conn, registered) -> dict[str, list[str]]:
    """输入:连接 + 在册店名 → 输出:{已在架 ASIN: [在架的规划内店, …]}(店名有序)。

    `_listed_asins` 的带店版本,**同一条 SQL、同一个身份键**
    (`walmart_catalog.shelf`;只认 PUBLISHED,与 alloc_push 的「码还活着」不是一个口径):
    点名分配要在表上写"这个品已经在哪家店在架"
    (所有者定稿 2026-09-17:已在架的点名品,店铺列写它所在的店、是否在线写「是」)。
    一个 ASIN 在多家规划内店同时在架(品牌冲突那种)就全列出来,用「、」连 ——
    那正是所有者要看见的事实,不挑一家藏起来。
    """
    mine = [s for s in registered if not sv.is_excluded(s)]
    return {a: sorted(s) for a, s in walmart_catalog.shelf(conn, mine).items()}


def _quota(qq: dict, m: dict, target) -> tuple[int, str]:
    """输入:配额输入 + 经营指标 + 该店日目标 → 输出:(本轮能接几个货位, 依据)。

    所有者定稿 2026-08-16(推翻原来的"从批量里按 need 分成"):
    **每家店自己能接多少就是多少,不从一个人为总数里切**。系统已经知道
    容量上限、当前在线、缺口,再套一个 `batch` 只会跟这些数打架。

        缺口货位数 = (日目标 − 日均净额实测) ÷ 单品日产出
        配额       = min(剩余容量, 缺口货位数)

    所有者原话:「上限 3500,在线 2200,还有 1300 个位置,按缺口算出来是 1500,
    但也只能上架 1300 个」——**容量是硬的,缺口是想要的,取小**。

    ⚠ 缺口换算成货位要除以**单品日产出**(收缩后,§7.4g #6a):它回答"这家店
    一个货位一天值多少钱",所以"还差多少钱 ÷ 一个货位值多少钱 = 还差多少货位"。
    ⚠ 已提示过的风险不再重复(§7.4a):除以货位值意味着**卖得越差的店要的货
    越多**。所有者已知情并选择缺口优先。
    ⚠ 算不出缺口(没填日目标)或算不出货位值时**退回剩余容量**,不是退回 0:
    「单店最大在线数」是所有者显式填的上限,拿它当界是尊重设置;退回 0 会让
    没填目标的店永远分不到货,而且不报错。报告会点名这些店。
    """
    room = int(qq.get("room") or 0)
    gap, slot = qq.get("gap"), m.get("slot_value")
    if gap is None or not slot or not target:
        return room, "剩余容量(缺口或货位值算不出)"
    want = math.ceil(gap * target / slot)        # gap 是比例,×日目标 = 缺口金额
    return (min(room, want),
            "剩余容量(缺口要得更多)" if want > room else "缺口换算")


def _flag(v) -> bool:
    """输入:-p 开关原文 → 输出:是不是"开"(1/true/yes)。"""
    return str(v if v is not None else "").strip().lower() in {"1", "true", "yes", "y"}


def run(params: dict) -> str:
    """输入:params(batch/days/sales_days/as_of/export/execute;from_sheet/cutoff;from_csv;pool_csv/quota_csv/held_csv/keep_csv/yield_csv)→ 输出:方案摘要。"""
    unknown = sorted(set(params) - _KNOWN_PARAMS - _CLI_INJECTED)
    if unknown:
        raise ValueError(
            f"alloc_plan 不认识这些参数:{unknown}(认识的:{sorted(_KNOWN_PARAMS)})。"
            f"宁炸不吞:`-p from_sheet=1` 打错一个字就会退化成全库分配并真落几千条占用")
    # ⚠ 按**键在不在**分派,不按值真假:`-p from_csv=$PLAN` 变量没展开时值是空串,
    # 按真假判就静默掉进下面的全库分配(缺省真跑、落几千条不可逆占用)——
    # 正是上面那句"宁炸不吞"要挡的事(2026-10-22 复核)
    if "from_csv" in params:
        path = str(params.get("from_csv") or "").strip()
        if not path:
            raise ValueError("-p from_csv= 给了空值(变量没展开?):宁炸不吞 —— "
                             "空着往下走就是全库分配并真落几千条占用")
        mixed = [k for k in _CSV_EXCLUSIVE if k in params]
        if mixed:
            raise ValueError(f"from_csv 不与 {mixed} 混用:定向清单不出方案表、"
                             f"不打分、不切批,这些参数在这条路上不起作用")
        return _run_csv({**params, "from_csv": path})
    preview = [k for k in _PREVIEW_KEYS if k in params]
    if _flag(params.get("from_sheet")):
        if preview:
            raise ValueError(f"from_sheet 不与 {preview} 混用:点名分配的池子来自产品分配表")
        return _run_sheet(params)
    pool_asins = quota_over = keep_want = look = None
    held_where: dict = {}
    if preview:
        if params.get("execute"):
            raise ValueError(f"{preview} 只出预览,请加 --dry-run;真落占用走 "
                             f"-p from_csv=<店铺,ASIN 清单>(逐行过硬闸、整批成败)")
        if params.get("batch"):
            raise ValueError(f"-p batch= 不与 {preview} 混用:候选池/配额已由清单限定,"
                             f"再等比缩配额等于两个上限打架")
        for k in preview:
            if not str(params.get(k) or "").strip():
                raise ValueError(f"-p {k}= 给了空值(变量没展开?):宁炸不吞")
        if "pool_csv" in params:
            pool_asins = alloc_sheet.read_asin_list(params["pool_csv"])
        if "quota_csv" in params:
            quota_over = alloc_sheet.read_store_quota(params["quota_csv"])
        if "held_csv" in params:
            if pool_asins is None:
                raise ValueError("-p held_csv= 只能与 -p pool_csv= 连用:它剔的是"
                                 "限定池里已经待上架 / 在途的 ASIN")
            held_where = alloc_sheet.read_held_pairs(params["held_csv"])
        if "keep_csv" in params:
            if pool_asins is None:
                raise ValueError("-p keep_csv= 只能与 -p pool_csv= 连用:它沿用的是"
                                 "上一版限定池预览的分配")
            try:
                keep_want = alloc_sheet.read_fixed_plan(params["keep_csv"])
            except ValueError as e:
                raise ValueError(f"keep_csv(上一版分配,表头 店铺,ASIN)读不了:{e}") from e
        if "yield_csv" in params:
            if pool_asins is None:
                raise ValueError("-p yield_csv= 只能与 -p pool_csv= 连用:它排的是"
                                 "限定池里哪些款先占位置")
            look = store_review.refill(alloc_sheet.read_yield_table(params["yield_csv"]))
    if "cutoff" in params and pool_asins is None:
        raise ValueError("-p cutoff= 只能与 -p from_sheet=1 或 -p pool_csv= 连用:全库分配的"
                         "淘汰线是 product_score.CUTOFF(口径 #17b),不给临时覆盖")
    # 限定池与点名分配同口径:候选是人挑的,缺省不设线(见 _run_sheet docstring ②)
    cutoff = ps.CUTOFF if pool_asins is None else float(params.get("cutoff", 0.0))
    execute = bool(params.get("execute"))
    # 默认**不设总量上限**:每家店能接多少由容量与缺口算出来(见 `_quota`)。
    # `-p batch=` 是想小步试跑时的安全阀,不是模型的一部分
    batch = int(params.get("batch", 0)) or None
    # ★ **两个窗口,不是一个**(所有者定稿 2026-08-16):
    #   days       店铺经营水平 —— 要"这家店**现在**什么水平",90 天;
    #   sales_days 产品销量信号 —— 要"这个品到底卖没卖过",近一年。
    # 合成一个的话:窗口取 90 天则产品侧覆盖率只有 1.0%(信号形同虚设),
    # 取 365 天则店铺的缺口与货位值被一年前的经营状况稀释。
    days = int(params.get("days", 90))
    sales_days = int(params.get("sales_days", ps.SALES_WINDOW_DAYS))
    as_of = str(params.get("as_of", ""))
    win = sv.sales_window(as_of, days)                    # 店铺侧
    pwin = sv.sales_window(as_of, sales_days)             # 产品侧
    export = str(params.get("export", "1")).lower() not in {"0", "false", "no"}

    try:
        cfg = store_targets.load_targets()
    except Exception as e:                          # noqa: BLE001
        return f"⛔ 限额表读不到({e}):没有类目/渠道/容量就没法分配"
    try:
        registered = stores_svc.enabled_names()
    except Exception as e:                          # noqa: BLE001
        return f"⛔ 凭证表读不到({e}):分不清在营店与冻结行,拒绝分配"

    absent_why: Counter = Counter()
    absent: dict = {}
    early: dict = {}            # 高产判定({ASIN: {first, way, …}});只有给了 yield_csv 才有
    unready: list[str] = []
    with db.pg_conn() as conn:
        data = (product_pool.load(conn, pwin) if pool_asins is None
                else product_pool.load(conn, pwin, asins=pool_asins))
        perf_raw = store_perf.load(conn, win)
        with conn.cursor() as cur:
            cur.execute(_SQL_ONLINE_NOW)
            online_now = {s: int(n) for s, n in cur.fetchall()}
        held_brand = claims.load_active(conn, claims.BRAND)
        held_prod = claims.load_active(conn, claims.PRODUCT)
        pending = _pending_delist(conn, cfg, registered)
        # 限定池要逐款写"已在哪家店在架",所以取带店的那份;全库只要集合
        listed_where = (_listed_where(conn, registered)
                        if pool_asins is not None else {})
        listed = (set(listed_where) if pool_asins is not None
                  else _listed_asins(conn, registered))
        if pool_asins is not None:
            in_pool = {row[0] for row in data["pool"]}
            gone = [a for a in pool_asins if a not in in_pool]
            if gone:
                absent = _why_absent(conn, gone)
                absent_why = Counter(w for w, _b in absent.values())
                unready = sorted(a for a, (w, _b) in absent.items()
                                 if w.startswith(_UNREADY))
            if look and not unready:
                early = store_review.ahead(conn, pool_asins, look, date.fromisoformat(win["day"]))
    if unready:
        # 限定池预览的前提是「清单里的品都已经有审核结论」。没采 / 没审的品在
        # 池口就被筛掉,方案表照出、只在漏斗下面多一行计数 —— 读起来像是它们
        # 被淘汰了,其实是流程没走完(所有者 2026-11-26:「未拿到审核结果时就
        # 分配并输出预览表,相当于跳过了审核步骤并丢弃了一大部分产品」)。
        # 宁炸不吞,不留放行开关:回去把采集 / 审核走完。
        cnt = " · ".join(f"{k} {v:,}" for k, v in absent_why.most_common()
                         if k.startswith(_UNREADY))
        return (f"⛔ 限定池里有 {len(unready):,} 个 ASIN 还没走完采集/审核({cnt}),"
                "不出预览:现在出的方案会把它们当成淘汰品丢掉。先把采集、审核走完"
                "(审核 `product_audit -p asins=…`,只在低谷时段),再原样重跑;"
                "不要靠删掉它们来换取通过。"
                f"前 {min(len(unready), 20)} 个:{','.join(unready[:20])}")

    # ── 店铺(先建,漏斗要用它们的条件)──────────────────────────────
    # ⚠ **顺序是有意的**:候选池的准入条件全部来自这批店的限额表行(渠道 /
    #   配送时长 / 准入类目),所以店必须先建好。所有者 2026-08-21 原话:
    #   "每一个店,对于配送时间的限制、配送方式的限制都在表格里……分配的时候
    #   会读取表,这些信息都能拿到,再拿着条件去拿品过来分配"。
    stores, basis, no_gap, at_target, total_q = _build_stores(
        perf_raw, cfg, registered, online_now, pending, days, batch,
        by_gap=pool_asins is not None)
    in_scope = set(stores)      # 参与分配的店(给了 quota_csv 也以这份为准:配额 0 ≠ 不在范围)
    if quota_over is not None:
        stores, basis, total_q = _override_quota(stores, quota_over)
        no_gap, at_target = [], []
    if not stores:
        return ("⛔ 没有一家店可以接货(在册 ∧ 规划内 ∧「单店最大在线数」> 0)。"
                "先跑 alloc_stores 看是谁被挡下的")

    # ── 候选漏斗 ──────────────────────────────────────────────────────
    gate_why: dict = {}        # 逐 ASIN 的硬闸原因:只有限定池逐款表要
    scored, gated = (product_pool.score_all(data, gated_by_asin=gate_why)
                     if pool_asins is not None else product_pool.score_all(data))
    if early:                   # 高产货先排:排队次序全看 `alloc_engine._rank`
        for c in scored:
            c["first"] = early[c["asin"]]["first"]
    # ⚠ 漏斗前四行的单位是**产品**,后两行是**组**。混在一列里报会骗人:
    # "60 个产品 → 20 组"会显示成 33.3%,读起来像丢了三分之二的货,
    # 其实一件没丢(每组 3 件)。所以组那两行同时给组数与货位数
    funnel = ([("限定池清单", len(pool_asins))] if pool_asins is not None else [])
    funnel += [("候选池", len(data["pool"])), ("过硬闸", len(scored))]
    live = [c for c in scored if c["score"] >= cutoff]
    funnel.append((f"≥ 淘汰线 {cutoff:.0f}", len(live)))
    # ★ 排除的是**已在架**的,不是已占位的。占位了没上架的照常进池,
    #   只是只能回它的占用店(见 alloc_groups.build 的 bound_asins)
    live = [c for c in live if c["asin"] not in listed]
    funnel.append(("去掉已在架 ASIN", len(live)))
    if "held_csv" in params:
        # ★ 发牌**之前**剔(所有者 2026-12-01):已经在上架表里待上架 / 上架在途的
        #   「店 + ASIN」再进牌堆,会回它的占用店再占一个配额 —— 那个货位在调用方的
        #   缺口里已经扣过一次,等于同一件货占两个位、挤掉池里别的款。先剔掉,
        #   配额自然由同一池里排在后面的款补上
        live = [c for c in live if c["asin"] not in held_where]
        funnel.append(("去掉已待上架 / 在途 ASIN(held_csv)", len(live)))
    # ★ **没有任何店的条件容得下的货,不进牌堆**(所有者 2026-08-21)。
    #   条件全在限额表同一行里(渠道 / 配送时长 / 准入类目),拿着条件去取品。
    live, out_of_reach = _in_reach(live, _pool_reach(stores))
    if out_of_reach:
        detail = " / ".join(f"{k} {v:,}" for k, v in out_of_reach)
        funnel.append((f"去掉没有店要的({detail})", len(live)))

    # 已占位但还没上架 ⇒ 绑定到占用店。这批是上一轮定了、还没执行的上架指令
    bound = {a: s for a, s in held_prod.items()
             if a not in listed and a not in held_where}

    # ── 沿用上一版(只有 `-p keep_csv=`)────────────────────────────────
    # ★ 发牌**之前**先把上一版里今天仍然成立的分配原样留下,各店只拿剩下的差额去
    #   发牌(所有者 2026-12-05:只剩一家店差 85 款,之后每出一版都把整个池重发
    #   一遍,同一家店一版之间移出一千多款又移入一千多款,缺口在 80~121 之间来回)。
    #   判据全在 `alloc_engine.keep_previous`(与发牌同一套闸);不给 keep_csv 时
    #   下面三个量就是原值,发牌一个字不变
    keep = None
    deck, deal_stores, deal_owner = live, stores, held_brand
    if keep_want is not None:
        keep = ae.keep_previous(live, stores, keep_want, held_brand, bound)
        deck = [c for c in live if c["asin"] not in keep["kept"]]
        deal_stores, deal_owner = keep["stores"], keep["owner"]

    # ── 发牌:分片 → 片内组队 → 轮转(全在 alloc_engine 里,纯函数)──────
    # ★ 组队**不在这里**做了(所有者 2026-08-22 纠正)。旧版在这里全池组队、
    #   再按组分切口,于是"一个 95 分带四十个 41 分"的品牌整组排进前排。
    #   现在切口在产品层,组队挪进片内 —— 见 alloc_engine.deal 的 docstring。
    # ⚠ 限定池的轮数放开到池子见底:每轮只取「各店剩余差额之和」件,只剩一家店差几款时一轮只翻几件,
    #   缺省的 20 轮翻不完几万款 —— W51 就是还有 52,977 件没翻、一家店差 4 款时停下的
    rounds = {} if pool_asins is None else {"max_rounds": max(ae.MAX_ROUNDS, len(deck))}
    result = ae.deal(deck, deal_stores, held_brand=deal_owner, bound=bound, **rounds)
    if keep:
        kept_full = {s for s, v in deal_stores.items()
                     if int(v["quota"]) <= 0 < int(stores[s]["quota"])}
        result["dir_out"] = [
            (g, DIR_OUT_KEPT_FULL if g["store"] in kept_full and w in (
                "占用店容量已满", "占用店本批不接货") else w)
            for g, w in result["dir_out"]]
    dir_out, dir_trim = result["dir_out"], result["dir_trim"]
    below_cut = result["queued"]
    free = [g for g in result["groups"] if not g.get("store")]
    directed = [g for g in result["groups"] if g.get("store")]
    # ⚠ 定向流分两种,**不许合并报**:
    #   · 已占品牌 —— 所有者手上既有的占用,这是业务事实;
    #   · 同轮续发 —— 同一个品牌被切口切在两片里,第二片看到它已经有主了。
    #     那是本轮自己刚发的,是分片的机械后果。合起来报的话,一条占用都没有
    #     的时候报告也会说"定向流 45 件(补齐已占品牌)",纯属误导
    held_grp = [g for g in directed if g.get("bound_by") == "claim"]
    same_rnd = [g for g in directed if g.get("bound_by") != "claim"]
    grouped = [("片内组队·自由流", len(free), sum(x["size"] for x in free)),
               ("片内组队·定向流(已占品牌)", len(held_grp),
                sum(x["size"] for x in held_grp))]
    if same_rnd:
        grouped.append(("片内组队·同轮续发(品牌被切口切在两片)", len(same_rnd),
                        sum(x["size"] for x in same_rnd)))
    # 画像在**剪之前**算:定向流会按件剪掉少数派(`ae._fit_to_store`),
    # 剪完再量等于量自己的处置结果,那个数永远好看
    brand_lines, brand_rows = _brand_profile(free, directed)

    acc = ae.acceptance(result)
    taken = sum(r["taken"] for r in result["rounds"])
    dir_items = sum(int(a["group"]["size"]) for a in result["assign"]
                    if a["group"].get("bound_by") == "claim")
    rnd_items = sum(int(a["group"]["size"]) for a in result["assign"]
                    if a["group"].get("store")
                    and a["group"].get("bound_by") != "claim")
    placed_items = sum(v["items"] for v in result["by_store"].values())
    L = ["", "═══ 分配方案 ═══", "",
         f"▍本轮可分 {total_q:,} 个货位 = {len(stores)} 家店各自"
         + ("「quota_csv 给定配额」之和(同时作为本轮容量)" if quota_over is not None
            else "「min(剩余容量, 缺口 ÷ 单品日产出)」之和"),
         f"  实发 {placed_items:,} 个货位(定向流 {dir_items:,} = 补齐已占品牌"
         + (f",同轮续发 {rnd_items:,} = 品牌被切口切在两片" if rnd_items else "")
         + f",自由流 {placed_items - dir_items - rnd_items:,} = 拓新品牌)"
         + (f";⚠ `-p batch={batch:,}` 把配额等比缩过" if batch else "")
         + (f";另有 {len(keep['kept']):,} 个货位**沿用上一版**、不在这次发牌里"
            f"(见下面「沿用上一版」一节)" if keep else ""),
         f"  取货 {taken:,} 件 / {result['params']['rounds']} 轮 × "
         f"{ae.SLICES} 片(每轮取「各店剩余差额之和」件,不够就再取一轮);"
         f"窗口 {win['day']} 往前 —— 店铺经营水平 {days} 天、"
         f"产品销量信号 {sales_days} 天"]
    L += _take_ledger(taken, placed_items, result)
    # ★ 「本轮取货」单独一行(2026-08-22)。不加这一行的话,漏斗从
    #   「去掉没有店要的 60 件」直接跳到「片内组队 12 件」,读起来像丢了 48 件
    #   —— 其实那是**切口**,它们在排队,下一轮/下一批照常轮到。
    funnel.append((f"本轮取货(N = 各店剩余差额之和,不够再取一轮)", taken))
    L += ["", "▍候选漏斗(前五行单位是**产品**,后两行是**组**——别拿组数除产品数)"]
    L += textfmt.table(
        ["", "产品", "占候选池", "组"],
        [[k, f"{v:,}", _pct(v, len(data["pool"])), ""] for k, v in funnel]
        + [[k, f"{n:,}", _pct(n, len(data["pool"])), f"{c:,}"]
           for k, c, n in grouped],
        align="<>><")
    if absent_why:
        L.append("  限定池里不在候选池:" + " · ".join(
            f"{k} {v:,}" for k, v in absent_why.most_common()))
    if gated:
        L.append("  硬闸淘汰:" + " · ".join(f"{k} {v:,}"
                                                for k, v in sorted(gated.items())))
    if result["dropped"]:
        L.append("  组队时剔除:" + " · ".join(
            f"{k} {v:,}" for k, v in result["dropped"].most_common()))
    if data["risk_err"]:
        L.append(f"  ⚠ product_risk 读不到({data['risk_err']}):黑历史罚分全为 0")
    if data.get("season_err"):
        L.append(f"  ⚠ 过季闸:{data['season_err']}")
    L += brand_lines

    if keep:
        L.append("  ⚠ 下表的「剩余容量 / 本轮配额」是**扣掉沿用件数之后**的余量;"
                 "「定向流(已占品牌)」里也含跟着沿用款回原店的同品牌货")
    L += _report_deal(result, acc, deal_stores, basis)
    L += _report_ratio_gap(acc, result, deal_stores)
    over = [s for s in deal_stores if result["by_store"].get(s, {}).get("items", 0)
            > deal_stores[s]["quota"]]
    if over:
        # 这不是 bug:组是原子的,配额在挑人**之前**判,所以最后一张牌可以把它
        # 顶过头(否则 40 件的组遇上剩 12 配额的店就永远发不出去)。不说破的话,
        # "配额 10 却分了 12"看起来像算错了
        L.append(f"  ({len(over)} 家分到的货位多于配额:组是原子的,配额在挑人**之前**判,"
                 f"最后一张牌可以顶过头;真正不许越的是剩余容量)")

    L += _report_unplaced(result, deck, taken, below_cut)
    # ★ **「搭车上架」现在结构上不可能发生了**(2026-08-22 重排)。
    # 旧版的毛病:切口切在组这一层、组分取组内最高 ⇒ 一个 95 分的爆款能把
    # 同品牌四十个 41 分的货一起拉进牌堆,那些货位挤掉的是排队里更好的组。
    # 所有者 2026-08-16 追问「产品分 38.6 和 91.4 怎么混到一起去的」问的就是它。
    # 重排之后组只由**取到的产品**组成,而取到的全在切口之上 ⇒ 组内不可能有
    # 低于切口线的件。这一节因此撤掉 —— 报一个结构上恒为 0 的数只是噪声。
    # 不变量由 test_no_low_scorer_can_ride_along_any_more 钉着。
    if dir_trim:
        L.append(f"  定向流按件筛掉 {dir_trim:,} 件(品牌的类目跨度或货期超出占用店的准入);"
                 f"**同组里占用店收得了的那些件照常发** —— 不因为组里多数派是别的"
                 f"大类就整组扔掉")
    L += _report_dir_out(dir_out)
    if bound:
        L.append(f"  其中 {len(bound):,} 个 ASIN 是**上一轮定了、还没上架**的,"
                 f"本轮照常参与(只能回占用店)—— 占位不等于上架,方案表始终是"
                 f"「现在该上什么」的完整清单,不是增量")
    if no_gap:
        L.append(f"  ⚠ {len(no_gap)} 家没填日目标销售额(或算不出货位值),"
                 f"**配额退回剩余容量** —— 它们能接多少全看容量,与经营水平无关:"
                 + "、".join(no_gap[:6]))
    if at_target:
        L.append(f"  {len(at_target)} 家已达日目标,本轮配额 0(所有者口径:"
                 f"把货给离目标最远的店):" + "、".join(at_target[:6]))

    pool_rows: list = []
    if pool_asins is not None:
        # ★ 限定池**逐款**结局(2026-12-01):清单里的每一个 ASIN 一行,不抽样、不截断。
        #   方案表只有分到的,未入选表里排队的只写头部 2,000 件 —— 几万款的清单
        #   拿这两张表对不出"每一款到底卡在哪"。归因与点名分配共用同一份判据
        outcome, live_chk = _pre_deal(pool_asins, scored, listed_where, absent,
                                      gate_why, cutoff, _pool_reach(stores),
                                      held_where)
        if {c["asin"] for c in live_chk} != {c["asin"] for c in live}:
            # 两处漏斗本该逐件一致;对不上说明有人只改了其中一处的判据
            L.append("  ⚠ 逐款归因与上面的漏斗**对不上**(进牌堆的集合不同)—— "
                     "逐款表的原因可能有误,先报给维护者,别拿它下结论")
        for a, st in (keep["kept"] if keep else {}).items():
            outcome[a] = {"flow": FLOW_KEPT, "store": st}
        _post_deal(outcome, deck, result, deal_owner, stores, bound,
                   owner_scope=in_scope.__contains__,
                   room_is_quota=quota_over is not None)
        if keep:
            L += _report_keep(keep_want, keep, outcome, result, stores)
        if early:
            L += _report_first(early, outcome)
        pool_rows = _pool_rows(pool_asins, outcome, scored, data, absent,
                               held_brand, held_prod, keep_want, keep, early)
        n_cat = Counter(r[4] for r in pool_rows if r[1] == FLOW_NONE)
        L += ["", f"▍限定池逐款结局 {len(pool_rows):,} 款:已分配 "
              f"{sum(1 for r in pool_rows if r[1] != FLOW_NONE):,} · 未分配 "
              f"{sum(n_cat.values()):,}",
              "  未分配按原因类别:" + (" · ".join(
                  f"{k} {v:,}" for k, v in n_cat.most_common()) or "无")]

    to_claim = _to_claim(result["assign"])
    if not export and not execute:
        return "\n".join(L)

    if export:
        # ⚠ **要动手的**和**诊断用的**分两张表。合成一张的实测后果:批量 3,000
        # 却出了 48,816 行,其中 45,815 行是排队与淘汰 —— 那张表没法用,而所有者
        # 第一眼看到的就是那个总行数。摘要里两个数都报,不存在"藏起来"的问题
        p_plan, n_plan = _write_plan(result["assign"])
        p_out, n_out = _write_rejects(result["unplaced"], dir_out,
                                      below_cut[:QUEUE_SAMPLE])
        p_brand, n_brand = _write_brands(brand_rows)
        L += ["", f"▍要上架的 {n_plan:,} 行 → {p_plan}",
              "  逐产品一行(品牌组 / 组分 / 去向店 / 逐段得分 / 层号 / 流别)。"
              "**先看上面的验收指标再看明细** —— 一家独吞是参数错了,不是模型判断"]
        if n_out:
            L += [f"▍没进这一批的 {n_out:,} 行 → {p_out}",
                  "  「排队」等店铺腾出容量、或缺口变大,下一轮自然轮到;"
                  "「淘汰」要你改配置或释放品牌;「未发出」看原因列"]
            if len(below_cut) > QUEUE_SAMPLE:
                L.append(f"  ⚠ 排队的只写了**产品分最高的 {QUEUE_SAMPLE:,} 件**"
                         f"(共 {len(below_cut):,} 件)—— 全写这张表要十万行。"
                         f"要看更靠后的,先下架腾出容量让切口下移")
        if pool_asins is not None:
            p_pool = report_csv.write("alloc_限定池逐款.csv", _POOL_HEADER, pool_rows)
            L += [f"▍限定池逐款 {len(pool_rows):,} 行 → {p_pool}",
                  "  清单里**每个 ASIN 一行**(结局 / 去向店 / 原因类别 / 原因 / 品牌归属店 /"
                  " 产品占用店)。按「原因类别」筛就是每一类卡住的完整名单"]
            if keep:
                L.append("  ⚠ 给了 keep_csv:上面「要上架的」方案表**只含这次新分的**;"
                         "完整的本版分配 = 逐款表里「结局 = 已分配」的全部行"
                         f"(流别「{FLOW_KEPT}」的就是沿用的)")
        if n_brand:
            L += [f"▍横跨多个大类的品牌组 {n_brand:,} 组 → {p_brand}",
                  "  按**少数派件数**降序:排在最前面的就是"
                  "「一个品牌拖着一堆做不了的货」最严重的那些(§11.3 #5 要处置的)"]

    if not execute:
        L += ["", f"🧪 dry-run:未落任何占用。审完方案表后去掉 --dry-run 重跑"
              f"(将落品牌 {sum(1 for c in to_claim if c['kind'] == claims.BRAND):,}"
              f" + 产品 {sum(1 for c in to_claim if c['kind'] == claims.PRODUCT):,} 条)"]
        return "\n".join(L)

    with db.pg_conn() as conn:
        ok, conflicts, landed = claims.claim_many(conn, to_claim)
        # 店铺事件账本(治理类):每店一条,**同事务** —— 台账落了而事件没落
        # 的话,事后按事件流回查"这个品牌当初什么时候归的它"会查不到。
        # 计数只数 `landed`(真落库行):幂等重跑那些行本轮什么都没写
        se.record_many(conn, claims.claim_created_rows(landed, SOURCE))
    logger.warning("alloc_plan 落库:成功 %d,已被别店占 %d", ok, len(conflicts))
    L += ["", f"✅ 已落占用 {ok:,} 条"
          + (f";与已有占用冲突 {len(conflicts)} 条(保持原归属不动)"
             if conflicts else ";无冲突"),
          "  货还没上架 —— 分配是计划层,上架由 list_new 按自己的节奏执行"]
    return "\n".join(L)


def _to_claim(assign: list, source: str = SOURCE) -> list:
    """输入:发牌结果(+ 落库 source)→ 输出:待落占用行。

    ⚠ **定向流的组不再落品牌占用**:它带着 `store` 进的牌堆,就是因为品牌
    已经被占了。重复落不会出错(ON CONFLICT DO NOTHING),但会让"落库 N 条"
    这个数对不上人能数出来的东西,而那是所有者唯一的核对手段。
    """
    out = []
    for a in assign:
        grp, store = a["group"], a["store"]
        if grp.get("brand") and not grp.get("store"):
            out.append({"kind": claims.BRAND, "claim_key": grp["brand"],
                        "store": store, "source": source})
        out += _prod_claims(grp, store, source)
    return out


def _prod_claims(grp: dict, store: str, source: str = SOURCE) -> list:
    return [{"kind": claims.PRODUCT, "claim_key": it["asin"], "store": store,
             "source": source, "walmart_pt": it.get("pt"), "pt_source": None}
            for it in grp["items"]]


def _build_stores(perf_raw: dict, cfg: dict, registered, online_now: dict,
                  pending: dict, days: int, batch: int | None,
                  *, by_gap: bool = False) -> tuple[dict, dict, list, list, int]:
    """输入:经营原始行 + 限额表 + 在册店 + 在线数 + 待下架 + 窗口 + 安全阀
    → 输出:(stores, 配额依据, 没填目标的店, 已达目标的店, 本轮可分总货位)。

    stores 为空 = 没有一家店可以接货,调用方硬拒。全库分配与点名分配**共用
    这一份**建店逻辑(第二份就是双轨,配额口径迟早漂开),只差一个开关:

    · 缺省(全库):`fit` 恒 0(§7.5 设计的店铺适配分从未落地,发牌序退化成
      「已接÷配额 → 店名」),梯队 1 = 有在线品的店先吃、空店只吃剩货
      (§7.5:空店缺口天然巨大,同池竞争会把最好的品吸走);
    · `by_gap=True`(点名,所有者定稿 2026-09-17 **甲1**):`fit` = 缺口比例
      —— 离日目标越远越先挑。点名池小、常常一圈发完,**第一圈的顺序就是全部
      结果**,不能再按店名字母序;且**梯队拍平**:点名的品是所有者手选的,
      优先喂缺口最大的店(含空店)正是目的,不存在"吸走好货"的顾虑。

    配额**在漏斗之前算**(所有者 2026-08-22 纠正):切口的单位是产品,数量 =
    各店配额之和;不先算配额就不知道该从候选池里取多少件,只能像旧版那样在
    组这一层拍一个倍数 —— 而组分取最高分时,那等于把一堆低分品跟着高分同门牌
    一起拉进牌堆。`batch` 只是可选的安全阀(想先小步试跑时用),不是模型的
    一部分:给了就按比例等比缩,保持各店之间的形状不变。
    """
    metrics = store_perf.derive(perf_raw, days)
    q = store_perf.quota_inputs(metrics, cfg, online_now, pending)
    stores: dict = {}
    for s, qq in q.items():
        if s not in registered or sv.is_excluded(s) or not qq.get("participates"):
            continue
        stores[s] = {"quota": 0, "room": int(qq.get("room") or 0),
                     "categories": (cfg.get(s) or {}).get("categories") or [],
                     "channel": (cfg.get(s) or {}).get("channel"),
                     "lead_limit": (cfg.get(s) or {}).get("lead_limit"),
                     "fit": float(qq.get("gap") or 0.0) if by_gap else 0.0,
                     "tier": 1 if (by_gap or online_now.get(s)) else 2}
    if not stores:
        return {}, {}, [], [], 0
    basis, no_gap, at_target = {}, [], []
    for s in stores:
        stores[s]["quota"], basis[s] = _quota(
            q[s], metrics.get(s, {}), (cfg.get(s) or {}).get("gmv"))
        if q[s].get("gap") is None:
            no_gap.append(s)
        elif stores[s]["quota"] == 0 and (q[s].get("room") or 0) > 0:
            at_target.append(s)
    total_q = sum(v["quota"] for v in stores.values())
    if batch and total_q > batch:
        for s in stores:
            stores[s]["quota"] = math.ceil(stores[s]["quota"] * batch / total_q)
        total_q = sum(v["quota"] for v in stores.values())
    return stores, basis, no_gap, at_target, total_q


def _override_quota(stores: dict, quota: dict[str, int]) -> tuple[dict, dict, int]:
    """输入:`_build_stores` 建好的店 + {店: 配额}(quota_csv)→ 输出:(stores, 配额依据, 总配额)。

    配额同时作为本轮容量(`room`):仓外算配额时已经扣过在线与有效待上架,
    再拿引擎自己的剩余容量去夹,两个口径会打架。清单没有的店 / 配额 0 的店
    本轮不参与;写了正配额却不在 `stores` 里(未启用 / 规划外 / 容量 0 或未填)
    的店**报错**,不静默丢。
    """
    bad = sorted(s for s, n in quota.items() if n > 0 and s not in stores)
    if bad:
        raise ValueError(f"quota_csv 给了正配额、但不在分配范围的店:{bad}"
                         f"(未启用 / 规划外 /「单店最大在线数」为 0 或未填)")
    out = {s: {**v, "quota": quota[s], "room": quota[s]}
           for s, v in stores.items() if quota.get(s, 0) > 0}
    return out, {s: "quota_csv 给定" for s in out}, sum(quota[s] for s in out)


# ⚠ 与 `alloc_产品分.csv` 的同名列**必须是同一个数**(同一个 product_pool
# 取数、同一个窗口常量)—— 两张表对不上账时,人第一个怀疑的就是分配算错了
def _pool_reach(stores: dict) -> dict:
    """输入:参与分配的店 → 输出:候选池准入条件的**并集**(限额表同一行三列)。

    所有者 2026-08-21 原话:「每一个店,对于配送时间的限制、配送方式的限制都在
    表格里,和该店的目标销量、销售额、产品数量限制、类目,都在同一个表里,
    分配的时候会读取表,这些信息都能拿到,再拿着条件去拿品过来分配」。

    所以这里**一个字面量都不写**,三条全从店铺行推:

    | 条件 | 并集怎么取 | 谁能让它失效 |
    |---|---|---|
    | 渠道 | 各店 `channel` 的集合 | 无(未填的店本就不接自由流) |
    | 货期 | 各店**生效上限**的 **max**(未填回落 7 天) | 无 —— 没有"不限"的店 |
    | 品类 | 各店准入品类的并集 | **任一店三列全空 = 不限制** ⇒ 整条不筛 |

    ⚠ 后两条的"任一店放开就整条不筛"不是偷懒,是**并集的定义**:只要存在
    一家店可能要它,这件货就有去处,池口没有资格替发牌阶段做决定。反过来写
    (取 min / 取交集)会把一家店的严格条件强加给所有店,静默丢货。

    ⚠ 用的是**参与分配的店**(在营 ∧ 规划内 ∧ participates),不是全部在营店:
    拿一家不接货的店的限额表行去放宽池口,等于让货进来又没人接。已满的店仍在这个集合里
    (`room` 是发牌阶段的事),所以"今天恰好满了"不会被读成"我们不做这个渠道"。
    """
    rows = list(stores.values())
    limits = [store_targets.lead_cap_of(r) for r in rows]
    cats = [store_targets.super_categories_of({"categories": r.get("categories")})
            if (r.get("categories") or []) else None for r in rows]
    return {
        "channels": {r.get("channel") for r in rows} - {None},
        # 未填回落 7 天(所有者 2026-08-21 统一到上架链的口径)⇒ 恒有上限
        "lead_cap": max(limits) if limits else None,
        # 三列全空 = 不限制(store_targets.allowed 的口径),同理
        "super_cats": None if any(c is None for c in cats)
                      else set().union(*cats) if cats else set(),
    }


def _in_reach(cands: list, reach: dict) -> tuple[list, list]:
    """输入:候选 + 准入并集 → 输出:(留下的, [(报告用标签, 件数), …])。

    ⚠ 归因**按第一道拦下它的条件**分,不合并成一个总数:三者的处置完全不同
    (开一家该渠道的店 / 放宽某店配送时长或换货源 / 给某店开这个品类),而且
    货期里还要再分「超期」与「没采到」—— 后者**补一次采集就能进池**。
    自由流的未发出归因刚为同一个毛病返过工(见 alloc_engine 常量段)。
    """
    kept, bad = [], Counter()
    for c in cands:
        why = _reach_why(c, reach)
        if why:
            bad[why] += 1
        else:
            kept.append(c)
    return kept, bad.most_common()


def _reach_why(c: dict, reach: dict) -> str | None:
    """输入:一件候选 + 准入并集 → 输出:第一道拦下它的池口条件(报告用标签);都过返回 None。

    `_in_reach` 按它计数,点名分配按它逐行写「未分配原因」—— 判据只有这一份。
    """
    ch, lead = c.get("channel"), c.get("lead")
    cap, cats = reach["lead_cap"], reach["super_cats"]
    if ch not in reach["channels"]:
        return f"渠道 {ch or '未知'}"
    if cap is not None and lead is None:
        return "配送天数没采到(补一次采集就能进池)"
    if cap is not None and int(lead) > int(cap):
        return f"配送超 {int(cap)} 天(各店限制里最宽的那个)"
    if cats is not None and resources.super_bucket(c.get("category")) not in cats:
        # ⚠ 与 `store_targets.allowed` 同一个折法(`super_bucket`)。
        # 这里用 `super_category` 的实测后果:填了「其他」的店在 allowed
        # 那边收得了 Everything Else,池口却把它当"归不到"筛掉 —— 那家店
        # 于是永远等不到它唯一能收的那批货,而且报告说的是"品类 归不到"
        return f"品类 {resources.super_bucket(c.get('category')) or '大类未知'}"
    return None


def _report_deal(result: dict, acc: dict, stores: dict, basis: dict) -> list[str]:
    """输入:发牌结果 + 验收指标 + 参与分配的店 + 配额依据 → 输出:▍发牌结果一节。"""
    # ⚠ 与 run 里的 `placed_items` **同源同式**(`result["by_store"]` 各店 items
    #   之和)。本节标题里的「个货位」与上面「实发 N 个货位」必须是同一个数,
    #   两处不一致等于报告自己跟自己对不上 —— 改一处必须改两处
    placed_items = sum(v["items"] for v in result["by_store"].values())
    # ★ **真正的入场线是"最后发出去的那张牌的分",不是候选切口**。
    #   实测 2026-08-16:切口 42,705 组(组分 43.0),但配额在第 6,517 张牌上
    #   就填满了 —— 只报切口会让人以为 43 分的货都进来了,差着十几分。
    #   所有者按"每层 23,000 个、要选两万多"推算时,用的就是那个错前提。
    dealt = sorted((a["group"]["score"] for a in result["assign"]))
    L = ["", f"▍发牌结果:{len(result['assign']):,} 组 / {placed_items:,} 个货位"
         + (f";**实际入场线:组分 {dealt[0]:.1f}**(最后发出的那张牌),"
            f"平均每组 {placed_items / len(dealt):.1f} 件" if dealt else "")]
    dir_by_store: Counter = Counter()
    for a in result["assign"]:
        if a["group"].get("store"):
            dir_by_store[a["store"]] += int(a["group"]["size"])
    rows_tbl = []
    for s in sorted(stores, key=lambda x: -result["by_store"].get(x, {}).get("items", 0)):
        b, a = result["by_store"].get(s, {}), acc.get(s, {})
        got = b.get("items", 0)
        rows_tbl.append([s, f"{stores[s]['room']:,}", f"{stores[s]['quota']:,}",
                         f"{got:,}", f"{dir_by_store[s]:,}",
                         f"{stores[s]['room'] - got:,}",
                         ("—" if a.get("top_ratio") is None
                          else f"{a['top_ratio']:.2f}"),
                         basis[s],
                         "⚠ 独吞" if a.get("over_cap") else
                         ("⚠ 顶层越界" if a.get("top_ratio") is not None
                          and not 0.7 <= a["top_ratio"] <= 1.3 else "")])
    L += textfmt.table(["店铺", "剩余容量", "本轮配额", "分到", "其中定向",
                        "分完还剩", "顶层比值", "配额依据", ""],
                       rows_tbl, align="<>>>>>><<")
    L.append("  顶层比值 = 「这家店拿到的**自由流**货里顶层占多大比例」÷"
             "「全体的同一比例」—— 1.0 = 质量构成与平均一致,1.5 = 好货比例是"
             "平均的一倍半。**要落 [0.7, 1.3]**(§7.4b)")
    L.append(f"  ⚠ 分母是**它自己拿到的自由流总量**,不是配额:定向流只有占用店"
             f"能要、跳过排队,拿配额当分母会让被定向流填满的店比值趋近 0 而被"
             f"误标越界。自由流不足 {ae.MIN_FREE_FOR_RATIO} 件、"
             f"或不足自己配额 {ae.MIN_FREE_SHARE_OF_QUOTA:.0%} 的店不出比值(—):"
             f"量太小时比值是数学假象(全落在 L1 就恒等于 1÷base),不是信号。"
             f"总量独吞看「分到」与「本轮配额」两列")
    return L


def _report_ratio_gap(acc: dict, result: dict, stores: dict) -> list[str]:
    """输入:验收指标 + 发牌结果 + 参与分配的店 → 输出:比值为空/越界的归因行。"""
    L: list[str] = []
    # ★ **全表 15 个「—」有两种完全不同的成因,不说破就分不出来**
    #   (2026-08-16 生产实测:定向流 25,420 / 自由流 3,078 那一跑,15 家全是「—」):
    #     ① 每家的自由流量都没过门槛 —— 那确实是"样本太小,别当信号";
    #     ② **顶层(L1)一件自由流都没有** ⇒ 全体占比 base = 0 ⇒ 除法没有分母,
    #        所有店一律 None。这时门槛过没过根本不影响结果。
    #   ② 不是"看不出问题",而是**反堆积这一轮压根没被验证过** —— 牌堆顶部被
    #   定向流吃光了。照 ① 去读会以为"量小而已,没事",那是读反了。
    tot_top = sum(v.get("top_items", 0) for v in acc.values())
    tot_own = sum(v.get("own_items", 0) for v in acc.values())
    if tot_own and not tot_top:
        L.append(f"  ⚠ **本轮全表无比值,原因是顶层一件自由流都没有**(自由流共 "
                 f"{tot_own:,} 件,全落在 L1 以下)——不是样本太小。牌堆顶部被"
                 f"定向流占满了,**反堆积这一轮没有被验证过**:好货有没有堆到"
                 f"一家店,这份报告答不了。要它重新有效,得先把已占位的货上架"
                 f"(占用消化掉,定向流才会退回去)")
    # ⚠ 「顶层越界」只说了**有问题**,没说问题在哪。实测 2026-08-16:两家店
    # 比值 0.00(自由流各 3,868 / 2,139 件,远超小样本门槛),而报告里查不出
    # 它们的货究竟来自哪几层 —— 只能手工翻方案表的「层」列。越界的店直接把
    # 自由流层分布摊开:**全堆在末尾几层 = 这家店过不了前面几层的闸**
    # (类目/渠道/货期太窄,前面的牌它一张都要不了),不是运气。
    bad = [s for s in stores
           if acc.get(s, {}).get("top_ratio") is not None
           and not 0.7 <= acc[s]["top_ratio"] <= 1.3]
    if bad:
        L.append("  越界店的自由流层分布(层号×件数,层号越小分越高;"
                 "末位那层是发完所有层之后的兜底扫尾):")
        for s in sorted(bad, key=lambda x: acc[x]["top_ratio"]):
            hist = result["by_store"].get(s, {}).get("by_layer_free") or {}
            L.append(f"    {s}(比值 {acc[s]['top_ratio']:.2f}):"
                     + (" ".join(f"L{li}×{n:,}" for li, n
                                 in sorted(hist.items())) or "无自由流"))
    return L


def _report_unplaced(result: dict, live: list, taken: int,
                     below_cut: list) -> list[str]:
    """输入:发牌结果 + 候选 + 本轮取货量 + 切口外的产品 → 输出:未发出与切口说明。"""
    L: list[str] = []
    if result["unplaced"]:
        why = Counter(u["reason"] for u in result["unplaced"])
        # ⚠ **组数与件数一起报**(所有者 2026-08-22 追问「只有 26,785 个货位
        #   为什么取了 50,457 件」)。只报组数的话,这一行跟上面的「取货」
        #   「实发」不同单位,账对不上,人只能自己去减
        why_n = Counter()
        for u in result["unplaced"]:
            why_n[u["reason"]] += int(u["group"]["size"])
        L.append(f"  未发出 {len(result['unplaced']):,} 组 / "
                 f"{sum(why_n.values()):,} 件:"
                 + " · ".join(f"{ae.REASON_LABEL[k]} {why_n[k]:,} 件"
                              for k, _ in why.most_common()))
        L += _unplaced_breakdown(result["unplaced"])
    # ★ 「我那个高分品怎么没分出去」必须答得上来(所有者 2026-08-16 追问)。
    # 分数最高的品也可能只是**排在切口之外** —— 它既不在方案表也不在未入选表,
    # 哪儿都查不到。把切口位置显式报出来:低于这条线的就是"排队中",不是被闸挡了
    if below_cut:
        L.append(f"  候选 {len(live):,} 件,本轮取了 {taken:,} 件;"
                 + (f"切口在产品分 {below_cut[0]['score']:.1f} —— "
                    f"⚠ **这不是入场线**,配额早在那之前就填满了"
                    f"(入场线见上一节);低于切口的 {len(below_cut):,} 件是"
                    f"**排队中**(连片都没进,不是被闸挡了 —— 两者处置不同)"
                    if taken else
                    f"**本轮可分为 0,{len(below_cut):,} 件一件都没发** —— "
                    f"所有店的剩余容量或缺口都是 0,先下架腾位"))
    return L


def _report_dir_out(dir_out: list) -> list[str]:
    """输入:定向流淘汰的 (组, 原因) → 输出:总述 + 按真实拦路闸摊开的三段。"""
    if not dir_out:
        return []
    L: list[str] = []
    L.append(f"  定向流淘汰 {len(dir_out):,} 组 / "
             f"{sum(x['size'] for x, _ in dir_out):,} 件"
             f"(品牌已被占,但**去不了**占用店):"
             + " · ".join(f"{k} {v}" for k, v in
                          Counter(w for _, w in dir_out).most_common())
             + " —— 除「容量已满」外,这批要你去改配置或释放品牌,"
               "不是等下一批就能好;**满店那部分反过来**:配置一个字都不用改,"
               "下架腾出容量下一轮自然进来")
    # 光给总数没法动手。按「店 × 缺的大类」摊开,所有者一眼看出
    # "给 A085 开厨房能救回多少件" —— 那是他真能做的决定
    # ⚠ 归因必须按**真实原因**分。三个闸的处置完全不同(开个大类 /
    # 放宽货期 / 换渠道),混在一起报会把所有者送去改根本没用的那一项
    blocked: Counter = Counter()
    slow: Counter = Counter()
    full: Counter = Counter()
    kept_full = sum(g["size"] for g, w in dir_out if w == DIR_OUT_KEPT_FULL)
    if kept_full:
        L.append(f"  其中**{DIR_OUT_KEPT_FULL}**的 {kept_full:,} 件不用处理:"
                 f"那家店有缺口、只是被沿用的上一版分配占满了,配置一个字都不用改")
    for grp, w in dir_out:
        if w == "占用店类目不符":
            blocked[(grp["store"], grp["category"] or "(未归类)")] += grp["size"]
        elif w == "占用店货期不符":
            slow[grp["store"]] += grp["size"]
        elif w == "占用店容量已满":
            full[grp["store"]] += grp["size"]
    if full:
        L.append("  其中**容量已满**挡下的,按店:"
                 + " · ".join(f"{s} {n:,} 件" for s, n in full.most_common(6))
                 + " —— 这些店的剩余容量是 0,**开类目/放宽货期都救不回**,"
                   "只能先下架腾位(它们的类目配置对不对,等有容量了再看)")
    if blocked:
        L.append("  其中**类目**挡下的,按「店 × 缺的大类」:"
                 + " · ".join(f"{s} 缺「{c}」{n:,} 件"
                              for (s, c), n in blocked.most_common(6))
                 + f"(共 {len(blocked)} 组合)—— 给该店开这个大类就能救回")
    if slow:
        L.append("  其中**货期**挡下的,按店:"
                 + " · ".join(f"{s} {n:,} 件" for s, n in slow.most_common(6))
                 + " —— 放宽该店「配送时长限制」或换货源才救得回,开类目没用")
    return L


def _unplaced_breakdown(unplaced: list) -> list[str]:
    """输入:自由流未发出的组 → 输出:按**真实拦路闸**摊开的摘要行。

    与定向流那边(`dir_out` 的三段)同一条纪律,只是维度不同:定向流的去向店
    是固定的,所以摊「店 × 缺的大类」;自由流没有固定去向,所以摊的是
    **这批货自己的属性** —— 缺哪个大类 / 卡在几天 / 差哪个渠道。

    ⚠ 光报总数没法动手。所有者能做的动作只有三种(给某店开大类 / 放宽某店
    的配送时长 / 给某店配上渠道),摘要就得按这三种摊开,否则他只能看着一个
    五万件的总数干瞪眼 —— 2026-08-21 实测,他照着旧摘要去开类目,而实际拦路
    的是货期,一件没救回来。
    """
    L: list[str] = []
    by_cat: Counter = Counter()
    by_lead: Counter = Counter()
    by_ch: Counter = Counter()
    for u in unplaced:
        g, n = u["group"], int(u["group"]["size"])
        if u["reason"] == ae.NO_CATEGORY:
            by_cat[g.get("category") or "(未归类)"] += n
        elif u["reason"] == ae.NO_LEAD:
            by_lead[g.get("lead")] += n
        elif u["reason"] == ae.NO_CHANNEL:
            by_ch[g.get("channel") or "(未知)"] += n
    if by_cat:
        L.append(f"  其中**类目**挡下的 {sum(by_cat.values()):,} 件,按缺的大类:"
                 + " · ".join(f"{c} {n:,} 件" for c, n in by_cat.most_common(8))
                 + f"(共 {len(by_cat)} 个大类)—— 给任意一家店开这个大类就能救回")
    if by_lead:
        # 货期 None = 组里有件没采到配送天数(§7.2 组货期取最长,任一件未知就整组未知)。
        # 它和"确实慢"的处置不同:前者补采集就好,后者要放宽限制或换货源
        unk = by_lead.pop(None, 0)
        if by_lead:
            L.append(f"  其中**货期**挡下的 {sum(by_lead.values()):,} 件,按组货期"
                     f"(= 组内最长的那一件):"
                     + " · ".join(f"{d} 天 {n:,} 件"
                                  for d, n in sorted(by_lead.items())[:8])
                     + " —— 放宽某店「配送时长限制」或换货源才救得回,**开类目没用**")
        if unk:
            L.append(f"  其中**货期未知**挡下的 {unk:,} 件:组里有件没采到配送天数,"
                     f"受限店一律拒收(§7.2「任一件采不到就整组算未知」)—— "
                     f"这批**补采集就能救**,不用改任何配置")
    if by_ch:
        L.append(f"  其中**渠道**挡下的 {sum(by_ch.values()):,} 件:"
                 + " · ".join(f"{c} {n:,} 件" for c, n in by_ch.most_common())
                 + " —— 没有一家参与分配的店把「配送限制」列填成这个渠道")
    return L


def _take_ledger(taken: int, placed: int, result: dict) -> list[str]:
    """输入:取货量 + 实发量 + 发牌结果 → 输出:**取货去哪了**的对账行。

    所有者 2026-08-22 追问:「只有 26,785 个货位为什么取了 50,457 件?」——
    因为取货是按**产品**取的,而取进来的产品未必发得出去:过不了闸、占用店
    不接、组队时被剔除。这三笔此前分散在报告的三个地方,且**单位还不一样**
    (未发出报的是组数),人只能自己去减。

    ⚠ 这条一定要**能对上**。对不上就说明有一笔货在实现里凭空消失了 ——
    那种 bug 从任何单项数字上都看不出来,只有做减法才会露头,所以差额不为 0
    时直接把它印出来,不许悄悄吞掉。
    """
    unplaced = sum(int(u["group"]["size"]) for u in result["unplaced"])
    dir_out = sum(int(g["size"]) for g, _ in result["dir_out"])
    trimmed = int(result["dir_trim"])
    dropped = int(sum(result["dropped"].values()))
    known = placed + unplaced + dir_out + trimmed + dropped
    parts = [("实发", placed), ("过不了闸(未发出)", unplaced),
             ("定向淘汰(去不了占用店)", dir_out),
             ("定向按件剪掉", trimmed), ("组队时剔除", dropped)]
    line = ("  取货去向:" + " + ".join(f"{k} {v:,}" for k, v in parts if v)
            + f" = {known:,}")
    out = [line if known == taken else
           line + f" ⚠ **对不上取货 {taken:,},差 {taken - known:,} 件**"
                  f" —— 这不该发生,有一笔货在实现里丢了"]
    if taken > placed:
        out.append(f"  ⇒ 取了 {taken:,} 件只发出 {placed:,} 件,是因为取货按"
                   f"**产品**取,而取进来的未必发得出去(上面那几笔)。"
                   f"每轮取「各店剩余差额之和」件,发不满就再往下取一轮 ——"
                   f"所以总取货量高于总货位数是**正常的**,它等于"
                   f"「为了填满配额一共往下翻了多深」")
    cap = result["params"].get("capped_tiers") or []
    if cap:
        out.append(f"  ⚠⚠ **梯队 {'、'.join(map(str, cap))} 撞到轮次护栏"
                   f"({result['params']['max_rounds']} 轮)就停了,不是发完了** ——"
                   f"配额还没填满、池子也还有货。上面的「未发出」因此**偏小**,"
                   f"少的那部分连片都没进。要么提高 alloc_engine.MAX_ROUNDS,"
                   f"要么先查为什么每轮发得这么少(通常是闸把大半挡住了)")
    return out


def _brand_profile(free: list, directed: list) -> tuple[list, list]:
    """输入:组队后的自由流 + 定向流 → 输出:(控制台行, csv 行)。

    **只读画像,不参与任何判断**,回答 §11.3 #5/#6 两条未决要的那几个数:
    组有多大、一个品牌横跨几个大类、**少数派件数**在两个口径下各是多少。

    少数派 = 组内不属于组大类的那些件。它们跟着品牌去了一家做不了这个大类的
    店,**既上不了架、又占着位置挡别人** —— 这个数就是方案 A 的标的。

    ⚠ 调用点在漏斗之后:进来的候选**都已经过了「至少有一家店的条件容得下」**
    那一闸(`_in_reach`)。所以少数派的语义是"**有店能收它,只是不是它品牌
    去的那家**",这正是方案 A 能救的那部分;一件都没店能收的货不在此列,
    它们的处置是开类目或放宽货期,漏斗里单独报。§11.6 的 105,571 是**全池**
    口径,比这个数大 —— 两者不能互相印证,也不该互相印证。

    ⚠ 两个口径都要报。26 类是代码现行判据,五品类是所有者心智里的大类
    (§11.6),两者差着约 5 万件 —— 只报一个,"折到上层能救回多少"这个问题
    就问不出来。
    ⚠ 归不到五品类的(Safety & Emergency / Everything Else)单列
    `resources.SUPER_OTHER`「其他」这一桶,不许并进别处 —— 并进去等于把
    "谁都能收"算成"某一家专收",正好反了。名字取自 registry:它同时是
    限额表里**可填**的值,报告与表格必须是同一个词。
    ⚠ 组大类不在这里重算:26 类那个直接用 `alloc_groups.build` 定的
    `g["category"]`,五品类那个走同一个 `_major`(并列按值定序)。画像与发牌
    对不上同一个组大类,这份画像就是假的。
    """
    real = ([(g, "自由流") for g in free if g["brand"]]
            + [(g, "定向流") for g in directed if g["brand"]])
    solo = [g for g in free if not g["brand"]] + \
           [g for g in directed if not g["brand"]]

    def _super(cat) -> str:
        # 走 `super_bucket`(与闸门同一个折法);它对空值回 None,
        # 而画像里"大类采不到"也该单独看得见,所以这里再兜一次
        return resources.super_bucket(cat) or NOT_SUPER

    buckets = (("1 件", 1, 1), ("2–5 件", 2, 5), ("6–20 件", 6, 20),
               ("21–100 件", 21, 100), ("100 件以上", 101, 10 ** 9))
    by_size = {b[0]: [0, 0] for b in buckets}          # 名 → [组数, 件数]
    sp26_g, sp26_i, sp5_g, sp5_i = (Counter() for _ in range(4))
    minor26 = minor5 = 0
    rows: list = []
    for grp, flow in real:
        n = int(grp["size"])
        for label, lo, hi in buckets:
            if lo <= n <= hi:
                by_size[label][0] += 1
                by_size[label][1] += n
                break
        c26 = Counter(x["category"] for x in grp["items"])
        c5 = Counter(_super(x["category"]) for x in grp["items"])
        maj26 = grp["category"]
        maj5 = alloc_groups._major(_super(x["category"]) for x in grp["items"])
        m26, m5 = n - c26.get(maj26, 0), n - c5.get(maj5, 0)
        minor26 += m26
        minor5 += m5
        # 跨 4 类以上归一个桶:再往上分对处置没有区别,徒增表格行数
        sp26_g[min(len(c26), 4)] += 1
        sp26_i[min(len(c26), 4)] += n
        sp5_g[min(len(c5), 4)] += 1
        sp5_i[min(len(c5), 4)] += n
        if m26 or m5:
            rows.append([flow, grp.get("store") or "", grp["brand"], n,
                         round(grp["score"], 1), maj26, maj5,
                         len(c26), len(c5), m26, m5, grp["channel"],
                         " | ".join(f"{k}×{v}" for k, v in sorted(
                             c26.items(), key=lambda kv: (-kv[1], kv[0])))])
    rows.sort(key=lambda r: (-r[10], -r[9], -r[3], r[2]))

    tot = sum(int(grp["size"]) for grp, _ in real)
    L = ["", "▍品牌组画像(组是原子的 —— 一张牌打不出去,卡住的是**一整块**货)"]
    L.append(f"  真品牌组 {len(real):,} 组 / {tot:,} 件 · "
             f"无品牌单品组 {len(solo):,} 组 / {len(solo):,} 件"
             f"(每 ASIN 自成一组,不参与品牌排他)")
    L += textfmt.table(
        ["组规模", "组数", "件数", "占件数"],
        [[k, f"{v[0]:,}", f"{v[1]:,}", _pct(v[1], tot)]
         for k, v in by_size.items()], align="<>>>")
    L += textfmt.table(
        ["一个品牌横跨", "组数(26类)", "件数(26类)", "组数(五品类)",
         "件数(五品类)"],
        [[("4 类以上" if k == 4 else f"{k} 类"), f"{sp26_g[k]:,}",
          f"{sp26_i[k]:,}", f"{sp5_g[k]:,}", f"{sp5_i[k]:,}"]
         for k in sorted(set(sp26_g) | set(sp5_g))], align="<>>>>")
    L.append(f"  **少数派件数**:26 类口径 {minor26:,} 件({_pct(minor26, tot)})"
             f" · 五品类口径 {minor5:,} 件({_pct(minor5, tot)})")
    L.append("  少数派 = 跟着品牌去了一家做不了它那个大类的店:上不了架、"
             "还占着位置挡别人(§11.3 #5 的标的)")
    L.append("  ⚠ 分母是**过了漏斗「去掉没有店要的」那一闸之后**的池子 —— 一件"
             "都没有店能收的货不算少数派(它的处置是开类目/放宽货期,在漏斗那行"
             "已单独报了)。所以这个数会**小于** §11.6 全池量出来的 105,571,"
             "两个数说的不是同一件事")
    return L, rows


_BRAND_HEADER = ["流别", "去向店", "品牌", "组件数", "组分",
                 "组大类(26类)", "组品类(五大类)",
                 "跨大类数(26类)", "跨品类数(五大类)",
                 "少数派件(26类)", "少数派件(五大类)",
                 "渠道", "组内大类分布(26类)"]


def _write_brands(rows) -> tuple[str, int]:
    """输入:品牌组画像行 → 输出:(路径, 行数)。**只写有少数派的组** ——
    没有少数派的组在这张表上没有任何要处置的东西,写进来只会淹掉要看的那些。"""
    return report_csv.write("alloc_品牌组.csv", _BRAND_HEADER, rows), len(rows)


# ⚠ 四列类目并排是有意的(所有者 2026-08-22:"我看不清晰")。组大类是**多数派**,
# 而一张牌整组去一家店 —— 商品自己的大类跟组大类不一样的那些件就是「少数派」,
# 它们上不了架却占着位置(§11.3 #5)。只给组大类的话,那批件在表上根本看不出来。
_HEADER = ["流别", "去向店", "层", "品牌组", "组分", "组件数",
           "组大类(26类)", "组品类(五大类)", "渠道",
           "ASIN", "商品大类(26类)", "商品品类(五大类)",
           "产品分", "口碑分", "销量加分", "罚分", "罚分原因",
           "售价", "运费", "落地价", "窗口销量(件)", "窗口销售额(毛额)",
           "评分", "评论数", "配送天数"]


def _write_plan(assign) -> tuple[str, int]:
    """输入:发牌结果 → 输出:(路径, 产品行数)。**只放要上架的。**"""
    rows: list = []
    for a in sorted(assign, key=lambda x: (x["layer"], -x["group"]["score"])):
        flow = "定向流" if a["group"].get("store") else "自由流"
        rows += _rows(flow, a["store"], a["layer"], a["group"])
    return report_csv.write("alloc_分配方案.csv", _HEADER, rows), len(rows)


def _write_rejects(unplaced, dir_out, queued=()) -> tuple[str, int]:
    """输入:三类没进这一轮的 → 输出:(路径, 产品行数)。

    与方案表分开,是因为它们的处置**完全不同**:排队的下一批加大 batch 就能发,
    淘汰的要所有者改配置或释放品牌。混在一张表里,3,000 行要动手的会被 45,815 行
    诊断淹掉(2026-08-16 实测:所有者第一眼看到的就是 48,816 这个总行数)。

    `queued` 是**排在切口之外的产品**(按产品分降序,只写前 `QUEUE_SAMPLE` 件)。
    2026-08-22 起它是产品不是组 —— 切口挪到了产品层,这批压根没进过任何一片,
    也就没有"组"可言。不写的话,"我那个高分品怎么没分出去"在两张表里都查不到
    —— 那才是真的藏。全写又会把这张表撑到十万行,所以取头部并说明截断。
    """
    rows: list = []
    for grp, why in dir_out:
        rows += _rows(f"定向流淘汰({why})", grp["store"], "", grp)
    for u in unplaced:
        rows += _rows(f"未发出({ae.REASON_LABEL[u['reason']]})", "", "",
                      u["group"])
    # ★ 排队的现在是**产品**不是组(2026-08-22 重排:切口在产品层)。
    #   包成一件一组再走同一个写行函数 —— 表头只有一套,别为它另开一张表
    for c in queued:
        rows += _rows("排队(产品分排在本轮切口之外)", "", "",
                      {"key": "(未组队)", "score": c["score"], "size": 1,
                       "category": c.get("category"),
                       "channel": c.get("channel"), "items": [c]})
    return report_csv.write("alloc_未入选.csv", _HEADER, rows), len(rows)


def _rows(flow, store, layer, grp) -> list:
    """输入:流别 + 去向店 + 层号 + 组 → 输出:该组逐产品一行的 csv 行。"""
    return [[flow, store, layer, grp["key"], round(grp["score"], 1),
             grp["size"], grp["category"],
             resources.super_label(grp["category"]), grp["channel"],
             it["asin"], it.get("category") or "",
             resources.super_label(it.get("category")),
             round(it["score"], 1), round(it["base"], 1),
             round(it["bonus"], 1), round(it["penalty"], 1), it["why"],
             it.get("price"), it.get("shipping"),
             None if it.get("price") is None or it.get("shipping") is None
             else round(it["price"] + it["shipping"], 2),
             it["sales"], round(it.get("gross") or 0, 2),
             it["rating"], it["reviews"], it["lead"]]
            for it in grp["items"]]


# ══════════════════════════════════════════════════════════════════════════════
#  点名分配(口径 #19,所有者定稿 2026-09-17):只分「产品分配表」ASIN 列点名的品
# ══════════════════════════════════════════════════════════════════════════════

# 点名品不在候选池时回库问一句"哪一条把它挡在池外"。判据顺序与
# product_pool._SQL_POOL 的 WHERE 逐条对应(美站 / 已审核 / 有标题 / PT 已映射 /
# 大类可解析)—— 池口条件改了这里要跟着改,否则「未分配原因」会撒谎。
_SQL_ABSENT = """
SELECT p.asin, p.brand, p.audit_status,
       (p.title IS NOT NULL AND btrim(p.title) <> '') AS has_title,
       p.walmart_pt, r.category
FROM catalog.products p
LEFT JOIN catalog.risk_product_types r ON r.product_type = p.walmart_pt
WHERE p.marketplace = 'US' AND p.asin = ANY(%(asins)s)
"""


def _why_absent(conn, asins: list) -> dict[str, tuple[str, str | None]]:
    """输入:连接 + 不在池里的点名 ASIN → 输出:{ASIN: (原因, 品牌原文或 None)}。

    所有者定稿 2026-09-17:「不在库 / 未审核的 ASIN 只报」—— 报就要报准是哪一条
    池口条件挡的(不在库 ≠ 未审核 ≠ PT 没映射,三者处置不同:去采集 / 去审核 /
    去补类目映射)。品牌原文一并带回:表上的「品牌」列不在池里也要有字。
    """
    if not asins:
        return {}
    with conn.cursor() as cur:
        cur.execute(_SQL_ABSENT, {"asins": list(asins)})
        found = {r[0]: r for r in cur.fetchall()}
    out: dict[str, tuple[str, str | None]] = {}
    for a in asins:
        r = found.get(a)
        if r is None:
            out[a] = ("不在库(产品库没有这个 ASIN)", None)
            continue
        _a, brand, status, has_title, pt, cat = r
        if status != "approved":
            why = ("未审核" if status in (None, "", "pending")
                   else f"审核未过({status})")
        elif not has_title:
            why = "无标题(产品库 title 为空)"
        elif not pt or pt == "unknown":
            why = "PT 未映射(walmart_pt 空或 unknown)"
        elif not str(cat or "").strip():
            why = "PT 没有登记大类(risk_product_types 缺这个 PT 或 category 为空)"
        else:
            why = "不在候选池(池口条件之外的原因,对照 product_pool._SQL_POOL 查)"
        out[a] = (why, brand)
    return out


def _facts(asin: str, by_asin: dict, raw_by_asin: dict, data: dict,
           absent: dict) -> dict:
    """输入:一个点名 ASIN + 三份取数 → 输出:表格数据列的值(能拿到多少写多少)。

    三层回落:打过分的候选(全字段)→ 池里但被硬闸挡下的(原始池行,没有分)
    → 池外的(只有回库带回的品牌原文)。**不猜**:拿不到的列留空,不写 0。
    """
    c = by_asin.get(asin)
    if c is not None:
        return {k: c.get(k) for k in ("brand", "category", "rating", "reviews",
                                      "channel", "lead", "price", "shipping",
                                      "gross", "score", "penalty", "why")}
    r = raw_by_asin.get(asin)
    if r is not None:
        (_a, brand, _m, _pt, cat, price, shipping, _st, _ss, lead,
         rating, reviews, ful) = r
        return {"brand": brand, "category": cat, "rating": rating,
                "reviews": reviews, "channel": product_pool.norm_channel(ful),
                "lead": lead,
                "price": float(price) if price is not None else None,
                "shipping": float(shipping) if shipping is not None else None,
                "gross": data.get("gross", {}).get(asin),
                "score": None, "penalty": None, "why": ""}
    return {"brand": (absent.get(asin) or (None, None))[1]}


def _sheet_row(oc: dict, f: dict) -> dict:
    """输入:结局 {flow, store?, why?, online?} + 数据列 → 输出:机器域 16 字段的值。

    键 = registry.ALLOC_SHEET 的字段名(不是列字母、不是位置):落到哪一列由
    `alloc_sheet.write_rows` 按表头名算。「品牌」写**原文**(所有者定稿),不写
    归一键;「是否在线」只有 是/否 两个值。
    """
    price, shipping = f.get("price"), f.get("shipping")
    cat = f.get("category")
    return {
        "store": oc.get("store") or "",
        "brand": f.get("brand") or "",
        "score": "" if f.get("score") is None else round(float(f["score"]), 1),
        "penalty": "" if f.get("penalty") is None else round(float(f["penalty"]), 1),
        "penalty_why": f.get("why") or "",
        "flow": oc["flow"],
        "unassigned_why": oc.get("why") or "",
        "super_category": resources.super_label(cat) if cat else "",
        "category": cat or "",
        "rating": f.get("rating") or "",
        "reviews": f.get("reviews") or "",
        "channel": f.get("channel") or "",
        "lead": "" if f.get("lead") is None else int(f["lead"]),
        "landed_price": ("" if price is None or shipping is None
                         else round(price + shipping, 2)),
        "gross": "" if f.get("gross") is None else round(float(f["gross"]), 2),
        "online": "是" if oc.get("online") else "否",
    }


def _leftover_why(c: dict, brand_store: dict, stores: dict,
                  bound: dict | None = None) -> tuple[str, str]:
    """输入:进了牌堆却哪儿都没出现的候选(+ 入场时的产品占用)→ 输出:(原因, 原因类别)。

    引擎对这几类只留**计数**不留 ASIN(`dropped` / `dir_trim`),全库模式够用,
    点名与限定池要逐款写原因,只能按同一套判据倒推:渠道未知 → 组队时整组剔除;
    ASIN 已被 A 占位而所在品牌组归 B → 两条占用打架(`alloc_groups.build` 的
    「ASIN 占用与组归属矛盾」);品牌有主且占用店收不了这一件(类目 / 货期)→
    定向流按件剪掉(`alloc_engine._fit_to_store` 的判据,同一对 store_targets
    谓词);其余 → 渠道少数派(随品牌走不了)。
    """
    if c.get("channel") is None:
        return "渠道未知(快照采不到配送方式,组队时整组剔除)", CAT_CHANNEL
    key = brand_key.brand_key(c.get("brand"), c.get("manufacturer"))
    st = brand_store.get(key) if key else None
    held = (bound or {}).get(c["asin"])
    if held is not None and held != st:
        # st 为空 = 品牌本身没有主,同组别的 ASIN 被另一家占着、组跟着多数派走了
        return (f"产品占用冲突:这个 ASIN 已被 {held} 占位,而它所在的品牌组归 "
                f"{st or '另一家店'}(两条占用互相矛盾,先对账)"), CAT_CLAIM_CLASH
    row = stores.get(st) if st else None
    if row is not None:
        if not store_targets.allowed({"categories": row.get("categories") or []},
                                     c.get("category")):
            return (f"定向流按件剪掉:占用店 {st} 的类目不收「{c.get('category')}」",
                    CAT_CATEGORY)
        if not store_targets.lead_ok({"lead_limit": row.get("lead_limit")},
                                     c.get("lead")):
            return (f"定向流按件剪掉:货期 {c.get('lead')} 天超出占用店 {st} "
                    f"的配送时长限制"), CAT_LEAD
    return "渠道少数派(随品牌走不了:组里多数派是另一个渠道)", CAT_CHANNEL


def _none(why: str, cat: str = "") -> dict:
    """输入:未分配原因(+ 类别)→ 输出:一条「未分配」结局。"""
    return {"flow": FLOW_NONE, "why": why, "cat": cat}


def _pre_deal(asins: list, scored: list, listed_where: dict, absent: dict,
              gate_why: dict, cutoff: float, reach: dict,
              held_where: dict | None = None) -> tuple[dict, list]:
    """输入:点名 / 限定池的 ASIN + 发牌前的各份取数 → 输出:(发牌前就定了结局的, 进牌堆的)。

    点名分配与限定池预览**共用这一份**逐款归因(第二份就是双轨:同一个 ASIN 在
    两张表上会写出两个原因)。判定顺序 = 漏斗顺序:已在架 → 不在池 → 硬闸 →
    淘汰线 → 已待上架/在途 → 池口条件。已在架先于池口判:一个在架的品哪怕今天
    掉到淘汰线下,所有者要看见的也是"它已经在 X 店"。`held_where` 只有限定池预览
    给(`-p held_csv=`):{ASIN: [(店, 待上架|在途), …]}。
    """
    outcome: dict[str, dict] = {}
    for a in asins:
        if a in listed_where:
            outcome[a] = {"flow": FLOW_NONE, "store": "、".join(listed_where[a]),
                          "why": "已在架(不重复分配)", "cat": CAT_LISTED,
                          "online": True}
    for a, (why, _brand) in absent.items():
        outcome.setdefault(a, _none(why, CAT_ABSENT))
    for a, why in gate_why.items():
        outcome.setdefault(a, _none(why, CAT_GATE))
    live: list = []
    for c in scored:
        a = c["asin"]
        if a in outcome:
            continue
        if c["score"] < cutoff:
            outcome[a] = _none(f"产品分 {c['score']:.1f} 低于淘汰线 {cutoff:g}",
                               CAT_CUTOFF)
            continue
        held = (held_where or {}).get(a)
        if held:
            outcome[a] = {"flow": FLOW_NONE, "cat": CAT_HELD,
                          "store": "、".join(st for st, _ in held),
                          "why": "不重复分配:" + "、".join(
                              f"{st} {state}" for st, state in held)}
            continue
        why = _reach_why(c, reach)
        if why:
            outcome[a] = _none(f"没有店的条件容得下({why})", CAT_REACH)
            continue
        live.append(c)
    return outcome, live


def _post_deal(outcome: dict, live: list, result: dict, held_brand: dict,
               stores: dict, bound: dict | None = None,
               owner_scope=None, room_is_quota: bool = False) -> None:
    """输入:发牌前的结局 + 牌堆 + 发牌结果(+ 入场时的产品占用、归属店范围判定)
    → 输出:无(就地把牌堆里每一件的结局补进 `outcome`)。

    `owner_scope(店) -> bool` 只有限定池预览给:定向流的占用店不在本轮 `stores`
    里时,引擎只说得出"本批不接货",而那是两件处置相反的事 —— 店不在分配范围
    (未启用 / 规划外 / 限额表不接货)要等店恢复或释放品牌;店在范围、只是本轮
    配额为 0,等它腾位下一轮自然进来。点名分配不给,原因文字一字不变。
    `room_is_quota` 是给了 quota_csv 的标志:那时容量就是配额,"容量塞不下"
    一律记成配额已满(见 `_UNPLACED_CAT` 上的注释)。
    """
    brand_store = dict(held_brand)
    for a_ in result["assign"]:
        grp, st = a_["group"], a_["store"]
        if grp.get("brand"):
            brand_store[grp["brand"]] = st
        flow = FLOW_DIRECTED if grp.get("store") else FLOW_FREE
        for it in grp["items"]:
            outcome[it["asin"]] = {"flow": flow, "store": st}
    for u in result["unplaced"]:
        grp, cat = u["group"], _UNPLACED_CAT[u["reason"]]
        why = ae.REASON_LABEL[u["reason"]]
        if room_is_quota and cat == CAT_ROOM:
            cat, why = CAT_QUOTA, "有店放行,但它们本轮的配额在它之前已填满"
        if grp.get("store") and cat in (CAT_QUOTA, CAT_ROOM):
            # 定向组只有占用店能要:它的"配额满"是**那一家**满了,不是各店都满
            cat, why = CAT_OWNER_FULL, f"占用店 {grp['store']} 的配额在它之前已填满"
        for it in grp["items"]:
            outcome[it["asin"]] = _none(why, cat)
    for grp, why in result["dir_out"]:
        cat, tail = _DIR_OUT_CAT.get(why, ""), ""
        if owner_scope is not None and why == "占用店本批不接货":
            if owner_scope(grp["store"]):
                tail = ";在分配范围内,本轮配额为 0"
            else:
                cat, tail = CAT_OWNER_OUT, ";不在本轮分配范围(未启用 / 规划外 / 限额表不接货)"
        for it in grp["items"]:
            outcome[it["asin"]] = _none(
                f"定向流淘汰:{why}(占用店 {grp['store']}{tail})", cat)
    for c in result["queued"]:
        outcome[c["asin"]] = _none("排队:各店配额与容量在它之前已填满", CAT_QUOTA)
    for c in live:
        if c["asin"] not in outcome:
            outcome[c["asin"]] = _none(*_leftover_why(c, brand_store, stores, bound))


_POOL_HEADER = ["ASIN", "结局", "去向店", "流别", "原因类别", "原因",
                "品牌", "品牌键", "品牌归属店", "产品占用店",
                "商品大类(26类)", "商品品类(五大类)", "渠道", "配送天数",
                "落地价", "产品分", "上版去向店", "沿用情况",
                "先排", "补货方向", "每货位月销售额(美元)", f"近{store_review.SOLD_DAYS}天单数"]


def _keep_note(a: str, oc: dict, keep_want: dict | None, keep: dict | None) -> tuple[str, str]:
    """输入:ASIN + 它的结局 + 上一版分配 + 沿用结果 → 输出:(上版去向店, 沿用情况)。

    沿用情况三种:「沿用」/「失效:<原因>」/ 空(上一版里没有它)。在牌堆里失效的,
    原因取 `alloc_engine.keep_previous` 的;没进牌堆的(已在架、已待上架、硬闸…),
    原因就是它在漏斗里的那个原因类别 —— 同一个 ASIN 不出两个说法。
    """
    prev = (keep_want or {}).get(a)
    if prev is None or keep is None:
        return "", ""
    if a in keep["kept"]:
        return prev, "沿用"
    if a in keep["lost"]:
        return prev, f"失效:{keep['lost'][a][1]}"
    return prev, f"失效:{oc.get('cat') or oc.get('why') or '原因待查'}"


def _report_first(early: dict, outcome: dict) -> list[str]:
    """输入:高产判定 + 逐款结局 → 输出:▍高产货先排 一节(池里几款、分到几款、没分到的卡在哪)。"""
    good = [a for a, x in early.items() if x["first"]]
    left = Counter(outcome[a].get("cat") or "原因待查" for a in good if outcome[a]["flow"] == FLOW_NONE)
    return ["", f"▍高产货先排(yield_csv):池里 {len(good):,} 款(其中近 {store_review.SOLD_DAYS} 天卖过的 "
            f"{sum(early[a]['sold'] > 0 for a in good):,}),分到 {len(good) - sum(left.values()):,};没分到的:"
            + (" · ".join(f"{k} {v:,}" for k, v in left.most_common()) or "无")]


def _report_keep(keep_want: dict, keep: dict, outcome: dict, result: dict,
                 stores: dict) -> list[str]:
    """输入:上一版分配 + 沿用结果 + 逐款结局 + 发牌结果 + 沿用前的店表
    → 输出:▍沿用上一版 一节(总数、失效原因、逐店 上版/沿用/移出/移入/净变化/仍缺)。

    「移出」= 上版在这家店、这一版不再沿用的(原因见逐款表「沿用情况」);
    「移入」= 这一版新分到这家店的(新候选,或从别的店失效后改配过来的)。
    """
    prev_n: Counter = Counter(keep_want.values())
    kept_n: Counter = Counter(keep["kept"].values())
    new_n: Counter = Counter()
    for a_ in result["assign"]:
        new_n[a_["store"]] += int(a_["group"]["size"])
    why: Counter = Counter()
    off_pool = 0
    for a in keep_want:
        if a in keep["kept"]:
            continue
        if a in keep["lost"]:
            why[keep["lost"][a][1]] += 1
        elif a in outcome:
            why[outcome[a].get("cat") or "原因待查"] += 1
        else:
            off_pool += 1
    lost_n = len(keep_want) - len(keep["kept"])
    L = ["", f"▍沿用上一版分配(keep_csv):上版 {len(keep_want):,} 行 · 沿用 "
         f"{len(keep['kept']):,} · 失效 {lost_n:,};这次发牌只补各店剩下的差额",
         "  失效按原因:" + (" · ".join(f"{k} {v:,}" for k, v in why.most_common())
                             or "无")]
    if off_pool:
        L.append(f"  ⚠ 上版里有 {off_pool:,} 个 ASIN **不在这次的限定池清单里**"
                 f"(pool_csv 应当包含上一版分配过的全部款;少了就是清单生成有问题),"
                 f"它们按失效算、逐款表里没有行")
    rows = []
    for s in sorted(set(prev_n) | set(stores),
                    key=lambda x: (-(prev_n[x] + new_n[x]), x)):
        quota = int((stores.get(s) or {}).get("quota") or 0)
        total = kept_n[s] + new_n[s]
        out_n = prev_n[s] - kept_n[s]
        rows.append([s, f"{quota:,}", f"{prev_n[s]:,}", f"{kept_n[s]:,}",
                     f"{out_n:,}", f"{new_n[s]:,}", f"{new_n[s] - out_n:+,}",
                     f"{total:,}", f"{max(0, quota - total):,}"])
    L += textfmt.table(["店铺", "配额", "上版", "沿用", "移出", "移入", "净变化",
                        "本版合计", "仍缺"], rows, align="<>>>>>>>>")
    return L


def _pool_rows(pool_asins: list, outcome: dict, scored: list, data: dict,
               absent: dict, held_brand: dict, held_prod: dict,
               keep_want: dict | None = None, keep: dict | None = None,
               early: dict | None = None) -> list:
    """输入:限定池清单 + 逐款结局 + 取数 → 输出:逐款表的行(清单序,每个 ASIN 一行)。

    「品牌归属店」「产品占用店」是**入场时**台账上的占用,不含本轮模拟出来的归属:
    拿着这两列就能核对"它为什么只能去那家店"。「去向店」在已在架的行上写它
    在架的店(与点名分配同一写法)。
    """
    by_asin = {c["asin"]: c for c in scored}
    raw_by_asin = {row[0]: row for row in data["pool"]}
    rows = []
    for a in pool_asins:
        oc = outcome.get(a) or _none("原因待查(逐款归因没覆盖到,报给维护者)", "原因待查")
        f = _facts(a, by_asin, raw_by_asin, data, absent)
        c, r = by_asin.get(a), raw_by_asin.get(a)
        manuf = c.get("manufacturer") if c else (r[2] if r else None)
        key = brand_key.brand_key(f.get("brand"), manuf) or ""
        price, shipping, cat = f.get("price"), f.get("shipping"), f.get("category")
        placed = oc["flow"] != FLOW_NONE
        rows.append([
            a, "已分配" if placed else FLOW_NONE, oc.get("store") or "",
            oc["flow"] if placed else "", "" if placed else (oc.get("cat") or ""),
            "" if placed else (oc.get("why") or ""),
            f.get("brand") or "", key, held_brand.get(key, "") if key else "",
            held_prod.get(a, ""), cat or "",
            resources.super_label(cat) if cat else "", f.get("channel") or "",
            "" if f.get("lead") is None else int(f["lead"]),
            "" if price is None or shipping is None else round(price + shipping, 2),
            "" if f.get("score") is None else round(float(f["score"]), 1),
            *_keep_note(a, oc, keep_want, keep),
            *(("是" if x["first"] else "", x["way"], round(x["value"], 3), x["sold"])
              if (x := (early or {}).get(a)) else ("",) * 4)])
    return rows


def _sheet_csv_header() -> list[str]:
    """输入:无 → 输出:点名结果 csv 表头 = 表行号 + 产品分配表的 17 个表头原文。"""
    sheet = resources.ALLOC_SHEET
    return ["表行号"] + [sheet.headers[c] for c in sheet.columns]


def _run_sheet(params: dict) -> str:
    """输入:params(from_sheet=1;cutoff/days/sales_days/as_of/export/execute)→ 输出:点名分配摘要。

    口径 #19(所有者定稿 2026-09-17)。同一个引擎、同一套闸(四道闸 / 容量 /
    配额 / 品牌排他一样不少),只换候选池 = 「产品分配表」ASIN 列点名的品
    (池口在 SQL 里筛,不拉全库)。与全库分配的差别只有三处:

    ① `-p batch=` 不许给 —— 点名池本身就是切口,再封顶等于两个上限打架;
    ② **缺省不设淘汰线**(所有者定稿 2026-09-23),`-p cutoff=` 才临时加一条。
       点名的品是所有者亲手挑的,挑选本身就是质量判断;而 40 那条线是为
       "货多得用不完"的全库池子设计的兜底,量的又是评论数与**我们自己店里**
       的销量 —— 新挑的品两样都天然没有(销量加分恒 0,4.8 分零评论也只有
       36 分),拿它一票否决等于让所有者的判断给缺数据让路。硬闸(落地价 /
       库存)与四道店铺闸照旧;产品分照算照写,只管发牌顺序;
    ③ 发牌序 = **缺口大的店先挑、梯队拍平**(甲1,见 `_build_stores`);
       落占用 source 记 `alloc_plan_sheet`。

    逐行结局(「流别」只有 自由流 / 定向流 / 未分配 三个值,细节在「未分配原因」):
    · 已在架 → 未分配,「店铺」写它在架的店、「是否在线」写 是;
    · 不在库 / 未审核 / 硬闸 / 低于淘汰线 / 没有店的条件容得下 → 未分配 + 原因;
    · 品牌或 ASIN 已被别店占位 → **定向回占用店算成功**(定向流);
    · 「店铺」已填的行 → 跳过不读不写(所以 dry-run **不回写表格**:回写了
      这些行下次就被跳过了,真跑反而分不到)。

    **先落库再回写表**(防重纪律):回写失败只告警,占用已经在台账里;重跑会把
    这批按定向流补写进表,不会重复占。
    """
    execute = bool(params.get("execute"))
    if params.get("batch"):
        raise ValueError("-p batch= 不能与 -p from_sheet=1 连用:点名池本身就是切口,"
                         "再封顶等于两个上限打架")
    # 缺省 0 = 不设线(分数夹在 0~100,`score < 0` 恒假);见 docstring ②。
    # ⚠ 别把它改回 ps.CUTOFF:那条线的松紧是跟着全库的 60/40 权重调的,
    #   与点名池无关(2026-09-23 所有者定稿前,点名品大面积卡在它下面)
    cutoff = float(params.get("cutoff", 0.0))
    days = int(params.get("days", 90))
    sales_days = int(params.get("sales_days", ps.SALES_WINDOW_DAYS))
    as_of = str(params.get("as_of", ""))
    win = sv.sales_window(as_of, days)                    # 店铺侧
    pwin = sv.sales_window(as_of, sales_days)             # 产品侧
    export = str(params.get("export", "1")).lower() not in {"0", "false", "no"}

    try:
        cfg = store_targets.load_targets()
    except Exception as e:                          # noqa: BLE001
        return f"⛔ 限额表读不到({e}):没有类目/渠道/容量就没法分配"
    try:
        registered = stores_svc.enabled_names()
    except Exception as e:                          # noqa: BLE001
        return f"⛔ 凭证表读不到({e}):分不清在营店与冻结行,拒绝分配"
    try:
        rows = alloc_sheet.read_targets()
    except Exception as e:                          # noqa: BLE001
        return (f"⛔ 产品分配表读不到({e}):检查 .env 的 FEISHU_ALLOC_SHEET_ID "
                f"与表头 17 列是否与 registry.ALLOC_SHEET.headers 一致")

    done = [r for r in rows if r["store"]]
    todo = [r for r in rows if not r["store"]]
    if not todo:
        return (f"▍产品分配表 {len(rows)} 行,其中 {len(done)} 行已有店铺(重跑跳过),"
                f"没有待分配的 ASIN —— 在 ASIN 列填上要分的品再跑")
    from services import sku_asin
    bad = [r for r in todo if not sku_asin.is_standard_asin(r["asin"])]
    asins = sorted({r["asin"] for r in todo} - {r["asin"] for r in bad})

    with db.pg_conn() as conn:
        data = product_pool.load(conn, pwin, asins=asins)
        perf_raw = store_perf.load(conn, win)
        with conn.cursor() as cur:
            cur.execute(_SQL_ONLINE_NOW)
            online_now = {s: int(n) for s, n in cur.fetchall()}
        held_brand = claims.load_active(conn, claims.BRAND)
        held_prod = claims.load_active(conn, claims.PRODUCT)
        pending = _pending_delist(conn, cfg, registered)
        listed_where = _listed_where(conn, registered)
        in_pool = {row[0] for row in data["pool"]}
        absent = _why_absent(conn, [a for a in asins if a not in in_pool])

    stores, basis, no_gap, at_target, _total_q = _build_stores(
        perf_raw, cfg, registered, online_now, pending, days, None, by_gap=True)
    if not stores:
        return ("⛔ 没有一家店可以接货(在册 ∧ 规划内 ∧「单店最大在线数」> 0)。"
                "先跑 alloc_stores 看是谁被挡下的")

    gate_why: dict = {}
    scored, _gated = product_pool.score_all(data, gated_by_asin=gate_why)
    by_asin = {c["asin"]: c for c in scored}
    raw_by_asin = {row[0]: row for row in data["pool"]}

    # ①~⑤ 发牌前的逐款归因(已在架 / 不在池 / 硬闸 / 淘汰线 / 池口条件)——
    #   与限定池预览共用 `_pre_deal`,判据只有那一份
    outcome, live = _pre_deal(asins, scored, listed_where, absent, gate_why,
                              cutoff, _pool_reach(stores))

    # ⑥ 发牌:同一个引擎。已占位未上架的只能回占用店(bound),品牌有主的定向
    listed = set(listed_where)
    bound = {a: s for a, s in held_prod.items() if a not in listed}
    result = ae.deal(live, stores, held_brand=held_brand, bound=bound)
    _post_deal(outcome, live, result, held_brand, stores, bound)
    for r in bad:
        outcome[r["asin"]] = _none(f"ASIN 格式不对(表上原文「{r['asin_raw']}」)")

    to_claim = _to_claim(result["assign"], source=SOURCE_SHEET)
    ok, conflicts = 0, []
    if execute and to_claim:
        with db.pg_conn() as conn:
            ok, conflicts, landed = claims.claim_many(conn, to_claim)
            se.record_many(conn, claims.claim_created_rows(landed, SOURCE_SHEET))
        logger.warning("alloc_plan(点名)落库:成功 %d,已被别店占 %d", ok, len(conflicts))
        # 取数到落库之间台账变了(别家抢先):表上不能写"分给 A"而台账归 B
        for kind, key, _want, owner in conflicts:
            hit = ([key] if kind == claims.PRODUCT else
                   [it["asin"] for a_ in result["assign"]
                    for it in a_["group"]["items"]
                    if a_["group"].get("brand") == key])
            for a in hit:
                outcome[a] = _none(f"落占用时发现已被 {owner} 占(重跑会定向回它)")

    updates, csv_rows = [], []
    for r in todo:
        vals = _sheet_row(outcome[r["asin"]],
                          _facts(r["asin"], by_asin, raw_by_asin, data, absent))
        updates.append((r["rownum"], vals))
        csv_rows.append([r["rownum"]] + [r["asin_raw"] if c == "asin" else vals[c]
                                         for c in resources.ALLOC_SHEET.columns])
    p_csv = report_csv.write("alloc_点名分配.csv", _sheet_csv_header(),
                             csv_rows) if export else None
    sheet_err, written = None, 0
    if execute:
        try:
            written = alloc_sheet.write_rows(updates, execute=True)
        except Exception as e:                      # noqa: BLE001
            logger.exception("产品分配表回写失败")
            sheet_err = (str(e).strip().splitlines() or [repr(e)])[0]

    n_flow = Counter(outcome[r["asin"]]["flow"] for r in todo)
    why_ct = Counter(outcome[r["asin"]].get("why") for r in todo
                     if outcome[r["asin"]]["flow"] == FLOW_NONE)
    by_store: Counter = Counter(outcome[r["asin"]]["store"] for r in todo
                                if outcome[r["asin"]]["flow"] != FLOW_NONE)
    L: list[str] = []
    if sheet_err:
        # 首行点名(与缺席店同款纪律):通知里第一眼就得看见表没写
        L.append(f"⚠ 产品分配表回写失败({sheet_err}):占用已落库 {ok} 条;"
                 f"重跑 `alloc_plan -p from_sheet=1` 会把这批按定向流补写进表,不会重复占")
    L += ["", "═══ 点名分配(产品分配表)═══", "",
          f"▍表里 {len(rows)} 行:已有店铺 {len(done)} 行(重跑跳过);"
          f"本轮处理 {len(todo)} 行 / {len(asins)} 个 ASIN"
          + (f";ASIN 格式不对 {len(bad)} 行" if bad else ""),
          (f"  淘汰线 {cutoff:g}(-p cutoff= 临时加的线)" if "cutoff" in params
           else "  淘汰线 不设(点名缺省:硬闸与四道店铺闸照旧,产品分只管发牌顺序)")
          + f";窗口 {win['day']} 往前 —— 店铺经营水平 {days} 天、产品销量信号 {sales_days} 天",
          f"▍去向:自由流 {n_flow[FLOW_FREE]} 件 · 定向流 {n_flow[FLOW_DIRECTED]} 件 · "
          f"未分配 {n_flow[FLOW_NONE]} 件"]
    if why_ct:
        L.append("  未分配原因:" + " · ".join(f"{k} {v}" for k, v in why_ct.most_common()))
    if data.get("season_err"):
        L.append(f"  ⚠ 过季闸:{data['season_err']}")
    if by_store:
        L.append("  按店:" + " · ".join(f"{s} {n}" for s, n in by_store.most_common()))
    L.append(f"▍参与分配的店 {len(stores)} 家(发牌序 = 缺口大的先挑、梯队拍平;"
             f"配额 = min(剩余容量, 缺口 ÷ 单品日产出)):")
    L += textfmt.table(
        ["店铺", "剩余容量", "本轮配额", "缺口", "分到", "配额依据"],
        [[s, f"{stores[s]['room']:,}", f"{stores[s]['quota']:,}",
          f"{stores[s]['fit']:.0%}",
          f"{result['by_store'].get(s, {}).get('items', 0):,}", basis[s]]
         for s in sorted(stores, key=lambda x: (-stores[x]["fit"], x))],
        align="<>>>><")
    if no_gap:
        L.append(f"  ⚠ {len(no_gap)} 家没填日目标销售额(或算不出货位值),"
                 f"**配额退回剩余容量、缺口按 0 算**(它们排在最后挑):"
                 + "、".join(no_gap[:6]))
    if at_target:
        L.append(f"  {len(at_target)} 家已达日目标,本轮配额 0(所有者口径:"
                 f"把货给离目标最远的店):" + "、".join(at_target[:6]))
    if p_csv:
        L.append(f"▍逐行结果 {len(csv_rows)} 行 → {p_csv}(与表格同 17 列 + 表行号)")
    if not execute:
        L += ["", f"🧪 dry-run:未落占用、**未回写产品分配表**(将落品牌 "
              f"{sum(1 for c in to_claim if c['kind'] == claims.BRAND):,} + 产品 "
              f"{sum(1 for c in to_claim if c['kind'] == claims.PRODUCT):,} 条)。"
              f"表格只在真跑时回写 —— 「店铺」一填这些行下次就被跳过了。"
              f"审完 csv 后去掉 --dry-run 重跑"]
        return "\n".join(L)
    L += ["", f"✅ 已落占用 {ok:,} 条"
          + (f";与已有占用冲突 {len(conflicts)} 条(保持原归属不动,表上记为未分配)"
             if conflicts else ";无冲突"),
          (f"  产品分配表已回写 {written} 行;货还没上架 —— 照着表上「店铺」列去上架"
           if not sheet_err else "  产品分配表**未回写**(见首行)")]
    return "\n".join(L)


_read_fixed_plan = alloc_sheet.read_fixed_plan


def _fixed_claims(want, scored, cfg, registered, online_now,
                  listed, held_brand, held_prod, gate, why=None):
    """输入:已明确去向的清单及实时证据(+ 不在池的逐 ASIN 原因)→ 输出:全清单通过硬闸后的占用行。

    不自动换店、不放占用、不扩充池；任何一行冲突就整批拒绝。
    用户点名选品与 from_sheet 一样不设分数线，仍共用产品池/库存硬闸和店铺谓词。

    **一次报全**:每道闸都查完再整批拒绝,不在第一处就停 —— 否则 80 行的清单
    有几类问题就要 dry-run 几轮才清得干净;不在池的 ASIN 带上具体原因(不在库 /
    未审核 / 落地价…),分得清该去 `product_audit -p refresh=1` 还是该删行。
    店级不成立的店(不在范围 / 容量未填或为 0),它的行照查与店配置无关的闸
    (已在架 / 占用冲突 / 品牌分两店 / 风控),只跳过类目 / 货期 / 渠道三道店铺谓词。
    """
    from services import brand_key, risk_gate
    why = why or {}
    problems: list[str] = []
    by_asin = {r["asin"]: r for r in scored}
    gated: dict[str, list] = {}         # 按原因并成一行:换季那天一次能卡住几百款,逐款写会被下面的 40 行截掉
    for a in sorted(set(want) - set(by_asin)):
        gated.setdefault(why.get(a) or "原因未知", []).append(a)
    problems += [f"{'、'.join(xs)}:未通过产品池/库存硬闸({w})" for w, xs in gated.items()]
    counts = Counter(want.values())
    bad_store = set()           # 店级就不成立的店:它的行不判类目/货期/渠道(店铺谓词无从谈起)
    for store, n in sorted(counts.items()):
        conf = cfg.get(store)
        if store not in registered or sv.is_excluded(store):
            problems.append(f"店铺不在分配范围:{store}")
            bad_store.add(store)
        elif not store_targets.accepts_allocation(conf):
            problems.append(f"店铺容量未填或不接货:{store}")
            bad_store.add(store)
        elif n > int(conf["max_online"]) - online_now.get(store, 0):
            problems.append(f"当前容量不足:{store} 请求 {n},剩 "
                            f"{max(int(conf['max_online']) - online_now.get(store, 0), 0)},"
                            f"不预支尚未完成的下架")
    result, assigned_brands = [], {}
    for asin, store in want.items():
        r = by_asin.get(asin)
        if r is None:
            continue
        if asin in listed:
            problems.append(f"产品已在架:{asin}")
        brand = brand_key.brand_key(r.get("brand"), r.get("manufacturer"))
        if held_prod.get(asin) not in (None, store):
            problems.append(f"产品占用冲突:{asin} 属于 {held_prod[asin]}")
        if brand and held_brand.get(brand) not in (None, store):
            problems.append(f"品牌占用冲突:{asin}→{store},品牌 {brand} 属于 {held_brand[brand]}")
        if brand and assigned_brands.get(brand) not in (None, store):
            problems.append(f"清单把同品牌分给两店:{asin}→{store},品牌 {brand} "
                            f"已在清单里给了 {assigned_brands[brand]}")
        reason = risk_gate.check(gate, r["pt"], r.get("brand"), r.get("manufacturer"))
        if reason:
            problems.append(f"风控拦截:{asin}/{reason}")
        if brand and brand not in assigned_brands:
            assigned_brands[brand] = store
            result.append({"kind": claims.BRAND, "claim_key": brand,
                           "store": store, "source": "alloc_plan_csv"})
        if store in bad_store:
            continue
        conf = cfg[store]
        if not store_targets.allowed(conf, r["category"]):
            problems.append(f"店铺类目不符:{store}/{asin}")
        if not store_targets.lead_ok(conf, r["lead"]):
            problems.append(f"店铺货期不符:{store}/{asin}")
        if not conf.get("channel") or conf["channel"] != r.get("channel"):
            problems.append(f"店铺配送方式不符:{store}/{asin}")
        result.extend(_prod_claims({"items": [r]}, store, source="alloc_plan_csv"))
    if problems:
        raise ValueError(
            f"定向清单 {len(problems)} 处不通过,整批拒绝(未落任何占用):\n"
            + "\n".join(f"  · {x}" for x in problems[:40])
            + (f"\n  …另有 {len(problems) - 40} 处" if len(problems) > 40 else ""))
    return result


def _run_csv(params):
    """输入:from_csv 指定已确认店铺/ASIN → 输出:只登记这份清单的占用，不推上架表。"""
    from services import risk_gate
    want = _read_fixed_plan(params["from_csv"])
    cfg, registered = store_targets.load_targets(), stores_svc.enabled_names()
    # 分数这条路不用(不设淘汰线、不排序),窗口只是 load 的必填参数:取缺省,
    # as_of / sales_days 在 run() 里就拒了
    pwin = sv.sales_window("", ps.SALES_WINDOW_DAYS)
    with db.pg_conn() as conn:
        data = product_pool.load(conn, pwin, asins=sorted(want))
        if data.get("risk_err"):
            raise ValueError(f"产品风险记录不可用:{data['risk_err']}")
        gate_why: dict = {}
        scored, _gated = product_pool.score_all(data, gated_by_asin=gate_why)
        in_pool = {row[0] for row in data["pool"]}
        why = {a: w for a, (w, _b) in _why_absent(
            conn, [a for a in sorted(want) if a not in in_pool]).items()}
        why.update(gate_why)
        with conn.cursor() as cur:
            cur.execute(_SQL_ONLINE_NOW)
            online_now = {s: int(n) for s, n in cur.fetchall()}
        listed = _listed_where(conn, registered)
        held = {claims.BRAND: claims.load_active(conn, claims.BRAND),
                claims.PRODUCT: claims.load_active(conn, claims.PRODUCT)}
        to_claim = _fixed_claims(want, scored, cfg, registered, online_now, listed,
                                held[claims.BRAND], held[claims.PRODUCT],
                                risk_gate.load_gate(conn), why=why)
        counts = Counter(want.values())
        head = "定向清单:" + "、".join(f"{s} {n} 款" for s, n in sorted(counts.items()))
        stale = f";⚠ 过季闸:{data['season_err']}" if data.get("season_err") else ""
        if not params.get("execute"):
            # 报"将落品牌 N + 产品 M 条",并点名新落的品牌排他去哪家店 —— 品牌占用
            # 一落,同品牌的别的货都只能去这家(人眼闸门要看得见)。只数**真会新落**的:
            # 已在本店名下的那些 claim_many 按幂等成功处理,一行不写
            new = [c for c in to_claim
                   if held[c["kind"]].get(c["claim_key"]) != c["store"]]
            brands = [f"{c['claim_key']}→{c['store']}" for c in new
                      if c["kind"] == claims.BRAND]
            n_prod = sum(1 for c in new if c["kind"] == claims.PRODUCT)
            n_kept = len(to_claim) - len(new)
            return (f"🧪 {head};全部通过现行硬闸{stale};将落品牌 {len(brands)} + 产品 {n_prod} 条"
                    + (f"(品牌排他:{'、'.join(brands[:20])}"
                       f"{f' …另 {len(brands) - 20} 个' if len(brands) > 20 else ''})"
                       if brands else "")
                    + (f";已在本店名下 {n_kept} 条不重落" if n_kept else "")
                    + ";未落占用、未写上架表")
        ok, conflicts, landed = claims.claim_many(conn, to_claim)
        if conflicts:
            # 同事务回滚，不能留下“品牌冲突但单品却成功”的半份清单。
            raise ValueError(f"并发占用冲突，整批回滚:{conflicts[:10]}")
        se.record_many(conn, claims.claim_created_rows(landed, "alloc_plan_csv"))
    return (f"✅ {head}；占用核验成功 {ok} 条，实际新增 {len(landed)} 条"
            f"；未释放他店占用、未写上架表、未执行上架{stale}")
