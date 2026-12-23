# 未完成工作总账(backlog)

> 2026-08-10 三路深查(文档承诺全量 / 代码孤儿扫描 / 事件账本·清理链·黑名单专题)
> 交叉合并的结果,每项带出处。**维护规则**:做完一项就删一行并回写对应文档的状态;
> 新发现的缺口先进这里再动工。plan.md 管"迁移到哪了",本文件管"欠了什么"。
>
> 状态标记:🔴 决策未决(等所有者拍板) / ⬜ 零代码 / 🟡 就绪未验收 / 📄 文档失真 / ⚙ 配置

## 一、黑名单/风控中心 —— 消费侧有了,收集侧整体为零

现状一句话:**新系统只会「读黑名单」,不会「产黑名单」。**
已有:`catalog.risk_product_types` + `catalog.brand_blacklist`(risk_sync 从飞书镜像)
+ `catalog.product_risk` 防呆视图;唯一实质消费方都是 `list_new`。

| 状态 | 缺口 | 出处/关键事实 |
|---|---|---|
| ✅ | ~~清理→品牌黑名单自产回路~~(2026-08-11 生产验收:渠道独立表 brand_err_hits(不与总清单去重,修掉"总表已有品牌进不了渠道"的建模缺陷)→ beyKyi 整表重写 2,012 行(总表认领 2,011 + 时间线推导 1);缺品牌候选走 brand_scrape 推采集闭环(非标准过滤 + 尝试台账防循环);实时链路 cleanup 尾段双落库:渠道表 + 否决闸) | `services/blacklist.py` / `workflows/brand_scrape.py` |
| ✅ | ~~BRAND_BAN_SHEET 缺 D 列~~(2026-08-11 已补登记;risk_sync 现把 D 列 ASIN 镜像进 src_sku,空不覆盖) | — |
| ✅ | ~~ASIN 黑名单~~(2026-08-11 PG 侧+投影生产验收:按标准 asin 重灌 56,812 行;numeric 1,739 键原文兜底。**2026-08-12 上架拦截消费方接通**:blacklist.load_banned_asins → list_new 闸门链(去重后、防呆前)+ match_listing 三道闸,N/F 列写来源与类别) | `services/blacklist.py` |
| 🟡 | **BIZ-CN 独立维度:收集侧已单列**(两张黑名单表 biz_cn 布尔列,`blacklist.is_biz_cn` 独立判定)。余:PT 5 维度预警里的 BIZ-CN 聚合——**后置**(所有者 2026-08-12:等给出具体数据再考虑处理) | `services/blacklist.py:68` |
| 🟡 | ~~`risk_sync` 无调度~~(2026-08-17 起进调度:`blacklist` 任务每天 15:00 跑 `risk_sync blacklist_push`)、生产验证未做(env 模板已补齐 2026-08-11) | `registry/schedule.py:78` / `docs/listing_plan.md:103` |
| ✅ | ~~match_listing 不过风控闸与防呆~~(2026-08-12 接通两道闸:SPEC 交叉字段过 risk_gate(PT/品牌)+ asin_blacklist(交叉 ASIN);交叉不出的字段跳过该道闸;命中写 F 终态,清 F 重排队。同日曾附加"删除史/GTIN 删除史"拦截,**当日按所有者口径拆除**——防呆=黑名单,不看删除史) | `workflows/match_listing.py:_gate_reason` |
| ✅ | ~~UPC `gs1_restricted_prefix` 6,665 条历史黑名单~~(所有者拍板 2026-08-12:**不需要管**,不导入) | — |
| 🔴 | PT 5 维度风险表 / 禁售政策知识库 / TRO·商标黑名单 / 新审核系统三表(~25k 行):跨仓,迁移边界未定 | `docs/legacy_survey.md:2000-2001,1806,1915,1954,1963` |
| ⬜ | "飞书表停用后的接班者"——产品中心黑名单增量脚本,四处文档承诺零代码 | `services/risk_gate.py:9` / `workflows/risk_sync.py:11` / `docs/listing_plan.md:80-82` / `refdata/schema.sql:225-227` |

## 已拍板(2026-08-11,所有者六条)

1. **品牌名来源**:从采集库读 `catalog.products.brand`(前置早已就位)。
2. **「禁止品牌收集」D 列语义**:溯源列(该品牌来自哪个 SKU);**去重按品牌**。
3. **ASIN 黑名单表已建**(收):wiki `UhZJw3EtsiFN9skbG0Ac24Dgn4b` / sheet `mPwUBu`,
   列 = 黑名单ASIN / 来源 / 日期;来源格式 = 「沃尔玛-〈13 类之一〉」
   (过期/禁售/品牌/价格/知产/限类/药品/信息/内容/特殊/审查/系统/其他),
   日期 = 入库日期。与邮编黑名单同一个 wiki 承载。
4. **品牌黑名单表已建**:同 wiki / sheet `beyKyi`,
   列 = 黑名单品牌(后台报错集成) / 来源 / 入库日期 / SKU。
5. **41.7 万行建模方向**:按 ASIN 去重后远小于 41.7 万;同一 ASIN 的多次报错
   保留**时间线**形态(⇒ 事件表,不是 per-run 快照平移);报错要能挂到产品,
   但产品库缺行的 ASIN 怎么办(建 stub 行 vs 只进事件表)**待定**。
   → **导入骨架已就绪**(cleanup_history_import,2026-08-11):时间线折叠进
   product_events(occurred_at=旧 run_ts,擦净重灌幂等)、seen 对进
   ops.cleanup_seen_categories、brand_cache 进 ops.dedupe;预览模式先探测
   旧表列名/类别分布再 apply。缺产品行不阻塞(事件不依赖 products 行)。
7. **ASIN 黑名单入选口径**(2026-08-11):只有永久禁止类进表(沿旧规则
   B/C/E/F/G/K),13 类词表只是来源列的格式约定。
6. **DELETE 防重口径**:旧的自然日防重是"一天跑 4 次"的产物,现按日执行,
   改**滚动 48h**,且**仅限 feed 无终态的**;有终态但商品又被扫到(= 提交成功、
   沃尔玛给了结果、实际没删掉)⇒ **直接再执行,不等 48h**。
8. **两张品牌表角色**(2026-08-11 厘清,曾混过一次):「黑名单品牌总表」
   (jF8dOw,FEISHU_BRAND_*)= 各渠道人工归拢的总清单,飞书→PG(risk_sync);
   「黑名单品牌(后台报错集成)」(beyKyi)= 沃尔玛后台渠道,PG→飞书
   (blacklist_push,源=brand_err_hits),**渠道不与总清单去重**。
9. **sku≠asin 两列口径**(2026-08-11):sku=沃尔玛侧订货号原文,asin=源头
   标准码(services/sku_asin 唯一规则出处,record_many 自动清洗,存量走
   sku_normalize);黑名单身份 = coalesce(asin, sku)。
10. **采集库缺 asin 走推送采集**(2026-08-11):不设邮编不截图;非标准 asin
   过滤 + 尝试台账,防无限循环(workflows/brand_scrape)。

## 二、问题商品清理链 —— 旧 7 个 Step 只迁了中间一段

| 旧 Step | 状态 | 说明 |
|---|---|---|
| Step 0 监管合规删除(飞书 eGjQRX) | ✅ | **不迁**(所有者拍板 2026-08-11:与 product_clear 是同一能力,不再另做——删除/停用登记走「商品停用删除表」一条通道;旧表 eGjQRX 与其 F 列幂等锚点随旧系统退役) |
| Step 1/1.5/1.6/2 识别/反补/停用/删除 | ✅ | `problem_product_cleanup`,2026-08-07 生产验收 |
| Step 3/4/5 报表(错误统计/店铺汇总/每日问题商品) | ✅ | **不迁**(所有者拍板 2026-08-11:以后需要数据让 AI 直接读库,不再维护飞书报表)。"累计语义保不保留"之争随之消解——且事实上口径早已动过:BIZ-CN 已独立成维度,旧口径本就没被逐字沿用 |
| Step 6 品牌采集 | ✅ | 2026-08-11 生产验收:brand_err_hits 渠道表 + beyKyi 2,012 行;缺口补采走 brand_scrape(预览→推采→摄取→入账闭环) |
| Step 7 黑名单同步 | ✅ | 2026-08-11 生产验收:ASIN 表按标准 asin 整表重写 56,812 行 |

旧数据入库:✅ **三笔全部完成**(2026-08-11 生产实跑,cleanup_history_import):
- error_items 485,345 行 → 变迁事件 239,253 条(时间线折叠;擦净重灌数与首跑
  完全一致,折叠确定性有实证)
- seen 207,355 对 → ops.cleanup_seen_categories
- brand_cache 2,609 个 ASIN → ops.dedupe('cleanup:brand_asin');
  **pending_batches 实为 0 条**——「在途批次结果永久丢失」的担忧自动消解
实操沉淀:seen 真实形状 {"seen": [[SKU, 码], ...]} 其实一直记在
legacy_survey.md:1350,写解析器前先 grep 摸底文档;seen/brand 参数传反已有
形状指纹护栏,文件检查已前置到重活之前。

待确认:
- ✅ ~~DELETE 防重口径~~(2026-08-11 拍板:滚动 48h 仅限无终态,有终态又扫到直接重发——见「已拍板」第 6 条;cleanup 完善时落实)
- ✅ ~~存量 feedId 历史回查~~(所有者拍板 2026-08-12:**不做**——feed 要完全有结果后才算完成,三态防重已覆盖,无需回查)
- ✅ ~~RETIRE_ITEM 与 DELETE 职责边界~~(所有者拍板 2026-08-13:旧脚本重复实现,product_clear 已覆盖相关功能,不再纠结)

## 三、产品事件账本(catalog.product_events)

