# 飞书多维表格规范

> 多维表格是本系统的"人机界面":人看数据、登记任务、改配置都在飞书;
> 程序的事实来源是 Postgres。谁是权威以本文档每张表的标注为准。

> **读写一律经 `api/feishu` 标准通道**(写 `sheet_write_ranges` / 读
> `sheet_values_rows`;「已知小范围」——表头、单行、固定几行——走薄壳
> `sheet_values_small`。别的写法一律不新开,端点路径字面量只准长在
> `api/feishu.py` 里)。**限额 = 官方 × 95%**(所有者定稿 2026-08-27),
> 向下取整,官方另给更严的自荐值时取更严者;全部限额常量在 `api/feishu.py`
> 顶部的「限额登记表」里出生,**对照表 `refdata/feishu_limits.tsv`**
> (官方原句 + URL + 核对日期,含「官方未说明」项)。四个错误码分工:
> **90221**(读超,单响应 10MB)/ **90227**(写超,请求体过大)/
> **99991400**(频控)/ **99991403**(月配额耗尽,**不可重试**,下月 1 号
> 才刷新)。速记见 `docs/conventions.md` §八,守门在
> `tests/test_feishu_guard.py`。

## 多维表格的关键特性(设计依据)

- **按字段名(表头)索引**,不按列号。读写记录形如 `{"fields": {"店铺": "A085", ...}}`。
  → 表头改名会静默弄坏硬编码引用,因此**字段名只准写在 registry/resources.py 的
  字段常量里**,业务代码禁止出现字段名字符串字面量。
- 字段有类型(数字/单选/多选/日期毫秒时间戳/复选框/人员/超链接),读回即结构化数据。
- 服务端过滤查询:按字段名下条件(and/or 组合)+ 排序 + 分页(每页 ≤500),
  不要整表拉回自己扫。
- 每行有 record_id,更新按 record_id;需要"同步"语义的表必须设计去重键字段。
- 写限制:批量增/改 ≤500 条/次,整批全成功或全失败;写 QPS 约 10/s,同表串行写。
  ⚠ 条数以「限额登记表」为准:2026-08-27 核对官方为增/改 1,000 条/次、删 500
  条/次 → 本仓 950 / 950 / 475。本行的 ≤500 沿自旧系统摸底口径
  (`docs/legacy_reference.md` 同款原话),F1 之前 api/feishu.py 也只有一个
  `_BATCH_LIMIT = 500` 管增/改/删三件事 —— 它不是官方给增/改的上限。

## registry 登记格式(约定)

```python
# registry/resources.py(实际实现)
STORE_CREDENTIALS = Bitable(
    name="店铺凭证表",
    app_token=os.environ.get("FEISHU_STORE_TABLE_APP_TOKEN", ""),
    table_id=os.environ.get("FEISHU_STORE_TABLE_ID", ""),
    fields=_fields(store="店铺", client_id="ClientId", client_secret="ClientSecret",
                   proxy_type="代理类型", proxy_host="IP地址或域名", proxy_port="端口",
                   proxy_user="IP登录账号", proxy_pass="IP登录密码", enabled="启用"))
```

代码里永远 `STORE_CREDENTIALS.fields.client_id`。飞书改表头 = registry 改一行。
app_token/table_id 走 `<DATA_ROOT>/.env` 登记(键名在 registry 声明,值不进 git);
未登记时 `Bitable.require()` 抛错并提示,不会静默空跑。

## 表格清单(随建随登记,执行 AI 维护)

