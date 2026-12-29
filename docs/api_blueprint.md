# api 层总蓝图 — 全量端点调研与设计

> 目的:把旧仓库**所有**工作流用到的沃尔玛接口一次摸清,交叉出完整的 api 层设计。
> 以后开发任何工作流,都是"拿参数调 api 层现成函数",不再改造 api 层。
> 证据来源:①旧仓库 19 路并行代码通读(每条结论带 文件:行号,旧仓库 commit d5237fb);
> ②独立 grep 全仓完备性审计;③developer.walmart.com 官方文档核验(2026-08-05);
> ④官方限速表 refdata/walmart_rate_limits.tsv(2026-04-15 抓取)。
> 详细模块级证据见 docs/legacy_survey.md;本文件是 api 层视角的汇总与设计定稿。

## 1. 全量端点清单(旧系统真实调用过的全部 30 个)

按新 api 层文件归属排列。"调用方式"标注旧系统是否已走公共层(safe_* 系),
决定迁移时自愈能力是白得的还是要新补的。

| # | 端点 | 归属 | 旧系统用途 | 调用方式 | 使用模块 |
|---|---|---|---|---|---|
| 1 | POST /v3/token | _client | 认证(全部前置) | 公共层 | 全部 |
| 2 | GET /v3/items | items | 商品列表/按状态筛选 | safe_get_ex | 7 个模块 |
| 3 | GET /v3/items/{sku} | items | 单品查询(catalog_sync 报表兜底 / 上架核对;「截断补漏」2026-09-08 撤销) | safe_get_ex | catalog_sync, auto_listing |
| 4 | GET /v3/items/count | items | 按状态统计商品数 | safe_get | 店铺日报 |
| 5 | GET /v3/items/walmart/search | items | 全站目录搜索(DEFAULT/SPEC 双格式) | safe_get_ex | 4 个模块 |
| 6 | POST /v3/items/catalog/search | items | 本店目录精确查询 | safe_post_ex | 产品查询 |
| 7 | POST /v3/items/spec | items | 拉 PT 上架模板(≤20 PT/次) | safe_post_ex | auto_listing |
| 8 | POST /v3/feeds?feedType=MP_ITEM | feeds | 新品上架 | safe_post_ex | auto_listing |
| 9 | POST /v3/feeds?feedType=MP_ITEM_MATCH | feeds | 跟卖 + **改码**(v5,2026-09-07 升版;v4.2 退役) | safe_post_ex | match_listing / sku_migrate |
| 10 | POST /v3/feeds?feedType=MP_MAINTENANCE | feeds | 改标题/属性/endDate / **改 SKU**(SkuUpdate=Yes,按 Product ID 匹配) | safe_post_ex | 5 个模块 |
| 11 | POST /v3/feeds?feedType=DELETE_ITEM | feeds | **永久删除**(最高危) | **裸 httpx×3 处** | 批量下架/问题清理 |
| 12 | POST /v3/feeds?feedType=RETIRE_ITEM | feeds | 可恢复下架 | 混合 | 问题清理/auto_listing |
| 13 | POST /v3/feeds?feedType=PRICE_AND_PROMOTION | feeds | 批量改价(三件套共享 10/hour) | safe_post_ex | auto_listing |
| 14 | POST /v3/feeds?feedType=price | feeds | 批量改价(旧版) | safe_post_ex | 商品维护 |
| 15 | POST /v3/feeds?feedType=inventory | feeds | 批量改库存 | safe_post_ex | 2 个模块 |
| 16 | GET /v3/feeds | feeds | feed 列表(提交防重反查/轮询) | safe_get_ex | 2 个模块 |
| 17 | GET /v3/feeds/{feedId} | feeds | feed 状态+逐 SKU 明细 | safe_get_ex | 9 个模块 |
| 18 | GET /v3/feeds/{feedId}/errorReport | feeds | 失败明细 CSV(**二进制**) | 裸 httpx | auto_listing |
| 19 | PUT /v3/price | prices | 单品改价(同步快路径) | safe_put_ex | 3 个模块 |
| 20 | PUT /v3/inventory | inventory | 单品改库存(同步快路径) | safe_put_ex | 4 个模块 |
| 21 | GET /v3/inventories | inventory | 全店库存分页(bulk) | safe_get_ex | sync_online_products |
| 22 | GET /v3/inventories/{sku} | inventory | 单品库存(bulk 漏数据兜底,**全节点合计**) | safe_get_ex | sync_online_products |
| 23 | GET /v3/orders | orders | 订单增量拉取/销量统计 | **裸 httpx(async)** | 订单审核/店铺日报 |
| 24 | GET /v3/returns | returns | 售后单全量拉取 | safe_get_ex | 售后同步 |
| 25 | GET /v3/report/payment/statement | reports | 结算摘要/店铺状态/sellerId(响应形状与「回款」口径见 §3.3) | 混合(裸×1) | 3 个模块 |
| 26 | GET /v3/report/reconreport/availableReconFiles | reports | 可下载对账账期列表 | 混合 | 2 个模块 |
| 27 | GET /v3/report/reconreport/reconFileJson | reports | 对账明细 JSON | 混合 | 2 个模块 |
| 28 | GET /v3/insights/performance/{8 项}/summary | insights | 绩效比率(8 端点) | safe_get_ex | 店铺日报 |
| 29 | GET /v3/insights/performance/{8 项}/report | insights | 问题订单明细 **xlsx 二进制** | 裸 httpx | 店铺日报 |
| 30 | GET /v3/settings/partnerprofile | settings | Partner ID(**无自建仓时**的上架 shipNode) | safe_get_ex | auto_listing |
| 31 | GET /v3/orders/{purchaseOrderId} | orders | 单单详情:**下单时间的真相来源**(新单首见查;没被详情核对过的存量行每轮查直到定稿;定稿后不再查。2026-09-02 新增,旧系统未用;探针 4 实证 550 单详情全对) | safe_get_ex | order_sync |
| 32 | PUT /v3/inventories/{sku} | inventory | **按发货节点**改库存(shipNode 在 body、**部分成功语义**) | safe_put_ex | maintenance(受管仓的店,多仓批次 2) |
| 33 | GET /v3/settings/shipping/shipnodes | settings | 该店发货节点列表(校验「维护仓库」填的 FC ID) | safe_get_ex | maintenance/listing(多仓批次 1) |
| 34 | POST /v3/reports/reportRequests | reports | On-request 报表创建(ITEM 报表=数字 itemId 唯一批量来源,2026-08-05 实证;LISTING_QUALITY v1 = 每个在架款 30 天浏览量,`snapshotDate` 可要两年以内任何一天的、当天的不给,2026-12-24 照官方页写;2026-W53 第一次真跑:一家店第一份拿到了,等够本地桶估的间隔去建第二份被 429;reportType/reportVersion 走 query;body 带 dataStartTime/dataEndTime 近 365 天 —— **不带日期只回 1 行**,2026-09-07 22:05 实证;**每店每类型每小时一次**(估的,W53 没有证实,见 §3),POST 不自动重试) | safe_post_ex(max_retries=0) | item_id_sync / traffic_sync |
| 35 | GET /v3/reports/reportRequests | reports | 报表请求列表(**轮询走这条**;官方表 200/min 但生产实见小时级桶,与单查共用 18/hour;nextCursor 是完整 query 串**直接拼 URL**;requestStatus / src 过滤;只能查 30 天) | safe_get_ex(逐页生成器,找到即停) | item_id_sync / traffic_sync |
| 36 | GET /v3/reports/reportRequests/{requestId} | reports | 单个请求状态(20/hour,与列表共用 reports.query 桶,只作列表找不到时的兜底) | safe_get_ex | item_id_sync / traffic_sync |
| 37 | GET /v3/reports/downloadReport | reports | 预签名下载地址 + 时效(20/hour) | safe_get_ex + download_bytes | item_id_sync / traffic_sync |
| 38 | POST /v3/settings/shipping/shipnodes | settings | **建仓**(新建自发货 PHYSICAL 节点;body `{shipNodeHeader:{version:'1.2'}, shipNode:[…]}`,必填 shipNodeName/status/timeZone/postalAddress/≥1 shipping method;响应数组带生成的 `shipNode`。2026-10-24 所有者定稿由预留转正:人给信息、人手动执行,永不进调度;**不自动重试**,三种结局三种信号(200 成功 / 4xx 确认未达 / None·5xx·200 读不出 = 不明,留台账 pending 反查)) | safe_post_ex(max_retries=0) | node_create |
| 39 | GET /v3/settings/shipping/carriers | settings | 该店可用承运方法(`carrierMethodName/Type`),建仓前校验 `-p carrier=` 填的认不认;不缓存 | safe_get_ex | node_create |