- ✅ ~~事件码清单不一致 / 无代码常量~~(2026-08-11 已修:常量 + EVENTS 成为唯一出处,record_many 对未登记码抛错,schema.sql/db_schema.md 清单降级为指路;发出点与读侧 SQL 全部改绑常量)
- 🟡 **审核五列已接通(2026-08-12,分配 A0),入库/审核事件仍未接**:~~`workflows/audit_sync.py` 直连审核系统库回流五列,待生产验收~~ —— **audit_sync 已撤销**:审核系统迁入本仓后,审核结论由 `workflows/product_audit.py` 直写 `catalog.products` 的 audit_status/audit_reason/audited_at/audit_version 五列,全仓已无 audit_sync 引用;product_ingest 仍不写账本,入库/审核**事件**保持休眠(接缝在 `services/product_events.py` docstring,届时补常量)
- ✅ ~~只写不读~~(2026-08-11:`status_changes` / `feed_failures` 两个读侧视图平铺 jsonb,AI/人工直接 SELECT;`list/match_submitted` 计入 risk 视图 submit_times;`retire_feed_success` 属回执流水,读侧走 feed_failures 之外的 ops.feed_items,不另建)
- ✅ ~~product_risk 只按 sku 聚合~~(2026-08-11:**身份键修成 coalesce(asin, sku)**——原按订货号原文聚合,三段式 sku 名下的删除史拦不住同 ASIN 换号重上,而 list_new 拿 ASIN 查,防呆实际是漏的;新增 `product_risk_store` 店铺维度;list_new 防呆理由带证据列(计数+最近移除时间),listed_times/last_removed_at 有了读者。**拦截条件口径**(所有者两次拍板 2026-08-12,后者为准):**防呆=黑名单,不看删除史**——拦"出现过侵权/审查等拉黑类别"的(asin_blacklist/brand_blacklist),不拦"因产品问题删过"的(可修复类删除后重上是正常经营)。product_risk 视图降级为纯查询档案;曾短暂上过"有删除史即拦",当日拆除。"不明原因消失"史(item_missing 且从未提交删/停=疑似平台下架)只提示不拦截(unexplained_missing 标志,list_new 摘要报警)。"要不要拦停用史"之争随之消解——停用同样看拉黑类别,不看动作)
- ✅ ~~旧库历史导入~~(2026-08-11 完成,见第二节:485,345 行 → 239,253 条时间线事件,occurred_at=旧 run_ts)
- ✅ ~~sku≠asin~~(2026-08-11:product_events 加 asin 列,record_many 自动清洗
  + sku_normalize 存量补填;残余 numeric 1,739 个 item id 键倒查零命中,
  原文兜底,等 walmart_items.item_id 覆盖扩大后重洗)

> ✅ 已核实非缺口(防止再被误报):`maintenance_submitted` **有生产者**——
> `problem_product_cleanup.py:61` 反补路径在发(动作表里 "relist" 直接绑 `product_events.MAINTENANCE_SUBMITTED`),"反补满 2 次转删"计数是通的。
> 2026-08-10 一次代码扫描曾误判为断链(grep 漏了作为参数传入的字面量)。

## 四、死表 / 死列 / 僵尸登记

- ✅ ~~`listing` schema 架空双表~~(2026-08-12 workflow 逐一核证零代码引用后清理:`listing.tasks`/`listing.upc_pool` DROP,schema.sql 退役清理节;legacy_reference.md:74 落点同步改正——UPC 池已拍板不迁)
- ✅ ~~orders.orders / order_center 视图~~(2026-08-12 清理:视图零读者直接 DROP;旧表带"仅空表才删"守卫防手滑)
- ✅ ~~catalog.products 十列死列~~(2026-08-12 判定:**assigned_upc/listing_attrs/last_feed_id/store/owner 五列删除**(零读写,职责被 catalog.upc_pool/llm_cache/ops.feed_log/飞书上架表接管);**audit_* 五列保留**=二期审核接缝,三处登记一致,非遗忘死列——同日由分配 A0 的 audit_sync 接通写入,见第三节)
- ⬜ `LISTING_SHEET` R~U 四列(L3 暂缓遗留,`registry/resources.py:470-476`);listing_sheet 实际靠硬编码 range 坐标写列,columns 元组的"唯一权威"被绕过
- 🟡 只写不读的列(2026-08-12 逐列核证,三种命运):`ops.perf_problem_orders` 14 业务列**留着**(所有者拍板 2026-08-13:已映射到飞书多维表格,是运营参考数据);`ops.scrape_failures.error_detail` **仍是零程序读者**(⚠ 2026-08-14 订正:上一版写它"有读者(v_scrape_failure_stats 视图)"——但那个视图**自己**全仓零引用,拿它当读者是循环论证,会一直给下次盘点提供假证据。视图与列都保留:视图是人工/AI 排查采集失败的聚合面,与 catalog.product_risk_store 等四个视图同性质;error_detail 是 variant_offset 的 `page=<实际ASIN>` 唯一载体),status/retry_count 零读方但为采集契约镜像,随上一条一并保留;`catalog.snapshots.completeness_ok` **保留**(db_schema 登记的人工排查维度+采集契约字段);`catalog.llm_cache.hit_count/last_hit_at` **保留**;清理器**暂不做**(所有者拍板 2026-08-13,上量后再议)
- ⬜ `ops.cleanup_seen_categories`(20.7 万对):原定消费方是 Step 3/4/5 报表的累计数,报表不迁(2026-08-11 拍板)后**暂无消费方**——数据保留,AI 读库出数时可用,不删
- ⚠ `ops.runs` 无程序读方——**设计如此**(人工/看板存档),不算缺口,记录在此防误报
- 🟡 **死店 walmart_items 冻结行**(2026-08-12 核实):catalog_sync 只扫凭证表活店,店铺从凭证表停用/删除后其行**永久冻结为"在架"**(missing_since 恒 NULL)——当前污染三个消费方:①在线产品总表投影死店商品常驻 ②list_new 全局 ASIN 去重闸被死店 SKU 永久占位 ③maintenance 每轮对死店行生成意图再"凭证缺失跳过"。处置**已落代码**:`workflows/store_release.py` 整店释放时同步标 missing_since(缺省开,`-p mark_offline=0` 可关),并有 `-p dead=1` 批量清死店(所有者 2026-08-22);名录权威 = 凭证表「启用」勾选(`stores.enabled_names()`)。余存量清单核对(`docs/allocation_plan.md` §9.4「死店冻结行」)

## 五、决策未决汇总(等所有者拍板,阻塞下游)

3. ✅ ~~AMZ_IN_STOCK_QTY 终值~~(所有者拍板 2026-08-12:**定 10**,文档已划待定)
5. ✅ ~~listing 的 channel 口径分叉~~(所有者确认 2026-08-12:现行代码为定稿——读 `raw->>'is_fba'` 分两套区间,采不到不定价不上架;listing_plan 过时行已勘误)
6. ✅ ~~outcome=not_found~~(所有者拍板 2026-08-12:比照 TERMINAL **直接建议拒绝**,不再重采;已落代码 services/order_audit.py + 用例)
7. 🔴 TRO/商标/新审核系统三条跨仓黑名单链的边界(**暂放**,所有者 2026-08-12;已备边界建议:数据快照现收/审核功能二期建/TRO 采集链不进本仓)
8. ✅ ~~退款能力~~(所有者拍板 2026-08-13:**不纳入**,显式排除;蓝图预留位保留不实现)
9. ✅ ~~密钥轮换~~(所有者拍板 2026-08-12:**忽略**,不处理)
10. KPI 8 个阈值真告警 + 日报群发(**暂放**,所有者 2026-08-12;方案已备:daily_report 尾段扫 ops.store_kpi_daily 阈值,webhook 配好即生效)
11. ✅ ~~AK 图片历史截图~~(所有者拍板 2026-08-12:**不迁**,留旧表归档备查;新链路截图已在正常跑)
12. ✅ ~~missing_since 清理~~(所有者拍板 2026-08-12:**永不删**——技术上事件在 product_events 独立账本不受主表影响,但保守留行;db_schema.md 已回写)

## 五之二、逐条测工作流(2026-08-17 起)发现的问题

> 本节记「测试会话实测撞出来的」缺陷。已修的写清落在哪;所有者说先不修的
> 原样留着,别再重复报一遍。

