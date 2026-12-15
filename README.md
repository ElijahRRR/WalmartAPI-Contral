# WalmartAPI-Contral

沃尔玛(Walmart Marketplace)多店铺运营的自动化工作流系统。

本质是**脚本 + 调度 + 数据库**,不是 ERP:一条业务动作对应一个工作流文件,
全部经同一个入口 `cli.py` 执行,状态落 PostgreSQL,人机界面在飞书表格。

```
python cli.py <workflow> [-p key=value ...] [--dry-run]
```

- **98 条工作流**,覆盖订单、产品数据、审核、上架、维护清理、风控黑名单、
  类目映射、店铺分配、KPI 日报八个业务域,外加建设中的 eBay 扩展(6.11);
- **13 条自动任务**在生产运行(电脑 launchd 4 条高频 + 智能体定时任务 9 条每日/每周);
- **PostgreSQL 17** 单库五 schema(56 表 / 14 视图)为唯一权威状态;
- **3081 个单元测试**(3033 跑 + 48 跳过;`python -m pytest -q` 的实数,**随批次手工同步、没有守门测试** —— 漂了不会红,改动后请重跑一遍再改这个数)。

---

## 目录

- [一、四条铁律](#一四条铁律)
- [二、架构](#二架构)
- [三、执行入口 cli.py](#三执行入口-clipy)
- [四、数据版图](#四数据版图)
- [五、外部依赖](#五外部依赖)
- [六、业务域与工作流全表](#六业务域与工作流全表)
- [七、调度](#七调度)
- [八、部署](#八部署)
- [九、出问题看哪里](#九出问题看哪里)
- [十、开发约定](#十开发约定)
- [十一、文档索引](#十一文档索引)

---

## 一、四条铁律

任何代码不得违反。完整条文见 `CLAUDE.md`。

**1. 依赖只准自上而下。** `cli.py → workflows → services → api → registry`。
workflows 可以调 services 和 api;api **不准** import services;任何层**不准** import workflows。
工作流之间要复用逻辑,把那段代码提到 `services/`。

**2. api 层只做接口适配,不写业务判断。** `api/` 只负责"把接口调对":认证、代理、
重试、分页、分批、速率限制。出现"如果价格低于成本就…"这类判断,说明放错层了。

**3. 一切路径、token、表 ID、服务器地址只准从 `registry/` 取。** 任何文件出现硬编码的
飞书 token、表 ID、绝对路径、IP,都是违规。新增外部资源先登记进 registry 再引用。

**4. 沃尔玛 API 必须走 `api/_client.py`;出口走法只由凭证表决定。**
(所有者定稿 2026-10-21;判据唯一出处 `services/stores.proxy_of`)

| 凭证表的代理三件套(类型 / IP / 端口) | 走法 |
|---|---|
| **填齐**(账号密码可选) | **必须**走这个代理;连不上按原逻辑处理(代理无效/代理波动 → 串行补试 → 缺席点名 → 链尾重赛),**不许退成直连** |
| **五个字段全空** | **直连**(`proxy=None`) |
| **只填了一半** | **整店拒跑并点名** —— 填了一半说明本来要走代理,当没填处理就是拿真实店铺凭证裸连沃尔玛 |

**允许多个凭证共用同一个代理。** 共享出口(直连共享本机 IP、多店共用一个代理)
会被沃尔玛用来做店铺关联,这个风险由所有者承担;代码的责任是**忠实执行 +
每轮点名**(`services/stores._log_egress` 把"直连几家 / 半配被排除几家 / 哪几家
共用一个代理"打进日志),**只告警不拦**。

### 三条安全纪律

| 纪律 | 为什么 |
|---|---|
| **缺省即真跑,空跑用 `--dry-run`** | 进了调度之后,"缺省 dry-run"这条防线只会伤到自己:调度里漏写一个开关的后果是**那条链每天空转而且报成功**,比误跑更难发现 |
| **改完代码先 `--dry-run`,人眼确认输出后才跑真的** | 默认值不再替你挡,所以更要自觉 |
| **防重状态先落库再调接口** | 提交 feed 前先写 `pending`,成功后改 `done`;重启时所有 pending 先去沃尔玛查实际状态再决定是否补交 |

> **贯穿全项目的一条判断标准:静默常态化 = 主路径已坏而没人知道。**
> 兜底触发必须记日志计数;钳制必须说出来;算不出的东西不许当 0 用。
> 代码里大量 `⚠` 注释记的都是这类"错了也不报错"的坑,别当噪声删掉。

---

## 二、架构

```
触发层    launchd 定时  │  智能体定时任务  │  手动命令
              └──────────────┴─────────────────┘
                              │
                    python cli.py <workflow>
        加载 .env → flock 单实例锁 → 写 ops.runs → 执行 → 飞书通知(成败都发)
                              │
workflows/    一条业务工作流一个文件,只暴露 run(params) -> 摘要字符串
              不含 argparse、不自行处理调度/通知/锁
                              │
services/     跨工作流复用的积木(先查重再新增)
              业务判断、飞书表读写、台账、纯函数规则引擎
                              │
api/          按外部系统与沃尔玛 API 域分文件,只做接口适配
              ├─ _client.py   认证/token 缓存/每店固定代理/令牌桶/429 退避
              ├─ 沃尔玛域      items prices inventory orders returns feeds
              │                reports insights settings
              ├─ feishu.py    多维表格 + 电子表格(批量/串行写/重试)
              ├─ scraper.py   亚马逊采集服务
              ├─ yingdao.py   影刀客户端本地任务接口(仅 macOS 生产机)
              └─ llm.py / llm_vision.py
                              │
registry/     接线盒:全项目唯一允许出现 token / 表 ID / 路径 / 地址的地方
              ├─ resources.py  飞书表格与字段名常量、服务地址
              ├─ paths.py      DATA_ROOT 推导全部路径
              ├─ db.py         唯一数据库连接入口
              └─ schedule.py   调度表(时间/命令/参数的唯一出处)
```

### 分层的两个落地后果

**工作流之间没有 import,链靠 cli 串联。**

```bash
python cli.py order_sync order_audit returns_sync
```

每步各拿各的锁、各写一行 `ops.runs`、各进各的日志文件;**前一步不成功就不跑后面的**;
飞书**整链只发一条**通知。参数 `-p k=v` 发给每一步,`-p 工作流名:k=v` 只发给那一步。

**扫描与执行分家。** 破坏性动作一律拆成两条工作流:

```
maintenance_scan (DANGEROUS=False,只读,产建议行)
      ↓  ops.dispositions
maintenance      (DANGEROUS=True,纯执行件,只消费建议行,自己不做决策)
```

`problem_scan` → `problem_product_cleanup` 同款。好处是"想看看今天该删哪些"
不必跑一个危险工作流,而且建议留痕、事后追得到"当初为什么删它"。

### 并发模型

| 层次 | 并发度 | 出处 |
|---|---|---|
| **跨店** | 24 | `services.stores.STORE_WORKERS` —— 配额按 `(store, endpoint)` 计,`api/_client` 的令牌桶按 `(client_id, bucket)` 记,店与店不抢同一个桶。⚠ 这里曾拿"每店有自己的固定出口代理"当论据,2026-10-21 起允许共用代理/直连,**论据换成令牌桶的键,结论不变**;共用出口共享的是带宽与连接池(吞吐问题),不是配额 |
| **店内跨接口** | 各链自定 | 按端点配额定(如 `catalog_sync._FILL_WORKERS=8` 对应 items.get 800/min) |
| **店内同接口** | 1(串行) | 同店同端点是同一个桶,并发只会让自己排队等退避 |
| **审核判定** | 默认 128 | `product_audit -p workers=N`;线程等的是 LLM 的 HTTP,不是 CPU。**按 PG `max_connections` 余量自动钳并在摘要里说明** |

并发下的两条硬要求:**各线程各写各的局部计数,主线程按店名排序合并**
(`n[k] += 1` 是读-加-写三步,交错会丢计数且不报错;明细直接 append 会按完成
先后乱序,同一轮跑两次输出不一样,没法对拍);**飞书电子表格写按表加锁**
(各写函数内部的节流只在一次调用内部生效,跨店线程池会整体绕过它)。

---

## 三、执行入口 cli.py

`cli.py` 是唯一的执行门。launchd 定时、智能体定时任务、手动触发、未来的网页按钮和
MCP 工具,全部走这一条路径。它统一负责七件事:

1. 加载 `<DATA_ROOT>/.env`
2. **flock 单实例锁**(`<DATA_ROOT>/locks/<工作流名>.lock`,整轮持有)
3. 写 `ops.runs` 运行记录(谁触发的、跑了多久、成没成、摘要全文)
4. 按 `importlib` 分发到 `workflows/<name>.run(params)`
5. 飞书通知(成功/失败都发,链只发一条)
6. 退出码
7. **链尾缺席店重赛**(店级重试标准④,2026-08-26):主链全成且含
   catalog_sync 的**全船**链,按目录水位找出缺席店,把链内声明
   `SUPPORTS_STORE` 的步骤带 `store=X` 逐店重跑一次(逐步拿锁、写
   ops.runs),再失败即止;结果拼进那条链通知,**不影响退出码**。
   四道闸:主链带 store= 不重赛 / 长期缺席(>72h)只点名 / 今日缺席
   超 5 店判系统性故障不重赛 / 重赛后按水位复核"救回"是否属实。

### 退出码

| 码 | 意思 | 该做什么 |
|---|---|---|
| `0` | 成功 | 什么都不做(通知会自己发) |
| `1` | 失败 | 取日志末尾,连同失败的那一步一起看;**不要自动重跑** |
| `2` | 工作流名写错 | 调度配置与 `workflows/` 脱节了 |
| `3` | 没抢到锁,上一轮还在跑 | **不是失败,不要重试**;连着两次才值得追 |

### 参数

```bash
python cli.py list_new --dry-run              # 空跑
python cli.py product_audit -p limit=2000     # 传参(审核**缺省不限量**,要限量才给)
python cli.py catalog_sync -p store=A085朱丽霖  # 限单店
python cli.py order_sync order_audit -p order_audit:wait=0   # 串联 + 定向传参
```

⚠ **参数名不校验**:打错的参数名会被静默吞掉(`catalog_sync -p stores=A085` 会跑
全部店而不报错)。除 `ping_stores` 用复数 `stores=` 外,其余一律单数 `store=`。

---

## 四、数据版图

| 存储 | 内容 | 说明 |
|---|---|---|
| **PostgreSQL 17** `walmart_data` | 五 schema、49 表、12 视图 | **唯一权威**。DDL 在 `refdata/schema.sql`,说明在 `docs/db_schema.md` |
| **飞书表格** | 店铺凭证、运营填的驱动表、结果回写 | **人机界面**,不是权威。程序按**表头字段名**索引,字段名常量在 registry |
| `<DATA_ROOT>/` | `.env`(密钥,chmod 600)、`specs/`、`cache/`、`logs/`、`backups/`、`locks/`、`reports/` | 不进 git;路径唯一出处 `registry/paths.py`,可用 `WALMART_DATA_ROOT` 覆盖 |
| SQLite | 仅 `cache/` 下可重建缓存(现无使用方,合规入口已随 2026-08-27 死件清理撤除——真要用先在 registry/db.py 加门) | 业务数据一律不放 SQLite |

### 五个 schema

| schema | 装什么 | 代表表 |
|---|---|---|
| `catalog` | 产品与商品主数据 | `products`(亚马逊侧主档)、`snapshots`(采集快照)、`walmart_items`(沃尔玛在架现值)、`product_events`(产品一生的病历)、`upc_pool`、`claims`(占用台账)、四张黑名单表、`llm_cache` |
| `orders` | 订单域行级数据 | `order_lines`、`return_lines`、`perf_events`、`settlement_lines` |
| `audit` | 审核 | `audit_runs` / `audit_hits`(判定明细)、`walmart_pt_meta`、`walmart_category_map`、`amazon_taxonomy` |
| `ops` | 运行与台账 | `runs`(每次运行)、`feed_log` / `feed_items` / `feed_item_errors`(feed 三层台账)、`dispositions`(处置建议)、`cursors`、`dedupe`、`rate_events`、`scrape_batches` / `scrape_failures`、`store_kpi_daily` |
| `listing` | 上架状态 | `retire_cooldown` |

**只读访问**(Metabase / NocoDB / AI 的 MCP 连接)用 Postgres 只读角色 `readonly`;
**写路径全世界只有 `cli.py` 一道门**。

### 两条贯穿全库的账本

**`ops.feed_*` 三层 feed 台账。** 所有 feed 提交(上架 / 跟卖 / 删除 / 停用 / 维护)
无一例外经 `api/feeds.submit_feed`,提交即落 `feed_log`,回执落 `feed_items`,
报错明细落 `feed_item_errors`。写在 api 层,工作流绕不过去。`feed_poll` 负责把
`submitted` 推进到终态,再由五个反哺器把结果写回各自的飞书表。

**`catalog.product_events` 产品病历。** 一个 SKU(= ASIN)从入库、审核、上架、
观测、下架到删除核验的全部事件。它是"这个商品当初为什么被删/被拒"的唯一答案来源,
也是若干判据的输入(如顽固 SKU 判定)。

---

## 五、外部依赖

| 系统 | 用途 | 关键约束 |
|---|---|---|
| **沃尔玛 Marketplace API** | 商品、价格、库存、订单、售后、feed、报表、Insights | 每店固定出口代理;配额按 `(store, endpoint)` 计;**价格三件套 feed 共享桶**,其余 feedType 各自独立;端点/配额定稿见 `docs/api_blueprint.md` |
| **飞书开放平台** | 多维表格 + 电子表格 + 群通知 | 批量写 ≤500/次;同表串行写 + 批间节流(写 QPS≈10);字段名按表头索引 |
| **亚马逊采集服务** | 产品数据来源(标题/价格/库存/类目/运费/图) | 取回两条路:**全局增量流只归 `product_ingest`**(游标独占,漏斗铁律),各链同轮闭环走**批次端点**只拉自己推的批;推送有四条(`product_refresh` / `order_audit` 按邮编 / `product_audit` 刷新+补采 / `list_new` 候选刷新) |
| **DeepSeek** | 类目 rerank、属性映射、语义审核 | 按用途路由模型;输入哈希缓存在 `catalog.llm_cache` |
| **火山方舟(豆包)** | 视觉审核 L4 | 默认关,`-p l4=on` 开 |

**LLM 花了多少钱**:每轮摘要按**用途**报 token 与估算金额(`audit_l1` /
`audit_l3` / `list_new` 各占多少、缓存命中率多少)。token 是接口回的事实,
记在 `api/llm.py`;单价是会变的参数,表在 `registry.LLM_PRICING`
(DeepSeek **没有任何端点**能查单价或单次花费,只能落本地)。**币种人民币**
(2026-09-10 起;官方定价页只标人民币,此前表里存的是折过汇率的美元)。
⚠ **峰谷价差一倍** —— 高峰 = 北京时间**周一至周五** 09:00–12:00 与
14:00–18:00,其余半价,**周末全天谷价**。大批量重审排在北京时间
**晚 18:00 至次日早 08:00** 或周末跑,直接省一半。
⚠ **`deepseek-v4-pro` 在北京时间 2026-09-14 12:00 之前仍是真 Pro 价**(未命中
4.5 倍、输出 3.4 倍于 Flash):官方定价页注(2)说的是那一刻**之后**才把对 V4 Pro
的请求全部路由到 V4.1 Flash 并按 Flash 计费 —— 只看调价公告很容易漏掉这个日期,
把账少算四倍多。折价按时刻自动判(日期在 `registry.LLM_PRO_ROUTING_STARTS`),
摘要每轮报当下这一段;V4.1 Pro 上线时官方撤路由,那时才要动
`registry.LLM_ROUTED_MODELS`。
不认识的模型**只报 token 不报钱**并点名 —— 按 0 计价 = 假账。
**模型统一 `deepseek-flash`**(= V4.1 Flash 的正式 id;审核与上架同一个,
所有者定稿 2026-09-10),不填 `.env` 也是它。
⚠ **模型名的唯一判据是 `GET /models` 的返回,不是定价页**:2026-09-10 实测只回
`deepseek-flash` 与 `deepseek-v4-pro` 两个,而同一天上午的定价页还列着
`deepseek-v4-flash` / `-vision-exp`、更新日志最新一条还是 8/21 —— **文档站会滞后
于线上**(当天 15:21 复核时页面才追上,也只剩这两列;判据仍是 /models)。
`deepseek-flash` 去掉了版本号、原生多模态,所以 vision-exp 一并退役。
⚠ 切换当轮 `catalog.llm_cache` **全量作废**(V4.1 与 V4 是两个模型、两套答案,
名字只差一个版本号,键空间故意分开),下一轮审核/上架全额重付,大批重审排谷
时段或周末。**别填已退役的名字**(`deepseek-chat` / `deepseek-reasoner` /
`deepseek-v4-flash`):官方注(1)说它们**仍可调用但对应模型已下线**,请求由
V4.1 Flash 顶替、按 Flash 计费 —— 也就是今天不报错,但拿回来的答案已经不是你
以为的那个模型;而宽限期一断,**全仓 LLM 调用一起失败**;用了摘要会点名。
`deepseek-v4-pro` 仍可用,但 9/14 12:00 之前它本来就是真 Pro 价、路由期一结束
(V4.1 Pro 上线)又会变回去,所以不拿它当缺省。
`thinking 必须显式 disabled` 那道闸按 **`registry.LLM_THINKING` 登记表**门控
(2026-09-10 由 `"flash" in model` 子串匹配改来 —— 缺省模型切成 v4-pro 的那一刻
子串门控整条失效,而那正是它最该生效的时候);表里没有的模型不下发该字段并
点名警告一次。
| **影刀 RPA** | 日报的店铺状态抓取 | 仅生产 macOS 有效;文件交接(`input.json` / `latest.json`)。**两段各管一件事**:① 客户端没开时经 launchd 代理拉起(`com.walmartapi.yingdao`,`launchd_install` 落盘后在图形会话里 `launchctl load -w`;日报链跑在智能体上下文里,没有 Aqua GUI session,直接 spawn 会在 `_RegisterApplication` 崩溃,2026-09-01 实证)② 跑哪个机器人走客户端**本地任务接口**(`api/yingdao`:提交拿 taskId → 跟踪到终态 → 核对 `latest.json` 新鲜)。⚠ 影刀 1.22.x 删了 `shadowbot:Run` 协议(2026-10-31 事故),整条不留回退;体检用 `yingdao_probe`。社区版/创业版账号每提交一次扣一次每日额度 |
| **USPTO 商标库** | **本仓当前无消费方**(2026-09-03 C 批删了 L2 R5 商标反查;连接登记 `registry/db.uspto_conn` 保留待重建) | 跨库只读 |

---

## 六、业务域与工作流全表

标记:**危** = `DANGEROUS=True`(会写沃尔玛/不可逆);**调** = 在调度里;
**一** = 一次性/建库用。全部命令形如 `python cli.py <名字>`。

### 6.1 订单域

从沃尔玛拉单 → 审核出结论 → 投影到订单中心六表。

| 工作流 | | 做什么 |
|---|---|---|
| `order_sync` | 调 | 拉销售订单入 `orders.order_lines`。行身份 `ol_+sha256(PO+SKU)[:24]`,**店铺与行号都不参与身份** |
| `order_audit` | 调 | 五道审核出结论:钓鱼(邮编)→ 采集完整性 → 商品一致性(标题相似度)→ 配送时长 → 采购方匹配 → 限价。任一道给不出确定答案一律**待人工,绝不当通过**。只出建议,不自动下单 |
| `returns_sync` | 调 | 售后单同步(45 天窗口全量重拉) |
| `perf_problems` | 调 | 绩效问题订单明细(Insights report)→ `ops.perf_problem_orders` + `orders.perf_events` |
| `settlement_sync` | 调 | 对账明细。账期双周节奏,已入库账期**永不重拉** |
| `order_asin_normalize` | 调 | 订单行 SKU→ASIN 清洗(只补 NULL,可反复跑) |
| `order_center_push` | | 订单中心六表**手动全量补推 / 对账入口**。日常增量由各链跑完自己写 |
| `order_center_cleanup` | 危 一 | 建库一次性:删掉对不上订单的售后/绩效/对账烂账行 |
| `order_history_import` | 一 | 旧订单汇总 xlsx → `order_lines` |

### 6.2 产品数据域

沃尔玛在架现值 + 亚马逊采集数据,两侧汇进产品中心。

| 工作流 | | 做什么 |
|---|---|---|
| `catalog_sync` | 调 | 全店扫沃尔玛在架商品 + 库存 → `catalog.walmart_items`。**它是几乎所有判据的现值来源**,链里必须排第一 |
| `item_id_sync` | 调 | 用沃尔玛 On-request **ITEM 报表**补 `walmart_items.item_id`(数字 itemId 只有报表批量给)。每天只为有缺口的店各拿一份报表(创建每店每小时一次、生成 15–45 分钟),先落台账 `ops.report_requests` 再调接口,超时/限流下轮接着;写库**报表为准**;首轮 `-p all=1`,探针 `-p store=X -p probe=1`。飞书 itemId 列仍由 catalog_sync 投影 |
| `product_refresh` | 危 调 | 在架产品全量重推采集(维护链的数据新鲜度源头;凭证未启用的店不推,2026-10-22)。`-p wait=1` 阻塞等采完 |
| `product_ingest` | 调 | 采集服务增量 → `catalog.products` / `snapshots`。**全项目唯一从采集器取数的工作流**;游标在 `ops.cursors`,空页不推进 |
| `scrape_missing` | 危 | 给库里缺亚马逊数据的产品补采(分类分档 + 冷却期) |
| `brand_scrape` | | 缺品牌的 C/E 类 ASIN:推采集 → 摄取 → 品牌入账 |
| `catalog_health` | | 产品库完备度体检(纯 SQL 只读) |
| `product_query` | | 按产品 ID 查沃尔玛商品详情 |
| `node_backfill` | | 从已存快照回填类目 ID 锚(零重采) |
| `pt_backfill` | | 历史实证 PT 回填产品主档 |
| `sources_backfill` | 调 | 在架商品来源登记簿补齐(格式回填,幂等):维护链只维护 `listing_sources` 里 source_type=amz 的行,旧系统上的存量没登记就是维护盲区;dry-run=盲区统计,真跑按 SKU 格式回填(像 ASIN→amz,其余→unknown 不自动维护)。回填后先 `maintenance_scan --dry-run` 看破坏面 |
| `sources_reclassify` | | 来源码人工归类导入(一次性人工件,不进调度):`sources_backfill` 把非 ASIN 形态一律登记成 unknown,这些行按路由铁律进不了任何自动维护;缺省=预览并导出待归类清单 csv(带机器提议,「标准 ASIN+尾巴」只标 guess 不预填),人核过后 `-p file=<清单>` 读回、**`-p apply=1` 才写库**(`-p overwrite=1` 才盖已有键)。归类 = 把商品交还自动链,改完先 `maintenance_scan --dry-run` 看破坏面 |
| `pt_census` | | 沃尔玛类目(PT)四源对账:哪些 PT 真实存在 |
| `sku_normalize` | | 事件账本 SKU→ASIN 清洗 |
| `taxonomy_import` | | 亚马逊类目树入库(ID 主键) |
| `taxonomy_derive` | | 从产品自有数据反推中间层类目节点(零采集) |

### 6.3 审核域

判"这个产品能不能上"。分层:L0 前置拦截 → L1 类目 → L2 类目准入 →
L3 语义(LLM,读 **44 篇沃尔玛官方英文政策全文**)→ L4 视觉(LLM,默认关)。
**2026-09-03 C 批瘦身后**:L0 = 库黑名单等值 + 商标符号 + 专利自述 +
Made in USA 五条硬拒,外加一条 0 分软证据(品牌黑名单扫文案,**不终止**判定,
随产品进 L3);L2 **只剩 R1 类目准入白名单**(R3/R5/R7/R8 删除,判据交给
官方政策全文与本 PT 的 requirements 行)。
结论是**三段**(2026-09-02 第三步 B1 定稿):判定结果 / **类别** / **具体内容**
—— 类别只有两种来源(`audit.walmart_prohibited_policy.category_en` 实时集合,
或 registry 的两条非政策类别 `内部黑名单` / `类目准入`),**零兜底**:判拒而
没有类别 = 代码 bug,落 NULL + 计数,不许编一个政策名出来。
**逐层怎么判、每条规则做什么、判不了怎么办,见 `docs/audit_pipeline.md`。**

⚠ **一个类目能不能做,只有一处判据**(2026-08-20 定稿):
沃尔玛侧看 `audit.walmart_pt_meta` 的类目准入白名单(L2 R1),亚马逊侧看
`catalog.amazon_cat_blacklist`(L0)。原先并存的三份沃尔玛类目黑名单
(L2 R0 代码常量 8 大类 / L2 R2 yaml 18 条禁售大类 / L1 excluded yaml 13 条)
已全部删除 —— 同一件事三份清单,改一处漏两处而且不报错。

⚠ **亚马逊类目闸判据全在库里**(`catalog.amazon_cat_blacklist`,2026-08-20 起),
代码里一个类目常量都没有。首选按 `browse_node_id` **拦整棵子树** —— 名单写
「拼图」,`拼图 > 3-D 拼图` 跟着被拦,类目改名也不失效;顶级类目(亚马逊顶级
无 node id)按名字拦;归一化完整路径等值是飞书镜像的历史行,**父级不覆盖子级**,
故排最后。判定件 `services/category_blacklist.py` 零 DB 访问,一次 `load()`
装配后是纯函数。

| 工作流 | | 做什么 |
|---|---|---|
| `product_audit` | 危 调 | 审核主流程。判定落 `audit.audit_runs`/`audit_hits`,结论写 `catalog.products` 五列。`-p from_sheet=1` 由上架表驱动并把结论投影回表 D~I(标题/PT/结果/类别/具体内容/日期);缺数据的行**同轮**推采集 → 等采完 → 就地摄取 → 本轮判掉。加 `-p force=1` 则 F 列(审核结果)为空的**一律重判**(库里已有结论的也重判,不是回填);`-p repts=1` 按**飞书类目表判据变更**取候选(risk_sync 落的台账,不看版本号);`-p asins=A,B -p refresh=1` 点名新品:12 小时内没有快照的先同轮补采再审(12 小时内刚采过的不重推,沿用采集冷却),不与 from_sheet 混用,仍采不回的逐个原因进摘要(前 30 个) |
| `audit_why` | | 这个 ASIN 为什么是这个结论(只读排查) |
| `audit_replay` | | **回放评估**(手动跑,不进调度):拿沃尔玛自己的裁决考现在这条链。反例 = `walmart_items.unpublished_reasons` 归类主码 ∈ POLICY/IP/CONTENT/BRAND/PROHIBITED_FINAL 的下架品(期望 reject,期望类别按 `error_taxonomy` 抽出的政策名 join 政策表;PT_WRONG/GATED 不进集),正例 = 在架在售且从没给过下架原因的品(期望 pass);`sku→asin` 走 `services/sku_asin`。每个样本调**与生产同一条** `audit_rules.audit_one`,与沃尔玛裁决 / 旧链最近一次 `audit_runs` 三方对照,出召回、类别准确率 + 混淆表、**正例误伤新旧并排**(所有者底线:新链不高于旧链)、新旧一致率、按置信分层错误率、pending 分层、成本与耗时。⚠ **只写** `audit.replay_results` 与 `<DATA_ROOT>/reports/audit_replay.txt`(判定链自己会写 `llm_cache`,那是缓存);`catalog.products`/`audit_runs`/`audit_hits`/事件/飞书**一个字都不碰**。`--dry-run` = 抽样 + 规模 + 预估成本,零 LLM。参数 `neg`(600)/`pos`(400)/`seed`/`tag`/`workers`/`limit_per_category`。⚠ **样本身份是 `run_tag` 不是 `seed`**:该 tag 已有行就**重放那一批 asin**(候选面 `walmart_items` 天天被 catalog_sync 重写,同 seed 隔天已不是同一批);**旧链基线**取每个 asin 最近一次 `audit_version` 不是当前版本的 `audit_runs` 行(那一列 2026-09-02 B2 补,否则 `mode=stale` 跑过之后就是新链自己跟自己比)|
| `audit_calibrate` | | 双跑校准报告 |
| `audit_import` | 危 一 | 旧审核库 13 表一次性搬迁 |
| `audit_history_fold` | 一 | 历史审核结论折叠进产品事件账本 |
| `spec_split` | | 把官方 **450MB 单文件** MP_ITEM spec 流式拆成按 PT 的目录(`_pt_index`/`_orderable`/`_header`/`{PT}.json`)。mmap + 括号配对,**整份 JSON 从不变成 Python 对象**(旧仓 json.load 膨胀 1.3GB 触发 OOM);与在用版**并排放**不覆盖,`-p diff=1` 出换版差集(新增顶层必填 × 影响 PT 数);已拆好的目录用 `-p out=<目录> -p diff=1` 只对账不重拆 |
| `pt_spec_sync` | | 用**本地官方 spec**(`<DATA_ROOT>/specs/MP_ITEM/<版本>/`,上架链同一份)重建类目准入明细:由 spec 必填字段推「要什么认证」→「中国搬运能不能做」(是/需评估/否),落 `audit.walmart_pt_spec`,导出**飞书粘贴表(10 列整齐)+ 差异复核表(带判据溯源)**;顺带对账「spec 有、准入明细没有」的类目,并与现表逐条比出收紧/放松。`-p pt=<名字>` 单点看证据链;`-p explain=<PT>` 对表字段读法;`-p sheet=<现表CSV>` 逐 PT 逐字段比现表与 spec 的差异(双向);`-p spec_dir=<新版目录>` 换版对账(不动 registry)。**不调接口** |
| `audit_reason_backfill` | 一 | 存量「理由未留存」批量刷成旧 run 真实命中,顺带产出规则码分布(挑误伤类型的输入) |
| `policy_sync` | 危 | 官方禁售政策转录件 → `audit.walmart_prohibited_policy`(手动跑,不进调度)。来源是 **`refdata/policy_pages/en/*.md`**(skill `policy-refresh` 派子代理逐页忠实转录进仓,**不是爬虫**;git diff 即政策变更审计记录)。只动机器列(`full_policy`/`official_url`/`policy_updated_at`/`synced_at`/`raw`),**中文人工列一律不读不写**;官方有表无 → 新增(id 从 max+1 连续),表有官方无 → **不删行**只报告,对不上的**不猜**、进「未对上清单」等所有者裁决。逐类别 diff 落 `<DATA_ROOT>/reports/policy_sync.txt`。⚠ **2026-09-02 起表内名一律改为官方拼写**(定稿 `docs/policy_sync.md` §十.7:官方政策类别名 = 全链唯一键,旧脚本跟随新流程):对上但拼写不同的行进「将改名」清单,真跑在同一事务里由独立一条 `_RENAME_SQL` 先改名再刷新,**id 不变**;⚠ **2026-09-03 C 批起对行只认词形**(`norm_category`:&↔and / 逗号 / 括号后缀 / 撇号 / 单复数):存量缩写名靠 `POLICY_LEGACY_NAMES` 自动认领的那一级已随改名落地退役,**改名的人工入口 = 报告的「疑似改名对」**(把「未对上」与「官方已不含」里同概念的两条并排点名,由人裁决改名还是新增);目标官方名已被另一行占用的**不改名也不刷新**,进「改名冲突」等人裁决。⚠ **dry-run 必须人眼核对两处**:①「将改名」清单逐条确认确实是同一政策类别;②「未对上」清单裁决新增/忽略(先看「疑似改名对」有没有点到它 —— 官方改了名却按新增裁决,写出来的是同概念双行)。⚠ 真跑连带后果两条(摘要会逐条提醒):①`AUDIT_RULES_VERSION` **已随判据批次递增,首跑无需再手动递增**(摘要按实时版本号渲染,这里不写死;合并后又改判据则另计);⇒ **成本**:L3 的 system prompt 随政策表逐字节变化,`catalog.llm_cache` 里 L3 那一批全量未命中,与全量重审叠加 = 那批产品**全额重付**(大批重审排北京时间 18:00–次日 08:00 谷时段,单价减半);②新增行人工中文列全 NULL,S4 现渲染为**空壳标题**待运营补中文。(原第三条「audit_l3 提示词硬写 37 条」已随本批动态化 —— S1/S3 按实时政策条数渲染,不再有对不上的字面量)|

**重审政策**(唯一出处 `product_audit._DEFAULT_CANDIDATE`):没结论的审;
`pending` 隔天重试;`approved`/`rejected` **不自动重审**。要整批重审只有显式通道:

| 通道 | 圈谁 | 什么时候用 |
|---|---|---|
| `-p asins=A,B` | 点名这几个,无视现有结论 | 排查单品 |
| `-p mode=nonpass` | **非 pass 全部**(rejected + pending + 未审) | **判定标准改了**,整批用新标准重认一次 |
| `-p mode=pass -p stages=L0` | 现役 pass,**只重过 L0** | 黑名单在长,放行过的行也要被新拉黑覆盖;L0 未命中**保持原状不动**,命中即 reject |
| `-p mode=online -p stages=L0` | **在架且非 rejected**(approved / pending / 未审),只重过 L0 | **唯一进调度的一条**(product_chain 13:00):今天新拉黑的在架品当天翻拒 → problem_scan 建删除建议;L0 未命中保持原状(2026-10-14 起不再限 approved) |
| `-p rerule=<规则码>` | 历史命中过某条规则、现仍 rejected | 只改了一条规则,定点翻案 |
| `-p force_rerun=<旧版本>` | `audit_version` ≠ 该值的**全部**(含 pass) | 全链全库重审,最贵 |
| `-p mode=pending` | 只重刷 pending,无退避 | LLM 故障恢复后排空待定存量 |
| `-p mode=stale -p active_days=90` | `approved` 且版本落后、**且近 N 天有动销** | 判据提版后消化存量;`active_days` 缺省 90,`=0` 显式不按动销过滤(全量 approved,最贵)。动销口径 = `orders.order_lines` 上按 `asin` 列、窗口打 `order_date`、只排 `Cancelled`(与 `alloc_survey` 同一条口径)|

`mode=nonpass` / `mode=stale` / `rerule` 带**版本闸做天然分页**:真跑判过的自动
退出候选集,`limit` 撞满再跑一轮接着判,不会原地打转。`mode=pass` / `mode=online`
**没有**版本闸(L0 未命中不盖版本、不退出候选),所以**别给 limit**(2026-09-03 起
缺省不限量;给个小 limit 只会每轮重扫同一批前缀)。

### 6.4 上架域

| 工作流 | | 做什么 |
|---|---|---|
| `list_new` | 危 调 | 上架主链。七道闸门(非 ACTIVE 店 / 配额 / 风控 / 黑名单 / **本店去重**(2026-08-28 取消全局去重:同店重复才拦,跨店分布归分配链;**占用闸 2026-11-25 已撤**,产品/品牌归属不在本链判)/ 防呆 / 数据过滤,含**店铺渠道闸**:限额表「配送限制」标了 fba/fbm 就只上该渠道的货,**没标不限制**;另有**定制品闸**:产品数据标为定制的不上架(2026-08-28 定稿);**库存门槛与最大库存**:门槛决定上不上,亚马逊库存 <5 不上架(理由「亚马逊库存不足5」);限额表「最大库存」N 决定上多少,上架数量 = min(亚马逊库存, N)(2026-09-25 定稿,换算与维护同一个函数 `store_limits.stock_for`);缺数据同轮闭环:推采集→等窗口→就地摄取→本轮续走)→ 预备期(LLM 属性映射 + spec 一致化,128 并发占位号,缺必填本地拦)→ **通过的行才领 UPC** → 按店打包提交 MP_ITEM feed(三条防线:起跑抖动 0~800ms 去同步 / 遇 5xx 并发按 24→16→12→8→4 降档、只降不升 / 不确定的片子**整轮跑完再结算**,退避走官方阶梯 2-4-8-16-32 + 抖动)→ 回写上架表。**首尾各同步一次 UPC 池**,等于顺带跑了 `upc_sync`。变体自动成组(单维/多维)、组内标题差异化 摘要末尾报本轮 **LLM 用量与花费**(按用途分行,含每千条单价;dry-run 的 `check_spec` 预检同样报——那一步是真调 LLM 的)。|
| `match_listing` | 危 | 跟卖上架(MP_ITEM_MATCH) |
| `upc_sync` | | UPC 池注入同步与投影回写(手动体检入口) |
| `sku_locked_heal` | 危 | `SKU_LOCKED` 自愈链:RETIRE → 冷却 24h → 清列重上新 UPC |
| `sku_migrate` | 危 | **存量改码**(SKU 改造批次 3,手动、永不进调度):把存量 SKU(裸 ASIN / 三段式)迁到 12 位不透明码。先落库并 **commit**(新码行指回旧码 + 旧行 `replaced_by`)→ 发 `SkuUpdate=Yes` 的 MP_MAINTENANCE feed → **回执成功不定案**,等 `catalog_sync` 观测到「新码在架且旧码缺席」才 confirmed(旧行弃码、UPC 改标、上架表 SKU 列回写、处置迁键、节点库存清行);观测反证或回执失败 ⇒ rolled_back;判不准超期 ⇒ stalled 点名人工。`-p store=` **必填**,节奏硬闸 1 → 10 → 按 limit,`-p settle_only=1` 只定案;要挑着改用 `-p skus=` / `-p asins=` 点名、`-p exclude_skus=` / `-p exclude_asins=` 排除(可叠加,**排除优先**;点名**不越闸**,落选的逐条给理由) |
| `variant_probe` | | 变体维度为什么没发?(只读三路诊断) |

**提交结局三态**(UPC 回收只发生在其中一态):`submitted` → 上架表 K=Yes、
UPC 标已用;`failed`(4xx 拒)→ 理由回填、UPC 回收;`unknown` → K=Unknown
(**不重复提交**)、UPC **不回收**,交给 `feed_poll` 的自愈反哺器收尾。

### 6.5 维护与清理域

| 工作流 | | 做什么 |
|---|---|---|
| `maintenance_scan` | 调 | 扫描定性,产建议行(改价 / 改库存 / 改标题 / 删除);先判凭证是否启用、再判店铺是否终止,任一步不过即整店不维护(2026-10-22)。判据全在 `services.maintenance_intents.classify()` —— 全项目唯一一处决定"这个在线商品该拿它怎么办"。改库存跟随亚马逊时:<5 写 0(所有店),过了门槛写 min(亚马逊库存, 限额表「最大库存」N)(2026-09-25;首行报「封顶 N」) |
| `maintenance` | 危 调 | 维护执行件。改价 ≤5 / 改库存 ≤10 走单品 PUT,否则走 feed;标题恒 feed |
| `problem_scan` | 调 | 问题商品扫描定性(一切非 PUBLISHED 的在架行 + 审核判拒但仍在架;2026-08-28 定稿一律建议删除,反补退役;先判凭证启用、再判店铺终止,任一步不过整店不处置,2026-10-22)。尾段顺手收黑名单并投影飞书 |
| `problem_product_cleanup` | 危 调 | 问题商品处置执行件(删除 / 停用) |
| `error_reclass_report` | | 报错归类对照(只读排查,手动跑):同一批生产数据在 `services.error_taxonomy` 16 码下的主码分布 / unknown 全文 / 政策表缺口 / feed 政策族分类 / 已产生后果的黑名单行。⚠ 2026-09-04 换轨完成后**退役了「旧码 → 新码迁移矩阵」那一面**,旧引擎 `problem_products.categorize()` 一并删除 |
| `error_reclass` | | **存量报错按新码重新归类并回填**(手动跑;所有者 2026-09-03「标准不统一,审核误差很大」)。写 `audit.walmart_error_records` 与 `catalog.asin_blacklist` 的 `taxonomy_*` 新列,**老列与判定行为一个字不动**;原文四级优先(records 全文 → events 病历 → items 当前值 → 本表 200 字符样本,都没有就留 NULL 不猜);`taxonomy_version` 天然分页,跑一半可直接重跑。⚠ 报出「依据在新码下站不住」的黑名单行,但**不放行任何一条** —— 那是另一次裁决 |
| `blacklist_route` | ⚠ | **存量 ASIN 黑名单按新码裁决重新路由**(手动跑,**删行不可逆**;所有者 2026-09-03 逐码裁决,表在 `docs/error_taxonomy.md` §十二)。留下 = 七个永久码(PROHIBITED_FINAL/POLICY/IP/BRAND/RECALL/FLAGGED/GATED)+ `OTHER` 的 business decision / trust & safety 两个词条 + **判不出来的**(查不出理由就继续禁);其余全删,主体是 `PT_WRONG`。三道闸:只动回填过的行、删前整行落 `backups/`、`--dry-run` 一行不动。⚠ 删完要跑 `blacklist_push` 才同步飞书 |
| `product_clear` | 危 调 | 飞书停用/删除表驱动的商品清理 |
| `retire_push` | 危 | 已确认的停用/删除清单(店铺,SKU,动作,原因)→ 追加进停用删除表 A~D,交给 product_clear 执行 |
| `node_clear` | 危 调 | 把**受管仓以外**的节点库存清零(搬仓收尾,一次性,不进调度):切到受管仓后旧节点的存量货自动链一律不碰,等受管仓充起来再用它清空旧仓。2026-09-25 起**不调接口读库存、不逐条写**:从库里的分仓库存(`catalog.item_node_inventory`)查出要清的「SKU × 旧仓」,按「店 × 旧仓」分批用分仓库存 feed(MP_INVENTORY)写 0,结果由 feed_poll 回写。判断条件:**维护仓以外有货就清**(不再区分维护仓是否已接管,2026-09-25 所有者定稿;维护仓还没有记录的商品清完在所有仓都是 0,靠维护链往维护仓补货,非亚马逊来源的就此停售);维护仓永不清;同步时没给 shipNode 的数量不碰。不带 `-p store` = 所有填了「维护仓库」且校验通过的店;第一次真跑先只跑一家店看回执 |
| `weight_fix` | 危 调 | **按名单改已上架商品的发货重量**(临时工具,不进调度;所有者 2026-10-16):读 `-p file=` 的 xlsx/csv,只认「店铺」「SKU」两列,把名单里的品的发货重量统一改成 `-p weight=`(缺省 11 磅)。走 MP_MAINTENANCE 部分更新,载荷只有 sku + UPC + ShippingWeight,价格、库存、标题都不碰(字段依据官方规范原件,摘录在 `refdata/specs/`)。目录里查不到 / 已缺席 / 没 UPC 的不发并点名。回执成功不等于改成了:**第一次真跑先 `-p store=<店> -p limit=1`**,后台确认重量变了再跑全量。只改线上值,不改上架链「> 11 磅写 1 磅」的规则 |
| `node_create` | 危 | 给店铺账户**新建一个自发货物流中心**(发货节点,`POST shipnodes`;2026-10-24 所有者定稿,推翻 multi_node_plan §8「不自动建仓」:建仓是在有需要时**人给信息、人手动执行**,永不进调度)。信息全走 `-p`(清单见 `services/ship_nodes.PARAM_HELP`,必填 name/address1/city/state/country/postal/tz;L001 实证国内仓 country=CN、tz=CST;`distributorSupportedServices` 缺省发 `[]`,首跑实证不能为 null),`-p store=A,B` 可多店同一个仓(共用地址点名不拦)。防重:发前 `GET shipnodes` 同名不重建、先落 `ops.ship_node_requests` pending 再 POST、结局不明留 pending 下次反查收编(宽限 10 分钟内按兵不动);填了 `carrier` 先对该店 `GET carriers` 校验。建完**不替你填**「维护仓库」、不做运费模板(两件人工,摘要提醒;顺序:配模板 → 等 4 小时 → 再填 FC ID) |
| `node_probe` | | 多仓实测探针(纯只读):对指定店验 `docs/multi_node_plan.md` §2.4 的四条官方文档空白(shipnodes 有无 Virtual Node / 单品库存端点真形状 / 订单行带不带 shipNode / 新节点何时出现在库存响应)。每新开一个仓的店跑一次,输出贴回给 AI 核对 |

**定价口径**:落地价 =(亚马逊单价 + 运费)× 区间倍率,按**配送方式**(FBA/FBM)
选区间。⚠ 运费没采到(NULL)一律不改价不上架 —— 当 0 用会定出偏低的价,而两侧都不报错。

**店铺渠道**(限额表「配送限制」,所有者定稿 2026-08-25):标了 fba/fbm 的店只做该渠道。
一列三个消费方,取数唯一口 `store_targets.store_channels`、判定唯一谓词
`store_targets.channel_conflict`:

| 链 | 货是另一个渠道时 | 这一格**没填**时 |
|---|---|---|
| 分配 `alloc_engine` | 不把这组发给它 | **不接自由流**(没渠道过不了硬闸) |
| 上架 `list_new` | 不上架(N 列写「本店只做 X,该品是 Y」) | **不限制**,什么渠道都能上 |
| 维护 `maintenance_intents` | 库存写 0(`channel_mismatch`);连续 N 天卖不了 → 删除链「渠道不符 N 天」下架 | **不限制**,判据逐字退回旧口径 |

⚠ 三条链对"产品渠道**没采到**"口径一致:**不算不符**(放行/不动)。第三种值恒高
说明采集侧 `is_fba` 解析坏了,那是要修采集,不是要动商品。
⚠ **规划外店(谭总系)照判**(所有者定稿 2026-08-25):规划外排除的是「归属」,
不是"这家店能不能卖这个渠道的货"。由此分配/审计与上架/维护在这一点上口径不同
**且都对** —— 这些店的渠道不符行永远不进 `alloc_audit` 的下架清单,却照样被维护链
清零与下架;`maintenance_scan` 用 ⚑ 旗标标出来,免得两份报告对不上被当成漏报。
⚠ 删除窗口是**向后看**的:某店刚把这一格填上,当轮就可能看见过去 15 天的另一渠道
历史而给出整批删除建议 —— 填之前先 `maintenance_scan --dry-run` 看删除名单。

### 6.6 风控与黑名单域

| 工作流 | | 做什么 |
|---|---|---|
| `risk_sync` | 调 | 飞书四表 → PG 镜像(类目表 / 黑名单品牌总表 / 黑名单卖家 / 黑名单亚马逊类目)。⚠ 黑名单亚马逊类目表是**五列整表镜像**(A=类目 B=browse_node_id C=中文翻译 D=匹配方式 E=原因),飞书是它的唯一维护面;骤缩超 50% 拒绝重灌(报错里带**新数据构成**),确认要缩加 `-p allow_shrink=1`;四张表都认 `--dry-run` |
| `blacklist_push` | 调 | PG 自产黑名单 → 飞书两张收集表(**整表重写**,带骤缩护栏) |
| `asin_blacklist_import` | 危 一 | 黑名单 ASIN 批量导入 |
| `category_blacklist_import` | | 类目黑名单**离线**录入:`-p csv=<规则表>`、`-p replace=1` 先清同源旧行。⚠ 只作飞书不可用时的应急 —— 日常维护改飞书表跑 `risk_sync`,整表镜像会覆盖本工作流灌的行。**代码里不留任何类目清单**,子树与否由「匹配方式」列说了算 |

⚠ **两条时间线**:否决闸在 `problem_scan` 写完 PG 那一刻就生效(上架与审核读 PG,
从不读飞书表);飞书表格是投影,`problem_scan` 收尾顺手推一次,`blacklist_push` 兜底。

### 6.7 类目映射域

沃尔玛 PT ↔ 亚马逊类目的映射维护。九条工作流,唯一文档 `docs/category_mapping.md`。

| 工作流 | | 做什么 |
|---|---|---|
| `catmap_mine` | | 从产品实证数据挖映射(纯 SQL 零 LLM) |
| `catmap_align` | | 类目路径别名对齐(纯函数) |
| `catmap_suggest` | | 缺口批量出建议(LLM,按路径去重) |
| `catmap_promote` | 危 | 把 LLM 建议升级进映射表 |
| `catmap_gap` | | 缺口清单(树 × 产品 × 映射三方对账) |
| `catmap_fix` | 危 | 按 node 定点修正 |
| `catmap_prune` | 危 | 清掉指向不存在 PT 的行 |
| `catmap_export` | | 映射明细投影到飞书 |
| `catmap_import` | 危 | 飞书 → 库(与 export 反向) |

### 6.8 店铺分配域

品牌/产品/类目/渠道四重排他占用 + 分配引擎。子计划 `docs/allocation_plan.md`。

| 工作流 | | 做什么 |
|---|---|---|
| `alloc_audit` | | 动工前的存量审计 + 数据探针(只读) |
| `alloc_products` | | 产品分体检 |
| `alloc_stores` | | 店铺经营水平体检 |
| `alloc_plan` | 危 | 产品分配方案。`-p from_sheet=1` 点名分配(产品分配表);`-p from_csv=<店铺,ASIN 清单>` 定向清单只落占用、不写上架表(先 `--dry-run`;不过闸一次报全、整批拒绝);`-p pool_csv=<ASIN 清单> -p quota_csv=<店铺,配额>` 限定池 + 覆盖配额,**只出预览**(标准选品流程用) |
| `alloc_push` | 危 | 已落占用 → 追加进飞书上架表 A/B 两列(分配链与上架链的接口) |
| `alloc_backfill` | 危 一 | 存量在线商品 → 占用台账 |
| `claim_audit` | | 占用台账对账:已落的占用现在还站得住吗 |
| `store_release` | 危 | 释放占用(整店 / 点名品牌 / 点名 ASIN) |

### 6.9 KPI 日报

| 工作流 | | 做什么 |
|---|---|---|
| `daily_report` | 调 | 店铺日报:KPI 指标 + 影刀店铺状态 + 看板两页 + 真发日报。`-p yingdao=0` / `-p push=0` 可关;影刀没跑成时摘要点名卡在哪一类(没开/未登录/被拒/跑挂/没写出…)并带 taskId |
| `yingdao_probe` | | 影刀本地任务接口体检,**默认只读**:发现文件、探活、版本、登录与账号等级、模式与队列、应用类型核对,最后给"能不能提交"的结论(令牌不打印)。`-p run=1` 走日报同一条路径真提交一次(扣一次额度) |
| `store_watch` | 调 | 店铺事件账本(`ops.store_events`)的**唯一推送出口**:每小时扫未推送高危 → 一轮一条飞书 → 标已推;顺带比对治理配置快照。`-p seed=1` 首次上线吞存量,`-p hours` / `-p limit` 调窗口与单轮上限 |
| `kpi_history_import` | 一 | 旧「店铺KPI」飞书历史 → `ops.store_kpi_daily` |

### 6.10 基础设施

| 工作流 | | 做什么 |
|---|---|---|
| `feed_poll` | 调 | 全局 feed 轮询(所有 feed 操作共用)+ 五个业务表反哺器(链间并发,同表串行) |
| `backup` | 调 | `pg_dump -Fc` 先写 `.part` → `pg_restore --list` 校验 → 原子换名;保留期清理只碰自家命名 |
| `db_init` | | 执行 `refdata/schema.sql` 建五 schema(幂等)+ 只读角色 |
| `init_data_root` | | 初始化 `<DATA_ROOT>` 目录结构与 `.env` 模板(幂等) |
| `ping_stores` | | 端到端验收:读凭证表 → 每店经代理调只读端点 → 汇总 |
| `egress_preview` | | **只读**预览:每家店会走代理 / 直连 / 还是因代理半配被拦;点名「本次改动新增进名单」与「启用从未勾过」的店(出口规则改动的配套闸,见 plan.md 2026-10-21) |
| `launchd_install` | 危 | 生成高频链的 launchd plist(装完就是真调度) |
| `skill_export` | | 生成智能体定时任务的技能包(从调度表渲染) |
| `cleanup_history_import` | 一 | 旧问题商品三笔历史入库 |

### 6.11 eBay 扩展(建设中)

设计与进度见 `docs/ebay_design.md`,操作步骤见 `docs/ebay_runbook.md`。eBay 的表和代码全部新建,**对上面各域的代码只调用、不修改**;本域工作流全部手动跑,不在调度里。环境看 `EBAY_ENV`(留空 = 生产,`sandbox` = 沙箱)。

| 工作流 | | 做什么 |
|---|---|---|
| `ebay_authorize` | 危 | 给一个 eBay 卖家账号授权:先取授权链接,人工在浏览器同意后交回授权码,长期令牌落库 |
| `ebay_account_health` | | 账号巡检:探活(授权是否已被撤销)、长期令牌到期预警、采样权限与额度 |
| `ebay_bootstrap_account` | 危 | 给一个账号开通上架要用的东西:开通业务政策 → 付款 / 退货 / 物流三份政策(国内免运费)→ 发货仓位 → 编号写进账号户口。**每一项先查后建,可重入**;已有同名但条款不同的不改也不采用,报出差在哪。条款(处理时效、物流服务、退货、发货地)全是必填参数,没有默认值。`--dry-run` 只读 eBay,打印将发出的请求体 |
| `ebay_taxonomy_sync` | | 同步 eBay 类目树(版本变了才重拉)与点名类目的属性要求到本地库;残缺的树拒绝写入 |
| `ebay_catmap_suggest` | | 亚马逊类目 → eBay 叶子类目的建议:本地类目树词面检索(生产环境另并 eBay 类目建议接口)取候选,**一个节点调一次 LLM**,过两道机器闸(在候选集里、是当前树叶子)后写建议表;**只写建议,永不写放行**。缺省处理有货且没有已放行映射的节点,按可上架商品数排序输出。**九个亚马逊根类目不上 eBay**(Kindle Store、Audible Books & Originals、Apps & Games、Gift Cards、Amazon Renewed、Books、Software、Movies & TV、CDs & Vinyl;所有者 2026-12-11),挂在它们下面的节点不出建议、不占 `limit` |
| `ebay_catmap_promote` | 危 | 人工逐条点名放行类目映射(`-p nodes=` 必填,`-p as=高\|中\|低` 缺省中,`-p category=` 只配单个节点);逐条点名的放行入口(批量放行见下一行)。上架只认「已放行 + 高 + 目标仍是当前树叶子」;根类目不上 eBay 的节点点了名也不放行 |
| `ebay_catmap_promote_file` | 危 | 把**所有者认可的全量类目映射文件**(`docs/ebay_catmap_full.tsv`,2026-12-15 认可)整份装进放行表。上架只读放行表,不装进去每个产品都会被拦在「类目没有映射」。文件里有 eBay 类目的 15,765 行不论原标高 / 中 / 低都按可上架写入(所有者:「中和低也算数」),原来标的档另存。**只认那一版内容**:数据段哈希钉在 `registry/ebay.py`,对不上整轮拒跑,没有换文件的参数。逐条过闸,过不了的不装并点名:根类目不上 eBay、目标类目不在当前类目树里或不是叶子、类目改了名或挪了位置(看过新旧对照后 `-p path_changed=1` 才装)。库里已有人工点名放行的不同结果一律保留,按文件覆盖只能 `-p nodes=<节点> -p overwrite=1`。文件里超过两成的目标类目在树上找不到 → 整轮不写(多半是树不对;按文件每一行算,点名的小批量不受它管)。参数名敲错直接报错(敲错的 `nodes` 若被当成没给就是整份文件)。`--dry-run` 不写库,只多写一个本地明细文件。不调 eBay、不调 LLM;装进哪个环境看 `EBAY_ENV`;重跑安全(已在位的不动) |
| `ebay_list_new` | 危 | eBay 上架。**入口是飞书「eBay 上架表」**(与沃尔玛上架表同一套做法:「店铺」「ASIN」两列人填,列按表头名定位),不自动选品。**开头先推采集**(像沃尔玛上架那样:本轮要看的产品里 12 小时内没采过的,推批次、插队、等它采完、按批摄取;`-p gap_wait=分钟` 缺省 20,`0` 只推不等;推不上或等不到不阻塞上架)。然后每个账号按表上的先后:续跑上轮没走完的行 → 还没上过的行逐条过闸(产品在库且审核通过、类目映射、品牌归属、亚马逊数据新不新、货源能不能卖、定制品、定价、类目属性;**清单只定范围,不免任何闸**)→ **占一条发一条**(登记行、品牌、UPC 先落库,再调建商品 / 建报价 / 发布,每步调用前先落流水)→ 把 SKU、类目、价格、数量、是否上架、eBay 编号、上架日期、未上架理由回写表格。**表只定「上什么」,上没上以库里的登记簿为准**:已上的不会重复上,回写列被人改了下一轮按库里的写回去。`-p account=` 只跑一个账号的行,`-p limit=N` 每账号本轮最多提交 N 条。结果不明的提交**不重发**(表上写 Unknown),留给 `ebay_reconcile`;账号级问题只停那一个账号并在首行点名。`--dry-run` 不写库、不调 eBay、不写表、不新调 LLM |
| `ebay_reconcile` | 危 | eBay 对账:把结果不明的提交逐条去 eBay 反查,落「已达(收编)/ 未达(隔几秒确认两次,下轮上架重走这一步)/ 读不到(无结论,不补交)」;只读 eBay,不补交。`ebay_sync` 改价改库存留下的未落定记录不反查,直接记「未确认」(下一轮同步照目标值再发)。收尾按登记簿回写「eBay 上架表」(Unknown 变 Yes 或清掉)。`--dry-run` 只查不落定、不写表 |
| `ebay_sync` | 危 | eBay 价格库存同步(**手动跑,不在调度表里**)。管每个账号登记簿里已发布的刊登(不看上架表)。**开头先推采集**(与上架同一套,`-p gap_wait=`)。逐条按亚马逊最近一次观测算目标值:货源能卖 → 数量 5,不能卖或审核被否决 → **0(清零,不下架、不删除)**,有货了再回补成 5;价格按定价表倍率重算,算不出来就不动价格。**观测超过 48 小时、没采到、最近一次采集没成功、或看不出有没有货的,整条不动并点名**(读不到不是无货,清零要有正面证据)。只发有变化的(价格差不足 1 分不发),一批最多 25 条走批量改价改库存接口:先落流水、逐条读 eBay 的结果、eBay 确认的才更新登记簿。被拒的点名,**不换接口、不拆批、不当场重试**;结果不明的记「未确认」、**不需要对账**(接口设的是绝对值),下一轮照目标值再发。每条刊登最近 24 小时发满 200 次(官方上限 250 次/天)就不发并点名。收尾回写上架表的「eBay价格」「eBay数量」「最近同步时间」。`-p account=`、`-p limit=N`(每账号本轮最多发几条,清零优先)、`-p batch=N`(一次请求带几条,1~25)。`--dry-run` 不写库、不调 eBay、不写表、不推采集,报将改价 / 将清零 / 将回补 / 没动各几条并带样例 |

---

## 七、调度

**时间、命令、参数的唯一出处是 `registry/schedule.py` 的 `JOBS`。**
文档里不再抄第二份 —— 同一张表写两处必然漂,而漂了没有任何东西会报错。

两个 runner,按频率分工:

### 电脑 launchd(高频,4 条)

写死在电脑上最稳,不依赖任何智能体在不在线。装载:`cli.py launchd_install`。

| 任务 | 时间 | 跑什么 |
|---|---|---|
| `feed_poll` | 每小时 :00/:30 | `feed_poll` |
| `order_chain` | 每小时 :20 | `order_sync` → `order_audit` → `returns_sync` |
| `store_watch` | 每小时 :45 | `store_watch`(店铺高危事件扫描 → 飞书 → 标已推;顺带比对治理配置快照。**首次上线先手动 `-p seed=1`**) |
| `product_ingest` | 每小时 :50 | `product_ingest`(全局增量泵:本地产品中心 ↔ 采集器对齐;各链已按批自取,这条管其余一切增量) |

### 智能体定时任务(每日/每周,10 条)

改时间不用改代码、不用 `launchctl unload/load`,而且每次执行有个**能读日志、
能当场判断要不要重跑的东西**在旁边。提示词由 `cli.py skill_export` 从调度表渲染到
`skills/walmart-schedule/`(进 git,**生成物不要手改**)。

| 任务 | 时间(台北) | 跑什么 |
|---|---|---|
| `backup` | 每天 02:00 | `backup` |
| `item_id_sync` | 每天 05:00 | `item_id_sync`(有缺口的店各拿一份 ITEM 报表补 item_id;首轮手动 `-p all=1`) |
| `daily_report` | 每天 06:40 | `catalog_sync` → `daily_report`(产品三列取今早现状,不再差一天) |
| `order_daily` | 每天 07:30 | `perf_problems` → `order_asin_normalize` |
| `product_chain` | 每天 13:00 | `catalog_sync` → `sources_backfill` → `product_refresh`(wait=1,采完就地按批摄取)→ `product_audit`(mode=online + stages=L0,在架行重过 L0:approved/pending/未审都扫,只排 rejected)→ `maintenance_scan` → `problem_scan` → `maintenance` → `problem_product_cleanup`(建议期在前、执行期在后,2026-08-24) |
| `blacklist` | 每天 15:00 | `risk_sync` → `blacklist_push` |
| `product_clear` | 每天 15:00 | `product_clear` |
| `audit_sheet` | 每天 18:10 | `product_audit -p from_sheet=1` |
| `list_new` | 每天 20:00 | `list_new` |
| `settlement` | 每周三 08:00 | `settlement_sync` |

### 当天的次序是硬约束

```
product_chain 13:00 → blacklist 15:00 → audit_sheet 18:10 → list_new 20:00
```

谁提前谁就是拿昨天的数据做今天的判断,而且**不报错**。链内的依赖同理:
`catalog_sync` 没跑成,后面的判据就是拿隔夜现值去比,会对已下架 SKU 建议改价改库存。

### 两条铁规

**同一条链绝不许两个 runner 都挂。** 撞上了后到的那次拿不到锁直接退 3 空跑一轮,
而且看起来一切正常。`tests/test_launchd.py` 钉住这条。

**调度里永不出现 `--dry-run`。** 写进去的后果是那条链每天空转而且报成功。

---

## 八、部署

### 首次

```bash
uv pip install -e . --group dev
python cli.py init_data_root            # 建 <DATA_ROOT> + .env 模板(chmod 600)
vi ~/walmart_data/.env                  # 填飞书凭据、代理、DSN 等(密钥永不进 git)
createdb walmart_data                   # PostgreSQL 17
python cli.py db_init                   # 五 schema + 只读角色(幂等)
# 飞书建「店铺凭证表」,app_token/table_id 填进 .env(字段名见 registry/resources.py)
python cli.py egress_preview            # 只读:先看清谁走代理、谁直连、谁被拦
python cli.py ping_stores               # 每店经代理连通沃尔玛 = 地基就绪
```

### 挂调度

```bash
python cli.py launchd_install --dry-run   # 先看要生成什么
python cli.py launchd_install             # 写 plist(还没生效)
launchctl load -w ~/Library/LaunchAgents/com.walmartapi.<任务名>.plist
launchctl list | grep com.walmartapi      # 回读校验

python cli.py skill_export                # 生成智能体那 9 条的提示词
cat skills/walmart-schedule/REGISTER.md   # 整篇交给智能体去注册
```

⚠ 装完**等到下一个整点看 `<DATA_ROOT>/logs/launchd/*.log`**:装上了不等于跑得起来,
解释器路径错、venv 被删这类问题只出现在那里,`logs/<工作流>.log` 里一个字都没有。

### PG 配置

`db.pg_conn()` 是一次 `psycopg.connect`(不用连接池),**审核的每个 worker 独占一条
连接**。默认 128 worker 需要 129 条,而 PostgreSQL 的 `max_connections` 缺省是 100
—— 工作流会自动按余量往下钳并在摘要里说明。要跑满就调大 `max_connections`
(改 `postgresql.conf` 后重启),不是调 `-p workers=`。

---

## 九、出问题看哪里

**先看 `ops.runs`。** 每次运行都有一行:谁触发的、跑了多久、成没成、摘要全文。
"昨天那次到底跑没跑"看这张表,不要靠回忆。

```sql
SELECT started_at, workflow, status, operator,
       finished_at - started_at AS took, left(summary, 200)
FROM ops.runs ORDER BY started_at DESC LIMIT 20;
```

**日志**一个工作流一份。目录问代码要,别写死:

```bash
tail -n 60 "$(python -c 'from registry import paths; print(paths.logs_dir())')/<工作流名>.log"
```

### 按症状查

| 症状 | 先看哪里 |
|---|---|
| 某个 ASIN 为什么被拒 | `python cli.py audit_why -p asins=B0XXXXXXXX` |
| 变体没成组 / 维度没发出去 | `python cli.py variant_probe -p asins=…` |
| feed 提交了没结果 | `ops.feed_log` 找 `submitted` 行 → `ops.feed_items` 看 SKU 级结果 → `ops.feed_item_errors` 看报错码 |
| 上架表某行一直空着 | H 列(具体内容)的原因 → `ops.dispositions` / `catalog.products.audit_status` |
| 某商品当初为什么被删 | `catalog.product_events` 按 SKU 查时间线 |
| 采集为什么没数据 | `ops.scrape_batches`(批次状态)+ `ops.scrape_failures`(逐 ASIN 真实 `error_type`) |
| 黑名单表格没更新 | 闸门读 PG 已经生效了;表格投影跑 `cli.py blacklist_push -p probe=1` 体检 |
| 撞限流 / 变慢 | `ops.rate_events`(稀缺桶跨进程限速状态);摘要里的 LLM 退避计数只有 `http_429` 才叫撞限流 |

### 三个"长得像正常"的故障

这三种坏法不会报错,必须知道它们的样子:

1. **feed `pending` 堵死。** 那批 SKU 每轮都报「在途防重跳过 N」而 N 不变 ——
   看着像正常防重,实际是再也发不出去了。识别信号与处置见 `docs/feed_closure_audit.md` §三.1。
2. **调度时区弄反。** 每天准时在错的时间跑,不报错、通知照发。
   台北 02:00 / 06:40 / 07:30 对应 UTC **前一天**。技能包里两列 cron 都算好了。
3. **参数名打错被吞。** `-p stores=A085` 会跑全部店而不报错(见 §三)。

---

## 十、开发约定

- **入口唯一**:所有执行走 `python cli.py <workflow> [参数]`。
- **workflow 形态**:只暴露 `run(params) -> 结果摘要`,不含 argparse,
  不自行处理调度/通知/锁。docstring 第一行写清它干什么(技能包会取这一行)。
- **数据库连接唯一入口** `registry/db.py`,禁止自行 `psycopg.connect` / `sqlite3.connect`。
- **新增 services 积木前先通读 `services/` 确认无重复**;每个函数 docstring
  第一行写清"输入什么 → 输出什么"。
- **飞书字段名只准引用 registry 中的常量**,不准在代码里写字段名字符串字面量
  —— 表格按表头索引,表头改名会静默弄坏所有硬编码引用。
- **写完/改完一个 workflow,同步更新对应文档**(动了表就更新 `docs/db_schema.md`)。
- **密钥永远不进 git**:真密钥全在 `<DATA_ROOT>/.env`(chmod 600),仓库里只出现变量名。

### 同一目的多种方法的取舍

| 情形 | 做法 |
|---|---|
| 能力不同的两个端点(单品 PUT vs 批量 feed) | 两个显式函数,由 services 层显式 `if` 路由。**严禁"试 A 失败自动落 B"式隐式降级** |
| 真兜底(外部 API 自身缺口) | 藏在同一个函数内;**触发必须记日志计数**;触发条件明确而非 catch-all |
| 写操作失败 | 只走 `ops.feed_log` 反查三态 → 确认未达 → **同一方法**补交。换方法重试 = 重复提交制造机 |

口诀:**兜底是补偿外部世界的缺陷,不是补偿自己的不确定。**

### 测试

```bash
python -m pytest -q          # 全量必须全绿(总数见文首:计数**已同步**,非守门)
```

测试钉的不是覆盖率,是**"错了也不报错"的那些接缝**:参数掉了那一段白跑、
两处词表错配导致"审过了但一行也上不去"、计数只加不看导致摘要里永远看不见、
生成物与调度表脱节。加用例时优先钉这类,而不是给纯函数补样例。

---

## 十一、文档索引

### 当前有效

| 文档 | 内容 |
|---|---|
| `CLAUDE.md` | 铁律 + 安全纪律 + 工程规范(**AI 开工必读**) |
| `docs/db_schema.md` | 五 schema 设计与 DDL 说明 |
| `docs/api_blueprint.md` | 沃尔玛端点 / 配额 / 分页模型 / feed schema 定稿(**写调用代码前必查**) |
| `docs/feishu_tables.md` | 飞书表格清单、字段约定、读写规范 |
| `docs/schedule_plan.md` | 调度为什么这么排(时间表本身在 `registry/schedule.py`) |
| `docs/category_mapping.md` | 类目映射链九条工作流的唯一文档 |
| `docs/allocation_plan.md` | 店铺占用与产品分配子计划 |
| `docs/listing_plan.md` | 上架子计划:闸门链、载荷构造、变体 |
| `docs/audit_pipeline.md` | **审核链逐层详细步骤**(L0→L4 每条规则做什么、判据在哪张表、判不了怎么办) |
| `docs/audit_migration_plan.md` | 审核链设计与分批 |
| `docs/audit_batch_c_decisions.md` | 审核 LLM 层裁决与 L1 候选面实证结论 |
| `docs/feed_closure_audit.md` | feed 闭环审计:六提交点 × 三台账 × 五反哺器 |
| `docs/scraper_migration_brief.md` | 采集服务对接约定;采集失败三档语义 |
| `docs/backlog.md` | 未完成工作总账 |
| `docs/frontend_brief.md` | 前端设计交办单(整篇发给设计侧;含库对象、状态枚举、必须区分的三组语义) |
| `skills/walmart-schedule/` | 智能体定时任务技能包(**生成物**,改调度表后重新生成) |

### 过程档案(留档,不当任务派活)

| 文档 | 内容 |
|---|---|
| `docs/plan.md` | 迁移总计划与逐条进度记录 |
| `docs/production_cutover.md` | 走进生产那一役的定稿与验收记录 |
| `docs/legacy_schedules.md` | 旧调度权威清单(停旧依据) |
| `docs/legacy_reference.md` / `docs/legacy_survey.md` | 迁移期的来源系统摸底,记的是必须保留的行为与踩过的坑 |