**预留(旧系统文档记载/规划但未实现,新 api 层留接口位):**
~~POST /v3/settings/shipping/shipnodes(建仓,人工 runbook,不自动化)~~(2026-10-24 转正为 #38,见上)、
POST /v3/returns/{returnOrderId}/refund(售后退款,旧系统人工执行)、
GET /v3/insights/items/unpublished/items|counts(被下架商品清单,清理工作流可换用)、
GET /v3/insights/items/buybox 类(旧系统承认缺失)、DELETE /v3/items/{sku}(单品 retire,全仓未用过)、
GET /v3/items/taxonomy、GET /v3/token/detail(ping_stores 已用)。

**⚠ 单仓假设(2026-08-24 由无意识默认转为有意识决策)。** 此前 inventory 域的
函数面 `(store, sku, qty)` 把 `(店铺, SKU)` 当成库存的完整主键,而沃尔玛的库存
主键是 `(店铺, SKU, 发货节点)`。这不是当初权衡过的取舍——本仓决策留痕密度极高
而此事零留痕,分节点端点连"预留"都没进(现已补上)。它成立的业务依据是
`api/settings.py:30-31` 记的那句:当时全部卖家"无实体仓 → 每店一个 Virtual
Node",一店一节点。**该依据正在失效**(所有者 2026-08-24 起自建第二个自发货仓),
改造范围/批次/官方端点形状全部定稿在 `docs/multi_node_plan.md`。
读侧已于批次 0 统一为"全节点合计"(#22 换端点);写侧已于批次 2 切换
(#32 分节点 PUT + MP_INVENTORY feed,按「维护仓库」显式路由,未配置的店
逐字节维持 legacy 单仓路径)。

**明确不做:** Walmart Affiliate API(非 marketplace 域,需独立资质)、
marketplacelearn.walmart.com 政策页爬虫(类目映射 pipeline 归档不迁移)、
影刀 RPA 抓前台页(保持原样,只改数据落点)。

> 政策页爬虫这条**继续不做**(2026-09-01,出处 `docs/policy_sync.md` §十):
> 政策表如今是 L3 判定与归类 join 的权威源、必须可同步,但**来源不是爬虫** ——
> html.parser 抓回来的是拍平纯文本,标题/列表/表格结构全丢。定稿改为 skill
> `.claude/skills/policy-refresh/` 派子代理逐页忠实转录进
> `refdata/policy_pages/en|zh/`,工作流 `policy_sync` 读转录件入库
> (`git diff` 即政策变更审计记录)。**仓内不实现政策页爬虫**,`api/` 层不新增
> 任何 marketplacelearn 端点。

## 2. 工作流 × 端点矩阵

计划中的每条工作流(docs/plan.md Phase 2)开工前,先查此表确认 api 层函数已就绪。

| workflow | 用到的端点(上表编号) | 备注 |
|---|---|---|
| 1 product_query | 5(DEFAULT+SPEC), 6 | 全只读,零状态 |
| 2 returns_sync | 24 | 支持真增量,时间窗成对下发(§4.3 实证;原记"不支持时间过滤"已于 2026-08-14 勘误) |
| 3 daily_report | 23, 25, 26, 27, 28 | 29(xlsx 二进制)已分给 perf_problems;商品三列改读 catalog.walmart_items(靠链上前置的 catalog_sync),不再自己调 4/2 |
| 4 order_sync | 23, 31 | 窗口全量重拉(缺省 days=45,不走 lastModifiedStartDate 增量,故无 179d 坑);order_audit 只读 PG/采集器,零沃尔玛调用 |
| 5 upc_sync | 无沃尔玛调用 | 号源由运营填「UPC池」表,注入/回写只走飞书 + catalog.upc_pool;计划中的 items.search 查重未实现(UPC 造号已定案不做) |
| 6 maintenance | 10, 14, 15, 19, 20, 17, (32, 33) | 同步/feed 双路由是 services 层职责;配了「维护仓库」的店走 32 + MP_INVENTORY feed(多仓批次 2) |
| 7 product_clear | 11, 12, 17 | 消费飞书「停用/删除表」:停用/下架→RETIRE_ITEM,删除或 C 列留空→DELETE_ITEM;防重走 ops.feed_log |
| 8 problem_product_cleanup | 10, 11, 12, 17 | 反补(MP_MAINTENANCE)+删除+停用;定性决策拆在 problem_scan(零沃尔玛调用),删除是否生效靠 catalog_sync 的 2 观测,本工作流不调 2/25 |
| 9 catalog_sync | 2(fast 动态切片), 3(ITEM 报表兜底单查), 21, 22 | sync_online_products 的接口面;itemId 回填 2026-09-07 归 item_id_sync(#34–#37) |
| traffic_sync | 34, 35, 36, 37 | 每个在架款近 60 天的浏览量(LISTING_QUALITY,每店两份,先要远的那份);不进调度表,`store_review` 每周跑之前手动跑一次。与 item_id_sync 共用 `services/item_reports.fetch` 和创建额度 |
| 10 list_new | 8, 30, 16, (33) | 主链只发 MP_ITEM(+ partnerprofile;反查/延后结算用 GET /v3/feeds);上架仓 FC ID 走 33 校验(未配置店仍用 30,多仓批次 3);跟卖的 9 与 5(SPEC) 在 match_listing;7 未用(spec 读本地 <DATA_ROOT>/specs),18 不可用(见 §5.3) |
| 11 sku_migrate | **9**(改码通道 MP_ITEM_MATCH,2026-09-06 定案;此前是 10 形态 A / 8 形态 B,两条都已作废),**3**(影子候选逐条单查),16 由 api/feeds 内部反查三态时用 | **存量改码**(SKU 改造批次 3,手动、永不进调度):载荷 `{Orderable:{sku 新码, productIdentifiers, SkuUpdate:'Yes'}}`,feedType 的唯一出生地是 `workflows/sku_migrate.FEED_TYPE`。**本工作流自己不调 17**:回执由 `feed_poll` 统一轮询落 `ops.feed_items`,改码只读那张台账(而且回执**不入病历、不反哺黑名单**);定案靠 2(catalog_sync)的观测,回执成功单独不定案。形态若改判为 B(MP_ITEM 全量),须先让 `mp_conform` 放行 SkuUpdate(否则被静默剔掉 ⇒ 每一行都双挂),且吃的是 list_new 的 MP_ITEM 桶。**3(GET /v3/items/{sku},补漏单查)2026-09-08 加**:只对「**影子候选**」逐条查 —— 新码在架 ∧ 旧码没缺席 ∧ **两码 wpid 相同**的那些行(判词 (a′),docs/sku_plan.md §9.15),**上限 = 该店 pending∪double 里的同 wpid 双挂行数**(A131吕灿荣 是 41 条),吃 `items.get` 桶(900/min);404 ⇒ 定案 confirmed、200 ⇒ 仍 double,抛异常/取不到凭证一律 fail-closed 判 double 并点名。dry-run 照样查(只读) |
| node_create | 33, 39, 38 | 先 33 按仓名查重(同名不发)→ 填了承运商再 39 校验 → 台账 pending → 38;手动、永不进调度(多仓 2026-10-24 节) |
| backup | 无沃尔玛调用 | — |

## 3. 配额表(三源对照,官方已核验)

三个来源:**官方现值**(developer.walmart.com/us-marketplace/docs/rate-limiting,2026-08-05 逐条核验)、
**tsv**(refdata/walmart_rate_limits.tsv,2026-04-15)、**旧代码认知**(rate_limiter.py 登记值/注释/README)。
官方限流按 **seller(店铺)级**分配(token bucket 算法,429 超限/413 超大小);
官方旧文档入口已迁移,tsv 表头注释同步更新。

### 3.1 读端点

| 端点 | 官方现值(2026-08-05) | vs tsv/旧代码 | 定稿(写进 api 层令牌桶) |
|---|---|---|---|
| GET /v3/items | 300/min;带 query 参数 60/min;**limit 上限 1000(默认 20)**;offset ≤10000;cursor 全程不变、2 分钟过期→400 | 一致;limit=1000 生产实证被官方背书 | 带参 55/min(页间 1.1s 沿用) |
| GET /v3/items/{id} | 900/min(带参 60/min) | 一致 | 800/min,报表兜底单查 ≤8 并发(已知 SKU 补截断的用法 2026-09-08 撤销) |
| GET /v3/items/count | 200/min(与 taxonomy 共享);status 枚举 PUBLISHED/UNPUBLISHED/SYSTEM_PROBLEM/IN_PROGRESS/ALL(**无 STAGE**) | 一致 | 180/min 共享桶 |
| GET /v3/items/walmart/search | 200/min;**SPEC 格式另有 1000/day**(新发现);DEFAULT 最多返回 40 条(旧记 20 过时);只返回 published 商品;asin 参数仅 SPEC | tsv 原缺 1000/day,本次已补 | 180/min 桶 + SPEC 每日计数器 |
| POST /v3/items/catalog/search | 200/min(与 associations 共享);⚠官方 schema 声明可选字段 itemId,**线上实测不返回**(2026-08-05 两店 195/195 含 PUBLISHED 全无;数字 itemId 唯一可靠来源=Item Search DEFAULT) | 一致 | 与 walmart/search 分桶,180/min |
| POST /v3/items/spec | 限流表 10/min,但 Get Spec 指南写 **3 TPM/seller**(官方自相矛盾) | 旧代码 3/60s 恰与指南一致 | **3/min(保守)** |
| GET /v3/feeds 与 /{feedId} | 5000/min 共享;列表 limit≤50;明细 includeDetails 时 limit 官方两页矛盾(参考页 ≤50/指南页 1000) | 一致 | 3000/min 共享桶;明细 limit=50(保守) |
| GET /v3/feeds/{id}/errorReport | 60/hour;**官方仅支持 FITMENT 类 feed**;响应是 zip(内含 CSV);204=无错误 | 旧代码用在 MP_ITEM 上,官方现文不支持 | 50/hour;api 层限定 fitment |
| GET /v3/inventories | 200/min | 一致;"单店 cursor 强制串行"是生产实证(2026-05-15 起),非官方文档结论 | 180/min,串行翻页 |
| GET /v3/orders | 5000/min | 一致 | 3000/min |
| GET /v3/orders/{purchaseOrderId} | 5000/min(tsv:119「An order」) | 新登记(2026-09-02) | 3000/min,与列表分桶(orders.get);探针 4:并发 8、550 次/69s 无 429 |
| GET /v3/returns | 50/min | 一致(旧 sleep1.3s≈46/min) | 46/min(沿用) |
| GET /v3/report/payment/statement | 15/min | 一致 | 12/min |
| POST /v3/reports/reportRequests(创建) | **US 页未列**;MX 站/1P 页「每种报表每小时一次」;生成典型 15–45 分钟,保留 30 天;**body 必须是 JSON 对象**(不带 body 回 415,2026-09-07 实证,缺省发 `{}`);**ITEM 不带 dataStartTime/dataEndTime 只回 1 行**(22:05 C021 实证,在架 1490 行;后台不设时间同现象)—— body 带近 365 天(所有者定,官方上限 730),按哪个日期列筛官方没写,靠覆盖率检验;**日期要带毫秒** `YYYY-MM-DDTHH:mm:ss.000Z`(参考页写的 `…ssZ` 传过去回 400「could not be parsed at index 19」,22:52 实证) | 08-05 测试期 429 实证(当时误记为"配额极低",真相是下面那行的轮询桶配错);**桶容量 1、被拒的 400 照样计数**(22:52 实证:400 后 x-current-token-count=0) | **1/hour/店** 持久桶(reports.create;22:58 创建成功后 x-current-token-count=0 ⇒ 桶容量就是 1;本地按 61 分钟一枚算,记账在发请求以前,多留 1 分钟),令牌走 `rate_try_acquire` 不睡等(一家店要连着建两份的 `traffic_sync` 传 `wait=True`,睡到有额度再建);⚠ **「每小时一次」没有证实**:2026-W53 `traffic_sync` 第一次真跑,同一家店等够这 61 分钟去建第二份 LISTING_QUALITY 仍回 429。真实间隔未知,桶先不动;429 回复头 `X-Next-Replenishment-Time`(`_client.replenish_at`)带在 `ReportQuotaError.at` 上,`traffic_sync` 摘要里写给人看,照它重跑,拿到几次实证再改桶;POST 不自动重试;429 / 本地桶已满 = 本轮放弃该店;**任何结局都不还令牌**(#117 的「4xx 还令牌」按实证撤销) |
| GET /v3/reports/reportRequests(列表) | 官方表 200/min;**生产实见不是**(2026-09-07 21:48 C021:连打 4 次第 4 次 429,X-Next-Replenishment-Time 在 142 秒后 —— 官方 Rate limiting 页说桶按固定速率连续补令牌,200/min 的桶下枚 0.3 秒就到,142 秒只能是小时级桶,与同路径前缀的单查 20/hour 一致);缺省 10 条一页,**nextCursor 是完整 query 串**(`reportType=ITEM&page=2&limit=10`,官方参考页「use nextCursor value instead of query params」)| 新登记(2026-09-07);同日按实证改配 | **与单查共用 `reports.query` 18/hour 持久桶**(22:58–23:23 A109 五次轮询每次响应 x-current-token-count=19 ⇒ 桶容量 20、小时级,实证坐实);**轮询用它**,按 requestId 匹配、找到即停(生成器,通常一枚令牌);cursor **直接拼 URL**(当 `nextCursor=` 参数传会被忽略、原样回第一页,实见同 cursor 连回三次),同 cursor 重复立即停;每次响应的 x-current-token-count / x-next-replenishment-time 进日志,真实桶大小以它为准 |
| GET /v3/reports/reportRequests/{id}(单查) | **20/hour** | 旧代码与 downloadReport 共用 55/min 桶、20 秒轮询一次 ⇒ 必 429 | 与列表共用 `reports.query` 18/hour 持久桶,只作兜底 |
| GET /v3/reports/downloadReport | **20/hour**;响应 downloadURL + downloadURLExpirationTime(时效长度未公布) | 同上 | 18/hour 持久桶(reports.download) |
| reconreport 两端点 | reconFile 100/min(availableReconFiles 未单列) | 一致 | 80/min;**明细只准走 CSV 端点 reconFile**(ZIP 包,Accept: application/octet-stream,text/csv 406)——reconFileJson 每账期硬截断 1000 行且 offset 只收 0,nextOffset 是字节偏移,超千行账期必丢数据(订单中心v1 2026-08-04 实证) |
| insights performance summary/report | **1/min/端点**;unpublished items/counts **100/min**;listingQuality score 10/hour | CLAUDE.md"Insights 全部 1/分钟"**不准确** | 按端点分档登记 |
| GET /v3/settings/partnerprofile | 50/min | 一致 | 40/min + lru_cache |
| GET /v3/settings/shipping/shipnodes | 50/min(tsv:153) | 新登记(2026-08-24) | 40/min + lru_cache(建仓成功后清缓存) |
| GET /v3/settings/shipping/carriers | 10/min(tsv:165) | 新登记(2026-10-24) | 8/min 持久桶,不缓存(只建仓前调) |
| POST /v3/settings/shipping/shipnodes | 10/min(tsv:155) | 新登记(2026-10-24) | 8/min 持久桶;POST 不自动重试 |
| DELETE /v3/items/{sku}(单品 retire) | 900/min | 全仓未用过 | 预留登记 |

### 3.2 写端点与 feed(官方"Feed type usage limits"表,按 feedType 独立配额)

**官方无"item 类 feed 共享一个桶"的说法**——各 feedType 独立 10/hour;
唯一官方共享桶是价格三件套(PRICE_AND_PROMOTION + Legacy bulk price + bulk promo 共享 10/hour)。
docs/legacy_survey.md 的"共享桶"结论与 CLAUDE.md 相应表述据此**修正**。

| feedType / 端点 | 官方配额 | 官方大小/条数上限 | vs 旧认知 | 定稿 |
|---|---|---|---|---|
| MP_ITEM | 10/hour | 25MB;≤10000 条 | 一致(大小旧记 10MB 过时) | 8/hour |
| MP_MAINTENANCE | 10/hour | 25MB;≤10000 条 | 一致 | 8/hour(**桶与维护链共享**:`maintenance` 的改标题/endDate、`problem_product_cleanup` 的反补走同一个 `feeds.post.MP_MAINTENANCE`。~~`sku_migrate` 的改码 + 单店单轮硬顶 2 个 feed(`FEEDS_PER_STORE_PER_RUN`)~~ **已作废**:改码 2026-09-06 起走 MP_ITEM_MATCH,那两个自设常量 2026-09-07 删除,见 docs/sku_plan.md §9.12) |
| DELETE_ITEM | 10/hour("代码零依据"的 10/hour 现已获官方背书) | **0.4MB(400KB)**;条数未单列(按 ≤10000 推定) | 旧 100KB 字节上限过于保守但方向对 | 6/hour;单 feed ≤350KB 且 ≤2500 条 |
| RETIRE_ITEM | **官方限流表无此行;guide 页已消失**;itembulkuploads 页仍保留 feedType 枚举**及 RetireItemHeader 请求示例**(仍可用的正面证据) | 未知 | 旧系统在用且实际零限速 | **6/hour**(实际落地值:按 DELETE_ITEM 同档保守;原定稿 10/day 未进代码)+ **迁移前实测是否仍被接受** |
| MP_ITEM_MATCH | **20/hour**(比 item 类宽一倍) | 25MB | 旧未登记 | 15/hour(**桶与跟卖链共享**:`match_listing` 的跟卖、`sku_migrate` 的改码同一个 `feeds.post.MP_ITEM_MATCH`;两条链都**整批一次 submit_feed**,条数由切片 1000 条/24MB 定,工作流层不再自设每轮上限 —— 2026-09-07,见 docs/sku_plan.md §9.12。⚠ 版本备注:载荷 2026-09-07 起是 **v5**(`5.0.20260607-22_38_54-api`,§5.1 分发表那行;v4.2 同日退役),**配额与桶不随版本变** —— 官方 20/hour、仓内 15/hour 照旧,升版不新增桶) |
| PRICE_AND_PROMOTION | **10/hour(价格三件套共享)** | 硬限 10000 条;建议 1000 条/<10MB(413 口径官方标 Not applicable) | **tsv 的 6/day 是错的**(6/day 属 legacy promo feed);官方页内 promo* 行自相矛盾 | **8/hour**(2026-08-26 三源复核:三处官方一致 10/hour;6/day 确证只挂 feedType=promo 行且本仓无该路径;promo 行内矛盾官方未修,与三件套无关) |
| price(Legacy) | 10/hour(三件套共享) | 10MB;硬限 10000 条(1000 条/<10MB 是官方 "we recommend" 建议值,2026-08-26 核) | 一致 | 与 PRICE_AND_PROMOTION 同桶 |
| inventory | 10/hour | 10MB(旧记 ≤10000 item/ship node 无美区官方出处——属 DSV 文档,2026-08-26 降级为自设批次上限) | 旧 50/hr vs 10/hr 之争:**官方 10/hour** | 8/hour |
| MP_INVENTORY | 50/hour | 1MB;多 ship node(spec 1.5,JSON only) | 旧未用;**官方站点已无 BETA 标记**(2026-08-24 核验),与 legacy inventory 中立并列,未见弃用/推荐表述 | ✅ **多仓批次 2 已实现**(2026-08-24):`build_payload` v1.5 小写 key、每 SKU `shipNodes[]`(恒单元素=受管仓)、切片 1000 条/950KB、桶 `feeds.post.MP_INVENTORY` 40/hour;缺 `ship_node` 直接报错不发。见 docs/multi_node_plan.md |
| PUT /v3/price | 100/hour(2026-08-26 复核:被弃用的是 Price management **文档族**,端点级零弃用标记、仍列 100/hour;Sunset 栏只有"2026"无月日,按无预告断供防御——断供即改走价格 feed,函数面已双轨) | — | 一致;维护 README 的 200/min 是错的 | 80/hour |
| PUT /v3/inventory | 200/min | — | 一致 | 160/min |

**feed 轮询官方建议节奏**:INPROGRESS 时 15 分钟 → 1 小时 → 2 小时 → 此后每 4 小时;
价格 feed 至少等 5 分钟再查(SLA 15 分钟)。

### 3.1 各操作「多久生效」的官方窗口(2026-09-12 全量核验,2026-09-25 逐页重核)

**明细与官方原句在 `refdata/walmart_slas.tsv`**(一操作一行,带官方 URL 与核对日期)。
**落定期限**(所有者 2026-09-25 定稿:「期限按官方值、不加余量,请实际查看官方给的期限值,
不猜测,不凭记忆回答」;唯一出处 `services/feed_track.FEED_DEADLINE_MINUTES`)速记:

| feedType | 官方口径(同一操作给了几个数时取最长) | 落定期限 |
|---|---|---|
| price / PRICE_AND_PROMOTION | 批量改价 SLA **15 分钟**(旧版、新版两页同句) | 15 分钟 |
| inventory / MP_INVENTORY | Seller Center 批量改库存:最快 15 分钟、最长 **4 小时**(开发者文档无时限) | 4 小时 |
| MP_ITEM / MP_MAINTENANCE | 处理最长 4 小时;**单条合规审核最长 24 小时**(审核期间 INPROGRESS);Seller Center 状态更新最长 24 小时 | 24 小时 |
| MP_ITEM_MATCH | 美国站最长 **24 小时**(09-12 登记的「无法导入时最长 72 小时」美国站页面已无,只剩加拿大站) | 24 小时 |
| RETIRE_ITEM | catalog 最长 **48 小时**(开发者文档与 Seller Center 同) | 48 小时 |
| DELETE_ITEM | 48 小时内删除,最长 **72 小时**从 Catalog 消失(开发者文档无时限) | 72 小时 |

例外(官方也写了,不进期限):危险品合规审核最长 3 个工作日;GTIN 豁免人工审核不给时长、
批准后须等 4 小时重新提交;WFS 的 Hazmat 审核最长 48 小时(本仓自发货不适用)。这几类
到期仍 INPROGRESS 的落「超期未完成」,生效与否交实际结果。

⚠ **官方不给 feed 级的"最长处理时间"**,也不给 feed 状态的保留窗口(feeds-overview /
list-all-feed-statuses / getallfeedstatuses / item-setup-sla 均无)。期限到了按明细强制
落定(docs/feed_ledger_v2_design.md「〇」节);GET 404 官方原文是「The feedId does not
exist or is not visible to your account.」,到期后遇到直接落「无法查询」。

⚠ **汇总(feed 级 head)会停更,别拿它当处理进度**(2026-09-22 生产实证,所有者
09-23 核实):A131吕灿荣 改价 feed(71 SKU)汇总 31 小时停在 `INPROGRESS / 成功 0 /
失败 0 / 处理中 71`、`modifiedDtm` 自提交后不动,**明细却 71/71 SUCCESS**、价格已
观测生效;同轮 16 条跨店改价 feed(1,960 SKU)同样。与官方 Legacy 改价页那句
「Individual SKU price update success or failure is only available after the entire
feed is processed」正好相反 —— 明细先有了,汇总没收口。⇒ 汇总未终态时它的计数不作数:
`services/feed_track.poll_feed` 到了 feedType 的落定期限(改价 15 分钟,见 §3.1)就不管
汇总怎么说,读明细强制落定(端点 17 的 `includeDetails=true`,50/页,吃 `feeds.get`
同一个桶,不另立桶)。2026-09-24 的 `HEAD_STALE_HOURS`(1 小时)闸已由它取代(09-25)。

⚠ **新建 item 发批量改价有前置条件**(官方原句在 tsv):「ensure that the Walmart Part ID
(WPID) has been assigned and that **at least 24 hours have passed since item creation**
before submitting a bulk price update feed」。本仓调度是 list_new 20:00、product_chain
(含 maintenance 改价)次日 13:00 = **相隔 17 小时 < 24 小时**;改价选品链路里未见按
item 年龄过滤(`services/maintenance_intents` 只有观测窗口过滤)——**待核**:昨夜新上架的
品今天会不会被改价 feed 扫到。见 docs/backlog.md。

### 3.3 结算摘要 `/v3/report/payment/statement` 的响应形状与「回款」口径

**2026-10-06 实证**(所有者提供两家店的真实响应 + 同一天卖家中心账单页 PDF,逐项对完)。
响应是 **JSON**(`Accept: application/json`,`safe_get_ex` 直接 `resp.json()`),
不是文件 —— 同族的 `reconFile`(ZIP 裹 CSV)和 insights 的 `/report`(xlsx)才是。

`payload.accountSummary` 线上实回 15 个键:`openingBalance` `orderActivity`
`walmartFulfillmentServices` `otherActivities` `reserve` `paidToYou`
`closingBalance` `scheduledSettlementDate` `paymentProcessor` `settleCycle`
`reserveToDate` `lastUpdatedDate` **`holdAmount`** `holdDates`
(+ `payload.outstandingMCABalance`)。`payload.transactionDetails` 下
`saleAggregate` / `refundDetails` / `adjustmentAggregate` / `wfs` 四组各带
`netPayable`,线上还比文档多回 `pricingAdjustment` `totalSFAmt` `totalWfAmt`
`dutyFees` `failedReturnFee` `totalWFSDiscount`。

三条结论,都是对着账单页算出来的,别凭直觉改:

1. **账单阶梯恒等式**:`期初余额 + 备用金 + 销售额 + 退款 + 服务费 + 调整
   − 付款给您的金额 = 期末余额`。两家店都严丝合缝(A090:`0 − 571.56 + 6667.28
   − 3731.46 − 78.04 = 2286.22`;A152:`0 + 0 + 6649.79 − 1197.29 − 7.50 = 5445.00`)
   ⇒ **`closingBalance` 已经扣过 `reserve`**。而接口回的 `reserve` 是**负数**,
   旧口径 `closing − reserve − hold` 的 `− reserve` 实际是**加回来**,有备用金的
   店一律虚高(A090 多报 571.56)。
2. **`closingBalance` 没有扣押款**:账单页「回款等待」那一行不参与上面的求和
   ⇒ `回款 = closingBalance − holdAmount`(现行口径,`services/kpi.extract_settlement`)。
3. **字段名以线上返回为准**:官方文档页样例写的是 `holdAmt`,**线上两家店回的
   都是 `holdAmount`**(A090 为 null、A152 为 3928.69)。同一个坑在模型名那次也踩过。

⚠ **「待付款金额」接口不给,也算不出来**:A152 账单页右栏明写 `待付款金额 $2,398.36`,
而 `5445.00 − 3928.69 = 1516.31`,差 882.05。押款是**按单逐笔释放**的(发货满 7 天),
接口只给押款**总额**、不给"其中多少已到期",用响应里任何字段组合都凑不出那个数。
现行口径因此是**保守值**(宁可少报不虚高);要精确值只能抓卖家中心页面。
没有押款的店,本式 = 账单页「账户余额」,分毫不差(A090 实证)。

同族另两个端点**不解决这个问题**,别再去试:`GET /v3/report/payment/performance`
只有 OTD/VTR/退款率/取消率的 7/14/30/60/90 天数值,**一分钱都没有**;on-request
`reportType=SETTLEMENT&reportVersion=v1` 只有 WFS 与多渠道(MCS)的费用明细,
自发货店用不上。

## 4. 分页模型(4 种,互不兼容,api 层各自封装)

旧系统 7 个 GET /v3/items 实现里 4 套翻页写法并存,其中 1 套是 bug(fetch_my_walmart_items
只拉了第 1 页)。新 api 层把 4 种模型分别封装,调用方不接触分页细节:

1. **items 型(cursor 锚定 + offset 翻页)**:首页 nextCursor='*' 换真 token 后**全程不变**
   (是快照会话 ID 不是游标),真翻页靠 offset 递增;offset 硬上限 10000 为官方明文,
   "超限返 400"是旧代码实证(官方未写明错误码);
   cursor 约 2 分钟过期(400→重置 '*' 重试一次);limit 生产实证 1000。
   超 10000 的部分**按 totalItems 动态切片**(所有者定稿 2026-09-08):首页 totalItems 就是
   这个查询的总数,超上限就不再翻页,改按 lifecycleStatus(ACTIVE / RETIRED / ARCHIVED)逐个
   扫,某个生命周期仍超再按 publishedStatus 扫;切到最细仍超才算截断。真正在线的品由
   catalog_sync 的 **ITEM 报表兜底**(报表 PUBLISHED 而扫描未见 → 单查补入)。此前「用 PG
   已知 SKU 单查补漏」撤销:已知的查不出未知的,一轮几千个 404 只烧时间。
   (sync_status_track.py:76-140 是唯一被生产验证的正确实现,已对拍 99,197 商品)
   **新系统生产实证(2026-08-05,两店对拍)**:① 某状态组合零商品时返回 **404 而非空列表**,
   必须按空轮处理;② **无参数调用返回全部状态的并集**(含 RETIRED,甚至含逐状态 5 轮
   组合覆盖不到的状态——实测多出 1 条,推断 IN_PROGRESS/ARCHIVED,即旧 5 轮配方有盲区),
   且无参限速 300/min(带参仅 60/min)。**定稿:全量扫店默认"无参全量 + RETIRED 兜底轮"**,
   逐状态 5 轮降级为对拍/回退用(api/items.py _SWEEP_MODES)。
2. **orders 型(cursor 即 URL 后缀)**:meta.nextCursor 返回带 `?` 的完整 query 串,
   直接拼在 /v3/orders 后;单店内**必须串行**翻页。
   **reports 列表同款**(2026-09-07 实证):顶层 nextCursor 形如
   `reportType=ITEM&page=2&limit=10`(不带 `?`,拼时补上),官方参考页「use nextCursor
   value instead of query params」;当参数传被忽略、原样回第一页,同 cursor 重复立即停。
3. **returns 型(与 orders 同款,2026-08-06 实证修正)**:meta.nextCursor 形如
   `?sellerId=...&limit=200&offset=200`,**直接拼 URL 重发**(parse_qs 拆参重发
   会被服务端忽略未知参数、原样返回第一页——订单中心v1 实证,原"需解析"描述作废);
   时间过滤可用但 returnCreationStartDate/EndDate **必须成对**,只传 start 返 400
   (legacy_survey"不支持时间过滤"结论过时);同 cursor 重复出现=服务端未推进,立即停。
4. **inventories 型(透明 cursor,严格串行)**:meta.nextCursor 透明 token;
   终止**只能看 cursor 是否为空,不能看页长**(某页可能 <limit 但仍有下页,历史 bug);
   2026-05-15 起单店 cursor 强制串行;limit 上限 50。

## 5. feed 体系设计(api/feeds.py,全项目唯一 feed 通道)

旧系统 6 套 header schema、3 处裸 httpx 提交 DELETE_ITEM、防重语义七零八落。
新系统全部收口到 api/feeds.py:

### 5.1 header schema 分发表(实测值,官方 sample 不可信)

| feedType | header | version(旧系统实测在用) | item 结构 | 切片上限(实践值) |
|---|---|---|---|---|
| MP_ITEM | MPItemFeedHeader{businessUnit,locale,version} **只准 3 字段** | 5.0.20260829-12_49_39-api(2026-10-25 换版;上一版 0608 自 2026-08-20 起用;完整时间戳,"5.0"拒收) | MPItem[{Visible:{PT:{}},Orderable:{}}] | 2000 条+24MB(单店打包后按此切片) |
| MP_MAINTENANCE | 同上 | 5.0.20260829-12_49_39-api(2026-10-25 与 MP_ITEM 同日换版;摘录 `refdata/specs/MP_MAINTENANCE_5.0.20260829-12_49_39-api.orderable_excerpt.json`) | 同上(Visible 可空) | 1000 条+24MB |
| MP_ITEM_MATCH | MPItemFeedHeader{businessUnit,locale,version} **只准 3 字段**(v5 原件 required 三个 + `additionalProperties:false`) | **5.0.20260607-22_38_54-api**(2026-09-07 升 v5,v4.2 同日退役;出处 = 官方规范原件 `refdata/specs/MP_ITEM_MATCH_5.0.20260607-22_38_54-api.json` 的 version enum)| MPItem[{Item:{}}] —— **仍是 Item 包装**,不是 MP_ITEM 的 Orderable/Visible 分段;Item required = productIdentifiers/sku/condition/ShippingWeight/price,可选 inventory[{quantity,fulfillmentCenterID}] / productName / mainImageUrl / externalProductIdentifier / stateRestrictions / productSecondaryImageURL / restoredProductIdentifier | 1000 条 |
| DELETE_ITEM | ItemFeedHeader{locale,version,businessUnit}(官方示例同名,已核验) | 5.0.20250919-16_45_47-api(**仍是官方现值**) | Item[{Deletable:{sku}}] | 官方 400KB;定稿 350KB+2500 条双约束 |
| RETIRE_ITEM | RetireItemHeader{feedDate,version} | 1.0(不是 1.5;feedDate 必须真 UTC)⚠官方 guide 已消失,仅存枚举,**迁移前实测** | RetireItem[{sku}] | 1000 条+350KB(按 DELETE_ITEM 同档保守) |
| PRICE_AND_PROMOTION | MPItemFeedHeader | 2.0.20240126-12_25_52-api(独立版本线) | MPItem[{"Promo&Discount":{sku,price}}] | 10000 条 |
| price(旧版) | PriceHeader{version} | 1.7 **无外层包装**(加 PriceFeed 包装→ERROR) | Price[{sku,pricing[]}] | 8000 条+9.5MB(所有者定稿 2026-08-26:官方硬限 10000 条留两成,1000 条只是官方建议值,新鲜度优先——单店整量当轮连发;单条载荷约 130B 字节远不顶 10MB。旧代码 25MB 超官方上限已收紧) |
| inventory | InventoryHeader{version} | 1.4 **Inventory 首字母大写**(小写→ERR_EXT_DATA_0503009) | Inventory[{sku,quantity}] | 4000 条+9.5MB(官方 10MB 留余量;旧代码 25MB **超官方上限**,收紧) |

version 字符串全部进 registry(不准散落硬编码),且**必须定期核对**:官方版本表约 4-6 周滚动一版(观察值,官方无更新频率承诺),
旧仓库在用的 MP_ITEM/MP_MAINTENANCE 版本 5.0.20260304 已过时(官方当前 5.0.20260608-18_15_07-api);**MP_MAINTENANCE 早已切,MP_ITEM 2026-08-20 切**。换版前用 `spec_split -p diff=1` 量过差集:PT 6951→6951 零增零减,Orderable 24→23(仅移除可选的 specProductType),顶层必填有变化的 PT 仅 48 个,**新增必填只有 center_bore、影响 1 个 PT**(轮毂中心孔径,汽车整顶级不做),其余 5 个字段全是「不再必填」。
仅 DELETE_ITEM 的 5.0.20250919 仍是现值(2026-08-05 核验)。来源:官方 Item spec versioning and diff reporting 页。
**2026-10-25 换版到 5.0.20260829-12_49_39-api(MP_ITEM 与 MP_MAINTENANCE 同日;所有者:先升最新版、再做兼容修复)**。
官方版本表当日:推荐 0829 / 上一版 0803 / 不推荐 0703,我们在用的 0608 **已整版不在表上**(两个 feed 都是)。
**所有者机器实测 0608→0829**(`spec_split -p diff=1`,自检 6973/6973):PT 6951→6973(+22,样例多为汽配;零消失),
Orderable 23→23 字段、5→5 必填,顶层必填有变化的 PT 7 个 —— 新增必填 size(2 个 PT)、vehicleType(1,汽配不做)、
metal_content / millesimal_fineness(各 1,Precious Metals);不再必填 vehicleType 2、number_of_lugs 1、vehicleRimSize 1、
recommendedUses 1。0608 原件不在沙箱,Visible 层细节用的是**代理口径 0703→0829**:PT 6967→6973(+6:Fashion Cover-Ups、Scarves、Fresh/Frozen Fruits、Fresh/Frozen Vegetables;
零消失零改名),Orderable 逐字节相同(23 字段 / 5 必填,含 SkuUpdate/ProductIdUpdate、无 specProductType),
顶层必填只有 Pool Chemicals 的 recommendedUses 放松;官方 0803→0829 差异报告为空。Visible 层的变化:
新增可选字段 `condition_notes`(3454 个 PT,minLength 25,不交给 LLM)、Wristwatches / CD Recorders /
Dog Waste Bag Dispensers 新增 anyOf 形条件必填(`mp_conform.evaluate_if` 已支持 anyOf/allOf/not)、
`input_and_output_type`→`inputsAndOutputs`(10 个 PT)、batterySize 等枚举改写(CRV3→CR-V3 等数百个 PT)
—— 字段块变了的 PT 提示词随之变,LLM 缓存按 PT 失效重打一次(代理口径约 1104 个 PT;Orderable 段不变,
不会全量失效)。MP_MAINTENANCE 0829:Orderable 仍 20 个属性同序、required=[sku, productIdentifiers]、
additionalProperties=false,摘录的三个字段 schema 一字不差,另有 allOf「IsPreorder=Yes ⇒ releaseDate」;
仍无 SkuUpdate/ProductIdUpdate。原件 sha256:Consolidated_Schema_File_MP_ITEM_OCT26.zip
`8adf7f84e2a4d99f9a36ab5e477ad3fdb80ab9fdfd32a4f8c8283fab27c8a769`,
Consolidated_Schema_File_MP_MAINTENANCE_OCT26.zip `36445ee4182733a00a2b5a4ac654b8cf08801996341da804e507b12ec748dbd0`。

**spec 换版步骤**(2026-10-25 起;MP_ITEM 的版本串同时决定 header 与 spec 目录,**先拆后切**):
1. 官方 zip 解压到单独空目录,在生产机**拉代码之前**跑
   `python cli.py spec_split -p src=<…>_MP_ITEM_0_0_en.json -p diff=1`(与在用目录并排写)。
   自检 + 差集两行都要看:消失 PT、新增顶层必填、Orderable 变化任一出现先停下评估。
   新版 spec_split 只认 MP_ITEM 原件、文件名版本串须在原件 header enum 里;⚠ **0608→0829 这一次**
   跑的还是拉代码前的旧 spec_split,两道防呆都没有 —— 人工核:文件名以 `_MP_ITEM_0_0_en.json`
   结尾(不是 `_MP_MAINTENANCE_`),输出是「发现 PT 6973」「Orderable:字段 23 / 必填 5」;
   20 字段 / 2 必填 = 拆成了维护原件,删掉该目录重拆。
2. `python cli.py pt_spec_sync -p spec_dir=<新目录> --dry-run`(单独跑一次,只看对账,不写库)。
3. 合并改版本串的提交、生产机 `git pull`(不要本地手改 registry,pull 会冲突);
   `python cli.py catalog_health` 看「E PT 拆分文件」全部就位,`python cli.py list_new --dry-run`
   不出「MP_ITEM spec 未就位」。
   已经先 pull 了、新版还没拆(上架链此刻停着):别改 registry,直接
   `python cli.py spec_split -p src=<…>_MP_ITEM_0_0_en.json -p diff=1 -p base=<旧版目录>` 拆进 registry
   指着的那个空目录(差集对 base)。
4. 切换后的派生物:`pt_spec_sync`(先 --dry-run)→ `pt_census -p only=准入漏了` → 飞书类目表补新 PT 的
   准入状态 → `risk_sync` → `product_audit -p repts=1` / `-p mode=pending`(先 --dry-run)→
   `catmap_prune --dry-run`(核过再真跑)。
5. 回退:旧版目录留在盘上。回退目标应仍在官方表上 —— 0608 已不在表上(与 MP_MAINTENANCE 同一处境),
   MP_ITEM 改回 0608 只作 0829 出事时的短期应急(header 与 spec 目录随一个串一起回);要留长期回退版,
   先按步骤 1 把表上的 0803 拆好。MP_MAINTENANCE 不回退(维护载荷用到的字段 0829 一字未变,没有回退的理由)。
数值字段一律 round 到 ≤2 位小数(sanitize 兜底,Walmart 拒收 >2 位)。
endDate/日期字段必须 ISO DateTime(spec 声称 yyyy-mm-dd 实际拒收)。
MP_MAINTENANCE 官方明确限制:**COO(原产国)不可改**;必填仅 SKU+GTIN,其余可选(partial update)。
**SkuUpdate(改 SKU)的官方出处**(2026-09-02 查证,SKU 改造批次 3 登记):CA 侧 [Manage items](https://developer.walmart.com/ca-marketplace/docs/manage-items) 明写「look for the SkuUpdate attribute in the payload and set it to Yes … provide the new SKU」;匹配键是 **Product ID 不是 SKU**([CA Update an item's SKU](https://marketplacelearn.walmart.com/ca/guides/Catalog%20management/Item%20management/update-an-item-s-sku):「Enter the correct SKU for that Product ID」「You are not allowed to submit two SKUs with the same Product Identifier」),生效 15 分钟~4 小时,WFS 的 item 不能改 SKU。US 侧 [Update my existing items](https://developer.walmart.com/us-marketplace/docs/update-my-existing-items) 只讲 MP_MAINTENANCE 做部分更新(「requires only the SKU and GTIN attributes」),**未点名 SkuUpdate** ——所以「US 的 MP_MAINTENANCE 最小载荷能否改码」列为**待单品实测**(docs/sku_plan.md §4 六件之 1、2);实测前 `sku_migrate` 只许 --dry-run。
**2026-09-05 定案(官方 spec 原件 + 生产实测)**:US MP_MAINTENANCE 5.0(20260501/0608/0703 三版)的 Orderable **没有 `SkuUpdate`**(20 个属性,additionalProperties=false),`SkuUpdate`/`ProductIdUpdate` 只在 **MP_ITEM** 的 Orderable 里;MP_MAINTENANCE 与 MP_ITEM 是**两份独立 spec、布局不同**(仓内只下载 MP_ITEM 一份,看不出差别)。带 SkuUpdate 的维护 feed 回执 SUCCESS 但被静默丢弃(2026-09-04 两条生产实证;0829 同样无 SkuUpdate/ProductIdUpdate,2026-10-25 实测)。**改码必须走 setup 类 feed**(MP_ITEM 全量 + SkuUpdate=Yes,或 Seller Center「Match items」底层的 MP_ITEM_MATCH),见 docs/sku_plan.md §9.10。
**2026-09-06 改码通道定案:`MP_ITEM_MATCH`**(所有者 Seller Center 实测,feed `18D2A25BB3895D7096CF1357C17C2A36@AYYBBwA`;详见 docs/sku_plan.md §9.12)。机制是「**同 GTIN + 新 SKU + `processMode=REPLACE`**」在**同一个 item 上原地换码** —— 探针:新旧码 wpid 相同、库存跟着过来(模板库存列为空)、价格不变、旧码 GET 404、feed 1 条 SUCCESS。**载荷里没有 `SkuUpdate`**:换码是 REPLACE 的机械后果不是开关,所以 `SkuUpdate` 在本仓已全部删除(`mp_mapper.build_sku_update_item` / `build_orderable(sku_update=)` / `mp_conform` 的放行分支)。⚠ REPLACE 会**覆盖**载荷里给到的每个字段,所以 `price` 必须把**现挂价原样发回去**,采不到现价的行不许发(判据在 `workflows/sku_migrate._CONDS` 的「有现挂价格」);`ShippingWeight`(单位**磅**,后台那一栏是 Shipping Weight (lbs))则**有意重写**成 `mp_mapper.shipping_weight_ex` 的新口径值 —— 单位从采集数据里读、不猜,解析不出或 > 11 磅写 1 磅(所有者 2026-09-06 定稿,详见 sku_plan §9.12)。配额吃 `feeds.post.MP_ITEM_MATCH`(15/h,与跟卖链 match_listing 共享)。模板顺带给出**沃尔玛 SKU 规格:Alphanumeric, 50 characters**。~~⚠ 仓里这条通道是 **v4.2**(sellingChannel header),模板是 v5.0;v4.2 能否同样换码由第一级投放(limit=1)实测定。~~ **已结**:v4.2 实测能原地换码(2026-09-06 第一级投放),但载荷里没有库存字段、REPLACE 把「没带」当 0 写。
**2026-09-07 升 v5(v4.2 退役,跟卖链与改码链一起升,不留双轨)**:依据是所有者从开发者门户下载、已放进仓的**官方规范原件** `refdata/specs/MP_ITEM_MATCH_5.0.20260607-22_38_54-api.json`(draft-07)。三件事:① header 换成 businessUnit 制**三字段封闭**(v4.2 的 `{processMode, subset, sellingChannel}` 在 v5 规范里根本不存在 —— REPLACE 语义没变,只是不再由 header 的开关表达);② 条目仍是 `{Item:{}}` 包装;③ Item 多了可选 `inventory[{quantity, fulfillmentCenterID}]`(array,minItems 1,项两字段闭集)⇒ **改码 feed 自己把库存带过去**,FC 走 `services/store_limits.listing_fc`(上架链同一入口)——**这是改码链写库存的唯一一条路**,定案时那条 `_restore_inventory` 起初降为兜底、2026-09-07 由所有者定稿**整段删除**(同一份数据不走第二条写路径,见 docs/sku_plan.md §9.12「定案不再回写库存」);跟卖链**不带**(行为逐字不变)。版本串取原件 version enum(只有这一个值,与 MP_ITEM 一样带 `-api` 后缀);所有者 2026-09-06 用 Seller Center 模板(版本串 `5.0.20260703-18_22_27`)上传成功过,但可下载的 API 原件是 0607 版,**以原件为准,试点若被拒再议**。守门:`tests/test_match_spec_v5.py` 现读原件校 header/Item/inventory 的键集合与 enum(`additionalProperties:false` 靠它拦)。

### 5.2 提交防重(三层,缺一不可)

1. **先落库**:提交前写 ops.feed_log(status=pending, payload_key=SKU 集合哈希)——
   CLAUDE.md 安全铁律,旧系统三大事故(2026-05-07 写回丢失重删、feed 重复提交)的总解。
   防重只拦**在途行**(pending/submitted);终态行(done/failed)允许重占再发
   (2026-08-07 审查修正:所有者定稿"不设时间防重窗",同载荷在上一笔完结后
   重发是合法新操作——顽固 SKU 每日双 feed 重发、反补第 2 次尝试依赖此语义)。
2. **反查三态**:网络异常后 GET /v3/feeds 按 (feedType, itemsReceived 精确数, feedDate 时间窗)
   匹配"刚才那笔"→ FOUND/NOT_FOUND/UNKNOWN;NOT_FOUND 还要 30s 后二次确认(防索引滞后)。
   候选**排除 ops.feed_log 已占用的 feedId**(2026-08-07 审查修正:同尺寸兄弟切片
   会满足同一 (feedType, 条数) 指纹,不排除会把片 2 误收编到片 1 整片静默丢失)。
   2026-09-25 起按店排除、**不分 feedType**:官方列表参数只有 feedId / offset / limit,
   列表是全店各类 feed 混在一起,同一批 SKU 的别类 feed 已记账的也不可能是"刚才那笔"。
   此能力从 MP_ITEM 专用上提为全 feedType 通用。
3. **pending 对账**(2026-09-25 所有者批,取代原「启动对账」提法 —— 那个从来没实现过):
   feed_poll 每轮先对 pending 行只读反查(`find_recent_feed` 事后模式:按发送时刻开窗、
   最多翻 20 页、条数精确 + 候选明细 SKU 集合完全一致,**恰好一条**对得上才收编),
   查到收编转 submitted;落定期限内查不到、或期限 + 24 小时仍查不动 / 核不清 ⇒ failed
   「提交未确认」;发送标记为空且原工作流不在跑 ⇒ failed「未发出」;原工作流还在跑的
   行不碰。**不补交**:再发由原工作流下一轮按原方法。submitted 行由 feed_poll 按
   落定期限轮询收口(§3.1)。判据在 `services/feed_track.reconcile_pending`。

### 5.3 状态轮询

- includeDetails=true 时 limit 官方两页矛盾(≤50 vs 1000),**保守按 50** offset 分页;
  终止条件双轨:`offset+len ≥ itemsReceived` 或页长 <50。
- feedId 含 `@`,必须 `quote(safe="")`。
- 终态集合(官方枚举已核验):feedStatus = RECEIVED/INPROGRESS/**PROCESSED/ERROR** 四值,
  **不存在 COMPLETE**——旧手动 CLI 认 COMPLETE 属多余但无害,编排器只认 PROCESSED/ERROR 反而正确;
  新系统按官方四值,收到未知状态**告警**而非静默"处理中"(防官方未来加值导致行卡死,C1 验证的卡死链条真实存在)。
- SKU 级映射(官方五值):SUCCESS→成功;DATA_ERROR/SYSTEM_ERROR/TIMEOUT_ERROR→失败;
  **INPROGRESS**(旧系统遗漏的官方值)→处理中。
- errorReport:官方**仅支持 FITMENT 类 feed**,响应是 zip 内含 CSV,204=无错误勿重试;
  一般 feed 的逐条错误只能走 includeDetails=true——旧系统对 MP_ITEM 调 errorReport 的用法不再可行。

### 5.4 错误码登记(registry,旧系统散落两文件)

SKU_LOCKED=ERR_EXT_DATA_0101211(解法:RETIRE→24h→新 UPC 重上)、
UPC 冲突=ERR_EXT_DATA_0101119、异步审核、可重试类、PROHIBITED 类——集中进 registry 常量。

**feed 级错误码**(挂在 head 的 `ingestionErrors` 上,**没有任何逐条明细**;
与上面那些 SKU 级的码不是一回事——整个 feed 被退回,`itemsReceived=0`):

| 码 | 原文 | 含义与处置 |
|---|---|---|
| `EXT_DATA_ERROR_50575703577001` | "You have exceeded your item setup limit of 5000. … Please resubmit your file to ensure that the total number of items in your catalog is below your designated limit." | 每店 **item setup limit**:沃尔玛按「店内现有 item 数 + 本 feed 条数」判,超了**整 feed 拒收**(MP_ITEM_MATCH 的改码在它眼里先算新增)。2026-09-07 A131吕灿荣 整店改码 2740 条实证(三个 feed 全中)。上限缺省 `resources.WALMART_ITEM_SETUP_LIMIT_DEFAULT`=5000、逐店可在限额表「商品上限」列覆盖;闸在 `sku_migrate._stage_cap`(余量 = 上限 − 现观测在架 item 数),详见 `docs/sku_plan.md` §9.12 |

⚠ **零明细的终态 ERROR 不是"查无"**:`services/feed_track.poll_feed` 对这种 feed
把 feed 级第一条 ingestionError 当作**每个台账 SKU 的 failed 回执**落账
(旧仓同款路径,重写时丢过一次);落成 `missing` 会让改码等满 24h 观测期、
上架/维护链把"整批没进去"读成"查无"。

## 6. 横切能力(api/_client.py 增强,Phase 1 落地)

Phase 0 已移植:token 缓存/每店代理/401 自愈/429 退避/连接池。还缺四块,
全部做在 _client 层,各域文件白得:

1. **per-store 令牌桶**:键=(store, bucket),bucket 支持共享桶
   (catalog/search+associations 同桶,walmart/search **独立桶**;feeds GET 全家同桶;
   item 类 feed POST **各 feedType 独立桶**——官方已核验,无共享)。
   未登记的 bucket **默认拒绝而非放行**
   ——旧系统 rate_limiter 对未知键直接放行,RETIRE_ITEM 实际零限速就是这么漏的。
   自适应:消费 x-current-token-count / X-Next-Replenishment-Time
   (三格式:秒/epoch 毫秒/ISO,旧系统已踩全)。
2. **raw/binary 响应模式**:落地成独立函数 safe_get_raw(...) → (status, headers, bytes)(可选 accept 覆盖),预签名 URL 另有 download_bytes(url, proxy);safe_get_ex 没有 raw 参数——
   errorReport CSV、insights xlsx、未来 reports 域全需要;旧系统因为没有这个,
   养出 2 处裸 httpx + 1 套重复退避实现。
3. **async 变体**:仅 orders 拉取需要(30+ 店并发),做在 api/orders.py 内部
   复用 _client 的 token/代理/退避语义,不另起体系(plan.md 定稿)。
4. **店铺失效语义**:401/403(经 401 自愈仍失败)→ 抛 StoreDeadError,
   调用方跳过全店而不是每页重试——旧 sync_status_track 的正确做法标准化。

## 7. 各域文件函数面(设计定稿,实现按工作流迁移进度分期)

命名规则:list_*=分页拉全量;iter_*=生成器;get_*=单对象;submit_*=写操作。
所有函数第一参数 store(dict,来自 services/stores.py),不接触凭证细节。

```
api/items.py
  list_items(store, *, published_status=None, lifecycle_status=None,
             limit=1000, max_offset=10000) -> (items, truncated)   # 分页模型1
  iter_all_items(store, stats=None, mode="full")
      # mode='fast' = 无参全量 + RETIRED 兜底两轮(catalog_sync 缺省即此档);
      # mode='full' = 逐状态 5 轮(api 层默认值,轮里仍含 STAGE),对拍/回退用。
      # ⚠ 2026-08-14 勘误:原写 5 轮组合器且列了 STAGE —— STAGE 状态已作废
      # (§3.1/§8.5 的枚举里都没有它),逐状态 5 轮也已按 §4.1 降级为对拍/回退用。
  get_item(store, sku)           # 单查;只作报表兜底 / 上架核对,禁止批量(旧教训:454 SKU=8min)
  count_items(store, status)     # GET /v3/items/count
  search_walmart(store, *, query=None, upc=None, gtin=None)         # DEFAULT 格式
  search_walmart_spec(store, *, upc=None, gtin=None, asin=None)     # SPEC 格式(跟卖路由)
  catalog_search(store, field, value)                               # 本店目录(field=itemId 无效,用 sku)
  get_spec(store, product_types)  # ≤20 PT/批
api/feeds.py
  submit_feed(store, feed_type, entries, *, workflow="", defer_settle=False)
      -> [{"feed_id","count","outcome"}] 逐切片结果       # 唯一提交口:schema 分发+切片+
                                                          # sanitize+ops.feed_log 防重+反查三态
  get_feed_status(store, feed_id)                         # 汇总
  iter_feed_items(store, feed_id)                         # 逐 SKU 明细(50/页自动翻)
  get_error_report(store, feed_id) -> bytes               # CSV
  find_recent_feed(store, feed_type, items_received, window_minutes=30,
                   *, since=None, expect_skus=None, recheck=True)        # 反查三态;
                   # since/expect_skus/recheck=False = pending 事后对账(只读)
  settle_deferred(store, settle)   # defer_settle=True 的延后结算:先反查后补交,最多 3 轮
api/prices.py
  put_price(store, sku, amount)                           # 单品(100/hour,慎用)
  # 批量走 feeds.submit_feed(feed_type="price");PRICE_AND_PROMOTION 尚未收录
  # (_SLICE_LIMITS 与 FEED_SPEC_VERSIONS 里都没有它,传进去直接 ValueError)
api/inventory.py
  put_inventory(store, sku, qty, ship_node=None)          # 不带 node = legacy 单仓;带 node 走端点 32(多仓批次 2,逐节点解析 status)
  list_inventory_nodes(store, expected_skus=None)         # {sku:{节点:数量}};分页模型4;单品兜底(端点 22)只在传 expected_skus 时才跑(catalog_sync 已撤接线,2026-08-28)
  list_inventories(store, expected_skus=None)             # ↑ 的求和包装({sku: 合计})
  get_inventory(store, sku)                               # 全节点合计(GET /v3/inventories/{sku})
api/orders.py
  iter_orders(store, *, created_start=None, created_end=None,
              last_modified_start=None, limit=200, stats=None)  # 分页模型2;
                                                          # 多店 async 并发在 api 内部:fetch_orders_bulk(stores, ...) 同步门面(§6.3)
  get_order(store, po) -> dict | None       # #31 单单详情(replacementInfo=true);404 返 None。
                                            # 下单时间的真相来源(2026-09-02):新单首见查;未经详情核对的存量行每轮查直到定稿
api/returns.py
  iter_returns(store, *, created_start, created_end=None, limit=200)
      # 分页模型3;⚠ created_start 是**必填关键字参数**,时间窗必须成对下发
      # (只传 start 返 400,见 §4.3 实证)。本行 2026-08-14 勘误:原写
      # `iter_returns(store)  # 无时间过滤,全量`,照抄直接 TypeError。
api/reports.py
  create_report_request(store, report_type, report_version, body=None)   # #34;429 → ReportQuotaError
  iter_report_requests(store, report_type, *, status=None, since=None)   # #35;逐页生成器,轮询走它、找到即停
  get_report_request(store, request_id)                                  # #36;兜底
  get_download_url(store, request_id) -> (url, expiration)               # #37
  download_report(url, proxy) -> bytes                                   # 预签名地址(经店铺代理)
  parse_report_csv(blob) / item_id_from_column(row) / item_id_from_url(row) / report_row_sku(row)
  payment_statement(store)                                # 含 sellerId 提取 helper
  available_recon_dates(store)
  iter_recon_records(store, report_date)
api/insights.py
  performance_summary(store, metric)                      # 8 指标;204=无数据是正常语义
  performance_report(store, metric) -> bytes              # xlsx
api/settings.py
  get_partner_id(store)                                   # lru_cache
  list_ship_nodes(store) -> {shipNode: 节点字段}             # #33,lru_cache;200 空解析抛不缓存
  list_carrier_methods(store) -> list[dict]                # #39,不缓存
  create_ship_node(store, node) -> dict                    # #38;4xx RuntimeError(确认未达)/ ShipNodeOutcomeUnknown(不明);成功清 #33 缓存
```

**明确不进 api 层的(业务规则,归 services/workflows):**
价格/库存同步 vs feed 的路由阈值、"价未变跳过"节流、上期回款 -14 天精确匹配、
反补 attempts 计数、dry-run 门禁(api 层无 dry-run 概念,cli 层强制)。

## 8. 官方核验结论(2026-08-05,7 问全部有果)与遗留问题

原 7 个待决问题的裁定:

1. **limit 上限 = 1000**(官方原文"cannot be more than 1000 entities per request",默认 20);
   旧 OpenAPI spec 的"≤50 仅 includeDetails"说法在现行官方文档中已消失(includeDetails 参数已除名)。
2. **item 类 feed 各 feedType 独立配额**(官方 Feed type usage limits 表 26-27 行逐条给值,两路核验计数差一行),
   MP_ITEM/MP_MAINTENANCE/DELETE_ITEM 各 10/hour、MP_ITEM_MATCH 20/hour;
   唯一共享桶是价格三件套 10/hour。"DELETE_ITEM 10/hour"从"零依据"变为官方背书。
3. **feedStatus 无 COMPLETE**(官方四值枚举三处文档一致);itemIngestionStatus 官方五值(含 INPROGRESS)。
4. **retire 语义**(2026-09-02 更正,依据 docs/sku_plan.md §4 的官方查证):官方 API 层面
   retire = 单品 DELETE /v3/items/{sku}(900/min,"permanently retire",catalog 更新至多 48h)——
   它**只退役不删除**,item 留在目录、lifecycle=RETIRED、内容/历史/评论保留,本质是把 end date 置过去。
   **unretire = 把 end date 改成未来**(官方 Item inventory FAQ:"To unretire an item, change the end
   date to the future … this API only retires the item, it does not delete it"),API 侧**没有专用的
   reactivate/unretire 端点** —— 原稿"API 无 reactivate"这句话本身没错,但读起来像"退役不可逆",
   而真正的口径是"可逆,只是没有专用端点,走 MP_MAINTENANCE 改 endDate"。
   ⚠ 退役 item 的 SKU 与 Product ID **不能给别的 item 用**(CA retireanitem)。
   DELETE_ITEM feed 官方明文"Deletions are permanent;
   需要可逆先 unpublish 或库存归零"。→ **批量下架工作流的设计选择**:
   若业务语义是"可逆下架"应走库存归零/RETIRE;若真要永久删除才走 DELETE_ITEM。
5. **枚举核验**:items/count 的 status 枚举含 SYSTEM_PROBLEM/IN_PROGRESS 但**无 STAGE**;
   getAllItems 响应 publishedStatus 文档描述 6 值(含 READY_TO_PUBLISH)但无机器可读 enum
   → api 层对未知 status 容错,不做白名单硬校验。
6. **inventory feed = 10/hour**(10MB),旧代码 50/hr 登记值是错的;MP_INVENTORY 才是 50/hour(**已无 BETA 标记**,2026-08-24 核验;本仓桶按 40/hour 保守配)。
7. **nextCursor 官方口径与实证一致**:"cursor 在所有翻页请求中保持不变,有效 2 分钟,
   过期返回 400 Invalid Cursor";offset ≤10000 官方明文。

六路对抗验证:C1-C6 **全部 CONFIRMED**(COMPLETE 卡死链条、假 dry-run、RETIRED 跨日重删、
cursor+offset 翻页模型、DELETE_ITEM 三处同构与容量 2628 条实测、清库存不存在)。
其中 C1 的严重性因官方枚举无 COMPLETE 而降级为"防御性设计要求"。

### 8.1 补充核验(2026-08-26,「提交 5xx」专题)

起因:2026-08-24/25 连续两晚,20:00 那一轮多家店的 MP_ITEM 提交被边缘 Akamai
回「Internal Server Error - Read」。查了四页官方(feeds / api-integration-usage /
rate-limiting / error-codes),四条结论:

1. **请求体 gzip:官方一个字都没提。** 四页均无 `Content-Encoding` / 压缩相关
   记载。→ **不做**。压缩几 MB 的 JSON 本可以把上传与源站读取时间同时打下来,
   但写操作靠猜不得:万一半接受半不接受,就是一笔状态不明的提交。
   要用先向 Partner Support 问明,或在**非破坏性** feedType 上实测。
2. **5xx 的官方处置是「retry with jitter」,逐条有原文**:
   `INVALID_SYSTEM_STATE(500)` = "Retry with jitter. If repeated, open a support
   ticket with examples.";`SYSTEM_ERROR(500)` = "Confirm Content-Type and payload
   format, then retry with jitter.";`DOWNSTREAM_SYSTEM_TIME_OUT(504)` =
   "Retry with exponential backoff.";平台可用性节 = "Retry with exponential
   backoff and jitter."。退避阶梯示例 **2/4/8/16/32 秒**,"Cap retries
   (for example, 5 attempts)"。
   ⚠ **抖动是官方明写的要求**。此前 `api/feeds` 只有一个**固定 30 秒**的二次
   确认,零抖动 —— 一批同时失败的店会在 30 秒后**再次同时**打过去,把洪峰
   原样复制一遍。已按官方阶梯 + 抖动重写(`feeds._backoff`)。
3. **429 之后官方要求降速续跑**,不是停:"Sleep until `x-next-replenish-time`,
   then **resume at a lower rate**"。→ `list_new._AdaptiveGate` 的降档阶梯
   (24→16→12→8→4,只降不升)与此同源。
4. **官方明确建议拆分大 feed**(feeds 页原文):"Keep your bulk files small
   enough to process reliably. **Split very large submissions into multiple
   feeds.**" —— 而 §5.1 现行策略是 MP_ITEM「单店单 feed 打包」、切片
   `(2000 条, 24MB)` 贴着官方 25MB 上限。**这是与官方建议相左的一处**,
   所有者 2026-08-26 暂未采纳切片(先上延后结算 + 降档看效果),
   留档待议:切片同时能把单次 5xx 的影响面从"整店"降到"一片"。

### 遗留问题(官方文档查不到,按保守处理并择机实测)

1. RETIRE_ITEM feed 是否仍被接受(guide 已消失、限流表无行、仅存枚举)——迁移 daily_cleanup 前实测。
2. **已核**(2026-09-02,SKU 改造批次 3 复核):DELETE_ITEM 删除后同 SKU 的重建等待期
   ——「wait for a 48-hour interval, and then set up a new item … using the same or a different
   SKU number」出自 **Marketplace 文档**
   ([Update my existing items](https://developer.walmart.com/us-marketplace/docs/update-my-existing-items)),
   不是原稿以为的"仅 1P 文档"。口径:**48h 后同 SKU 可重建**;GTIN 侧另记 24h 后可复用。
   本仓仍不复用旧码(码是免费的,复用只会把三条护栏的计数搅乱),这条记录的价值是
   「撞库/重上失败时不必怀疑是等待期没到」。
3. **已结案**(2026-08-26 三源复核,四代理交叉裁决):价格三件套共享桶三处官方一致 = 10/hour(rate-limiting 页脚注 + update-bulk-prices 页 + update-promotional-pricing 页逐字相同);6/day 只挂 feedType=promo 行(本仓无该路径)。promo 行内矛盾(单元格 6/day vs 脚注共享 10/hour)官方仍未修,但与三件套无关。生产从 6/day 上调为 **8/hour** 留余量;⚠ 将来若引入 feedType=promo 路径,须单独按 6/day 限流,不得并入共享桶计数。
4. GET /v3/feeds/{id} 明细 limit 50 vs 1000 官方两页矛盾——保守按 50。
5. **已核**(2026-08-26):被弃用的是 "Price management" **API 族/文档集**(Status 2025-10-24,
   Sunset 栏只有光秃秃的"2026",官方至今未给月日;旧 overview 页的 EOL 08-31-2025 已过期一年
   而端点未下线,属陈旧数据)。PUT /v3/price 端点页零弃用标记、仍列 100/hour,当下可用;
   但族级迁移可能无预告带走它——防御:断供即改走价格 feed(单品 PUT 与批量 feed 已是双轨显式函数)。
6. MP_MAINTENANCE 能否改价格/库存无官方明文——以 Get Spec 拉回的 schema 是否含相应字段为准。
7. 提交过时 spec version 的后果官方未写——registry 登记 + 每次上架季度性核对版本表。
   (2026-10-25 实见:在用的 0608 已从官方版本表整版消失,后果仍无官方明文;本次直接升 0829。)