| 状态 | 问题 | 出处/关键事实 |
|---|---|---|
| ✅ | ~~`-p store=` 打错名字静默少跑而且报成功~~(2026-08-17 修:`load_stores` 有名字落空就抛,分「在册但被过滤」/「查无此店」/「快照兜底分不出」三档) | `services/stores.py:load_stores` |
| ✅ | ~~失败通知只发 traceback 最后一行~~(2026-08-17 修:`cli._err_brief` 发整条消息。生产实见 catalog_sync 那次,飞书收到的整条通知是 `For more information check: https://…/400)`——整条消息里最没用的那一行;取"最后一行"只对**单行**异常成立,而本项目的失败摘要恰恰是多行的) | `cli.py:_err_brief` |
| ✅ | ~~换 token 的 400 判整轮失败~~(2026-08-17 修:沃尔玛凭证被拒回 **400** 不是 401,此前以 httpx 原生异常落进泛化 except ⇒ 一家店坏掉判整轮失败,而回 401 的同类店走"跳过、整轮成功"。已转 `StoreDeadError`;配套加"零店完成即判失败"防新静默口子) | `api/_client.py:get_token` / `workflows/catalog_sync.py` |
| ✅ | ~~`StoreDeadError` 两处只传一个参数~~(2026-08-17 修:真触发时抛 `TypeError`,不被 `except StoreDeadError` 接住 ⇒ 整轮判失败而非跳过该店,消息里也没有店名和状态码。加了 AST 用例钉住参数个数) | `api/reports.py:160` / `api/returns.py:44` |
| ⬜ | **`store=` 与 `stores=` 不统一,而 cli 不校验参数名**(所有者 2026-08-17:**记录,先不修**)。全项目只有 `ping_stores` 用复数 `stores=`,其余 17 条用单数 `store=`;参数名打错被静默吞掉 ⇒ `catalog_sync -p stores=A085` **跑全部店**、`ping_stores -p store=A085` **ping 全部店**,都不报错。在「缺省即真跑」下逐条测试尤其容易踩。规避:除 `ping_stores` 外一律 `-p store=`。三档修法(小:ping_stores 兼收单数 / 中:抽共用参数积木 18 处各一行 / 彻底:工作流声明参数名 + cli 层护栏)——彻底那档建议等 #36 落地再做,否则大面积冲突 | `workflows/ping_stores.py:38` vs 其余 17 条;`cli.py` 无未知参数校验 |
| ⬜ | `catalog_sync` 在**凭证表一家可用店都没有**时 `return "店铺凭证未找到"` 报成功(与上面"零店完成"同一类,但走的是 pool 之前的早退分支,本轮未动) | `workflows/catalog_sync.py:138` |
| ⛔ | **`maintenance_scan` 不向飞书投影建议**(2026-08-17 做过一版又撤除,所有者:「已确认执行内容无误,不需要再向飞书写入」)。⚠ 撤除前生产实跑暴露一个真坑,**谁要重做必须先解决**:两端算「建议」的方式不一样 —— 扫描件按 kind 取 `KIND_LABEL["delete"]='删除'`,执行件 `_record` 取 `it.get("label")`,而删除意图在 `maintenance_intents:597` 被塞成 `删除(<原因码>)` ⇒ 键对不上、每行都查不到、整行追加,**两边都不报错**。连接键必须两端同一个函数算出来。第二个坑见 `maint_sheet` 头注(水位跨过没有 feedid 的半行) | `services/maint_sheet.py` 头注 |
| ✅ | ~~审核把「无货」报成「采集缺字段」~~(2026-08-17 修:`stock_block` 三档 unavailable/no_buybox/out_of_stock 收成唯一出处,维护链与审核链共用**原因码**、措辞各归各链) | `services/order_audit.py:stock_block` |
| ⛔ | **`problem_scan` 的逐行建议不投影**(所有者拍板 2026-08-17:**不需要进表,也不需要导出**)。⚠ 它与 `maintenance_scan` 形状相同(同产 `ops.dispositions`、同由危险执行件消费),后者做了飞书投影 —— **两者的差别是所有者的决定,不是遗漏**,别再当缺口提。要看明细直接读 `ops.dispositions`;原「错误商品记录」表 2026-08-11 已拍板裁撤 | `workflows/problem_scan.py` |
| ⛔ | **`order_audit` 等截图的 180 秒不是 bug**(2026-08-17 核采集器源码):截图行建批次时就为每个 ASIN 预建(`common/pgdb/tasks.py:211`),由**独立子进程**渲染(`worker/engine.py:2345`)——任务完成 ≠ 截图完成,采集侧自己的 `status="completed"` 也要求 `screenshots.open==0`。日志那句「数据已采完」正说明任务信号读对了。唯一白等的情形是任务失败后其截图槽位永久 pending(代码注释已记) | `workflows/order_audit.py:_SHOT_GRACE_SEC` |
| ✅ | ~~**批次状态收口漏洞:超 20 分钟 wait 的批次永远停在 running,截图永不上传**~~(所有者 2026-09-24 生产诊断:9/23 13:23、9/24 13:22 两批耗时 20'43"/26' 超 wait 上限,远端已完成并出图;下一小时快照经全局泵到齐、`_SETTLE_SQL` 先把组合标 done,而批次复查只查「还有 pending 组合」的批次 ⇒ 永远不再问;取图门禁只放行不在途批次 ⇒ 3 天窗口 12 行现成的图永不上传。修:`_OPEN_BATCHES_SQL` 并上「台账仍在途」的批次,在途超 24h 仍未落定按 timeout 收口) | `workflows/order_audit.py:_OPEN_BATCHES_SQL / _INFLIGHT_STALE_HOURS` |
| ✅ | ~~**审核借用别的批次的快照,截图关联不上**~~(所有者 2026-10-17 生产诊断,订单 129129169167932:旧系统 09:44 批次采了同 ASIN 同邮编,10:21 审核直接复用那份快照;取图只查本链台账 ⇒「无批次」;且复用到的是 35 分钟前的价)。所有者定稿**每次的数据都是新鲜的**:`_SNAP_SQL` JOIN 台账只收本链请求之后落地的快照 + 行级 `_fresh_for`(请求须晚于本行 created_at)⇒ 没为这一单采过就本轮自己采;judge 把 batch_name/source_id 落进 audit_detail,`_payload` 先按它取图、老行回落台账;`_MARK_PENDING_SQL` 在上次请求已 done 时重置重试窗口 | `workflows/order_audit.py:_SNAP_SQL / _fresh_for / _prefer`,`services/order_audit.py:from_snapshot` |

## 六、配置与安全(便宜,但都在裸奔)

> ~~**整节后置**(所有者拍板 2026-08-12)~~ —— **2026-08-17 这一节的主体已完成**
> (备份、盘旧调度、挂调度全部做完,见 `docs/production_cutover.md` §九)。
> 剩下的只有几个 env 值,标 ⚙ 那几行。

| 状态 | 项 | 后果 |
|---|---|---|
| ✅ | ~~**backup 工作流零代码**~~(2026-08-13 落地 `workflows/backup.py`:`-Fc` 先写 `.part` → `pg_restore --list` 校验 → 原子换名;2026-08-13 生产首跑 1554.5 MB 过校验;2026-08-17 起每天 02:00 自动跑) | 结案 |
| ✅ | ~~**FEISHU_WEBHOOK_URL 未配** ⇒ 通知没人看~~ —— **这条早就不成立了,别再照它报**(所有者 2026-08-17 纠正)。`api/feishu.notify()` 的**第一条路是应用身份直发**(`FEISHU_NOTIFY_TO`,`im/v1/messages`),webhook 只是切换期的第二条退路;生产用的是应用直发,通知正常发出。⚠ 我在本轮把这条陈述从这里抄进 README 还加重了一遍 —— 教训:**"文档里写着没配"不是"没配"的证据**,证据是 `notify()` 的代码与生产日志 | 结案 |
| ✅ | ~~**FEISHU_LIMITS_\*** 未配~~ —— **2026-08-17 所有者已配好**。它是「上下架限额表」的 app_token/table_id(`registry.RETIRE_LIMITS`),没配时最要紧的两处是**静默降级**:倍率读不到 ⇒ 区间内的产品一律定不出价、只有出界品能上(300% 兜底);`库存特殊要求=0` 名单为空 ⇒ 该清零的店一件没清。两者都不报错 | 结案 |
| ⚙ | **READONLY_DB_PASSWORD** 未配(所有者 2026-08-17 确认) | ⚠ **不阻塞任何链**(此前这行写"各自阻塞一条链",不准)。它只在 `db_init` 里决定要不要建 PG 的 `readonly` 角色,给 Metabase/NocoDB/AI 的 MCP 只读连接用。想让 BI 或 AI 直连读库时填上再跑一次 `db_init` 即生效 |
| ⚙ | **SCRAPER_EXPORT_TOKEN** 未配(所有者 2026-08-17 确认) | 采集侧契约是**鉴权可选**(采集侧没配 `EXPORT_TOKEN` 时放行),所以本地/内网现在正常工作,`api/scraper._headers` 每进程告警一次。⚠ **采集服务上公网/VPS 那天必须两侧同时配**同一个值 —— 不配就是导出接口对全网开放 |
| ✅ | ~~**旧调度未盘清**~~(2026-08-17 所有者已停掉旧 erpAPI 的全部定时任务并核对:旧冲突的订单/KPI 调度原本已 `PAUSED`/`disabled`;`walmart-daily-cleanup` 那条也在 gpt 侧,随之一并停) | 结案。⚠ 旧上架/审核 worker **仍在跑**,是所有者的决定(不写表,留作备用),不是漏停 |
| ⬜ | `docs/legacy_schedules/` 归档目录不存在(plan.md:231 回滚预案要求删除旧调度前先归档) | 切换已完成,这条降为"旧配置没留副本";真要回滚只能靠旧仓库 |
| ⬜ | 旧仓库 `类目映射/.git-archive` 内嵌 git 仓含 7 个未推送 commit,归档前必须处理(legacy_survey.md:2172);`active/extract_pt_templates.py` 不是归档脚本,plan.md:202 "留在旧仓库归档"措辞会切断 erp-core 链(:2171) | 归档动作有前置 |
| ✅ | 新仓库无 `.claude/settings.json`,旧仓的 bypassPermissions 未被继承(已核实) | 结案 |

## 七、就绪未验收 / 调度 / 切换(概览,细节在 plan.md 各行)

> 调度/切换整体后置(见第六节批注)。验收进行中:**所有者 2026-08-12 起每日实测
> 在线产品拉取(catalog_sync)、几种订单拉取、日报拉取**。

- 生产验收:~~product_refresh(维护链前置,一次没跑过)~~(2026-08-13 生产实跑,此后每天随 `product_chain` 13:00 跑)、maintenance 清零、RETIRE_ITEM 实测(**`registry/resources.py:99-106` 明写 RETIRE_ITEM 的 spec 1.0 只是旧系统实测值,迁 daily_cleanup 前必须实测端点仍可用**)、risk_sync、upc_sync、match_listing(--execute 前置对拍)、kpi_history_import apply、KPI 看板建表首刷、returns_sync/catalog_sync 全店与对拍(**每日实测中**)、daily_report 双算对拍收口(**每日实测中**)
- ⚠ **kpi_history_import 店名无核对**(2026-08-12 核实):导入店名=旧 workbook sheet 标题,原样入库零核对——若与现凭证表店名不同,(store, data_date) 主键下新旧名**静默分裂成两个店**。apply 前人工核对 72 分页标题与凭证表店名是否同套(样例形态 A085朱丽霖,大概率同套但从未核对过);order_history_import 的 excel 店名("1杨宜凡" 式)已确认是另一套,预览会列分布(维度化统计下旧名行只进全局视图,不污染店×类目,`docs/allocation_plan.md` §八「销量统计维度化」)
- **涨跌幅闸**(`services/maintenance_intents.py:72`,所有者 2026-08-07"暂不需要"):改价安全阀,上量前建议重议 —— 2026-08-26 全局 5000/类闸废除后更该重议(错价面不再被数量闸封住)
- ✅ ~~挂调度:全部工作流一条没挂~~(**2026-08-17 全部上线**:launchd 2 条 + 智能体 9 条,顺序硬约束 `catalog_sync → product_refresh → product_ingest → maintenance` 收在 `product_chain` 一条链里;`feed_poll` 每半小时。唯一出处 `registry/schedule.py`)
- ✅ ~~停旧 cron 五条~~(**2026-08-17 所有者已全停**并核对;旧上架/审核 worker 按所有者决定保留当备用,不写表)
- 采集侧一周连续验收(scraper_migration_brief.md:245)未开始;两侧契约副本的定期对账机制未建(:113-116)
- 连续无货 15 天删除条:2026-08-23 前恒空(采集 08-08 才接线),**该日期已过,待复查**(判据搬到 `services/maintenance_intents.py:100` 的 `LONG_OOS_DAYS` 与 `delete_intents`;同一窗口 2026-08-25 起分出「渠道不符 N 天」、2026-09-14 起再分出「二手 N 天」两档)
- Phase 1:✅ ~~令牌桶~~(2026-08-12 完成:稀缺桶落 ops.rate_events 跨进程共享,PG 不可达 fail hard——所有者拍板;详见 plan.md Phase 1)、✅ ~~async 订单拉取~~(2026-08-13 完成:fetch_orders_bulk 跨店并发,order_sync 已接线)、feeds errorReport 下载(P3 可选)
- ✅ ~~历史数据迁移总批次~~(所有者逐项拍板 2026-08-12,**整批关闭**):
  上架表 26 列**不迁**;UPC 池 12 万行**不迁**(还有用的 UPC 所有者手动写入
  现 catalog.upc_pool);旧 pending_feeds **不处理**(所有者自己在旧系统看);
  retry_state 永久淘汰名单——历史报错已导入 product_events 且黑名单库已建,
  **视为已完成**;maintenance.db 旧维护记录**不迁**;settlement 账期对账明细
  旧系统本就没有(只有总对账单),**无需迁移**