| 表 | 用途 | 权威方 | 状态 |
|---|---|---|---|
| 店铺凭证表 | 店铺 ClientId/Secret + 代理配置 | 飞书(人工维护)→ 程序读 + 本地快照兜底 | **已建成接通**(2026-08-05 生产验收,ping_stores 经此读 49 家凭证)。⚠ 连接按**顺序判断**(2026-10-21):**勾了「启用」才连**(缺省不启用;**从未勾过的复选框飞书整个字段不返回**,别指望"没动它就是开着的")→ 再看代理(三件套填齐走代理 / 全空直连 / **只填一半整店拒跑**)。看现状:`python cli.py egress_preview`(只读) |
| 上架登记表 | 人工登记待上架 ASIN | —— | **已作废**:由「上架表(新)」承接(下方);listing.tasks 表同期废弃(见 docs/backlog.md 第四节) |
| 下架登记表 | 人工登记待下架 ASIN+店铺 | —— | **已作废**:由「商品停用删除表」承接(product_clear 在用) |
| 错误商品记录 | 问题商品每日汇总(展示) | —— | **已裁撤不迁**(所有者拍板 2026-08-11:Step 3/4/5 报表不再维护飞书投影,需要数据直接读库;累计真值在 ops.cleanup_seen_categories) |
| 店铺日报 KPI(看板) | 每日 KPI 展示 | Postgres 权威,飞书展示(整表重写,可随时重建) | 看板两页(总览=每店最新一行/历史=全店合一近 N 天),registry KPI_BOARD_OVERVIEW/HISTORY;建表+首刷已完成(2026-08-13)。**列序 2026-08-15 调整:首列店铺、次列日期**(原为 日期,店铺),两页均按店铺排序、历史页店内按日期降序。**2026-10-11 由 32 列加到 34 列**:「等待回款($)」「回款等待期」插在「无Hold」之后(末列「累计回款」右移 AF→AH);网格宽度由 `api/feishu.sheet_ensure_cols` 自动扩,不用人工去飞书拖宽。⚠ 与下方旧「店铺KPI」的列序**故意不同**,严禁互相照抄 |
| 订单审核结果 | 审核结论展示与人工复核 | Postgres 权威,飞书展示+人工改判回收 | **已由订单中心销售订单表的审核列承接**(ORDER_SALES_AUDIT,只更新不新建行;2026-08-10 生产回写 151 行) |
| 店铺KPI(旧 workbook) | **只剩一个用途**:每店分页=KPI 历史导入源(kpi_history_import 只读)。原「总览页=影刀输入投影」已于 2026-08-15 删除,影刀改读本地 input.json | Postgres 权威;此表仅为历史迁移保留,导入跑完即可归档 | **电子表格**(存量);registry KPI_SHEET(columns 已置空——本仓无按列位写入路径);.env FEISHU_KPI_SHEET_TOKEN / FEISHU_KPI_OVERVIEW_SHEET_ID。⚠ **别再往这里加写入**:老影刀应用可能仍在读它,新旧两个应用同时被喂数据 = 双 spawn 互抢 |
| 在线产品总表(新) | 沃尔玛在线商品投影(约 13 万行) | Postgres(catalog.walmart_items)权威,程序整表重写 | **电子表格**(非 bitable:超 5 万行套餐上限);**已接通**(catalog_sync 47 店全量验证;token/sheet_id 在 .env);列序登记在 registry ONLINE_PRODUCTS_SHEET;**只写在架行**(缺席商品不进表,2026-08-07 定稿),last_seen_at/missing_since 两列不投影(追踪在 PG + 事件账本)。**2026-09-02 加第 17 列(Q)`source_key`**(表头即此英文串,与既有 16 列同风格;人读名叫「来源码」= `catalog.listing_sources.source_key`,amz=ASIN、match=匹配 GTIN,LEFT JOIN 取、未登记行空)。⚠ 程序**不扩列**(sheet_overwrite 只 ensure_rows),所有者须先把该工作表列数扩到 ≥17 再放行 catalog_sync,否则撞 90204 并拖累 product_chain 整链。 |
| 订单中心六表(订单中心V1 应用) | 主订单/销售/采购/售后/绩效/对账 | Postgres(orders schema)权威,**2026-08-16 起四条业务链各自跑完就写自己那张**(order_sync→销售 + 主订单/采购补键;returns_sync→售后;perf_problems→绩效;settlement_sync→对账),投影逻辑住在 services/order_center(BY_WORKFLOW);order_center_push 退化成手动补推 / `-p reconcile=1` 全量对账入口,**不进调度**。主订单表/采购信息为人工域,程序只补键 | 代码已对齐用户既有表头(2026-08-06);**app_token/table_id 已在 .env 生效**(2026-08-10 审核列生产回写 151 行为证);遗留待办:售后表补「唯一键」字段 |
| 上架表(新) | listing 主驱动表(L2) | **表头 2026-09-02 由所有者第二次重排**,现 21 列 A~U:店铺 / ASIN / **SKU** / walmart上架标题 / walmart_product_type / 审核结果 / **类别** / **具体内容** / 审核日期 / amz价格 / 库存 / walmart价格 / 是否上架 / 上架feedid / 上架日期 / 未上架理由 / 上架结果 / 报错 / feed查询日期 / **登记日期** / **查询编码**(旧尾部 真实标题/真实PT/真实UPC/UPC是否一致 四列已删)。运营填 店铺/ASIN;**审核五列归审核链**(`product_audit -p from_sheet=1` 投影 标题/PT/审核结果/具体内容/审核日期):2026-09-02 B1 起「类别」= `products.audit_reason` 的**类别枚举**(pass/pending 留空)、「具体内容」= 新列 `products.audit_detail`,**没有 audit_detail 的存量老行**按命中规则渲染成人话 —— 不兜底的话老行会一夜变空白;其余机器列由 list_new/反哺器写;**「登记日期」「查询编码」是人工列,程序永不读写**;**SKU 列**(2026-09 SKU 改造)存量行为空 ⇒ 全链回落 ASIN;**批次 2 起由 list_new 提交时强制回写 12 位不透明真码**(submitted / failed / unknown 三种结局都写,与 是否上架/feedid 同一次落地 —— 分两次写、中间崩掉就留下「已提交但无码」的行,而回执反哺器正是靠 SKU 找行)。清列重上(sku_locked_heal)**不清 SKU 列**:码的寿命由登记簿 `abandoned_at` 说了算,清列不是弃码点。⚠ **读写一律按表头名定位列**(`services.listing_sheet.layout()` 每进程读一次表头行,对着 `registry.resources.LISTING_SHEET.headers` 认列)—— 所有者以后再挪列顺序,代码一行都不用改;表头缺列/重名则 fail-closed 抛错拒绝读写(宁可不跑也不写错列),多出的列只告警 | **电子表格**:「在线产品总表」内工作表(所有者建 2026-08-07);sheet_id 填 .env FEISHU_LISTING_SHEET_ID |
| 跟卖表(新) | match_listing 驱动表(替代旧 xlsx 输入,单路飞书读) | 运营填 A=UPC C=售价 D=重量 E=店铺;脚本填 B=SKU(**2026-09-02 起:B 列人工号仍优先,留空的行由 `sku_codec.mint` 抽 12 位不透明码;旧的 PHUMWMT+日期+序号已停用**)F=跟卖状态 G=匹配GTIN H=上架时间 I=feedId;J/K 由 feed_poll 反哺器回填 | **电子表格**:「在线产品总表」内工作表(所有者建 2026-08-07);sheet_id 填 .env FEISHU_MATCH_SHEET_ID |
| 产品分配表(新) | **点名分配**驱动表(`alloc_plan -p from_sheet=1`,allocation_plan.md 口径 #19) | 运营只填 **ASIN** 列;其余 16 列脚本一次写满:店铺 / 品牌 / 产品分 / 罚分 / 罚分原因 / 流别(只有 自由流 / 定向流 / 未分配 三值)/ 未分配原因 / 商品品类(五大类) / 商品大类(26类) / 评分 / 评论数 / 配送方式 / 配送天数 / 落地价 / 窗口销售额(毛额) / 是否在线(是/否)。**「店铺」已填的行重跑跳过**(不读不写),所以 dry-run 不回写;**PG(`catalog.claims`)权威**,表是所有者照着去上架的投影(占用 source=`alloc_plan_sheet`)。⚠ 读写**按表头名定位列**(`services/sheet_layout`,与上架表同一份算法):挪列不用改代码,表头缺列/重名 fail-closed 拒绝读写,多出的列只告警;表头文字只在 `registry.resources.ALLOC_SHEET.headers` 出生 | **电子表格**:「产品中心」文件(= 在线产品总表同一文件)内的「产品分配」工作表(所有者建 2026-09-17);token 复用 FEISHU_ONLINE_SHEET_TOKEN,sheet_id 填 .env FEISHU_ALLOC_SHEET_ID |
| 沃尔玛类目表 | 风控·类目准入(禁售/中国卖家可做) | risk_sync 每日镜像入 PG(catalog.risk_product_types,只增改不删);上架否决闸读库不读表;**表格随时会停用**(所有者 2026-08-07),停用后 PG 唯一权威 | **wiki 承载电子表格**(api/feishu 自动解析节点 token);.env FEISHU_RISK_PT_WIKI_TOKEN / FEISHU_RISK_PT_SHEET_ID;10 列 A~J |
| 黑名单品牌总表 | 风控·品牌黑名单**总清单**(各渠道由所有者人工归拢;2026-08-11 换新表,旧「禁止品牌收集」退役) | **飞书→PG**:risk_sync 镜像入 catalog.brand_blacklist(casefold 键,upsert 不碰 pushed_at);否决闸读库不读表 | **wiki 承载电子表格**;.env FEISHU_BRAND_WIKI_TOKEN / FEISHU_BRAND_SHEET_ID;列 品牌名/来源/入库日期(/SKU 可选) |
| 黑名单ASIN | 永久禁止类 ASIN(B/C/E/F/G/K)投影 | **PG→飞书**:blacklist_push **整表重写**(2026-08-17 所有者定稿「这个映射是从数据库映射上去的,不许管飞书里面的内容,直接清空覆盖」;骤缩超 2% 停手,确认要缩加 `-p allow_shrink=1`)。库(catalog.asin_blacklist)是权威,`pushed_at` 只表示「这行投影过了」 | **wiki 承载电子表格**(所有者建 2026-08-11);.env FEISHU_BLACKLIST_WIKI_TOKEN / FEISHU_ASIN_BLACKLIST_SHEET_ID;3 列 黑名单ASIN/来源/日期 |
| 黑名单品牌(后台报错集成) | **只承接沃尔玛后台问题商品拿到的品牌**——归拢总表的一条增量渠道(与总表方向相反,别混) | **PG→飞书**:blacklist_push **整表重写** catalog.brand_err_hits 的全量行(渠道表本身只装后台报错自产的品牌,不需要再加 src_sku 谓词);总清单 catalog.brand_blacklist 永不回推 —— 两张表各管各的,永不混写 | **wiki 承载电子表格**(所有者建 2026-08-11);.env FEISHU_BRAND_ERR_WIKI_TOKEN(可空,回落 FEISHU_BLACKLIST_WIKI_TOKEN)/ FEISHU_BRAND_ERR_SHEET_ID;4 列 品牌/来源/入库日期/SKU |
| 黑名单卖家店铺ID | 黑名单中心·卖家维度(审核 Phase0 卖家闸数据源;所有者定稿 2026-08-13) | **飞书→PG**:risk_sync 镜像入 catalog.seller_blacklist(**TRUNCATE 全量重灌**,空读绝不重灌+骤缩超 50% 拒绝两道护栏);审核闸读库不读表 | **wiki 承载电子表格**(黑名单中心同一文档,复用 FEISHU_BLACKLIST_WIKI_TOKEN);.env FEISHU_SELLER_BLACKLIST_SHEET_ID;单列 A=卖家店铺ID(表头条件式:A1 含「黑名单」才算表头) |
| 黑名单亚马逊类目 | 黑名单中心·类目维度(审核 L0 类目闸的**唯一维护面**;所有者定稿 2026-08-20「我把 233 条整个粘贴进飞书表格,你让黑名单中心按实际的读取」) | **飞书→PG**:risk_sync **整表镜像**(TRUNCATE + 全量重灌,表里有什么库里就是什么);两道护栏:读到 0 条可用规则绝不重灌、骤缩超 50% 拒绝(确认要缩加 `-p allow_shrink=1`)。行解析与离线 CSV 录入共用 `services.category_blacklist.make_rule` | **wiki 承载电子表格**(复用 FEISHU_BLACKLIST_WIKI_TOKEN);.env FEISHU_AMZCAT_BLACKLIST_SHEET_ID;**五列 A=类目 B=browse_node_id C=中文翻译 D=匹配方式 E=原因**(列序即表头顺序,不许改名换位)。D 列只认 `子树`/`顶级名`/`路径等值` 三个词:子树按 B 列 ID 拦整棵(首选)、顶级名按 A 列名字拦整个顶级(亚马逊顶级 browse node 不发 ID)、路径等值只拦这一行;D 列留空退回按 B 列有无 ID 推断**并在摘要报数** |
| UPC池(新) | UPC 号段注入与领用展示 | 运营填 A=UPC B=放入日期注入;upc_sync 校验(首位白名单 016789)入库并回写 C=状态(已领/已用/冲突/非法前缀)D=店铺 E=SKU F=上架日期;**PG(catalog.upc_pool)权威**,领用/回收由上架主链在事务内操作 | **电子表格**:「在线产品总表」内工作表(所有者建 2026-08-07);sheet_id 填 .env FEISHU_UPC_SHEET_ID |
| 维护记录 | maintenance 流水账(只追加) | 程序是唯一写入方(**两条链都写**:maintenance 写标题/价格/库存;problem_product_cleanup 自 2026-08-24 起写删除/顽固停用;其反补动作 2026-08-28 退役):提交时一次写全 11 列,feed 路径 **H=真 feedid、J=处理中**;PUT 同步路径 **H="sync"、J 当场落定**,**J/K** 由 feed_poll 反哺器(sync_from_ledger)按 ops.feed_items 回填;水位在 ops.cursors('maint_sheet') | **电子表格**:「在线产品总表」spreadsheet 内的「维护记录」工作表(所有者已建 2026-08-07;bitable 5 万行上限装不下);**A~K 共 11 列**(2026-08-16 所有者加「建议」「原因」两列,9→11):店铺/SKU/建议/原因/动作/旧值/新值/feedid/日期/结果/报错;列序唯一权威 = `registry.resources.MAINT_SHEET.columns`,代码一律 `_col(名)`/`_idx(名)` 取位置,不许写死字母;sheet_id 填 .env FEISHU_MAINT_SHEET_ID |
| 黑名单邮编 | 订单审核·钓鱼检测(所有者定稿 2026-08-09:**只匹配邮编**,旧系统的黑名单地址/街道双向 substring 整套不迁) | 每次运行现读,不入库;A 列邮编、无表头,zip+4 自动收敛到前 5 位;范围按实际行数取(旧系统写死 A1:A500,超出静默截断→漏放行) | **wiki 承载电子表格**;.env FEISHU_ZIP_BLACKLIST_WIKI_TOKEN / FEISHU_ZIP_BLACKLIST_SHEET_ID |
| 采购方 | 订单审核·按 配送方式 + 亚马逊单价区间 选采购方与汇率 | 每次运行现读,不入库;**一行都没启用就直接失败**(拿旧配置继续算钱比不出结论危险);每行实际套用的采购方/汇率落 audit_detail 可追溯 | 多维表格;.env FEISHU_SUPPLIER_APP_TOKEN / FEISHU_SUPPLIER_TABLE_ID;6 列 采购方/配送方式/价格区间起/价格区间止/汇率/是否启用(配送方式填 FBA\|FBM;是否启用支持复选框或「是」;区间只填一端=以上/以下;多个候选取**最低汇率**) |
| 商品停用删除表 | product_clear 驱动表 | 登记类:运营填 A~D(store/sku/停用或删除/操作原因),程序写 E~H(feedid/操作日期/结果/报错);状态权威在 ops.feed_log,G/H 由 feed_poll 反哺器或 product_clear 回写(2026-08-07 定稿:feed 结果统一交轮询回填) | **电子表格**(列序契约);已建,token/sheet_id 在 .env(FEISHU_RETIRE_SHEET_TOKEN / FEISHU_RETIRE_SHEET_ID) |
| 类目映射明细 | Amazon 类目 → Walmart PT 映射的**人看镜子**(所有者 2026-08-17:「以前的审核系统是从这里拿的,我们现在直接当映射查看使用」) | **PG→飞书**:权威在 `audit.walmart_category_map`,catmap_export 整表重写(骤缩超 2% 停手);catmap_import 只用于 2026-08-17 那次净删 1,847 行的事故回灌 | **wiki 承载电子表格**;.env FEISHU_CATMAP_WIKI_TOKEN / FEISHU_CATMAP_SHEET_ID;11 列,表头文案 = registry `CATMAP_SHEET_HEADER`,与 columns 一一对应,一个字都不许改 |
| PT上传模板_汇总 | 沃尔玛官方 MP_ITEM spec 拆出的 PT 模板汇总(「这个 PT 到底存不存在」的凭据之一) | 人在维护 → 本仓**只读**(2026-08-17 覆盖事故之后的纪律:人在维护的表除非明确要求一律只读) | **wiki 承载电子表格**(与「类目映射明细」同一 wiki,复用 FEISHU_CATMAP_WIKI_TOKEN);.env FEISHU_PT_TEMPLATE_SHEET_ID;7 列;registry `PT_TEMPLATE_SHEET`(当前无仓内调用方) |
| 上下架限额表 | **按店铺分行**的单日上/下架限额 + 店铺目标 + 渠道限制(店铺/fba区间1/fba区间2/FBM区间1/FBM区间2/上架限制/下架限制/库存特殊要求/**目标销售额/目标订单/单店最大在线数**(2026-08-12 建列,销售额与订单为**日目标**,最大在线数是总容量上限)/**配送限制**(2026-08-13 建列,填 fba/fbm,一店一渠道的权威;**一列三个消费方**:分配未填=不接自由流,上架/维护未填=不限制,见 registry 该列注释)/**类目1/类目2/类目3**(2026-08-15 建列:店铺准入大类目的**唯一权威**,只准入表里填的大类,三列全空 = 该店不限制类目;可填值 = 五大品类 + 「其他」+ 26 个 Walmart Category,大小写与多余空白不算错,认不出的值由 alloc_audit 逐店点名)/**配送时长限制**(2026-08-16 建列,逐店配送天数上限;**一列三个消费方**:分配 `store_targets.lead_ok` 只分 ≤该值 / 上架 list_new 超限不上架 / 维护 maintenance 超限库存写 0;没填时分配=不限,上架维护=回落全局 `amz_source.MAX_LEAD_DAYS`(=7))/**商品上限**(2026-09-07 建列,**沃尔玛给该店的 item setup limit**:店内现有 item 数 + 本 feed 条数 超了它,沃尔玛**整个 feed 拒收**——`feedStatus=ERROR`、`itemsReceived=0`、零逐条明细、feed 级 `EXT_DATA_ERROR_50575703577001`,2026-09-07 A131吕灿荣 整店改码 2740 条实证。填 Seller Center 查到的该店真实上限,**留空 = 走缺省 5000**(`resources.WALMART_ITEM_SETUP_LIMIT_DEFAULT`,出处即那句报错原文);读列唯一口 `services/store_limits.setup_limits`,消费方 = 改码 `sku_migrate` 的上架上限闸(余量 = 本列 − 该店现观测在架 item 数)。⚠ **与「单店最大在线数」是两回事,别合并**:那是我们自己定的经营容量目标(分配引擎读),这是沃尔玛的硬限)/**最大库存**(2026-09-25 建列,**每店单品最大库存 N**,留空或 0 = 不限;门槛(全局 5)决定卖不卖:亚马逊库存 <5 上架不上、维护写 0;N 决定卖多少:过了门槛写 min(亚马逊库存, N)。**一列两个消费方**:上架 `list_new`(上架数量)、维护 `maintenance_intents`(跟随亚马逊那一支);读列唯一口 `services/store_limits.stock_caps`,换算唯一实现 `store_limits.stock_for`。跟卖铺货、stockzero、非 amz 来源行不受管。⚠ **不是「库存特殊要求」**:那一格的 0 是整店停售开关)) | 飞书人工维护 → 程序读(product_clear 读「下架限制」;list_new 读「上架限制」;分配引擎读目标三列与配送限制;**上架 list_new 与维护 maintenance_intents 自 2026-08-25 起也读「配送限制」**,取数唯一口 services/store_targets.store_channels) | 多维表格;代码已接入,**token 已配(2026-08-17)**。⚠ 没配时最要紧的两处是静默降级:倍率读不到 ⇒ 区间内产品定不出价、只有出界品能上(300% 兜底);`库存特殊要求=0` 名单为空 ⇒ 该清零的店一件没清 |

## 订单中心六表同步契约(services/order_center ↔ 用户既有「订单中心V1」应用)

应用 token 填 `FEISHU_ORDER_APP_TOKEN`;六张数据表的 table_id 分别填:
`FEISHU_ORDER_MAIN_TABLE_ID`(主订单表)/ `FEISHU_ORDER_PURCHASE_TABLE_ID`(采购信息)/
`FEISHU_ORDER_SALES_TABLE_ID`(销售订单)/ `FEISHU_ORDER_RETURNS_TABLE_ID`(售后订单)/
`FEISHU_ORDER_PERF_TABLE_ID`(绩效订单)/ `FEISHU_ORDER_SETTLE_TABLE_ID`(对账明细)。

总规则(registry 只登记程序拥有的字段,未登记的列程序碰不到):

1. **任何表程序都不删行**:主订单表是永久枢纽、行间有关联字段,删行断链。
   滑出窗口(销售/售后/对账默认 90 天)的行只是停止刷新,不会消失。
2. **键列人工不得改动**:销售/主订单/采购/对账键 = `order_line_id`,
   绩效键 = `perf_key`(PO\|指标),售后键 = `唯一键`(RMA号\|order_line_id)。
3. **售后订单表需新增一个「唯一键」文本字段**(同一订单行可多次售后,
   首列 order_line_id 不唯一,道理同绩效表的 perf_key)。
4. **类型要求**(与现有列核对):日期类字段(下单时间/状态更新时间/预计发货/
   预计送达/退货创建/退货截止/结算日期/拉取时间)须为**日期**类型;金额/数量/
   佣金率为**数字**;keep-it单、计入绩效为**复选框**;其余文本。类型不符会写入报错。
   新增的**「来源码」列(销售/售后两表)为文本**类型。建列前用 `list_fields` 确认
   表里没有同名人工列——有的话程序一登记就开始覆盖它。
5. **首跑前清空旧数据行**:v1 草稿留下的旧行键格式不同(含店铺哈希),
   程序不删行,旧行会变成永远不更新的死行——复制/沿用旧表请先清空数据。

各表程序拥有的列(此外的列——人工列、采集列、关联字段、公式列——程序一律不写):

- **主订单表 / 采购信息**:只有 `order_line_id`(缺行补建,只写这一列;
  既有行永不更新/删除)。
- **销售订单**:order_line_id、下单时间、店铺、采购订单号、行号、SKU、来源码、商品名称、
  数量、销售状态、审核状态、状态更新时间、预计发货时间、预计送达时间、商品金额、
  运费金额、取消原因、行内退款金额、退款备注、承运商、物流单号、物流链接、
  收件人姓名、电话、地址1、地址2、城市、州、邮编、国家、拉取时间(=order_sync
  最后写库时间)。**不碰**:采购数量、币种、主订单表、父记录。
  - **「来源码」是 2026-09-02 加的**(值 = `orders.order_lines.asin`,登记簿反查后
    新旧码都有值):程序载荷与 registry 常量在所有者建完列**之后**才合
    (sku_workplan batch_0b D-0b-4),所以不存在「表里没列、程序每轮刷 WARNING」的
    窗口期。合并后**第一次 push 会把 90 天窗口全量重推一遍**(行指纹含全部程序列,
    加列 ⇒ 指纹全变),这是**预告不是故障**,第二次跑就回到「跳过 N」。建议挑非高峰
    时段建列 —— push 挂在 order_sync 链尾,那一轮会明显变慢(但不会失败,
    push_after 永不抛错)。
- **销售订单(审核列)**:同一张表的第二个登记条目 `ORDER_SALES_AUDIT`,
  由 **order_audit** 独占写:脚本审核、亚马逊单价、库存数量、配送方式、配送时长、
  卖家店铺名、产品截图、**建议采购方**、限价、**标题相似度**。**不碰**:建议采购日期
  (人工域,所有者定稿 2026-08-09 明确排除)、**采购方**(2026-09-07 起归人工填
  实际采购方;脚本判出的那个改写「建议采购方」列,所有者新建后切换)。
  - 分成两个条目是为了分家所有权:同步只覆盖载荷里出现的列,
    order_center_push 的载荷没有审核列 → 拉单冲不掉审核结论,反之亦然。
  - 「审核状态」是两条工作流都会写的**唯一一列**,但两边取的都是
    `orders.order_lines.audit_status` 同一个值,不会打架。
  - order_audit **只更新不新建行**(`services/order_center.update_audit_columns`):
    建行是 order_center_push 的职责,否则会造出只有审核列、没有订单本体的半截行。
    尚未建出的行不报错,下一轮自然补上。**2026-09-07 起按指纹只写变化行、日常零拉表**:
    键 → record_id 复用销售投影的本地状态(同一张表),审核载荷的指纹另存
    `ops.feishu_sync_state`(状态键 = 销售表 table_id + `#audit`)。此前每小时把整张表
    的键列拉回来换 record_id,再把 3 天窗口内全部已判定行不比指纹全量重写。
    人工把程序列改坏了要刷回程序值:`python cli.py order_audit -p repush=1`。
  - **类型要求**:亚马逊单价/库存数量/配送时长/限价/标题相似度为**数字**
    (标题相似度是 0~1 的小数,建议设 4 位小数),
    产品截图为**附件**(值 `[{"file_token": ...}]`,token 由
    `feishu.upload_media` 上传换取,与 app_token 绑定不能跨表复用),其余文本。
    「审核状态」若是**单选**字段,选项须含「✓ 通过 / 建议拒绝 / 待人工」三值,
    否则写入报错(见 services/order_audit.py 的结论常量)。
- **售后订单**:唯一键、order_line_id、下单时间、店铺、RMA号、客户订单ID、
  采购订单号、行号、SKU、来源码、售后状态、退款状态、退货方式、退款方式、总退款金额、
  退货原因、退货描述、退货截止日期、退货创建时间、状态更新时间、客户姓名、
  客户邮箱、数量、已退款数量、承运商、物流单号、keep-it单。**不碰**:主订单表、主订单表 2。
  - **「来源码」从 order_lines 借**(`return_lines` 无此列,SQL 已 LEFT JOIN 订单行,
    顺手 `SELECT l.asin`;2026-09-02 加):订单行滚出窗口或孤儿退货行为空 ——
    与该表 `下单时间` 同一口径。首次合并后同样会全量重推一遍 90 天窗口(同上)。
- **绩效订单**:perf_key、order_line_id(多行订单无法定位时为空)、下单时间、店铺、
  采购订单号、指标类型(emoji 展示名,日报同契约)、计入绩效、**问题描述**、
  绩效状态(影响中=仍出现在最近一期报表/已滚出窗口)、统计周期
  (首期 ~ 末期,共 N 期)、明细(最近一期原始行 JSON)、拉取时间。
  - **问题描述 = 归因**「原因 · 佐证 / 佐证」(`承运商无扫描 · 承运商 FedEx /
    单号 39…`、`缺货取消 · 损失 $47.55 / 取消于 09-01 01:34 UTC`),唯一出处
    `services/perf_reason`,**推送时现算不落库** —— 词表校准后老行下一轮自动
    跟着改口径,不用回填。2026-09-03 前这一列是把报表整行拍平,与「明细」一字
    不差(所有者报);现在原因在前,只带 ≤3 条佐证,整行原文照旧全在「明细」。
  - 原因逐级降级:**sheet 缺陷桶名 + 行内原因列**(两者不同就一起说,
    `错发商品(与描述/图片不符)`)→ 订单/售后接口的 `cancellationReason`/
    `returnReason`(标注「(订单接口)」)→ 指标通用语。桶名不在词表里就
    **原样透传**,perf_problems 的日志按 sheet 汇总告警,校准后补进
    `services/perf_reason._BUCKETS`。
  - 词表两个来源:沃尔玛官方 Seller performance standards + **2026-09-03
    生产报表实测**(全店 35 店 929 行 + 库内存量,覆盖 37 个真实桶名/原因取值,
    回归语料见 `tests/test_perf_reason.py` 的 `PRODUCTION`)。买家原因的
    `Change_Mind ` 是**前缀族**不是桶名,拆开翻译,后半仍走词表与未收录告警。
- **对账明细**(跨账期按订单行合并;逐账期原始明细在 PG orders.settlement_lines):
  order_line_id、下单时间、店铺、采购订单号、行号、入账状态(已入账/已冲销/已退款/
  待入账)、结算净额USD/商品销售额USD/实扣佣金USD(跨账期合计)、佣金率/原始佣金USD/
  佣金优惠USD/优惠计划/账期(最近账期值)、结算日期(最近)、拉取时间。**不碰**:主订单表。

设计规则:
1. **登记类表**(人写程序读):程序同步后回写状态列,永不删除人写的行。
2. **展示类表**(程序写人看):权威在 Postgres,飞书表可随时整表重建;
   按 record_id 增量更新,用去重键字段对齐。
3. 每张表建好后,把 app_token/table_id/字段清单登记进 registry 并更新本文档。
4. 密钥类字段(ClientSecret、代理密码)只在店铺凭证表;该表访问权限收紧到最小人群。

## eBay 扩展的配置表(2026-12-10;登记在 registry/ebay.py)

eBay 的飞书表**不登记在 `registry/resources.py`**,而在 `registry/ebay.py`
(eBay 的常量全部在那里,设计见 `docs/ebay_design.md` §九)。建表步骤与每列填法见
`docs/ebay_runbook.md` 第二节。

| 表 | 用途 | env 变量 | 字段常量 |
|---|---|---|---|
| eBay 应用表 | 一行 = 一个开发者应用在一个环境下的密钥与出口 | `FEISHU_EBAY_APP_TOKEN` + `FEISHU_EBAY_APPS_TABLE_ID` | `ebay.APPS.fields`:应用 / 环境 / AppID / CertID / RuName / 代理类型 / IP地址或域名 / 端口 / IP登录账号 / IP登录密码 |
| eBay 账号表 | 一行 = 一个卖家账号 | `FEISHU_EBAY_APP_TOKEN` + `FEISHU_EBAY_ACCOUNTS_TABLE_ID` | `ebay.ACCOUNTS.fields`:账号 / 应用 / 环境 / 启用 / 站点 / 刊登容量 |
| eBay 定价表 | 一行 = 一个账号的一个落地价区间 | `FEISHU_EBAY_APP_TOKEN` + `FEISHU_EBAY_PRICING_TABLE_ID` | `ebay.PRICING.fields`:账号 / 落地价起 / 落地价止 / 倍率 |

- 应用表与账号表的读取只经 `services/ebay_accounts.read_tables`,定价表只经
  `services/ebay_pricing.load_bands`(都走 `api/feishu.list_records` 标准通道);
  程序只读这三张表,不写。
- 定价表:每个账号的区间必须**从 0 起、首尾相接、最后一行「落地价止」留空(不封顶)**;
  「倍率」写 `2.5` 或 `250%` 都认。一个账号有任何一行读不懂或区间接不上,
  这个账号整个不定价(不上新品),并在摘要里点名原因;不拿默认倍率顶上。
- 「启用」是复选框,**缺省不启用**(从没勾过的复选框飞书整个字段不返回)。
- 代理五个字段的名字与填法同「店铺凭证表」:三件套齐走代理、全空直连、半配拒跑。
- eBay 账号名不得与沃尔玛店铺名相同(UPC 池按店名记归属)。

**eBay 上架表**(飞书**电子表格**,不是多维表格;登记在 `registry/ebay.LISTING_SHEET`,
env 变量 `FEISHU_EBAY_SHEET_TOKEN` + `FEISHU_EBAY_LISTING_SHEET_ID`):上架的入口,
一行 = 让某个 eBay 账号上某个 ASIN。做法与沃尔玛「上架表」同一套 —— 列按表头名定位
(`services/sheet_layout`),所有者可以调列顺序、加自己的列;表头缺失或重复则整轮
拒绝读写。读写只经 `services/ebay_sheet`。

| 表头 | 谁写 | 含义 |
|---|---|---|
| 店铺 | 人 | eBay 账号表里的「账号」 |
| ASIN | 人 | 要上的产品 |
| SKU | 程序 | eBay 自己的码(占位时发的) |
| eBay类目 | 程序 | 上到哪个 eBay 类目(编号) |
| eBay价格 | 程序 | eBay 最近一次确认收下的价格(建报价时的价,之后跟着 `ebay_sync` 的改价变) |
| eBay数量 | 程序 | eBay 最近一次确认收下的数量:5 = 在售,0 = 缺货(同步清零;**不是下架**,有货了会改回 5) |
| 是否上架 | 程序 | `Yes` = 已发布;`Unknown` = 有提交结果不明、等对账;空 = 还没上 |
| eBay编号 | 程序 | 发布后的刊登编号 |
| 上架日期 | 程序 | 发布日期(北京时间) |
| 最近同步时间 | 程序 | 上面的价格 / 数量最近一次被 eBay 确认的时刻(北京时间)。同步核对过、但值没变的行,这一格不变 |
| 未上架理由 | 程序 | 这一行为什么没上(过不了哪道闸、被 eBay 拒绝的原话、等对账等) |

- **表只定「上什么」,不是判据**:上没上、上到哪一步以库里的登记簿
  (`catalog.ebay_listings`)为准。程序回写的列是登记簿的投影,每轮重算、只写有变化的
  格子;被人改了或清了,下一轮会按库里的写回去。
- 「是否上架」被人手工填了 `Yes` / `Unknown` 而库里没有记录的行:不上(尊重人工
  标记),摘要点名。
- 从表上删掉一行不会下架、也不会释放它占的容量与 UPC。
- 没轮到的行(超出 `-p limit=` 或账号容量)不写理由;账号级的问题(授权失效等)
  也不写到每一行,只在摘要里说。