## 八、上架续迁缺口(2026-08-12 旧仓 erpAPI 全量对照,三路并行调研,证据在 listing_plan.md 续迁节)

**P0 — 真实业务缺口(所有者批复 2026-08-12,同日实现)**
- ✅ **K=Unknown 自愈**(批复:接受,判据加 feed 轮询结果与产品事件时间线):`listing_sheet.heal_unknown` 反哺器(feed_poll 挂载)——源① ops.feed_items 按 (店铺,SKU) 反查 MP_ITEM 最新终态:success/审核中→K=Yes+L=feedid+O/P/Q 回填,UPC 标已用;failed→K=No+O=FAILED 进限次重试通道,UPC 回收;SKU_LOCKED→只落 O 移交自愈链;源② catalog.walmart_items 在架→K=Yes(L 保持原样,**不造伪 feedId**,旧 healed: 前缀契约整个消掉)。三层防护按新形态映射:目录读空→源② 本轮停用;**"查无"永不负向写**(K=No 只来自 feed 终态)——旧 80% 熔断与 48h 豁免所防的负向误写路径在新形态下不存在
- ✅ **跟卖库存**(批复:同意):`maintenance_intents.match_inventory_intents`——source_type='match' 在架且库存 0/未知 → 补到 MATCH_INVENTORY_QTY(默认 10)。走 maintenance 唯一库存写路径(不在 feed_poll 推:反哺器"只读沃尔玛"契约不破);stockzero 店排除,解除后自动回补=清零/回补不对称一并修掉。⚠ 手动清零单个跟卖品会被回填,单品停售走停用/删除
- ❌ **闸门前淘汰计次**(批复:**否决**——每次都有新价格/库存数据,这次不在下次就可能在;怕烧 LLM 把便宜过滤放前面即可)。现行顺序已满足:全部闸门与数据过滤在前,LLM/领 UPC 只对配额切片后的幸存行执行
- ✅ **缺数据自动推采集**(批复:接上闭环):`list_new._push_scrape`——数据源缺席 ASIN 推采集批次 `listing_gap_<北京日>`,撞名(BatchExistsError)=当天已推不重推,增量次日随新批次;dry-run 只报数不推;推送失败不阻塞上架
- ✅ **配额切片后置**(批复:配额以成功提交为准,淘汰放切片前):list_new 重排——先过全部闸门+数据过滤+定价,幸存者按店切配额;超额行不写终态,次日配额刷新自动续上
- ✅ **manufacturer 双字段风控**(批复:接受):amz_source 契约顶层加 manufacturer(取 slow 段);risk_gate.check 增第四参,品牌+制造商都查(文案去品牌词 force_amazon_copy 早已两字段都洗,无需改)

**P1 — 回归/契约类(2026-08-12 接线批次三,全部落地)**
- ✅ 跟卖:重量留空默认 1 磅(match_feed 补回旧 DEFAULT_WEIGHT);"预检失败"移出终态、每轮自动重新预检(网络抖动不再永久停摆)
- ✅ 淘汰行回显 C/H/I/J(listing_sheet.write_data_cols:拉到数据的淘汰行写标题与价库,算出定价的连 J 一起;待提交行仍由 write_submit_cols 写全套不重复)
- ✅ attrs.weight 形态可见性:ShippingWeight 兜 1.0 磅的行数进 list_new 摘要(持续大面积出现 = 采集契约 weight 形态对不上,凭摘要触发核实)

**P2 — 能力补齐**
- ✅ ~~update_listed 五个维护字段集~~(所有者拍板 2026-08-13:**不需要**)
- ✅ ~~只读健康视图 cli.py health~~(所有者拍板 2026-08-13:**不要**)
- ✅ LLM 校验失败 payload 落盘诊断(2026-08-12:必填缺失行落 `<DATA_ROOT>/logs/llm_raw_*.json`,含 missing/notes/两段载荷)
- ✅ 三条实证抢救(2026-08-12 全部落位):日期字段硬闸进 mp_conform(第 5 轮,格式感知比 endDate 单点更广);PROHIBITED 三违禁码进回执分类(O=PROHIBITED 永不重试,heal 同步处理);"UPC 领过永久不再用"口径留档(历史迁移已关闭;该口径在 upc_audit 与未来注入校验中使用)
- 🟡 变体分组(**决策层与载荷层已落地** 2026-08-15;**2026-09-07 组号改不透明码**,
  余 list_new 生产验收(变体家族)):变体组 ID 不再是 `vg_<父 ASIN>` —— 那等于把
  亚马逊 ASIN 从后门递给沃尔玛(sku_wiring_audit G-7 目标级漏洞)。所有者定稿三条:
  新登记表 `catalog.variant_groups`((店, 家族键) → 不透明组号,唯一发号出口
  `services/sku_codec.mint_group_code`,发号点在 `list_new._prep_rows` 的抽码事务里)、
  **存量组不回改**(在架成员的 `vg_…` 原样登记沿用)、**不许拿 ASIN 取哈希**当组号。
  `variant_group.group_id` 改名 `family_key` 并去前缀,家族键只当查表键、永不外发。
  验收步骤见 `docs/sku_plan.md` §9.13(db_init 两遍 → dry-run 看"组号待发(家族键 …)"
  → 真跑一小批 → 同族第二批必须进同一个组)。原文:`services/variant_group.py` + `mp_conform.ensure_variant_bag(plan=...)` + `list_new._variant_plan`。⚠ **先决条件当初写错了**:不是「采集契约顶层暴露三字段」——数据一直在 `catalog.snapshots.raw`(生产实证 358,743 条有 variant_attributes、262,933 条有 variation_asins),之前判断卡在采集侧是**只翻了 products.slow**。`slow.variant.theme` 确实曾恒空,但那是采集侧导出的 bug(按 ':' 切、实际格式是 '='),已由采集侧 dad8f60 修复;即便修好也**只给维度名不给取值**,分变体要的取值仍只能从 raw 取。跨店重定向与 LLM remap 按原计划砍掉(20 个维度手写映射表);`full_set >= 10` 伪组闸**不抄**——采集侧 twister 版已用真实家族键取代会混进广告 ASIN 的旧正则

  ✅ **多维已补齐**(2026-08-17;此前是**漏的**不是砍的)。所有者问「单属性多属性
  都会自动用对应方法吧」时暴露:首版 `pick_walmart_dim` 只取第一个映得上的维度,
  color+size 的家族只发 `variantAttributeNames=[color]`。后果不是少一个字段——
  同族里只差 size 的两个成员会带着同一个 variantGroupId + 同一个 color 值发出去。
  所有者给了旧仓地址,**对着旧仓核实后补齐**(`auto_listing/mapper.py:1374`
  `common = sorted(allowed_names & set(var_attrs.keys()))` + 设计文档
  `auto_listing/docs/variant_groups_design.md` §3.5/§4.2):
    · `pick_walmart_dims` 取交集**全体**,同一沃尔玛属性名只出现一次,按名排序
      (跨兄弟顺序必须一致,否则同组几条看着像两组);
    · `_apply_variant_plan` 逐属性校验(枚举内 / spec 已登记 / 值过 enum 与
      integer·number 类型),**单个不合格只剔它**,剔到一个不剩才退单品
      ——旧仓 Feature A 同款;
    · `group_id` 补 `parent_asin == 自己` 时回落 `min(家族)`:旧仓设计文档 §3.3
      记着这个坑(DMIT 每行 parent 填自己,拿它当组 ID 会把同组切成 N 组且不报错)。
      我们的采集侧给真族主(生产实见 GustBuster 组),但改回去也能自愈;
    · list_new 摘要新增「其中多维 N」「有维度映不上 N」两栏做验收点。
  ✅ **Phase 0.8 维度错位重映射 + Feature B 组内标题差异化已补迁**(2026-08-17,
  所有者批「都补」)。`services/variant_remap.py`(2026-08-27 定案:①枚举内检查在调用方 list_new;本模块只提供 ②内置错位表 →
  LLM 兜底,整组一次决策过 llm_cache)+ `services/variant_title.py`(同组
  productName 全同时追加 ` - <维度取值>`,199 字截 base 保 suffix,幂等)+
  `list_new._remap_unmapped_dims` / `_differentiate_titles` 接线。
  **与旧仓三处有意差异**:① 只补映不上的维度,不推翻已映上的(旧仓一触发整组
  改用一个 key,会把已映上的 color 一起丢);② 本轮取值全同的维度不送 LLM
  (礼品袋组实证:三个成员 size_name 全是 `1 Count (Pack of 100)`,问了也白问);
  ③ 缓存键按 (PT, 维度名, 枚举) 而非样本值 —— 同组的 variantAttributeNames
  必须跨批次一致,按样本值缓存会让分批上架前后判出两套维度名。
  本轮只看见 1 个成员时只走内置表(判不了有没有差异,不问 LLM)。

  ⚠ **2026-08-17 对抗审查(7 个只读 agent)揪出五处并已修**,四处是"1460 个测试
  全绿也没挡住"的静默类:
    · **`db.pg_conn().__enter__()` 拿到的是已关闭连接**(两处)。`pg_conn` 是
      `@contextmanager`,临时 CM 对象在那一行之后立刻被回收 ⇒ 生成器 close ⇒
      `finally: conn.close()` 当场执行(实测 `conn.closed is True`)。后果:
      定稿③「同族已在架 ⇒ 沿用它的 variantGroupId」与 `family_has_primary`
      **在生产里从未真正生效过**(异常被 except 吞成一行 warning);另一处在
      重映射的 LLM 路径上**没有 except 兜着**,会一路冒到 run() 让整条
      list_new 失败。改用 `contextlib.ExitStack`,并补真调那段代码的用例。
    · **同一家族被切成两个组**:`group_id` 的判据写成 `parent == 自己`,
      "部分行 parent 填自己、部分行填某个兄弟"的混合形态下两条路各走一边。
      改成 `parent in 家族` 一律 min(家族)(真族主不在家族里 ⇒ 行为不变,
      **不动已发出去的组 ID**)。
    · **错位重映射对它的主场景不可达**:`no_dim` 早退时 `unmapped_dims` 留空,
      而接线侧按它入组 ⇒ 刚补迁的 variant_remap 对旧仓 Art Sets 那类案例
      一次都不会被调用。现在 no_dim 也带上维度名,重映成功后升回变体口径。
    · **载荷层最后一道类型闸有 catch-all**:`_coerce_variant_value` 末尾
      `return val` 让 array/boolean 型变体属性原样出去。删掉,认不出的类型
      一律剔;数字型顺带抽数(`48 Color` → 48,LLM 重映射回来的原始串靠它)。
    · **属性全被剔时不接单品口径**:只 pop 三件套就 return,spec 把三件套列
      必填的 PT 会每轮判必填缺失、永不上架,而 note 写着"退单品"。现在真的
      落到单品口径(SKU 占位补全),降级说明一并带出。
  顺带加固:`variant_attr_enum` 无条件读 `items.enum`(spec 没写 `type: array`
  时通用 `_enum_of` 读不到 ⇒ 空枚举 ⇒ 整批静默退单品,与"类目不支持变体"
  无从分辨);件数一族补 `multipackQuantity` / `pieceCount` 候选;`_DIM_MAP`
  表外维度名加一层驼峰归一兜底(零成本,省一次 LLM)。

  **与旧仓仍存的三处差异**(都是有意的):① 孤品也带 groupId(旧仓 full_set<2
  不注入)—— 所有者定稿,依据是沃尔玛报错原文明说支持 1 个成员的变体组;
  ② 发 `isPrimaryVariant`(旧仓从不发,怕分批出现两个 primary)—— 我们先查本店
  同族在架成员有没有主变体,旧仓没有这个查询;真撞见双 primary 就退回旧仓口径;
  ③ 属性名在枚举内但 spec 没登记该属性时**整套退单品**(旧仓照发,靠 strip_unknown
  剔掉,留下"说按颜色分组却不说自己什么颜色"的矛盾载荷)——这处我们比旧仓严。

**P3 — 可选**:live_spec 在线快照过期校验;跟卖逐行 condition(9 种,现只 New);errorReport CSV 下载

**上架验收与收尾待办(2026-08-12 晚定格;代码迁移已收官,以下全是验收/运维/后置)**
- ✅ ~~L2d 端到端验收~~(2026-08-13:3/3 SUCCESS,六轮错误账 30 错→0 错收官;报告在 listing_plan「重跑验收通过」)
- ✅ 三件生产验证:L2a/L2b 已验(2026-08-12);L1 跟卖试点后置(所有者:暂时用不上,启用前再验)
- ✅ ~~调度挂载(验收后)~~(**2026-08-17 全部上线**,唯一出处 `registry/schedule.py`):顺序硬约束收在 `product_chain` 13:00 一条链里,`list_new` 20:00 单挂、`feed_poll` 每 30 分、`risk_sync` 随 `blacklist` 15:00;`upc_sync` 按定稿并进 list_new(不单挂)、`sku_locked_heal` 按所有者定稿仍不挂调度(手动)
- ✅ ~~切换清单执行~~(**2026-08-17 所有者已停旧全部定时任务并核对**,见本文件第六节「旧调度未盘清」与第七节「停旧 cron 五条」;旧上架/审核 worker 按所有者决定留作备用、不写表,不是漏停)
- ✅ ~~L4~~ 全部关闭:upc_audit **不需要**(所有者拍板 2026-08-13);历史数据迁移批次已整批关闭(2026-08-12)
- ✅ ~~FEISHU_WEBHOOK_URL 未配置~~ —— 通知走**应用直发**(`FEISHU_NOTIFY_TO`),webhook 只是退路,不配也正常发(所有者 2026-08-17 纠正;见 `api/feishu.notify`)

**切换清单增补(归第六节后置,但必须记)**:旧系统有**第二条调度链**——AI skill 平台 erp-online-products-track(07:30,reconcile→sync_online_products→sync_status_track,写上架表 O/P/Q 与 R~W)。停旧时 launchd 5 条之外必须一起停,否则新旧双写同列
**26→21 列迁移口径**:旧 V/W(真实UPC/UPC一致)左移至新 T/U——**按列名对齐,严禁按位对齐**;真丢语义仅旧 T/U(状态跟踪,已由 catalog.walmart_items+product_events 升级承接)与 AA(变体组,随变体后置)

## 十、旧仓全量普查新发现(2026-08-12 晚;停旧权威清单见 docs/legacy_schedules.md)

- ✅ ~~UPC 造号能力~~(所有者拍板 2026-08-13:**不需要**——号段外购,人工注入池即可)
- ✅ ~~settlement 前端依赖~~(所有者口径 2026-08-13:erp-core 不在迁移范围,不考虑其功能与脚本;settlement_sync 数据面已承接并首跑)
- ⬜ **spec 拆分产物取证**:`<DATA_ROOT>/specs/MP_ITEM/` 的源头 MPSetup_by_pt(458MB)不在 git,权威副本只在生产 Mac——备份策略必须涵盖
  (2026-10-25 换 0829:源头改为官方 zip + `spec_split` 拆分。Consolidated_Schema_File_MP_ITEM_OCT26.zip
  sha256 `8adf7f84e2a4d99f9a36ab5e477ad3fdb80ab9fdfd32a4f8c8283fab27c8a769`,MP_MAINTENANCE_OCT26
  `36445ee4182733a00a2b5a4ac654b8cf08801996341da804e507b12ec748dbd0`;0829 拆分目录与两个 zip 同样只在
  生产 Mac,backup 工作流不覆盖 specs/,仍待纳入)
- 🟡 **类目映射链**(erp-core 依赖项已按所有者口径 2026-08-13 剔除):余两件——`.git-archive` 内嵌仓 7 个未推送 commit 归档前处理;"映射表产物导入 catalog"(plan.md 承诺)未见执行记录
- ✅ **lark_io sheets_registry 漏登记** Amazon 选品黑名单 sheet(QNIp…Bb/8280e8)——已定后**又被三次批复取代**(2026-08-13 黑名单中心统一):旧审核系统独立三列表不再是数据源,登记项撤销;审核四闸改直读 catalog 黑名单中心,卖家/类目两张新表从黑名单中心 wiki(UhZJ…4b sheet=B19LKn/twjmql)镜像,见 `registry.SELLER_BLACKLIST_SHEET` / `AMZCAT_BLACKLIST_SHEET`
- ⚪ 已核实降级:erp-core Celery(所有者 2026-08-05 确认未启用,切换日 ps 复核即可);walmart-kpi-afternoon(参数 bug 从未成功写入,直接停);tools/ 10 个救场脚本与顶层一次性脚本全部可弃

## 九、文档失真待回写

✅ **2026-08-12 全部回写完成**:legacy_reference 状态迁移清单补 3 项且逐行更新拍板结果;db_schema 的 store_kpi_daily 32 列补全;feishu_tables 修 4 处(错误商品记录裁撤、补登 KPI_SHEET 旧 workbook、订单中心六表状态、STORE_CREDENTIALS 示例先前已含 enabled);scraper_migration_brief "127 个批次"遗留文字改为过去时收口;resources.py:271 / schema.sql:331 更早已修。

## 十一、性能话头(先记着,**别顺手就建索引**)

> 索引不是免费的:占空间、拖该表每一次写入。低频查询宁可顺序扫。
> 本节记「哪天变高频就建它」,建之前先拿真实调用频率说话。

- ⬜ `catalog.products ((lower(btrim(brand))))` 表达式索引:`services/risk_trace.asins_of_brand`
  按品牌候选串等值查 products(约 128 万行,brand 列无索引)⇒ 顺序扫。**现在不建** ——
  它只被 TRO / 钓鱼波及展开调用,一年几次,为此拖住 products 的每一次写入不值。
  若哪天品牌反查进了高频链路(如每轮上架都查),再建它,并同步检查
  `slow->>'manufacturer'` 那条兜底腿要不要一起建。

## 十二、店铺事件账本 —— 明确不做项(2026-08-30 收口时逐条判过)

> 这一批**不是"还没做"**,是**做过判断决定不做**的。记在这里的唯一目的是
> 让下一个会话不必再判一遍(也别当任务派活)。每条都写清"漏的是什么"与
> "为什么现在不值得修" —— 哪天前提变了,按这里的判据重新过一遍即可。

- ⬜ **`catalog.walmart_items` 没有 `asin` 列 ⇒ 三段式订货号的 `still_listed` 盲区。**
  `risk_trace` 的证据源 ① 是 `WHERE sku = ANY(asins)`,而 `sku` 是**沃尔玛侧
  订货号原文**(2026-08-11 定稿:三段式 / 纯数字 item id 是常态)。所以一个
  ASIN 若在某店以三段式订货号挂着,证据源 ① 认不出它 —— **那家店照样会被
  追出来**(证据 ②③④ 兜住),但 `still_listed` 会偏保守(报"不在架")。
  **不做的理由**:修它要么给 walmart_items 加一列 `asin` 并全量重洗
  (`product_events` 已经走过这条路,代价是一次几百万行的回填 + 一条新的
  漂移面),要么在 SQL 里再写一套 sku→asin 提取(第二套规则,与
  `services/sku_asin` 必漂)。而波及展开的定位是"宁可多追出一家店让人去看",
  偏保守的 `still_listed` 不会让人漏看店,只会让人多点开一家。
  哪天要修:走 walmart_items 加列 + `sku_normalize` 同款回填,别在 SQL 里提。

- ⬜ **TRO 表里的脏品牌名追不出商品。** TRO 判据源是
  `catalog.brand_blacklist` 里 `source` 以 `tro` 开头的那 22,527 行,品牌名是
  人手填的自由文本;而 `risk_trace.brand_candidates` 只展开两形(strip+lower /
  `brand_key.normalize`),对着 `catalog.products.brand` 做**等值**比。库里存的是
  脏值(内部双空格、尾部标点、`Inc.`/`LLC` 后缀)而候选是干净串时,等值比不上
  ⇒ 那个 TRO 品牌**一个 ASIN 都追不出来,而且不报错**(摘要里表现为"波及 0 店")。
  **不做的理由**:这是 `risk_trace` 头注那条硬纪律的已知代价 —— 仓里并存三套
  互不一致的品牌归一(`brand_key` / `blacklist` 的 SQL 侧 / `risk_gate` 的
  `casefold`),在 SQL 里再写第四套就是第四个各漂各的版本。修它的正路是**先把
  三套归一收成一套**,那是独立的一役,不该顺手夹在 TRO 接线里做。

- ⬜ **跟卖(`match_listing`)上的货进不了品牌波及链。** `listing_sources` 里
  跟卖行的 `source_type='match'`、`source_key` 是**匹配 GTIN 不是 ASIN**,而
  证据源 ② 写死 `source_type = 'amz'`;跟卖品多半也没有 `catalog.products`
  行(它不是搬运来的),所以既没有 ASIN 也没有品牌可挂。结果:一个 TRO 品牌
  若只以跟卖形态存在于某店,波及展开追不到那家店。
  **不做的理由**:跟卖链本身还没进调度(对拍未完成,只许 `--dry-run`),
  在架量极小;而修它要给跟卖品建"GTIN → 品牌"的第二条链路(查沃尔玛 SPEC
  或建 products stub 行),那是跟卖域自己的欠账,应当在跟卖进调度那一役里
  一起解决,不该由风险追溯先垫一段。

- ⬜ **`locked`(撞锁空跑)不进 `ops.runs`。** `cli._run_step` 在没抢到 flock 时
  **在 `_record_start` 之前就 return** 了 —— 那一轮除了 stderr 一行和飞书通知
  里的「⚠ 已有实例在运行」,**库里不留任何痕迹**。于是"这条链这个小时其实
  什么都没干"这件事,事后按 `ops.runs` 完全查不出来(看起来只是少了一行)。
  **不做的理由**:改它要动 cli 的核心路径(在锁之前先写一行、拿到锁再改状态),
  而 cli 是全仓唯一入口,改错的代价远大于收益;而且撞锁本身是**设计内**行为
  (退出码 3 明确"不是失败,不要重试")。真正要防的是"连着几轮都在撞锁"
  而没人知道 —— 那件事更该由调度侧的分钟错峰解决(本次给 `store_watch` 选
  :45 就是这个理由),而不是靠事后查表。

- ⬜ **黑名单三表与「采购方」表的变更没有留痕。** `services/store_config`
  的治理快照只覆盖三样:上下架限额表、店铺凭证表的「启用」列、`registry` 里的
  规划外名单。但同样是**人在飞书上改、改完没有任何痕迹、改错当天就换一套行为**
  的还有:黑名单品牌总表 / ASIN 黑名单 / 黑名单亚马逊类目(`risk_sync` 整表
  镜像进 PG,骤缩护栏只拦"缩太多",拦不住"改错几行"),以及 `SUPPLIER_TABLE`
  (采购方:汇率 / 价格区间 / 是否启用 —— 一改就换一套订单审核的限价判据)。
  **不做的理由**:黑名单三表是**整表镜像**,PG 侧本来就有全量副本,要查
  "昨天是什么样"可以从 `ops.runs` 摘要与备份还原,不是零线索;而快照 diff
  的代价是每轮多敲几张飞书表(那正是治理快照最贵的一段)。采购方表则是
  **真缺口**,只是它属于订单审核域 —— 哪天做,照 `store_config` 的形状抄一份
  (整表原文快照 + 逐格 diff + `ops.cursors` 存最近一版)即可,别新造口径。

## 十三、僵尸列表与破坏类处置卡死(2026-09-07 生产诊断;**2026-09-09 前半段已落地**,后半段仍待办)

现象(A085朱丽霖):ops.dispositions 里 delete 655 / retire 592 条自 08-17/08-24 起停在
executing。回执分布:611 条删除回执 success 但带 `EXT_DATA_ERROR_60745664660159`
「[QARTH] No matching record found for the SKU」;592 条停用全部 `ERR_PDI_0004` 通用异常
(全船队近 30 天 RETIRE_ITEM 三万余条几乎 100% 同款);真在架却删不掉的只有 9 条
(WFS 不许删 0101218 / 已停用 60706056565050 / Reingestion 69730864580258 × 7)。
根因:08-28 沃尔玛列表接口可见性变更把已删档案照旧吐回(单条 GET 404 而列表 PUBLISHED/
ACTIVE),problem_scan 每天建议删/停,cleanup 每天发、每天失败;删除核验
(product_events.verify_deletions)只对 delete_feed_success 事件等"从列表消失",失败回执
没有任何路径收掉处置。
代价:每天烧 DELETE/RETIRE 配额发注定失败的 feed;这些 SKU 的码永远弃不掉、UPC 永不释放
(弃码点 1 靠观测触发);登记簿仍是活码 ⇒ list_new 本店去重闸判「同 ASIN 已在架」,
该 ASIN 在该店再也上不了;改码与维护对它们的排除本身无害(确实死了)。

⚠ **与改码链的接口(2026-09-07,所有者决定)**:僵尸列表让「同店双挂」的旧码在后台
删不掉,而双挂行原先留 pending、被改码的节奏闸数成"未定案",整店改码停摆(A131吕灿荣:
2 条压着 500 条)。已改成:双挂落持久状态 `double`,**不拦节奏闸、也不重复提交**,等本条
根治后由所有者回头处置(删旧码 → catalog_sync → `settle_only=1` 自动 confirmed)。
详见 `docs/sku_plan.md` §9.14 —— 本条(§十三)的范围**不变**,仍是另议。

⚠ **2026-09-08 追加**:改码链已按「**同 wpid + 旧码单查 404**」**逐条自救** ——
A131吕灿荣 43 条 `double` 里 41 条新旧 wpid 相同(= 同一条 listing 原地换码,改码
其实已经生效),`sku_migrate._settle` 现在对这些行逐条 `api.items.get_item`,404 就
判 `confirmed`(判词 (a′),详见 `docs/sku_plan.md` §9.15)。这只解决**改码链自己**
那一段账;**列表影子的根治仍归本条**:影子行的 `catalog.walmart_items` 仍是
`missing_since IS NULL`(标了也会被下一轮 upsert 翻回 NULL,见 §9.15),于是它照旧
留在维护面与问题面上、维护/删除 feed 对它照旧失败。本条建议的修法(对可疑行逐条
单查、404 ⇒ 当观测缺席)与 §9.15 用的是**同一个端点**,可一并落地。

建议修法(待所有者点头):对 executing 的破坏类处置、回执 failed 或 QARTH「No matching
record」的 (店, SKU) 逐条单查(api/items.get_item),404 ⇒ 标 missing_since 当观测缺席,
定案 / 弃码 / 释放 UPC 全走现有路径;单查配额有限,每轮限额几天清完;查到 200 的
(WFS 等)处置落 failed 终态放行维护,是否再建议按错误码定规则;problem_scan 对
「已判 No matching record」的行是否停止再建议一并定。

### 2026-09-09 前半段已落地(所有者实证 + 原话「动手做」)

诊断修正:**根因不是僵尸列表本身,是回执失败后没有任何落定路径**。feed_poll 把
`ops.feed_items` 落成 failed/missing、`catalog.product_events` 也记了失败回执事件,
而 `dispositions.settle` **只认观测事件**(delete_verified / delete_not_effective),
而观测流的起点是**成功**回执 —— 失败的回执一条都进不去。于是全船队约 800 条
delete/retire 停在 executing 数周;部分唯一索引 `dispositions_open_uidx` 挡住同 SKU
再建议 ⇒ 永不重删;`sku_migrate` 的候选判据「无未了结破坏建议」又把这些 SKU 剔出
改码面(A085朱丽霖 8 条实证)。

回执错误码分布(failed,全船队,2026-09-09 实测):

| 码 | 条数 | 原文 | 归类 |
|---|---|---|---|
| EXT_DATA_ERROR_01716105515970 | ~450 | [Invalid Item ID] Incoming Itemid does not exist in Matching | 沃尔玛侧已不存在 |
| EXT_DATA_ERROR_56516760015174 | ~200 | [PCF] This SKU has been deleted/retired and cannot be updated | 沃尔玛侧已不存在 |
| EXT_DATA_ERROR_60706056565050 | ~55 | Product set up error occurred as the product is already de-activated | 沃尔玛侧已不存在(已停用) |
| EXT_DATA_ERROR_61685350666762 | ~5 | [ASSET] Duplicate URLs…; [Invalid Item ID] does not exist in Matching | 沃尔玛侧已不存在(含 not exist) |
| EXT_DATA_ERROR_60745664660159 | 数百(**status=success 却带此码**,即上文 A085 的 611 条) | [QARTH] No matching record found for the SKU | 沃尔玛侧已不存在 |
| ERR_EXT_DATA_0101218 | ~12 | WFS eligible items can not be deleted | 永久拒(人工转出 WFS) |
| ERR_PDI_0004(RETIRE_ITEM) | ~30(近 30 天全船队 RETIRE 三万条几乎 100% 同款) | 通用异常 | 永久拒(人工) |
| EXT_DATA_ERROR_69730864580258 | ~170 | Error occurred while Product Reingestion during SKU delete operation | 临时,重发 |
| ERR_INT_SYS_01010010 | ~5 | 沃尔玛内部错误 | 临时,重发 |
| NULL 错误码 / missing | ~30 | feed 级失败 / 明细查无 | 临时,重发 |

回执 success 且**不带**死档码的那几百条不是卡死:它们在 48h 宽限内等观测核验,
现有 `verify_deletions` 路径会收,**一个字没动**。

落地的三件事:

1. **错误码分类,唯一出处 `registry/resources.py`**:`WALMART_ERR_ITEM_GONE`
   (上表前五个码)与 `WALMART_ERR_DESTRUCTIVE_PERMANENT`(WFS / PDI_0004)。
   两集合不相交;**临时类不建清单**(缺省即临时,清单只登记例外 —— 建了第二张表
   就要维护两份会漂的口径,而漏登记一个临时码的后果是永久停发)。
   `problem_scan._WFS_BLOCKED_CODE` 那个散落的字面量随之删除,守门用例钉住
   `.py`(registry / tests 除外)里不再出现这七个码。
2. **失败回执落定**:`dispositions._SETTLE_RECEIPT_SQL` —— executing 的
   delete/retire 行按 `(feed_id, sku)` 取回执,码 ∈ GONE(**不论 status**)⇒
   `confirmed` / `settled_by='receipt_gone'`;failed/missing ⇒ `ineffective` /
   `settled_by='receipt_failed'`;submitted 与 success-无码**不动**(分别归
   feed_poll 与观测核验)。观测判决优先(顺序:两条观测 SQL → 本条)。
   **不弃码、不改 walmart_items、不记 product_events** —— `receipt_gone` 是处置账
   的收尾,不是身份层的结论。
3. **两道再建议闸**(`services/feed_track.receipt_blocked`,SQL 只有这一份):
   `problem_scan` 对最近一次 DELETE/RETIRE 回执命中 GONE / PERMANENT 的 (店,SKU)
   不再建议(两桶分开计数、摘要点名,不静默);`sku_migrate` 对命中 GONE 的旧码
   不改码 —— 对沃尔玛侧已不存在的 item 发 MP_ITEM_MATCH **会新建一条 listing**
   而不是改码(A131吕灿荣 B09L3WXJ96 真双挂:旧码 RETIRED 死档、新码是新建 item)。
   闸按**最近一次尝试**判、没有时间窗:人工把件转出 WFS 之后,下一次尝试的回执
   自然把它放出来。

### 仍待办(本条的后半段,范围不变)

**目录里的死档行本身**:`catalog.walmart_items` 对它们仍是 `missing_since IS NULL`
(标了也会被下一轮 upsert 翻回 NULL,见 `docs/sku_plan.md` §9.15),于是它们照旧留在
**维护面**上,维护链对它们发的 feed 照旧失败 —— 上面三件事只挡住了破坏面与改码面。
根治方案不变:**ITEM 报表 / 单条 GET 当观测缺席**(对可疑行逐条 `api/items.get_item`,
404 ⇒ 标 `missing_since`),定案 / 弃码 / 释放 UPC 全走现有路径;单查配额有限,每轮
限额、几天清完。与 §9.15 的自救用的是同一个端点,可一并落地。

## 十四、新建 item 满 24 小时才能发批量改价(2026-09-12 官方核验,**待核我方链序**)

官方原句(`refdata/walmart_slas.tsv` 有登记,出处
https://developer.walmart.com/us-marketplace/reference/post_v3-feeds-feedtype-price-and-promotion):

> For newly created items, ensure that the Walmart Part ID (WPID) has been assigned and that
> **at least 24 hours have passed since item creation** before submitting a bulk price update feed.

我方调度是 `list_new` 20:00、`product_chain`(含 `maintenance` 改价)**次日 13:00**
—— 相隔 **17 小时 < 24 小时**。而改价选品链路里没看到按 item 年龄过滤的东西
(`services/maintenance_intents` 只有观测窗口 first_seen/last_seen 那几个 days 过滤,
那是"观测够不够稳"不是"item 够不够老")。

**待核三问**(没核之前不动代码):

1. 昨夜 20:00 上架的品,次日 13:00 的 `maintenance` 会不会真的被算进改价意图?
   (list_new 提交时已经按算法给了价,只有亚马逊价格当天漂了才会再生一条意图 ——
   所以可能"常态不发生、偶发发生",偶发的才最难查。)
2. 若真发了,回执长什么样?是 DATA_ERROR 带某个码,还是 `status=success` 却**不生效**
   (后者最坏:台账说成功、线上还是旧价,而且没有任何东西会说)。
   查法:`ops.feed_item_errors` 按 feed_type='price' 聚合,对着 `catalog.walmart_items`
   的 wpid 是否为空、以及该 SKU 的 `list_feed_success` 事件时间差 <24h 筛一遍。
3. 若确认有害,修法**不是**把 maintenance 往后挪(它 13:00 有别的依赖),而是在改价
   选品处加一条闸:**建品成功事件 <24 小时的 SKU 本轮不改价**,下轮自然轮到。
   判据来源已有(`catalog.product_events` 的 `list_feed_success`),不新增表。

⚠ 别顺手当 bug 修:官方这句写在**批量价格 feed** 的参考页上,而本仓价格默认走
`PUT /v3/price` 单品路由(蓝图 §3 的 100/hour 那行),单品路由官方没写这条约束 ——
先确认我方到底走的哪条路,再决定要不要加闸。

## 十五、批量改价从旧版 `feedType=price` 迁到 `PRICE_AND_PROMOTION`(2026-09-24 所有者提,**待排期**)

现状:`maintenance` 的批量改价走 `api/feeds.build_payload("price")` —— 官方页标题
**Update bulk prices (Legacy)**(`POST /v3/feeds?feedType=price`,`PriceHeader` 1.7)。
它属于官方 Deprecation Guide 里 **Price management = Deprecated**(状态日 2025-10-24,
迁移目标 Pricing and promotions API (New),Sunset 栏只写"2026"、无月日);sunset 的
官方定义是「may be disabled or removed, requests may return error responses」。
蓝图 §3 注 5 记过同族的 `PUT /v3/price`,批量 feed 这条此前没单独立项。

与 2026-09-22 汇总停更的关系:**不能断定是直接原因**(所有者原话),但旧通道出这类
收口异常的概率可能更高。那次的修法(汇总停更改读明细,plan 2026-09-24)对新旧通道都成立,
不依赖本迁移。

新通道要点(官方页核过,未实现):
- `POST /v3/feeds?feedType=PRICE_AND_PROMOTION`,载荷是 `MPItemFeedHeader`
  (版本 `2.0.20240126-12_25_52-api`)+ `MPItem[{"Promo&Discount": {sku, price}}]`
  —— 与 1.7 完全不同的形状(蓝图 §5.1 分发表那行);
- 配额与旧版**同一个桶**(价格三件套共享 10/hour,本仓 8/hour),迁移不加配额;
- 官方:「These different methods have different SLAs; there is no guarantee that price
  updates will be received in any particular order」⇒ **新旧不得并跑同一批 SKU**,切换
  当天先让旧通道的在途 feed 全部落定再切。

纪律:**显式切换,不做自动兜底**(旧通道失败就换新通道重发 = 换方法重试,铁律禁止)。
切换 = 一次代码改动 + 所有者点头,不是运行时开关。先用一个店、一小批做首跑核验载荷。

## 十六、审核「文案本身就违禁」这一类没有名分(2026-12-22 所有者报的 5 个案例带出来的)

所有者报的 5 个品,L3 当时全部放行。PFAS 那一类已用字面硬拒补上
(`services/pfas_claims`,见 `docs/audit_pipeline.md` §2 第 6 条),其余由 L3 的 D 类接(§16.1);
16.2、16.3 是**没做**的。

### 16.1 L3 提示词加「D 类」:✅ 已实施(2026-12-22,`c.2026-12-22.2`)

改法、模拟读数、上线前验收步骤都在 `docs/audit_step3_spec.md` §8.15。剩下的:

- **生产模型还没验**:云端没有 LLM key,合并前要在生产机上按 §8.15 跑一遍;
- **食用粉笔(B0DJYBLK5L)没一起改**:它的病在本体(做来吃的东西被看成普通粉笔)。候选
  改法是「先定本体」一节补「**做来给人吃的,就是本体的一部分**」。模拟里新旧两版都没拦住,
  而且判官说的是「食品那篇没有能直接引的条款」,只补这一句未必够。单独一版、单独回放;
- **自称 "Officially Licensed" 而上游没报品牌词**:品牌那一节只判上游扫出来的词,模型常以
  「上游无品牌命中」放行。D 类之前就有,不是这次引入的。

### 16.2 还能做成字面硬拒的(**待所有者拍板**,一条没加)

加任何一条之前先量在架命中数:L0 命中的在架品当天就会建删除建议并执行。

- **粗口**:✅ 字面能认的已做(2026-12-22,`phase0_profanity`,`c.2026-12-22.3`),含打码、省字母;
  拆字、谐音、只留首字母的写进了 L3 的 D 类。新上架硬拒、在架只报数。
  **待所有者定**:认不认可「打码也拒」(政策原文允许,实际全下架);在架命中的要不要清。竖中指这类造型没有字面判据,归 L3 的 D 类与看图审核。
- **Made in USA 扩词**:现行正则漏掉政策点名 5 种写法里的 4 种(Made in America、
  Grown in the USA、Assembled in America、Built in America),`Made in the U.S.` 也不命中。
  我方载荷原产地恒写 China,带这类宣称必然自相矛盾。扩动词要同步扩否定式
  (`_MADE_IN_USA_NEGATION`),并防「Made in Central America」。
- **skin whitening / lightening**:政策逐字点名。

### 16.3 文字判据够不着的

- **图片上印的宣称**:PFAS 政策连商品图片一起禁,而图片原样取自亚马逊,L4 视觉缺省关、
  提示词的 8 类里也没有 PFAS。
- **图案版权**(B09TKSY7B1 花形饼干模具):文字里没有依据,只能靠沃尔玛的拒绝反哺黑名单
  (2026-12-22 已接,见 `docs/error_taxonomy.md` §3.6)。
- **PFAS 的同族词**:fluorine-free、PFA、GenX 政策没点名,`pfas_claims` 故意不收。

## 十七、一个月报错复盘(2026-11-23 ~ 12-22)核出来、还没做的

来源是所有者转来的两份 Excel(目录报错 59,021 条、上架失败回执 2,938 次),数字都从明细重算过。
已做的:明确拒绝的回执 1,112 次重放,**1,112 次都不再重提**(原先漏 15 次,字段名 `RNA Post Publish`)。

1. **「正在审核」被当成永久禁售(待所有者定)**:原文 `requires pre-approval. We are currently
   reviewing this item` 命中 GATED ⇒ 删除 + 永久拉黑。20 件里 15 件这样没了;另 5 件没来得及
   归类,其中 4 件自己恢复过在架。改法:在 GATED 之前加一条等待态,进 `RECOVERABLE_CODES` 与
   `NOT_A_PRODUCT_BAN`;已拉黑的 15 个放出来重审。
2. **需要资质的类目重试 3 次**:`must request approval`(field=specProductType)62 个 SKU 提交
   123 次,0 次成功。应当首次即停,不拉黑 ASIN(一部分是我方类目选错)。
3. **店铺商品上限占掉重试次数**:A170 上限 250,39 个好商品被整单拒收,31 个已用满 3 次、
   不再提交。整 feed 拒收不该计次(`FEED_REFUSED_SQL` 现成),list_new 也该按 `setup_limits` 封顶。
4. **类目选错的品换个店原样再发**:73 个 ASIN 报过 PT_WRONG 之后又提交、又错,85 次类目一次
   都没变。个别映射比例畸高:Outdoor Light Holders & Ground Stakes 31/51、Beeswax Food Wraps
   23/144、Organizing Racks 51/452(全局 0.75%)。目录返回的类目几乎全是 default。
   2026-12-23 已逐件看完,结论见 §19 第 6~8 条。(0.75% 的分母是库内累计件数;按提交数算约 3.7%。)
5. **视觉审核按商品定向开**:✅ 代码已做(`-p l4=risk`,规格 §8.16),**还没接进调度**。开之前要定
   两件事:图片违规填哪条政策类别(现在拒了没类别);看图的钱花不花(在架品约两成要看,单价
   没有实测)。
6. **最终报文没有归档**:`ops.feed_log` 只存指纹,事后证明不了沃尔玛收到的是哪句话。
7. **「禁售且不可申诉」3,303 条**:沃尔玛不给理由,黑名单已按 ASIN 拦。品牌有聚集(去掉同款后仍
   有 15~30 个品牌占比 ≥30%),但只解释一成不到,**不要据此拉黑品牌**。

## 十八、逐件归因之后、不该靠提示词补的(2026-12-22,证据见规格 §8.16)

1. **上架标题清洗**:12-09 一天集中清了一批促销类标题。标题带这个词的商品里,被判「禁售、不可申诉」
   的占比:`clearance` 76/86、`$` 10/10、`deal` 4/4、`must have` 43/89、标题末尾粘着 `$$内部分类名`
   的 65/109(全部商品约 6%)。建议上架前把这些词删掉,不要拒。(2026-12-23 按全量 59,021 条重算,
   替换原先的 71/72、63%、51%。)`$$` 尾巴不是本仓代码写的,几乎都是旧系统老品。
   ⚠ 这是报错表里的占比,不是真实被判率;`must have` 只有单数出事,复数 `must haves` 当天 0 件。
   具体改法见 §19 第 1 条;
2. **连适配写法都被投诉的牌子**:IKEA 7 件全被判(5 件是同一款沙发套的不同颜色,
   在架品里 0 件带这个词),另有 Bambu Lab 2 件、HydroJug 2 件。政策允许写 for X,是权利人
   在投诉。要一张「适配也不碰」的牌子表(飞书可维护),不要写进提示词;
3. **「改一句就能卖」的**:关节炎可用、3 倍 / 12 倍放大、U.S.-made、五点里的 children 使用建议。现在
   只有拒和放两种结论,缺「改写再上」。放大镜 5 个牌子 5 件都收到通知,而同类在架的也有,样本小;
4. **品牌栏本身就是真品牌,上游没报词**(Hooters、Molten、OutIn、Coco Wyo):L3 的品牌那一节只判上游扫出
   来的词,没命中就无从判起。补法是反哺品牌黑名单,不是改提示词;
5. **「related to copyright」那句多半是误判**:108 件里 98 件看不出原因。拿它拉黑 ASIN 之前应先分开看;
6. **儿童用品两头不靠的**:没写岁数、只说 for kids 又有教室场景的通用品(便当盒、文件袋、贴纸)。标题带
   for kids 的出事率 12%,比平均高不了多少,按词拒会误伤一大片,所以提示词写了「顺手带一个不算」。

## 十九、59,021 条目录报错逐条归因之后(2026-12-23,**一条没做,待所有者拍板**)

每条事件都定了原因与把握:坐实 52,621、强线索 2,398、只查到怎么触发的 2,579、看不出 1,423。
大头不是商品问题:49,732 条是店铺停权(整店打回 10 家,3 家已恢复,7 家约 3.2 万件没恢复)。
下面的措施都用这个月的数据重放过,并由另一批人逐条挑错;数字是挑错之后的。

⚠ **看比例先看分母。** 报错表里没有一直正常在卖的商品,拿它算出来的「全部被拦」不可信。
本节初稿因此写错两处,已改:楼梯扶手不是「19 件全判」,是 19/468(18 件在同一家店);
卫衣不是整类受限,是穿戴毯被我们报成了卫衣(27/46)。源表「同期比较」列带真实总件数。

### 先做

0. **PR #165 先验收再合并**:PFAS 类「不含」宣称(这个月 94 件)、上架被明确拒绝的不再重提(1,112 次)、
   粗口硬拒与 L3/L4 新读法都在那条分支里,合并前线上一条都没生效。`feed_reject_backfill` 会按现有规则
   把牌子写进拦截表,**真跑之前先定下面第 2 条**。
1. **上架文案清洗**(小):标题去掉 `clearance`、单数 `must have`、`deal`、`$`、`premium quality`、
   `for heavy people`;五点里提到亚马逊的那一句整句删;五点不够拿详情凑数时不要带图片链接和销量排名
   (`_sentences` 先抹掉换行再按换行切,那一刀从没生效)。都在 `mp_mapper`,做成一个改动。
   · 依据:政策页 `refdata/policy_pages/en/44-product-details-policy.md` 点名禁 `clearance`、
   `premium quality`、`$` 和其他零售商名字;`must have`、`deal` 只有数据支持。
   · 命中:没说原因的内容问题 74 条(48 件五点提亚马逊 + 16 件标题 `premium quality`,正好全覆盖);
   heavy people 11 件;12-09 那批 294 件最多管到 131 件,**那是一次性清查,别按每月算**。
   · 误伤:只改字不拒商品,正常商品约 25/5,645 件少一句售后话。
   · 坑:`clearance` 只在「门缝/床底间隙」义时换成 `space`,`Clearance Banner` 这类直接删;亚马逊鹦鹉、
   Amazon Basics 要留;`amazon's … return policy` 也要认。PR #165 的 `audit_l3` 把 heavy people 判违规,必须
   同批改,否则清洗前就被自己拒了。
2. **报错的牌子只记账,不自动进拦截表**(小,**改所有者定过的规矩**):`blacklist.collect_brands` 写完渠道表
   紧接着写 `brand_blacklist`,绕过了人工。这个月会收 246 个牌子:确是自己牌子的 7、像是的 21、
   明确是别人牌子惹的 70、看不出 148。改为 ASIN 照拦、牌子过目后再拦;过目表要带「报过几件 / 一共
   几件、沃尔玛类型、报错原句」。之后再出一张存量表过目放回(先删飞书行再删库,否则次日写回)。
3. **「正在审核」加等待态**(小):即 §17.1,15 件现在都已删除并拉黑。同批看 10 件「不许宣称
   Cashmere」:都被归成需要资质、8 件已拉黑,其实是文案问题。
4. **三类限牌子的类型在飞书「沃尔玛类目表」填「否」**(不写代码):Handbags 19/20、Watch Repair Tools &
   Kits 8/8、Watch Boxes & Cases 6/6。填「中国卖家可做」列;直接改库会被 `risk_sync` 冲掉。填之前按
   「我方报的类型」查在卖件数。`risk_sync --dry-run` 不报变更清单,真跑后查 `audit.pt_meta_change_log`。
   Jewelry Holders 不填:我方几乎不报,是沃尔玛改放过去的,这条路拦不住。
5. **停权看得见**(小):日报每天列在营店里还停着的、第几天、压多少件;限额表加「停权原因」列贴通知
   原文;`problem_scan` 不再把停权逐件记账(一个月少记 49,509 条,真问题一条不丢)。最后这条要
   `_SQL_LAST_CAT` 与 `_record_categories` 一起改,只改一处会每轮重记几万件。

### 其次

6. **被退过的类型不再用**(中):`resolve_pt` 先读产品上存的类型,只改对照表对它们不生效。记下「哪个类型
   被退过」,候选里去掉,选不出就停在待定。重放拦 86 条。25/85 次其实没选错,所以不许硬换。退回待审后
   没有自动重审接,要手动跑一次 `product_audit -p mode=pending`。
7. **选类型前看同类在架**(中):我方要报的类型占同类在架不到两成时,让大模型重选。重放叫回 423/1,579
   (347 条确实错),惊动正常商品 616/7,718。先离线考试;门槛要用生产库全部在架品重算。
8. **对照表只改 6 条 + 穿戴毯**(小):Figurines、Paint Scrapers、Planner Refills、Gift Boxes、Window
   Stickers、Cups(管 31 件);亚马逊 Wearable Blankets 现在报成卫衣(26 件被要授权)。整表 402 条**不能导**:
   会动 6,867 件正常商品,4,508 件原来就对。`catmap_promote` 只补空白,要用 `catmap_fix` 加指定参数。
9. **价格先降再等,不当天删**(中):382 条里 368 条随后消失、364 条有删除核验;官方说改到合规后通常
   48 小时内自动恢复(`refdata/walmart_slas.tsv`)。先查三组数(倍数、单次涨幅、调倍数那天),再拿一家店
   试 7 天,恢复不到三成就停。被打下来的商品现在不重采,要先补采再降。**不要统一定倍数上限**:停权店里
   2.3~3 倍的 45,446 件只报 41 件。
10. **「截止日已过」分来源**(小):旧货 1,741(一家店首次扫到)、我方停用 312、停权恢复后露出 147、
    不明 886。886 件里 867 件是「已停用」,我方截止日填的是 2028-12-31,不是到期。**先查旧系统每
    6 小时那条清理是否还在跑**(`docs/legacy_schedules.md`,调度器一直没定位),再问运营。
11. **留证据**(中):报错时记下当时价格与沃尔玛类型;提交**之前**把发出去的内容压缩存档 120 天
    (放在提交成功之后写,结果不确定的批次就没有底)。
12. **被判率表**(小,只读):每行「被判 / 上过 / 几家店」,按批次、我方类型、沃尔玛类型、品牌。受限类型的
    月度名单并进来,不另写一套。
13. **「美国制造」补词**(小):政策点名 5 种说法,`_MADE_IN_USA_RE` 只认 1 种。命中 5 件,正常商品
    2/5,645(确实写了)。要升 `AUDIT_RULES_VERSION`,先空跑看在架命中。

### 可缓

- 标题与五点自相矛盾:70 条全在 12-17 以后,每天 1 → 22 条。规则闸误伤 5.7%,不能上;先每周数。
- 在架老品标题带禁词:`TITLE_SYNC` 关着,改不了;同店重上要填「删除」不是「停用」。先数件数。
- 儿童用品读法:改「顺手带一个 Kids 不算」那句,写成通用读法,不列产品名;先重考。
- 工单问「禁售、不可申诉」的原因:一家店一张、3~5 件,没有实质答复就停。

### 核过、不做

- 停掉扶手类:会白停约 449 件。
- 同款连坐暂停:同款多是同一天一起被判,只能少踩 23 件(0.7%)。
- 限制每天上架量、按类型暂停、训练模型预判(准头 0.55~0.59,瞎猜 0.5):数据不支持。
- 按标题词提前认「会被改放」的商品:准确率约 28%。
