# Postgres 数据库设计

> 本机 PostgreSQL 17,库名 `walmart_data`。五个 schema,职责互不越界。
> 本文档是唯一的表结构事实来源:任何 AI 建表/改表必须同步更新这里。
> 可执行同步产物是 `refdata/schema.sql`(幂等),执行走 `python cli.py db_init`。
> 连接只准通过 `registry/db.py`;Metabase/NocoDB/MCP 用只读角色 `readonly`。
> **每条连接带单条 SQL 超时**(2026-09-26,`registry/db.STATEMENT_TIMEOUT_S` = 30 分钟;`db_init`
> 传 0 关掉):此前库里没设超时,一条缺索引的查询逐条全表扫了 44 分钟不报错。超时 = 那条 SQL 报错、
> 工作流失败、cli 通知 —— 响亮失败好过无声卡死。附属步骤要更紧的在事务里自己 `SET LOCAL statement_timeout`。

## Schema 总览

| schema | 职责 | 写入者 |
|---|---|---|
| `catalog` | 产品主数据:产品身份 + 采集快照 + 黑名单中心 + 占用台账 | catalog_sync(在线商品)/ product_ingest(采集摄取)/ **product_audit 经 services.audit_store 直写 audit_* 五列(已落地,不再是「未来」)** / risk_sync·blacklist_push(黑名单中心)/ 分配链(claims) |
| `listing` | 上架域:`retire_cooldown`(SKU_LOCKED 自愈冷却)+ `sku_migrations`(2026-09-02 改码过程台账,批次 3);tasks / upc_pool 已于 2026-08-12 退役删除,在用的 UPC 池是 `catalog.upc_pool` | sku_locked_heal / sku_migrate |
| `orders` | 订单域:订单、审核结果、结算、售后 | order_audit / returns_sync / settlement 相关工作流 |
| `ops` | 运行域:运行记录、防重状态、游标 | cli.py 与各工作流 |
| `audit` | 审核域:规则字典、审核结论明细(2026-08-13 批次 A 迁自 walmart-audit-system) | audit_import(一次性)/ risk_sync(镜像)/ product_audit(批次 B 起) |
| `ebay_auth` | eBay 令牌(2026-12-10)。单独一个 schema 是为了躲开只读角色的授权,见文末「eBay 扩展」 | ebay_authorize / api/ebay(令牌刷新) |

设计原则:
- 同一业务域的表放同一 schema,跨域 JOIN 随便写,不再有跨库之苦。
- 会给人看/未来网页端会读的数据在 catalog/listing/orders;
  只给脚本自己用的状态在 ops;可重建缓存不进数据库(放 DATA_ROOT/cache 的 SQLite)。
- 核心业务表统一带:`store`(归属店铺)、`owner`(归属人,团队协作预埋)、
  `created_at` / `updated_at`。
- 时间一律 `timestamptz`,存 UTC。

## catalog — 产品主数据(设计核心:身份与观测分离)

采集服务反复采同一产品(不同邮编/参数)产生多条记录是**正确的**,它们是观测快照;
缺的是稳定的产品身份层。因此拆两张表:

```sql
-- 产品身份:一个 ASIN 一行,终身唯一(慢变字段 + 审核结论 + 复用资产)
CREATE TABLE catalog.products (
    marketplace     text NOT NULL DEFAULT 'US',  -- 站点;复合主键,加站点零迁移(2026-08-06 拍板)
    asin            text NOT NULL,
    title           text,
    brand           text,
    amazon_category text,
    image_url       text,
    slow_hash       text,        -- 慢变字段哈希:变了才需要重审
    -- 审核结论(由审核服务产出;2026-09-02 第三步 B1 起**三段分列**)
    audit_status    text,        -- 判定结果:pending / approved / rejected
    audit_reason    text,        -- **类别**:官方政策类别名(表内原拼写)/
                                 -- 内部黑名单 / 类目准入。pass 与 pending 一律
                                 -- NULL;**没有兜底类别**(判拒而无类别 = 代码
                                 -- bug,落 NULL + 计数,见 audit_reason.STATS)
    audit_detail    text,        -- **具体内容**(B1 新列):L3 拒 = 原文片段 +
                                 -- 条款要点(中文 ≤120 字);规则拒 = 命中规则
                                 -- 翻成的人话;pending = 待定原因;pass = NULL。
                                 -- ⚠ 存量行不迁移:老结论的 audit_reason 里还混
                                 -- 着中文句子/旧政策名,被重审前原样留着,飞书
                                 -- 投影按"有 audit_detail 用新格式,没有就用老
                                 -- 格式"渲染(workflows/product_audit._project_to_sheet)
    walmart_pt      text,        -- 映射的沃尔玛 Product Type
    pt_source       text,        -- PT 来历(2026-08-14 定稿):walmart_confirmed=沃尔玛
                                 -- 真接受过 / audit_llm=审核链 LLM 推断。catmap_mine 只数
                                 -- 前者,否则 LLM 猜的 PT 会被自己反复确认再放大到整类目
    slow            jsonb,       -- 采集 slow 段全量留存(卖点/描述/重量/尺寸/变体);
                                 -- 契约的 raw 是裁剪过的,只存 raw 会丢卖点与重量
    browse_node_chain text,      -- 根→叶 browse node ID 链(采集 slow.category_id_chain)
    browse_node_id  text,        -- 叶子 node;类目名会漂 ID 不会,类目闸与审核 L1 ②级
                                 -- 优先按 ID 判(索引 products_browse_node_idx)
    audited_at      timestamptz,
    audit_version   text,        -- 审核规则版本,规则升级后可按版本批量重审
    -- (原"复用资产/归属"五列 assigned_upc/listing_attrs/last_feed_id/store/owner
    --  已于 2026-08-12 退役:零读写,职责被 catalog.upc_pool / catalog.llm_cache /
    --  ops.feed_log / 飞书上架表接管;audit_* 五列保留 = 二期审核服务接缝)
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (marketplace, asin)
);

-- 采集快照:追加不改,永不去重(快变字段)
CREATE TABLE catalog.snapshots (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    marketplace  text NOT NULL DEFAULT 'US',
    asin         text NOT NULL,
    scrape_params jsonb NOT NULL DEFAULT '{}',  -- 邮编等采集参数,参与"最新值"分组
    price        numeric,
    stock_state  text,           -- in_stock / out_of_stock / unknown(封闭集)
    stock_count  integer,        -- ⚠ NULL=没采到,0=确实是 0(下游禁止 or 0)
    delivery_days integer,       -- 同上
    shipping     numeric,        -- 运费:⚠ 同上 NULL≠0。0.0=确认免运费(FREE),
    shipping_raw text,           --   NULL=没采到(N/A)⇒ 落地价算不出来;
                                 --   raw 存原始串,出现新形态不必等契约改版
    buybox       jsonb,
    raw          jsonb,          -- 采集器原始载荷(裁剪后)
    scraped_at   timestamptz NOT NULL,
    source_id    text,           -- 采集器侧记录 ID,幂等去重用
    outcome      text,           -- ok/not_found/blocked/parse_failed/stale
    completeness_ok boolean      -- 采到了但不完整(空值不覆盖旧值)
);
CREATE UNIQUE INDEX ON catalog.snapshots (source_id);
CREATE INDEX ON catalog.snapshots (marketplace, asin, scraped_at DESC);

-- 最新快照视图:每个 (marketplace, asin, 参数组合) 取最新一条
CREATE VIEW catalog.latest_snapshot AS
  SELECT DISTINCT ON (marketplace, asin, scrape_params) *
  FROM catalog.snapshots ORDER BY marketplace, asin, scrape_params, scraped_at DESC;
```

使用约定:审核服务只关心 products(slow_hash 未变则不重审);
价格库存维护读 latest_snapshot;上架 workflow 两层 JOIN 取完整输入。

**"这个 ASIN 为什么没有新数据"的两条查法**(2026-08-09 补齐,互补不重叠):

| 情形 | 落在哪 | 怎么查 |
|---|---|---|
| 采到了但降级/不完整 | `catalog.snapshots.outcome ≠ 'ok'` / `completeness_ok=false` | 该 ASIN **有**快照行,看 outcome |
| 根本没采到(验证码/超时/404/封禁) | `ops.scrape_failures` | 该 ASIN **没有**快照行,按 batch_name 或 asin 查 |

第二种在增量流里完全不出现(没产出记录就没有可导出的行),必须由
`product_refresh` 在批次落定时主动拉 `/api/batches/{batch_id}/failures` 落库
——与 feed 报错同款口径:**拉详情是标准动作,不是排障时才做**。

```sql
-- 沃尔玛侧在线商品:每 (店铺, SKU) 一行,catalog_sync 全量扫店 upsert
-- (替代旧飞书「在线产品总表」的沃尔玛列;amz 数据在 products/snapshots,sku=asin JOIN)
CREATE TABLE catalog.walmart_items (
    store text NOT NULL, sku text NOT NULL,
    wpid text,
    item_id text,                            -- walmart.com 数字商品ID(邮件/工单定位);
                                             -- 来源:On-request ITEM 报表(Item ID 列/Page URL);
                                             -- 其余路径实证排除(items/catalog_search 无此字段,
                                             -- 搜索召回 3/131);缺席复现重置 NULL 触发重查
    upc text, gtin text,                     -- upc/gtin 必须 text:前导零教训
    product_name text, shelf text, product_type text,
    variant_group_id text,                   -- 变体组 ID(同组共享;listing 工作流复用)。
                                             -- **新家族的值是 catalog.variant_groups.group_code**
                                             -- (2026-09-07 起不透明组号);存量行仍是
                                             -- `vg_<父ASIN>`,不回改 —— 同族新成员并入时
                                             -- 由 list_new 读这一列、原样登记进那张表
    variant_group_info jsonb,                -- 变体组详情(isPrimary/分组维度,原样存)
    price numeric, currency text,
    avail_qty integer,                       -- GET /v3/inventories 合并(**全节点合计**)
    node_count smallint,                     -- 该 SKU 铺在几个发货节点(多仓批次 0)。
                                             -- 现状恒 1;价值全在"什么时候不再是"
                                             -- ——catalog_sync 摘要按它告警。
                                             -- 与 avail_qty 同源于 merge_rows 的一份入参
    published_status text, lifecycle_status text, unpublished_reasons text,
    last_seen_at timestamptz NOT NULL,       -- 最近一次全量扫描见到它的时间
    missing_since timestamptz,               -- 连续缺席起点;NULL=最近一轮仍在
                                             -- 标缺席时 published/lifecycle_status
                                             -- 同步清空(2026-08-07 定稿):旧观测
                                             -- 不再展示,复现时 upsert 写回新状态
    created_at / updated_at,
    PRIMARY KEY (store, sku)
);
```

"整表重写"语义的 PG 等价:每轮扫完 upsert 所见行(清 missing_since),
再把本轮未见的行标 missing_since 并清空两个状态列(**不删除,永不清理**
——所有者拍板 2026-08-12;技术上事件在 product_events 独立账本、删主表行
不丢病历,但拍板保守留行,13 万行 PG 无压力)。飞书「在线产品总表」投影只写在架行
(missing_since IS NULL),缺席商品不进表;last_seen_at/missing_since
两列也不投影(追踪在 PG 与事件账本,表只给人看在架现状)。

```sql
-- 分节点库存明细(多仓批次 1):每 (店铺, SKU, 发货节点) 一行,
-- catalog_sync 与 walmart_items 同轮落库(同一份 GET /v3/inventories 响应)。
-- ⚠ 存在的理由是 walmart_items.avail_qty 是**合计**,而写只写一个节点:
-- 多节点店里"合计 == 单仓目标值"永远不成立 ⇒ 每轮判有差异 ⇒ 每轮全量重发,
-- 而 settle 又永远判 ineffective。维护链的比对基准与落定判据都改读这张表
-- (受管仓 = 限额表「维护仓库」填的 FC ID;未填的店不碰这张表,行为零变化)。
CREATE TABLE catalog.item_node_inventory (
    store text NOT NULL, sku text NOT NULL,
    ship_node text NOT NULL,                 -- FC ID(17-18 位数字);Virtual Node 时为空串
    avail_qty integer NOT NULL,              -- 该节点 availToSellQty
    seen_at timestamptz NOT NULL,            -- 本轮观测时刻;落定判据靠它比 executed_at
    PRIMARY KEY (store, sku, ship_node)
);
CREATE INDEX item_node_inventory_node_idx ON catalog.item_node_inventory (ship_node);
-- ⚠ 删除只有**一个出口** services/walmart_catalog.drop_node_rows(2026-09-02
-- 批次 3 O11),而且只给改码定案用:那时该 SKU 在沃尔玛侧已不存在,留着就是一条
-- 永不更新的幽灵节点库存(维护链的受管仓判据照读不误)。与上面「本轮没扫到的行
-- 不删」不冲突 —— 那条讲分页漏 SKU(行还在),这条讲我们自己把 SKU 改没了。
```

```sql
-- ITEM 报表行(2026-09-08 所有者定稿:报表兜底真正在线的品)
-- item_id_sync 真跑时整店替换(一店只留最近一份,探针不写);catalog_sync 扫店后拿
-- publish_status='PUBLISHED' 而本轮没扫到的 SKU 单查补入,在线品不许因分页 / 切片漏掉。
-- 依据:报表对在线品的覆盖 A109 实证 3355/3358;而 GET /v3/items 列表会把已删品当
-- 在售返回(库里 235 行"ACTIVE/PUBLISHED"单查 232 行 404)。
CREATE TABLE catalog.item_report_rows (
    store text NOT NULL, sku text NOT NULL,   -- PK (store, sku)
    item_id          text,                    -- 报表「Item ID」列(与 URL 尾段互校后)
    lifecycle_status text,                    -- 报表 Lifecycle Status
    publish_status   text,                    -- 报表 Publish Status
    request_id       text NOT NULL,           -- 来自哪份报表(ops.report_requests.request_id)
    reported_at      timestamptz NOT NULL     -- 报表提交时刻;兜底只认 48 小时内的
);
-- 唯一写入口 services/walmart_catalog.replace_report_rows;唯一读者 report_live_skus。
-- **加表后须 `python cli.py db_init`**。
```

```sql
-- 产品来源登记簿(2026-08-07 所有者定稿):每个上架产品登记"出身"
-- sku=asin 只对 amz 搬运品成立;跟卖/自建/1688 各有身份。谁上架谁登记,
-- 自动化按出身路由(源数据缺失驱动的破坏动作必须限定 source_type;
-- unknown 不自动动),手动通道全格式通吃。存量按 SKU 格式一次性回填。
CREATE TABLE catalog.listing_sources (
    store text, sku text,            -- PK (store, sku)
    source_type text NOT NULL,       -- amz / match / self / 1688 / unknown
    source_key  text,                -- amz=asin;match=匹配GTIN;1688=offer_id
    workflow    text,                -- 登记来源(backfill=格式回填;
                                     -- sources_reclassify=人工归类改写过)
    created_at  timestamptz,
    abandoned_at     timestamptz,    -- 弃码时刻;NULL = 活码(2026-09-02 批次 0a)
    abandoned_reason text,           -- delete_verified/sku_locked/upc_conflict/sku_update
                                     -- /sku_update_failed(改码回滚时弃掉那个新码)
    replaced_by      text,           -- 改码后的新 SKU;非空 = 在途改码(pending)
    replaces         text,           -- **新码行**指回被它替换的旧码(批次 3)
    replaced_at      timestamptz     -- 旧行进入 pending 的时刻(定案超时判据的唯一时间源)
);
-- listing_sources_key_idx (source_key) WHERE source_key IS NOT NULL
-- (2026-08-30 补):主键是 (store, sku),按 source_key 反查"这个 ASIN 被哪些店
-- 登记过"用不上它,原本全表扫。风险追溯 services/risk_trace ②号证据源要按
-- ASIN 反查,故补;局部条件是因为 self/自建行这一列本就空(索引更小)。
--
-- 弃码三列 + 三条索引(2026-09-02,SKU 改造批次 0a 唯一交付;**名字与条件本批
-- 定死,后续批次一律引用、不许 DROP/CREATE**):
-- listing_sources_opaque_sku_uidx UNIQUE (sku)
--   WHERE sku ~ '^[23456789ABCDEFGHJKMNPQRSTVWXYZ]{12}$' AND sku ~ '[A-Z]'
--   全局 sku 唯一,**只对 12 位不透明新码生效**:存量 sku=asin 跨店重复是既成
--   事实,无条件唯一在存量上建不起来,而 db_init 一次 execute 整份 schema.sql,
--   一条索引失败整份回滚。字符类与 services.sku_codec._ALPHABET 逐字一致,
--   末段 sku ~ '[A-Z]' 与 is_opaque 的「至少一个字母」同口径(防 12 位纯数字
--   沃尔玛 item id 混进来);守门 tests/test_sku_guard.py 钉住两者一致。
-- listing_sources_live_uidx UNIQUE (store, source_type, source_key)
--   WHERE abandoned_at IS NULL AND replaced_by IS NULL AND source_key IS NOT NULL
--     AND sku ~ '^[23456789ABCDEFGHJKMNPQRSTVWXYZ]{12}$' AND sku ~ '[A-Z]'
--   活码键唯一,拦并发双 mint;同样只对新码生效(存量同 GTIN 多个人工号、
--   存量 amz 行旧回填截断都可能撞键)。**replaced_by IS NULL 批次 0a 就带上**
--   (该列彼时全库 NULL,谓词恒真、零行为变化),批次 3 因此不必重建索引。
-- listing_sources_live_key_idx (store, source_type, source_key)
--   WHERE abandoned_at IS NULL AND replaced_by IS NULL
--   给 sku_codec.mint 的复用查询用(要看得见**存量活行**,故不限形态);
--   局部条件与 mint 的 WHERE 逐字对齐,不对齐 = 用不上索引。
-- listing_sources_abandoned_idx (store, source_type, source_key)
--   WHERE abandoned_at IS NOT NULL —— **已从 schema 移除**(2026-09-06)。
--   它只为 list_new 的换码**代际上限闸**的每轮 GROUP BY 而建;所有者当日删掉
--   了那道闸(上架表在不断更新,不设代数上限;上不去就拿 feed 返回的具体原因
--   去优化上架方法),索引再无消费方。
--   ⚠ **schema.sql 里不下 DROP INDEX**(仓规:DROP 未连库核对一律不执行):
--   存量库里那条索引仍然在,可由所有者手动
--   `DROP INDEX IF EXISTS catalog.listing_sources_abandoned_idx;`
--   —— 留着也只是多占一点写入开销,不影响任何查询。
--
--
-- 改码两列 + 两条反查索引(2026-09-02,SKU 改造批次 3 地基;**名字与条件同样一处
-- 定死**,后续批次一律引用、不许 DROP/CREATE):
-- listing_sources_replaced_by_idx (store, replaced_by) WHERE replaced_by IS NOT NULL
--   mark_missing / diff_catalog / problem_scan 每轮都要问「这行是不是在途被替换」,
--   不带它就是每轮全表扫登记簿。
-- listing_sources_replaces_uidx UNIQUE (store, replaces)
--   WHERE replaces IS NOT NULL AND abandoned_at IS NULL
--   堵住「两个**活着的**新码抢同一个旧码」(只在并发重跑里出现,出现后无法自动
--   分辨哪个码是真的)。⚠ `abandoned_at IS NULL` 不能省:改码回滚后那个作废的新码行
--   保留 replaces 当病历(行永不 DELETE),但不该再占旧码的认领位 —— 不带这一条,
--   同一个旧码这辈子只能改一次码,回滚之后再改必然撞索引,而 mint_replacement 会把
--   它误诊成"随机撞码"连抽 5 次报错(2026-09-02 沙箱 PG 实测到)。同一个条件也是
--   视图 catalog.sku_aliases 的条件 ⇒ 该视图里 (store, alias_sku) 至多一行。
-- 两列都可空无默认,落地时全库为 NULL(写侧接线在批次 3 的 workflows/sku_migrate)。
--
-- 纪律四条:① abandoned_at / abandoned_reason / replaced_by / replaces /
-- replaced_at 五列**只由 services/sku_codec 写**(abandon / mint_replacement /
-- settle_replacement),其它模块与工作流一律
-- 不得 UPDATE;行**永不 DELETE**(旧码带着订单/售后回来必须还查得到)。
-- ①′ **归类的唯一修改入口是 services/listing_sources.reclassify**(所有者
-- 2026-09-03):source_type / source_key 两列的 UPDATE 全仓只有这一条,唯一
-- 调用方是人工件 workflows/sources_reclassify(`-p apply=1` 才写)。
-- 与 ① 的两条写线**不许交叉**(守门 test_the_two_registry_update_lines_do_not_cross):
-- 归类那条顺手清了 abandoned_at 就等于把一个死码拉回自动化,而弃码那条若能改
-- source_key,身份键会在一次弃码里被悄悄换掉 —— 两种都零报错。
-- 写入前 source_key 必须过 sku_asin.is_standard_asin(灌一个"很像 ASIN、其实
-- 不存在"的键 = 采不到源数据 → 判成源头没了 → 清库存/删除);改完的行
-- workflow 列记 'sources_reclassify',这是归类在库里唯一的痕迹(product_events
-- 的事件码全集里没有一个说得清"我们改了对出身的认识",故不入病历)。
-- ⚠ 归类 = **把商品交还自动链**:改完才第一次满足消费方那条
-- source_type='amz' AND source_key IS NOT NULL 的 JOIN,盲区变辖区。
-- ② 「码弃用 ≠ 沃尔玛 lifecycle RETIRED ≠ product_clear 停用」是三个同名异义,
-- 列名故意用 abandoned 不用 retired。
-- ③ **db_init 不再写任何业务行**:schema.sql 里那条按 SKU 格式猜的存量回填
-- INSERT(`^B0[A-Z0-9]{8}$` → amz,其余 unknown)**已于 2026-09-06 删除**
-- (所有者定稿:一次性回填早已做完;留着只会把尚未登记的新码抢先登成 unknown,
-- 让「有新行没归类」的信号永久沉默)。新出现的未登记在架行由
-- `workflows/sources_backfill` **只登记不猜**地登成 source_type='unknown' +
-- source_key=NULL(不参与任何自动破坏动作),人工经
-- `workflows/sources_reclassify` 归类(导出 CSV → 填两列 → -p apply=1)。
-- 守门 tests/test_sku_guard.py::test_db_init_writes_no_business_rows_into_the_registry。
```

```sql
-- 代际继承的**唯一出处**(视图,2026-09-02 SKU 改造批次 3 地基)
-- 「这个新码继承那个旧码的历史」只在这里定义:改码之后新码在 product_events /
-- ops.feed_items / orders.order_lines 里一条历史都没有,五处按 (store, sku) 读历史
-- 的判据会同时失明(顽固件代际 / 问题归类 / WFS 删除拦截 / 在途防重 / 分配链销量)。
-- 消费方一律经本视图取别名,**不许各自现写 replaces 的 JOIN**(判据一处出生;
-- 守门 tests/test_sku_guard.py::test_only_sku_aliases_expresses_the_replacement_chain)。
CREATE VIEW catalog.sku_aliases AS
  SELECT store, sku, replaces AS alias_sku      -- sku=新码,alias_sku=它继承的旧码
  FROM catalog.listing_sources
  WHERE replaces IS NOT NULL AND abandoned_at IS NULL;
-- ⚠ 三条前提:① 只继承**一跳**(旧码改码后立即弃码、永不再改码;将来要连改两次
--   必须改成递归 CTE,否则第二跳静默断链);② 只出活着的认领 ⇒ (store, alias_sku)
--   至多一行,消费方可以放心 LEFT JOIN(回滚作废的新码行留着 replaces 当病历,
--   若也出现在视图里,LEFT JOIN 会把同一笔历史算两次,且不报错);
--   ③ 它是视图不是表 —— 改码前恒为空集,所有消费方的 UNION ALL / LEFT JOIN 在
--   改码前都是"加一个空集",结果集逐行不变(批次 3 零行为变化的地基)。
```

```sql
-- 变体组登记簿(2026-09-07 所有者定稿三条,docs/sku_plan.md §9.13)
-- 为什么有这张表:变体组 ID 从 `vg_<父 ASIN>` 改成不透明组号之后,「同族分批上架
-- 的兄弟怎么进同一个组」不再能靠各自派生同一个串 —— **必须查表**。
-- (不用「ASIN 取哈希」当组号:ASIN 空间公开可枚举,哈希等于没藏。)
CREATE TABLE catalog.variant_groups (
    store       text NOT NULL,
    family_key  text NOT NULL,   -- 家族键 = services/variant_group.family_key 的产出
                                 -- (父 ASIN,或父落在家族内时取 min(家族))。
                                 -- **只进库当查表键,永不发给沃尔玛**
    group_code  text NOT NULL,   -- 发给沃尔玛的 variantGroupId:新家族 = G + 11 位
                                 -- 不透明码(首字母 registry.VARIANT_GROUP_LETTER);
                                 -- 存量家族 = 沿用在架成员的 vg_… 原样登记
    workflow    text,            -- 发号来源工作流(今天只有 list_new)
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (store, family_key)
);
-- variant_groups_code_uidx UNIQUE (store, group_code)
--   一个组号在**一家店**内只能属于一族(两族共号 = 沃尔玛侧两族并成一组)。
--   ⚠ 为什么不是全局唯一:存量 `vg_<ASIN>` 号可能跨店重复(同一个 ASIN 被两家店
--   上过),全局唯一在登记存量的那一刻就插不进去。跨店同号只对**存量**成立;
--   新家族各店各抽各的号(与「跨店永不复用 SKU」同一条纪律)。
-- 纪律三条:
--   ① 本表的 INSERT **只有 services/sku_codec.mint_group_code 一个出口**
--      (守门 tests/test_sku_guard.py::test_the_variant_group_table_has_exactly_one_insert_site);
--      发号点在 workflows/list_new._prep_rows 的抽码事务里,与 SKU mint 同处一室
--      (不进 _one_store:串行补试重发号 = 载荷漂 = 在途防重不命中 = 双上架)。
--   ② 行**永不 DELETE**:删一行 = 下一个兄弟重新发号 = 同一族被劈成两组。
--   ③ **存量组不回改**:已在架成员的 `vg_…` 原样登记进 group_code;登记之后这一族
--      的延续不再依赖那个成员是否还在架。
-- ⚠ 本表**故意不加 12 位字符集条件**:存量沿用的 `vg_…` 根本不是 12 位码,加了
--   条件它们一条都进不来;而那个正则在 schema.sql 里只准出现两次(listing_sources
--   的两条部分唯一索引),守门 test_no_second_opaque_regex_in_the_repo 钉住。
```

```sql
-- UPC 池(L2a,2026-08-07 定稿):PG 权威,飞书「UPC池」表=注入口+投影
-- 领号=单事务 FOR UPDATE SKIP LOCKED(旧三层并发补丁消灭);状态机:
-- ''未用→claimed已领→used已用;回收仅三类(提交前失败/双确认未达/4xx),
-- Unknown 永不回收;conflict/bad_prefix(首位非 016789)永久弃用;
-- burned_delete / burned_lock(2026-09-02 批次 0a 登记)= **主动烧号**:码与 UPC
-- 同寿命,弃码时连号一起烧(delete=DELETE 经观测核验,lock=SKU_LOCKED 自愈退役)。
-- 与 conflict 的分工:conflict **只表示撞库**(全站已存在该 UPC),烧号不再复用
-- 这个语义,否则池表投影与 pool_stats 里分不清"撞库废的"与"我们烧的"。
-- 写入点**已于批次 2 接线**:三个烧号状态的唯一写入函数是
-- `services/upc_pool.burn(conn, pairs, status)`,唯一调用方 `sku_codec.abandon`
-- (状态由它的弃码原因分派表给:delete_verified→burned_delete、
-- sku_locked→burned_lock、upc_conflict→conflict)。旧的 burn_for_retire 与
-- 按单号写 conflict 的 mark_conflict 已删(单一实现路径)。
-- 改码只改 `sku` 一列(2026-09-02 批次 3 地基):唯一函数
-- `services/upc_pool.retag_sku(conn, [(店, ASIN, 新 SKU)])` —— 号还是那个号,只是
-- 它现在挂在新 SKU 名下。**asin / status / used_at 一律不动**(asin 是领号复用键;
-- 改码不是一次新消耗,时间戳不该被改写,所以不复用 mark_used);状态条件
-- `status IN ('claimed','used')` 与 burn 逐字一致。不改这一列的话,列里存的就是一个
-- 已经不存在于沃尔玛的串,而撞库标记与池表投影都按它反查 —— 标不上、归属显示错,
-- 且不报错。
CREATE TABLE catalog.upc_pool (
    upc text PRIMARY KEY,            -- 规范化 12 位
    status text NOT NULL DEFAULT '', -- ''/claimed/used/conflict/bad_prefix
                                     -- /burned_delete/burned_lock
    asin text, store text, sku text,
    put_date text,                   -- 运营注入日期(表格 B 列原样)
    claimed_at / used_at / created_at timestamptz
);
```

```sql
-- LLM 输入哈希缓存(L2c;旧 llm_cache.sqlite 的 PG 化,旧数据不迁)。
-- 一级:input_hash 精确命中(键含 model,换模型即失效——接受的语义)。
-- 二级(2026-08-18 所有者定稿):hash miss 时按 (asin, pt) 反查该 ASIN
-- 最近一次出参,reuse_sig 相等(spec 字段面/brand/category/变体属性都没变)
-- 且新旧标题过"规格 token 验证"才复用——标题描述图片等文案本就由系统
-- 每轮从最新采集数据覆盖,不靠 LLM,所以复用只赌"结构化字段没变"。
-- 四个元数据列只在 list_new 出参路径写入;audit_l3 等其它用途留 NULL
-- (它们的复用语义不同,不参与二级)。
CREATE TABLE catalog.llm_cache (
    input_hash text PRIMARY KEY,     -- sha256(model+messages+温度+tokens)[:32]
    model text NOT NULL, response jsonb NOT NULL,
    hit_count int DEFAULT 0, created_at, last_hit_at,
    asin text, pt text,              -- 二级反查键(部分索引 asin IS NOT NULL)
    src_title text,                  -- 出参时的亚马逊标题(规格 token 验证输入)
    reuse_sig text                   -- 硬条件签名:变了不许复用,直接重打
);
```

```sql
-- 风控库(L2b,2026-08-07):飞书两表镜像,闸门读库不读表(表格将停用)
-- 同步只增改不删;拦截条件:准入状态='禁售' 或 中国卖家可做 以'否'开头;
-- 品牌 casefold 精确匹配(brand_key)
CREATE TABLE catalog.risk_product_types (product_type PK, category, ptg,
    admit_status, cn_seller, cert_required, note,
    field_total, field_required, field_list, synced_at);
CREATE TABLE catalog.brand_blacklist (brand_key PK, brand, source,
    added_date, synced_at);
-- ↑ 黑名单品牌**总清单**镜像(risk_sync 飞书→PG)+ 否决闸数据源;
--   cleanup 自产品牌 DO NOTHING 补进闸门。src_sku/biz_cn/pushed_at 三列为
--   2026-08-11 过渡遗留;2026-08-14 逐列复核订正:**src_sku 仍是活的**
--   (risk_sync 把飞书总表 D 列 ASIN 镜像进来做溯源,services/risk_gate.sync_brands
--   的 INSERT 列清单里),真正零消费的只有 biz_cn / pushed_at 两列 —— 两列未删,
--   理由与「要删先连库自证」的判据见 schema.sql 该表注释。
--   2026-08-13 起同时是审核 Phase0 品牌闸的数据源(黑名单中心统一)。

-- 黑名单中心两张单列镜像表(所有者定稿 2026-08-13:审核四闸直读黑名单
-- 中心,不再维护旧审核系统的独立三列表)。同 wiki(黑名单品牌总表所在
-- 文档)sheet=B19LKn / sheet=twjmql;risk_sync 以 TRUNCATE 全量重灌镜像
-- (与"只增改不删"家族不同:飞书删行必须跟着消失),两道护栏:空读绝不
-- 重灌 + 骤缩超 50% 拒绝;各走独立事务
CREATE TABLE catalog.seller_blacklist (seller_id PK, synced_at);
-- ⚠ 类目表 2026-08-20 扩成**类目闸的唯一判据来源**(所有者定稿「代码里面
-- 的类目可以拿到数据库里来」):原 audit_phase0.FORBIDDEN_AMAZON_TOPS 四个
-- 硬编码顶级已迁进表内。三种匹配由 match_type 区分:
--   node_subtree  产品 browse_node_chain 里出现 browse_node_id ⇒ 拦整棵子树
--                 (**首选**;解决父级不覆盖子级 + 类目改名两个老毛病)
--   top_name      按顶级类目名(亚马逊顶级 browse node 无 ID,只能按名字)
--   path_exact    归一化完整路径等值(飞书镜像历史行,兼容保留)
-- source 只记来源('feishu'/'cleanup'/'seed'),**不再按它分家**(2026-08-20 所有者
-- 定稿:飞书那张五列表是本表的唯一维护面)—— risk_sync 是**整表镜像**:单事务
-- TRUNCATE + 全量重灌,表里有什么库里就是什么;分家会让「飞书里删了库里还在拦」
-- 的幽灵长期存在。代价是 category_blacklist_import 灌的行会被下次同步覆盖,
-- 那个工作流从此只作首次灌种 / 应急。判定件 services/category_blacklist.py 零 DB。
CREATE TABLE catalog.amazon_cat_blacklist (
    category_norm PK,   -- 归一化路径(audit_phase0.normalize_amazon_category,
                        -- 入库/查询两侧共用同一函数,读取端不再二次归一化)
    category_raw, match_type DEFAULT 'path_exact', match_value, browse_node_id,
    category_zh, reason, walmart_policy, enabled DEFAULT true,
    source DEFAULT 'feishu', synced_at);

-- 品牌·后台报错渠道表(beyKyi 投影源,PG 权威):完整记录沃尔玛后台问题
-- 商品拿到过哪些品牌;渠道内按品牌去重,**不与总清单去重**(所有者厘清
-- 2026-08-11)。历史重建走 blacklist_push -p rebuild_brand=1(擦净重灌 +
-- beyKyi 整表重写),日常由 problem_scan 尾段实时入账
-- (2026-08-14 批次 E:归类跟着决策搬到扫描件,黑名单收集是归类的副产品)。
CREATE TABLE catalog.brand_err_hits (brand_key PK, brand, source,
    added_date, src_sku, src_store, biz_cn, pushed_at, created_at);
-- 采集库缺品牌的候选走 brand_scrape 工作流补货(推采集→摄取→入账;
-- 防循环:非标准 asin 过滤 + ops.dedupe('cleanup:brand_scrape') 尝试台账)
```

```sql
-- 占用台账(分配 A1,docs/allocation_plan.md §五):品牌与产品的排他归属。
-- **占用是决策不是观测**:只有「分配」和「释放」两个显式动作能改它,在线快照
-- 怎么抖都不影响(店铺暂停、商品下架、从没上架成功,占用都不动)。排他性由
-- 部分唯一索引 claims_active_uniq (kind, claim_key) WHERE status='active' 保证,
-- 不靠代码自觉;released 行永久保留 —— 它是「这个品牌当初属于谁、什么时候为什么
-- 放出来」的唯一答案。读写唯一出处 services/claims.py;消费方是分配链(alloc_plan / alloc_push 等)。list_new 的占用闸 2026-11-25 已撤,本表不再被上架链读。
CREATE TABLE catalog.claims (
    id         bigint IDENTITY PRIMARY KEY,
    kind       text NOT NULL,            -- brand / product
    claim_key  text NOT NULL,            -- brand=services/brand_key 归一键;product=ASIN
    store      text NOT NULL,
    status     text NOT NULL DEFAULT 'active',   -- active / released
    walmart_pt text, pt_source text, audit_version text,  -- 决策时快照(2026-08-15)
    source     text NOT NULL,            -- 落它的工作流(alloc_backfill / allocate)
    note text, claimed_at timestamptz, released_at timestamptz, released_reason text
);

-- 产品事件账本(2026-08-06 所有者需求:产品全生命周期追踪,"病历")
CREATE TABLE catalog.product_events (
    id bigint IDENTITY PRIMARY KEY,
    sku text NOT NULL,              -- 沃尔玛侧订货号**原文**(2026-08-11 推翻
                                    -- 旧约定 sku=asin:三段式订货号/纯数字
                                    -- item id 实证)
    asin text,                      -- 产品源头侧标准码,record_many 补填:
                                    -- **带 store 的走 catalog.listing_sources
                                    -- 反查(切码后唯一通路)**;store 为空的
                                    -- **平台级事件**按 services/sku_asin 形态
                                    -- 提取(四个来源:product_ingest /
                                    -- audit_store.event_row / product_audit
                                    -- 补采 / audit_history_fold 直插 SQL,绕过
                                    -- record_many、asin 列直填)。两条都提不出
                                    -- 存 NULL,消费方 coalesce(asin, sku);
                                    -- 存量补洗走 sku_normalize 工作流(其
                                    -- _FILL_SQL 带 store 维度,并用
                                    -- IS NOT DISTINCT FROM 兼容 store=NULL 的
                                    -- 平台级行)
    store text,                     -- 平台级事件可空
    event text NOT NULL,            -- 事件码唯一出处 services/product_events.py:
事件码唯一出处 = `services/product_events.py` 的常量与 `EVENTS` 集合(`record_many` 对未登记码抛错);本文档不再复述清单——三处清单曾各漂各的,`maintenance_submitted`/`problem_categorized` 发了大半个月没登记就是这么漏的。
    source text NOT NULL, error_code text, detail jsonb,
    occurred_at timestamptz NOT NULL DEFAULT now()
);
-- ⚠ `problem_categorized` 的 detail 归类四键(2026-09-04,所有者:「产品级的
-- 记录已经有产品事件在做了」)——**产品级判定的账本就是这里**,下游
-- (`services/blacklist._judge_events` → 该不该拉黑)只读码、不再拿原文重判:
--   category / name        新 16 码与中文名(写入方 problem_scan;存量由
--                          `error_reclass -p scope=events` 回填)
--   taxonomy_term          OTHER 是混装桶,`is_permanent` 靠这个显式词条
--   taxonomy_version       增量谓词(同 audit_runs.audit_version 的套路)
--   taxonomy_src           这一行的码是拿哪一级原文判的:records / items /
--                          self(事件自己那份)/ keep(**没重判,原样留着**)
--   atoms                  逐原子 [{code, policy_name, text}](2026-09-10,所有者:
--                          「次要原子要落库」);主码只答"最重的是哪个",复合原文还带
--                          哪些原子看这里。problem_scan._SQL_LAST_CAT 拿它的码集合
--                          (去重、字典序、逗号拼)当归类事件"变没变"的签名,存量没
--                          atoms 的事件退回 category
--   recoverable            走向:原子集合 ⊆ error_taxonomy.RECOVERABLE_CODES ⇒ true
--                          (不删,等它自己/运营恢复);2026-09-10 起
-- ⚠ `detail.reason` 到 2026-09-04 为止被 `[:200]` 截过(判用全文、存留残文),
--   所以回填**不许**拿它简单重判 —— 那次把 2,595 条判对的 PT_WRONG 改成了
--   POLICY(可放 → 永久禁)。改法是 `error_source.restore`(候选须以事件自己
--   那份为前缀,只接回被切掉的那段)+ 一道棘轮(已是新码且还原不了就不动,
--   落 `taxonomy_src='keep'`)。全文见 docs/error_taxonomy.md §17。
-- 读侧视图 ×4(2026-08-11 补齐消费面;身份键一律 coalesce(asin, sku)——
-- 按订货号原文聚合时,三段式 sku 名下的删除史拦不住同 ASIN 换号重上):
--   product_risk        全局风险档案(上架/提交/删除/停用/缺席/未生效计数,
--                       最近移除时间;2026-09-02 批次 3 加**改码维度**两列
--                       sku_replaced_times / last_sku_replaced_at —— 身份键是
--                       coalesce(asin, sku),新旧码经登记簿都解析到同一个 ASIN,
--                       所以"这个 ASIN 用过哪些码、什么时候换的"就在同一条时间线上。
--                       ⚠ 一次改码留**两条** sku_replaced:旧码一条(abandon 记)、
--                       新码一条(settle_replacement 给新码的出生事件)。
--                       **观测侧只抑制、不补记**(2026-09-02 批次 3 O1/O3):
--                       diff_catalog 对新码不记 item_appeared(记了就是一次没有
--                       重上架事实的**假代际**,problem_scan 的顽固判定当场丢掉
--                       双 feed 加压;listed_times 同时灌水),mark_missing 对
--                       在途改码的旧码不记 item_missing(它的消失是我们自己造成
--                       的,记了 unexplained_missing 会对每个改过码的品置真)。
--                       抑制的是**事件**不是观测:missing_since 照标,它正是
--                       sku_migrate 判 confirmed 的证据。两处都只在 replaced_by/
--                       replaces 非空时改变行为,故改码前逐字节零行为变化)
--                       ——**只是查询档案,不是拦截条件**
--                       (所有者口径 2026-08-12:防呆=黑名单,按拉黑类别拦,
--                       不按删除史拦);list_new 仅消费 unexplained_missing
--                       (消失过且从未提交删/停=疑似平台下架)做报警,不拦截
--   product_risk_store  同口径按 (asin, store) 聚合:"这个产品在哪些店被删过
--                       几次";store 为空的事件只出现在全局视图
--   status_changes      status_changed 平铺(old/new/官方 reasons)——查"谁被
--                       平台下架、为什么":WHERE new_status <> 'PUBLISHED'
--   feed_failures       五类 feed 的逐 SKU 失败回执(kind/error_code/detail)
```

事件账本三条纪律:只追加永不改;**回执与观测分开记**(feed 回执 success 是
沃尔玛的一面之词,删除以 catalog_sync 观测核验为准——回执成功但宽限期后仍
在架 → delete_not_effective 告警,所有者实证的真实故障模式);写入点分布:
catalog_sync(观测迁移)/ feed_track(回执)/ product_clear(提交)/ product_ingest(入库)/
list_new·match_listing(上架)/ product_audit(审核)/ problem_scan(归类)/
problem_product_cleanup(破坏动作)/ sku_locked_heal(退役)——「未来 listing·审核」
那一档已在批次 B/E 全部接线,不再是待办。

## listing — 上架域

```sql
CREATE TABLE listing.retire_cooldown (  -- SKU_LOCKED 自愈链状态(sku_locked_heal)
    id bigint IDENTITY PRIMARY KEY,
    store text NOT NULL, sku text NOT NULL,
    feed_id text NOT NULL,              -- RETIRE_ITEM 的 feed
    retired_at timestamptz DEFAULT now(),
    status text DEFAULT 'pending',      -- pending 冷却中 / cleared 已清列重上 /
                                        -- failed RETIRE 回执失败,人工处置
    cleared_at timestamptz
);  -- 部分唯一索引 (store, sku) WHERE pending:同对只许一条在途冷却,防重复退役
-- 链路(旧实证:SKU 绑死旧 UPC,不先退役换 UPC 重发也失败):
-- RETIRE_ITEM → 24h 冷却 → 回执成功才清列(K~M/O~Q)→ list_new 领新 UPC 重上

CREATE TABLE listing.sku_migrations (   -- 改码过程台账(2026-09-02,SKU 改造批次 3)
    id bigint IDENTITY PRIMARY KEY,
    store text NOT NULL, old_sku text NOT NULL, new_sku text NOT NULL,
    source_type text NOT NULL, source_key text,
    feed_type text NOT NULL,            -- 发这一条改码时用的 feedType,存的就是
                                        -- workflows/sku_migrate.FEED_TYPE 的当时值。
                                        -- 2026-09-06 起 = MP_ITEM_MATCH(通道定案,
                                        -- 同 GTIN + 新 SKU + REPLACE 原地换码,
                                        -- docs/sku_plan.md §9.12);此前的历史行写着
                                        -- MP_MAINTENANCE(已作废的形态 A)——
                                        -- 那是**事实记录,不回填改写**
    feed_id text,                       -- 提交成功后落;NULL = 还没发出去
    status text DEFAULT 'pending',      -- pending / confirmed / rolled_back / stalled /
                                        -- double(同店双挂,2026-09-07,见下面状态段)
    submitted_at / settled_at timestamptz,
    sheet_synced_at timestamptz,        -- 2026-09-06 起**不再使用**,恒 NULL(见下)
    error text, detail jsonb DEFAULT '{}', created_at timestamptz DEFAULT now()
);
-- 索引:sku_migrations_open_uidx UNIQUE (store, old_sku) WHERE status='pending'
--       (同 (店,旧码) 只允许一条在途改码 = 崩溃重入的防重键;**不含 double 行**,
--        见下面状态段的最后一句)、
--       sku_migrations_new_uidx UNIQUE (new_sku)(一个码一辈子只替换一次)、
--       sku_migrations_status_idx (status, created_at)。
-- **分工写死**:身份权威在 catalog.listing_sources(replaces / replaced_by /
-- abandoned_at),本表只是 sku_migrate 的**过程账**(feed_id / 时刻 / 失败原因 /
-- 飞书同步态)—— 把这四样塞进身份表,会让一张被十几个消费方 JOIN 的表长出五个
-- 只有一个工作流看的过程列。两者的状态迁移必须**同一事务**完成(与
-- retire_cooldown 之于 catalog.upc_pool 同款分工)。
-- 状态(2026-09-07 起五个):pending(已落库,可能已发 feed)→ confirmed(catalog_sync
-- 观测到"新码在架且旧码缺席")/ rolled_back(回执失败)/ stalled(观测过了跟卖落定期限
-- 新码仍未出现 —— 2026-09-25 起交人工不再自动回滚;或超期判不准,点名人工)/ **double**(同店双挂:新码与旧码同时在架 —— 2026-09-07 所有者定稿,原话
-- 「双挂的就让他继续挂着,等到我其他的处理完了,我再回头处理他,中途不重复提交这种双挂
-- 的就可以」)。double **不是终态**(不写 settled_at):它不进节奏闸的 open(`_SQL_STAGE`
-- 只数 pending/stalled)⇒ 后续改码照发;不许再开第二条台账(候选判据「无未了结改码台账」
-- 含 double)⇒ 旧码永不重复提交;但每轮仍进 `_SQL_OBSERVE`(pending ∪ double)参与定案,
-- 所有者回头把旧码从沃尔玛后台删掉、catalog_sync 记了缺席,下一轮自动转 confirmed。
-- 身份层 catalog.listing_sources **一个字不动**(旧行仍 replaced_by=新码,新码仍是活码)。
-- ⚠ 部分唯一索引 sku_migrations_open_uidx(WHERE status='pending')**不覆盖 double 行**,
-- 这是有意的取舍:防第二条台账靠上面那条候选判据。展开见 docs/sku_plan.md §9.14。
-- ⚠ **2026-09-08 起 double 还有第二条自动出路**(判词 (a′)「影子双挂」,§9.15):
-- 两码 **wpid 相同**(= 同一条 listing 原地换码)且**旧码单查 404**(`api.items.get_item`)
-- ⇒ 直接定案 confirmed,后果与"旧码真缺席"那条逐字相同。起因是列表接口把已删档案照旧
-- 吐回(僵尸列表,docs/backlog.md §十三),A131吕灿荣 43 条 double 里 41 条属于此类。
-- 两条证据缺一不可;探不出来(凭证/GET 失败)一律 fail-closed 仍判 double。留在 double
-- 里的是**真双挂**(wpid 不同,或旧码单查 200),仍等人工。
-- sheet_synced_at:**2026-09-06 起不再使用**(所有者定稿:改码不回写上架表 ——
-- 「我们批量修改在线产品的 sku 无需回填上架表行,上架表我经常会清理,我们的 sku
-- 和对应的来源码已经填写到在线产品表格中了。上架表中的 sku 列由上架的填写即可。」)。
-- 身份映射的出口是 catalog.listing_sources(权威)+ 在线产品总表「来源码」列(人看的
-- 那份);上架表 SKU 列只由上架链(list_new)写。sku_migrate 的 `_sync_sheet` 与每轮
-- 补写查询已整段删除,**列保留只为不动存量库**(不 DROP、不 ALTER),新行恒 NULL;
-- 旧行留着的时间戳是历史事实记录,不回填改写。

-- (listing.tasks 与 listing.upc_pool 已于 2026-08-12 退役删除:全仓零代码
--  引用——上架状态权威 = 飞书上架表 + catalog.upc_pool + retire_cooldown,
--  从未经过 listing.tasks;在用的 UPC 池是 catalog.upc_pool,两者状态机定义
--  冲突;UPC 历史池已拍板不迁,有用号所有者手动写入 catalog.upc_pool)
```

## orders — 订单域(行级统一建模,2026-08-06 定稿)

order_audit / returns_sync / 绩效问题订单 / 对账明细四条链路共用同一行级标识:

```
order_line_id = 'ol_' + sha256(po_id + '\x1f' + sku)[:24]
```

身份设计(2026-08-06 v3 定稿;v2 曾用行号,项目所有者按业务规则改定 SKU):
- **真正的身份锚点是自然键 `UNIQUE (po_id, sku)`**;哈希 ID 是它的
  派生物,价值只在四表单列 JOIN,可随时从自然键重算。
- **店铺不参与身份**(v2 起,弃订单中心v1 方案):PO 号是沃尔玛发的、平台
  全局唯一;店铺名是我方标签(飞书凭证表),改名/换人是真实运营事件,参与
  哈希会瞬间作废全部行标识。店铺存列+索引,只做归属与过滤。
- **SKU vs 行号**(v3 修订):同一 PO 内同一 SKU 必合并为一行(所有者实证
  规则),(PO,SKU) 与 (PO,行号) 同样唯一;而绩效报表只给 PO+SKU 不给行号,
  SKU 身份使绩效事件**写入时直接建键**(订单不在库也成立),消掉 v2 两段回填
  的主缺口。行号存列做展示/对账。SKU 仅去首尾空白、大小写敏感。前提被打破
  (同 PO 同 SKU 多行)时 extract 告警,后行覆盖前行——兜底不许静默。
  售后行身份取 item.sku(必有;行号引用字段旧数据有缺失记录);对账 CSV 的
  SKU 两级解析:自带列(Partner Item Id 等候选)→ 按 (po,行号) 反查订单行,
  都无则跳过计数。无 SKU 的老版绩效报表行留 NULL,单行订单可回填,不硬造。
- **绩效跨周期**:逐周期累积,主键 (po_id, metric, period)(拒绝订单中心v1 的
  同键覆盖——丢历史后"影响范围"无法回答)。`perf_event_spans` 视图给出每条
  违规的存续区间与 still_active(以最新报表是否仍包含该单为准,不自行推算
  官方统计窗口)。
- **审核结论落在 order_lines 自身**(2026-08-09 定稿,不另建表):
  `audit_status`(✓ 通过 / 建议拒绝 / 待人工)+ `audit_detail` jsonb + `audited_at`。
  **结论与明细都没变的行不写**(2026-09-07):`audited_at`/`updated_at` 只在两列
  之一真变时刷新,所以 `audited_at` 是「结论最后一次变化」不是「最后一次被判」
  (待人工行每小时重判;无条件刷 updated_at 会让销售投影每小时重推这些行)。
  安全前提已核:`order_sync` 的 upsert 只覆盖它自己给出的列,拉单永远冲不掉
  审核结论;反之 order_audit 的 UPDATE 也只碰这三列。
  `audit_detail` 结构(order_audit 写,飞书审核列由它投影):

  ```jsonc
  {
    "note": "成本 54.0 ≤ 限价 75.0;采购方 甲",   // →「脚本审核」列
    "asin": "B001", "zip": "10001",              // 判定用的是哪个邮编的快照
    "amz_price": 50, "stock_qty": 5, "ship_method": "FBA",
    "ship_days": 3, "seller": "Acme", "amz_title": "...",
    "shipping": 0.0, "shipping_raw": "FREE",      // NULL 表示没采到,不是免运费
    "scraped_at": "...",
    "batch_name": "wm-audit-20261017-102105",     // 判定用的快照来自本链哪一批(截图沿它取,2026-10-17)
    "source_id": "...",                           // 采集侧记录 ID,事后可追到那一条采集
    "supplier": "甲", "rate": 1.0,                // 本行实际套用的采购方与汇率
    "price_cap": 75.0, "cost": 54.0,
    "title_similarity": 0.9673,                   // →「标题相似度」列
    "rules": {                                    // 各道审核的过程值,事后可复盘
      "phishing": {"hit": false},
      "title":    {"similarity": 0.9673, "min": 0.9},
      "delivery": {"days": 3, "max": 9},
      "supplier": {"hit": true, "name": "甲", "rate": 1.0},
      "price":    {"cap": 75.0, "cost": 54.0}
    }
  }
  ```

  配置(黑名单邮编/采购方表)不入库,每次运行现读飞书;**每行实际套用的
  采购方与汇率写进 audit_detail**,所以"当时按什么算的"事后仍可追溯。

生成函数唯一出处:`services/order_lines.py`;审核规则唯一出处:`services/order_audit.py`。

**两条 upsert 语义**(2026-08-10 生产实证后定稿,`services/order_lines._upsert`):

- **内容没变就整行不写**(`ON CONFLICT ... DO UPDATE ... WHERE 旧值 IS DISTINCT FROM 新值`)。
  原先无条件 `updated_at = now()`,而 order_sync 每轮**全量重拉 45 天窗口**
  ⇒ 窗口内每行 updated_at 都被刷新 ⇒ order_center_push 把它当「拉取时间」写进
  飞书载荷、载荷参与指纹 ⇒ **指纹必变 ⇒ 每轮重推窗口内全部行**
  (实证:销售订单 7100 行更新 3122,正是 45 天窗口行数;售后表没有「拉取时间」
  列,同一轮只更新真变化的 7 行——天然对照组)。改完 `updated_at` 才真正表示
  "这行什么时候变的",飞书指纹这道写放大治理也随之恢复效力。
- **电话全 0 不覆盖真电话**:沃尔玛常态把买家电话打码成 `0000000000`
  (实证 45 天窗口 2964/3542 = 84%),原样覆盖会把库里真值冲掉且**找不回**
  (`raw` 也是每次一起被覆盖的)。旧系统的「电话全 0 保护」,legacy_survey
  明列必须照搬。反向不设防:真电话覆盖全 0 是正常修复。

| 表 | 主键 | 内容 | 写入者 |
|---|---|---|---|
| `orders.order_lines` | order_line_id(UNIQUE po+sku) | 销售明细行:商品/状态/金额/物流/收件人 + 审核结论(audit_status/audit_detail);行号存列做展示。**`source`**:NULL=API 完整行,`'历史数据'`=order_history_import 导入的残缺行(只有下单时间/店铺/PO/SKU/品名/数量/金额,状态一律 Delivered),order_center_push 据此不推飞书;order_sync 覆盖同一行时会把它写回 NULL,API 拉到真行后自动回到推送流。**`order_date` 观测→定稿**(所有者定稿 2026-09-02「下单时间不应该被修改」;事故:沃尔玛 GET /v3/orders 的 orderDate 单次读取不可信,偶发给出别的订单的时间甚至未来日期):首见只写候选(`order_date_confirmed=false`;`order_date_seen` 记最近一轮观测值),**连续两轮拉取一致才定稿**,定稿后锁死不再改;未定稿时连续两轮出现同一个不同值则改判(首见就错的自愈通道);未来日期拒写留 NULL,晚于本行状态时间的记存疑;每次不一致(冲突/改判/待定)与拒写/存疑逐条告警并进 order_sync 摘要首行;`order_meta` 存首见信封摘要(orderDate 原值/customerOrderId/预计发货送达/各行状态时间)取证,只在插入时写;`order_date_streak` 记定稿后同一异值连续出现的轮数,到 3 在摘要首行报「疑错」并给修复命令(定稿值不自动动);观测记账不碰 `updated_at`(不触发飞书重推)。**详情接口第二来源**(所有者方案 2026-09-02,探针 4 实证 `GET /v3/orders/{po}` 可信):新单首见以详情值落库并直接定稿(`order_date_source='detail'`);没被详情核对过的存量行(`order_date_source` 为 NULL/`'list'`)每轮查详情直到定稿;详情定稿后列表再不一致只计数、不查不改(同一异值连续三轮才补查一次详情作保险);列表值明显异常时拒写并用详情补正;详情不可用退回两轮机制。语义唯一出处 `services/order_lines._ORDER_DATE_GUARD`/`_ORDER_DATE_STATE_SQL`;修复已定稿错行走 `order_sync -p repair_order_date=<PO 列表>` 显式模式(只改列出的 PO,裸开关报错);**加列后须 `python cli.py db_init`**。**`asin`**(A1.5,2026-08-15):源头 ASIN,由 `order_lines.upsert_order_lines` 落库当场经登记簿反查补填(`_fill_asins`,每批一条 SELECT);**纯数字 item_id 形态**由 `order_asin_normalize` 扫尾(那一跳要按 (店, item_id) 查 walmart_items,写入路径上做不了,且带一级按 item_id 全局兜底的反查);**提不出留 NULL**,不许拿 sku 原文当 asin;分配引擎的产品/品牌销量维度按 `asin IS NOT NULL` 过滤,**不许拿 sku 原文当 asin** | 订单拉取工作流 + order_audit 回写审核 + order_history_import 补历史 + order_asin_normalize 补 asin |
| `orders.return_lines` | (return_order_id, order_line_id) | 售后单行(一条 returnOrderLine 一行);行级状态实证在 returnOrderLines 内,物流在 returnLineGroups[].labels[].carrierInfoList[] | returns_sync |
| `orders.perf_events` | (po_id, metric, period) | 绩效问题订单,**逐周期累积**——同一违规在多个周期出现即多行,影响范围按 period 查询;历史累计 COUNT(DISTINCT (po_id,metric))(2026-08-26 所有者定稿:一单只属一店、PO 全局唯一,store 不进去重键,与 schema.sql 注释一致) **`sub_category`**(2026-09-03 加列,须 `python cli.py db_init`):报表 sheet 标题 = 沃尔玛的缺陷桶(No carrier scan / Out of stock / Ship window expired…),**原因本身只在这儿**,行里没有;加列前解析完就丢,于是飞书「问题描述」只能把整行拍平 ⇒ 与「明细」一字不差。归因见 `services/perf_reason` | `perf_problems`(2026-08-08 从 daily_report 摘出独立成流,已落地;写库经 services/order_lines) |
| `ops.store_settlements` | (store, report_date) | **结算账期台账**(2026-08-31):一个账期一行,存该期 PaymentSummary 的 Total Payable。**累计回款 = SUM(total_payable)**。⚠ 不能用 `settlement_lines` 求和代替(它按订单行聚合、过滤掉订单不在库的行、不含账期级费用);也不能按天求和 `store_kpi_daily.payout`(那是"当前待打款"快照,打款前天天出现 ⇒ 同一笔重复计)。另一半价值:沃尔玛的 `availableReconFiles` 只保留有限期,落库之后就永远留着 —— 这份累计随运行时间**越来越完整** | 结算同步 |
| `orders.settlement_lines` | (order_line_id, period) | 对账明细按行×账期聚合:net/gross/product/commission + 佣金明细。gross=各行绝对值和,用于区分"净 0=全额退款"与"净 0=无金额"(实证:Sale/Refund 同期相消) | 结算同步 |

视图:
- `orders.settlement_by_line` — 跨账期合并 + 入账状态推导(net>0 已入账 / net<0 已冲销 / net=0 且 gross>0 已退款 / 其余待入账;金额 round6 吸收浮点相消误差——实证 +52.68-52.68 = 4.44e-16 会误判);
- ~~`orders.order_center` 主视图~~(2026-08-12 退役删除:order_center_push 直连三张明细表与两个在用视图,主视图零读者)。
- `orders.v_order_line_dupes`(2026-09-02,SKU 改造批次 3 地基)— **订单双算体检的唯一判据**:按 (store, po_id, line_number) 分组、`HAVING count(DISTINCT order_line_id) > 1`,输出 store / po_id / line_number / n / skus / first_order_date,**不带时间窗口**(窗口由消费方自己加 `WHERE first_order_date > …`)。为什么需要它:`order_line_id = sha256(PO + SKU)`、唯一约束是 (po_id, sku) —— 改码之后若沃尔玛对**改码之前的 PO** 返回新码,那一行会被当成新行插入而旧行不删 ⇒ 同一笔销售算两次(销量、产品分、日报、对账全受影响)**且不报错**;官方对"改码后旧 PO 返回哪个码"零文档,只能用体检兜住。口径取 `count(DISTINCT order_line_id)` 而非 `count(*)`。消费方:`services/order_lines.duplicate_po_lines(conn, days=120)`(只加窗口与排序的**薄壳**,不许在函数里重写 GROUP BY/HAVING)、catalog_health、手工 psql。改码前的基线必须为 0 行,存档后与改码后对比。

完整列清单见 `refdata/schema.sql`。旧 po 级表 `orders.orders` 已于 2026-08-12 退役(schema.sql 的退役清理节:确认为空表才 DROP,防手滑)。

## ops — 运行域(状态与业务同库,可同事务修改)

```sql
CREATE TABLE ops.runs (             -- 运行记录:cli.py 每次执行写一行
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workflow    text NOT NULL,
    params      jsonb,
    started_at  timestamptz NOT NULL,
    finished_at timestamptz,
    status      text NOT NULL,      -- running / success / failed
    summary     text,               -- run() 返回的结果摘要
    operator    text                -- launchd / manual / web / mcp
);

CREATE TABLE ops.feed_log (         -- feed 防重(核心安全表):先落 pending 再调接口
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workflow    text NOT NULL,
    store       text NOT NULL,
    feed_type   text NOT NULL,      -- DELETE_ITEM / MP_MAINTENANCE / MP_ITEM ...
    payload_key text NOT NULL,      -- 内容指纹(如 SKU 集合哈希),防重复提交
    feed_id     text,               -- 提交成功后回填
    status      text NOT NULL,      -- pending / submitted / done / failed
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    -- 以下 5 列 2026-09-25 加(pending 对账);存量行为 NULL / 0,不回填
    item_count  integer,            -- 本片条数:反查按沃尔玛 feed 列表的 itemsReceived 精确匹配
    skus        text[],             -- 本片 SKU 列表:候选 feed 明细的 SKU 集合须与它完全一致
                                    -- 才收编;收编后按它补落 ops.feed_items
    post_started_at timestamptz,    -- 请求真正发出前落(单独提交);pending 行上为空 = 确定没发出
    recon_count integer NOT NULL DEFAULT 0,   -- 反查过几次(收口依据里要报)
    close_basis text                -- 落 failed 的依据:未发出 / 沃尔玛拒收 HTTP 码 /
                                    -- 反查未达补交未果 / 提交未确认…
);
CREATE UNIQUE INDEX ON ops.feed_log (feed_type, store, payload_key);
CREATE INDEX feed_log_feed_id_idx ON ops.feed_log (feed_id);   -- 2026-09-25:在途口径
-- (feed_track.IN_FLIGHT_SQL = 台账 submitted 且 feed_log 未收口)按 feed_id 反查
-- 防重语义(2026-08-07 定稿):唯一索引拦的是在途行(pending/submitted);
-- 终态行(done/failed)被 _log_claim 重占回 pending 后同载荷可再发(不设时间防重窗);
-- 重占时 item_count / skus 换成这一笔的,post_started_at / recon_count / close_basis 清空。
-- **pending 对账**(所有者 2026-09-25 批,推翻 08-16「不做对账器」;
-- services/feed_track.reconcile_pending,feed_poll 每轮先跑它):pending = POST 结局
-- 不确定、没拿到 feedId,**不等于没提交上**。每轮**只读**反查沃尔玛 feed 列表
-- (按发送时刻开窗 + 条数 + 候选明细的 SKU 集合核对),期限起点 = post_started_at:
--   查到 ⇒ 收编(转 submitted、补落 feed_items,时刻用发送时刻),下轮起按落定期限追踪;
--   发送标记为空、原工作流已不在跑(运行锁空闲)⇒ failed「未发出」;
--   落定期限内一直查不到 ⇒ failed「提交未确认」;反查一直查不动(或店铺不可调用)
--   过了期限 + 24 小时 ⇒ 同上;存量行没记条数无法反查 ⇒ 期限 + 24 小时后同上。
-- **不自动补交**:落 failed 只是解锁载荷(终态行可重占),再不再发由原业务工作流
-- 下一轮按原方法决定(写操作永不自动兜底)。

CREATE TABLE ops.feed_items (       -- feed 的 SKU 级台账(所有 feed 操作共用)
    feed_id     text NOT NULL,      -- 提交时由 api/feeds 落行(status=submitted)
    sku         text NOT NULL,
    workflow    text NOT NULL,
    store       text NOT NULL,
    feed_type   text NOT NULL,
    status      text NOT NULL,      -- submitted / success / failed / missing(汇总终态、明细里查无)
                                    -- / overdue / unrecognized / unreadable(见下)
    error_code  text,
    error_desc  text,               -- 沃尔玛给的人话描述(+字段名):光有数字码
                                    -- 无法诊断(2026-08-09 首跑 DATA_ERROR 教训);
                                    -- 合规审核中的行存 pendingStatusDescription,
                                    -- unreadable 行存读不到的原话
    submitted_at timestamptz NOT NULL DEFAULT now(),
    resolved_at  timestamptz,       -- **首次**落定时刻,之后不再刷新(2026-09-25)
    raw_status  text,               -- 沃尔玛原始 ingestionStatus;查无记「明细缺席」,
                                    -- 读不到记归类(沃尔玛404 / 代理波动 / 店铺不可调用…)
    settled_by  text,               -- head = 汇总终态时落 / deadline = 到期强制落 /
                                    -- unreadable = 到期后读不到(存量行两列为 NULL)
    PRIMARY KEY (feed_id, sku)
);
-- 终态由 services/feed_track 轮询回写(feed_poll 工作流全局扫,业务工作流也可
-- 单 feed 轮询);SKU 级状态权威在此,飞书驱动表的"结果"列只是投影。
-- **落定期限**(所有者 2026-09-25 定稿,官方值不加余量,原句见 refdata/walmart_slas.tsv;
-- 唯一出处 feed_track.FEED_DEADLINE_MINUTES):改价 15 分钟、库存 4 小时、建品/改品/跟卖
-- 24 小时、停用 48 小时、删除 72 小时。汇总终态就读明细落定;到期不管汇总怎么说都读明细
-- 强制落定:仍 INPROGRESS 或(汇总没收工时)明细里查无 ⇒ overdue,状态值不认识 ⇒
-- unrecognized;到期后读不到明细 ⇒ 404 当场、其他失败宽限 24 小时后 unreadable。
-- overdue / unrecognized / unreadable = **沃尔玛没给结论**(feed_track.NO_VERDICT_STATUSES),
-- 不是失败:消费方不许拿它们回收 UPC、不许当失败定案;处置建议按 receipt_none 关单。
-- **首次落定即定稿**:落账 UPDATE 一律带 `AND status = 'submitted'`,落过的行不改状态、
-- 不刷 resolved_at(每轮重写会让 problem_scan 在途闸的「待观测」永远成立)。
CREATE INDEX feed_items_submitted_at_idx ON ops.feed_items (submitted_at);  -- 实际结果回看一周

CREATE TABLE ops.feed_effects (     -- feed 明细的**实际结果**(所有者 2026-09-25 定稿)
    feed_id     text NOT NULL,
    sku         text NOT NULL,
    store       text NOT NULL,
    feed_type   text NOT NULL,
    workflow    text NOT NULL,
    feed_status text NOT NULL,      -- 判定时的 feed 结果(success / missing / overdue /
                                    -- unrecognized / unreadable;failed 不判)
    effect      text NOT NULL,      -- effective(生效)/ not_effective(未生效),只有这两个
    want        text,               -- 目标值(改价 / 改标题,取自处置建议 detail.new;库存不判)
    observed    text,               -- 观测到的:现值 / 在架 / 缺席 / RETIRED / 仍在架
    observed_at timestamptz,        -- 那次观测的时刻(观测与实际可能错开,人看时对时刻)
    basis       text NOT NULL,      -- 判据(人话)
    judged_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (feed_id, sku)
);
CREATE INDEX feed_effects_review_idx ON ops.feed_effects (judged_at) WHERE effect = 'not_effective';
-- 「feed 结果与实际结果……是两个东西,应该分开」:feed 结果在 ops.feed_items(沃尔玛说
-- 它执行了什么),实际结果在这里(线上到底变没变)。两本账互不写对方。
-- 写入方唯一 services/feed_effect.judge(catalog_sync 刷新观测之后调)。口径(所有者 2026-09-26,
-- 取代「回看 7 天」):
--   · **只在期限后的第一次观测判**:每店每轮只判落定期限落在 (该店上一次观测, 这一次观测]
--     的明细,错过这一次的不再补判;上一次观测时刻记在 ops.cursors 'feed_effect:observed'
--     ({店: 时刻},与判决同事务,空跑一起回滚);某店第一次出现只记基线、不判;
--   · **观测前同一参数又改过就不判**(后续同参数 feed、单品 PUT 改价);
--   · **库存不判**(订单随时在扣,快照对不上目标说明不了什么);
--   · 判**一次**,之后不改(ON CONFLICT DO NOTHING)。
-- 判据复用现有:改价/标题 = dispositions.maint_effective,删除 = product_events.GONE_SQL,
-- 上架/跟卖 = 目录出现,停用 = RETIRED 或缺席。**不挂任何自动化**:复核清单(feed 成功 ∧
-- 未生效,另列没给结论 ∧ 未生效)`python cli.py feed_poll -p review=1` 给人看。
-- 停用/删除/设置到期日期 + 上架/改价/改库存/改标题 feed 全走这一套 —— 七种
-- feedType 均已接线(DELETE_ITEM / RETIRE_ITEM / MP_MAINTENANCE / MP_ITEM /
-- MP_ITEM_MATCH / price / inventory),载荷构造唯一出处 api/feeds.py。

CREATE TABLE ops.feishu_sync_state (   -- 飞书投影同步状态(order_center_push)
    table_id    text NOT NULL,      -- 飞书 table_id;审核列指纹用派生键 <table_id>#audit
                                    -- (2026-09-07:同一张销售表两套载荷各存各的指纹,
                                    --  record_id 映射只有销售表那一份)
    row_key     text NOT NULL,      -- 行去重键(order_line_id / 唯一键 / perf_key)
    record_id   text NOT NULL,      -- 飞书行内部编号(更新按它定位)
    pushed_hash text,               -- 上次写入飞书时的载荷指纹
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (table_id, row_key)
);
-- 日常同步零拉表:本地比指纹定位要写的行;状态为空(首轮)或任何写失败
-- 自动清状态 → 下轮全量拉表重建映射(自愈);-p reconcile=1 强制对账。
-- 前提纪律:六表不删行、不复制行、键列不手改(打破由对账发现并告警)。

CREATE TABLE ops.cursors (          -- 各同步任务的增量游标(替代旧系统散落的 _meta sheet)
    name        text PRIMARY KEY,   -- 如 'order_sync:A085' / 'recon_done:A085朱丽霖'
    value       jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
-- recon_done:<店铺> = 已处理对账账期数组(台账):烂账入库过滤后某期可能
-- 0 行落库,只看 settlement_lines DISTINCT period 会把它当缺失账期无限重拉
-- store_config = 治理配置快照(services/store_config,2026-08-30):上下架限额表
--   的**登记列**原文 + 凭证表「启用」+ 规划外名单,与上一版逐格比,变化落
--   ops.store_events 的治理类事件。**只留最近一版**(整份覆盖);飞书读失败时
--   既不产事件也不覆盖 —— 把"读不到"记成"被清空"会造两轮假事件,而账本只追加、
--   删不掉。形状带版本号 `v`,**版本不同一律当首次快照**(不产事件、只覆盖)。
--   ⚠ 密钥列绝不进快照:凭证表只点名取「店铺」「启用」两列(本表无 chmod 600)
--   ⚠ v2(2026-09-01 生产实跑改口径):限额表**未登记列只存列名不存值**
--   (`limits_extra_cols`)。v1 存的是整表原文,里面有飞书内部字段 `SourceID`——
--   它的值是 base64 复合键、**含行内容的哈希**,谁动一格就全表跟着变,于是
--   凭空刷出一批 store_limits_changed 把真信号淹掉。口径:未登记列没有任何代码
--   消费它,改了系统行为一个字节都不变 ⇒ 不产逐格事件;只在**首次出现/整体
--   消失**时产一条 store_limits_columns_changed(store=NULL,表结构级)

-- 店铺日报域(daily_report 工作流;字段语义对齐旧飞书「店铺KPI」32 列,
--             2026-10-11 另加押款两列 ⇒ 看板 34 列)
CREATE TABLE ops.rate_events (           -- 跨进程限速事件(api/_client 稀缺桶)
    client_id  text NOT NULL,            -- 店铺维度
    bucket     text NOT NULL,            -- 桶名(唯一出处 _client._RATE_BUCKETS)
    called_at  timestamptz NOT NULL DEFAULT now()
);  -- 判据 window≥600s 或 limit≤10 的桶才落库(feeds.post.*/prices.put/
    -- reports.create/status/download/insights/SPEC 日额度);插入顺手清 2 天前旧行;
    -- PG 不可达稀缺桶 fail hard(所有者拍板 2026-08-12,写操作永不自动兜底)

CREATE TABLE ops.store_kpi_daily (
    store            text NOT NULL,
    data_date        date NOT NULL,
    seller_name      text,           -- 影刀前台抓取(可 stale 补);无则空
    partner_id       text,
    seller_id        text,
    store_status     text,
    payment_status   text,
    sales_status     text,           -- 影刀前台抓取;不新鲜宁可留空不回填(旧事故规则)。
                                     -- store_status 有值且非 ACTIVE(SUSPENDED/
                                     -- TERMINATED 等)→ 默认「不可售」:这些店不进
                                     -- 影刀清单,不给默认值会永远空着(2026-08-15)。
                                     -- 推导自本轮 store_status,非跨日回填
    items_online     integer,        -- 来自 catalog.walmart_items(PG 复用,不再调 API)
    items_in_stock   integer,
    items_out_stock  integer,
    orders_count     integer,        -- 24h 窗口(中国时间 06:30 锚)
    sales_amount     numeric,
    otd_rate         numeric, cancel_rate numeric, vtr_rate numeric,
    srr_rate         numeric, refund_rate numeric, negative_rate numeric,
    return_rate      numeric, inr_rate numeric,
    period_sales     numeric, commission numeric, refund_amount numeric,
    closing_balance  numeric, reserve_to_date numeric,
    payout           numeric,        -- 非 ACTIVE 强制 0;负归 0(业务规则)
    payout_date      text,
    payment_processor text, settle_cycle text,
    no_hold          boolean,        -- 仅 ACTIVE 且 payout>=closing 时 true
    hold_amount      numeric,        -- **押款额**(accountSummary.holdAmount)
    hold_dates       text,           -- 押款区间**原文**,如 "2026-09-13 to
                                     -- 2026-10-03" —— 是区间不是日期,故 text
    -- ⚠ 三个余额列的关系(2026-10-06 拿两家店真实响应对卖家中心账单页实证,
    --   推导全文见 services/kpi.extract_settlement 头注):
    --     closing_balance **已经扣过**备用金(账单阶梯:期初 + 备用金 + 销售 +
    --       退款 + 服务费 + 调整 − 已付给你 = 期末余额,两店都严丝合缝)
    --     closing_balance **没有扣**押款(账单页「回款等待」那行不参与求和)
    --   ⇒ payout = closing_balance − hold_amount。旧口径多减一次 reserve,而
    --     接口回的 reserve 是**负数**,减负数=加回来,有备用金的店一律虚高。
    --   ⚠ payout 是**保守值**:押款按单逐笔释放(发货满 7 天),接口只给总额、
    --     不给"其中多少已到期",所以有押款的店会低于卖家中心的「待付款金额」
    --     (A152 实测:本式 1516.31,账单页 2398.36)。宁可少报不虚高。
    prev_payout      numeric,        -- **已停用**(所有者 2026-08-31「这个字段
                                     -- 不需要」)。原口径 = 严格 -14 天那一期。
                                     -- 列不删(历史行的值是当时的真实观测),
                                     -- 日报不再写、看板不再投影
    total_payout     numeric,        -- **累计回款**:沃尔玛总共已付的钱
                                     -- = ops.store_settlements 各账期之和
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (store, data_date)
);

-- 店铺事件账本(2026-08-30 所有者需求:店铺维度病历,TRO 封店预警)。
-- 与 catalog.product_events 同构不同表:只追加、事件码唯一出处
-- services/store_events.py、record_many fail loud。与 store_kpi_daily 的
-- 分工:KPI 表是日粒度截面,本表是变化流;事件 detail 只记 {old,new},
-- 绝不复制 KPI 数值(要全貌按 store+日期回查 KPI 表)。
-- severity 按迁移方向写入时定级(同一码两个方向级别不同):
--   high = 任意→TERMINATED / store ACTIVE→SUSPENDED / payment ACTIVE→INACTIVE
--   mid  = 可售→不可售(影刀列)及未知迁移;info = 恢复方向(入账不推送)
-- 写入方(截至 2026-08-30):
--   risk       daily_report(三状态迁移)、product_audit(tro_brand_hit 源头 +
--              tro_brand_exposure 波及)、order_audit(phishing_order 收单店 +
--              phishing_brand_exposure 波及);
--   governance services/store_config(限额表**登记列**逐格 diff + 未登记列的
--              表结构 diff、凭证表在册/启用、规划外名单;快照存
--              ops.cursors['store_config'];**由 store_watch 每轮调用** ——
--              它是这个模块唯一的属主,别再从别处调)、alloc_plan /
--              alloc_backfill(claim_created,**按 claim_many 的真落库行**计数,
--              用"成功数"会把幂等重跑记成天天新占)、store_release
--              (claim_released:整店 high、点名/csv mid)。
--              治理类**与业务动作同事务**:台账落了而事件没落,事后按事件流
--              回查"这个品牌当初什么时候归的它"会查不到。
--   ops        五条执行链**每店每轮一条**(severity 恒 info):list_new /
--              maintenance / problem_product_cleanup / product_clear /
--              match_listing,detail = 该店本轮的计数字典。
--              ⚠ **绝不逐 SKU**(逐 SKU 归 catalog.product_events 与
--              ops.feed_items;五条链每天几万行,记几个月就是上千万行,
--              而且会把风险/治理两类淹到查不出来);**计数全 0 的店不落行**
--              (没活干不是事件);二轮重试的店两轮计数相加**只记一条**。
--              运营类与业务动作**不同事务**(services/store_events.
--              record_round_safe 自开连接 + 兜底):货已经提交出去了,
--              账本缺一轮可以补,而记账炸掉整轮不可以 —— 与治理类方向相反,
--              因为治理类的两半必须同生共死,运营类的账本只是事后对时间线。
-- 防重不在本表(只追加、无唯一键),两条链各有各的办法:
--   · TRO   ops.dedupe 两个 scope:'audit:tro_brand'(一个品牌一条源头)与
--           'audit:tro_expand'(整品牌展开一次,**不按店**)。分开是为了让
--           "先以未判身份报过、后被 L3 确认"的品牌仍能补做波及展开;
--   · 钓鱼  身份键在 detail 里(store_events.record_line_events 的 NOT EXISTS:
--           (event, store IS NOT DISTINCT FROM, detail->>'order_line_id')),
--           不占 dedupe —— order_audit 每轮重判窗口内的行,写入口自己幂等,
--           而且它还要**每轮重扫窗口补记**账本里漏掉的钓鱼行。
CREATE TABLE ops.store_events (
    id bigint PK,
    store text,                  -- NULL = 全局源头事件(TRO 命中本体,波及店
                                 -- 由 services/risk_trace 展开成逐店行)
    event text NOT NULL,         -- 合法值见 services/store_events.EVENTS
    severity text NOT NULL,      -- high / mid / info
    source text NOT NULL, detail jsonb,
    occurred_at timestamptz DEFAULT now(),
    notified_at timestamptz      -- store_watch 已推送标记;NULL=待扫描
);  -- 索引:(store, occurred_at DESC) / (event, occurred_at DESC) /
    -- 局部 (severity, occurred_at DESC) WHERE notified_at IS NULL
```

事件码唯一出处 = `services/store_events.py` 的常量、`CLASS` 分类表与 `EVENTS`
集合(`record_many` 对未登记码抛错);**本文档不复述清单**,照 `product_events`
的老规矩 —— 三处清单必然各漂各的。上面按 risk/governance/ops 三类列的是
**写入方**(谁在什么场景落行),不是码表;要看有哪些码、各归哪一类,读那份代码。
一条码的摘要文案也在同一处(`store_events.brief`,全事件码唯一渲染出处)。

**唯一消费方 = `store_watch`**(每小时 :45,launchd)。写入方一律只落行不发通知
——谁发谁就得各自实现去重与限流,而同一次封店会从三个地方各响一次。
`notified_at` 只由它写:扫「未推送 + 高危 + 窗口内」→ 一轮一条飞书 → 标已推;
**推送失败一条都不标**(账本只追加,标了就是永久埋掉)。首次上线要先
`python cli.py store_watch -p seed=1` 把存量标掉,上线三步见 `docs/store_events.md`。

读侧视图 ×2(2026-08-30;**零程序读者是设计如此**,留给人工与 AI 排查,
判死前先查 `pg_stat_statements`):

| 视图 | 一行是什么 | 回答什么 |
|---|---|---|
| `ops.v_store_timeline` | 一事件 | 这家店身上按时间发生过什么。`old/new/data_date` 三个常看的 jsonb 键摊平,`明细` 列仍给整个 jsonb(TRO/钓鱼/治理三族的 detail 里根本没有 old/new,只留摊平列会显示成一片空);`store IS NULL` 渲染成 `(全局)` |
| `ops.v_store_profile` | 一店 | 此刻什么样 + 身上压着几条高危 + 还有几条没推出去 + 五条运营链上次动它是什么时候。**店铺全集来自 `store_kpi_daily`**(没跑过 daily_report 的店不出现,全局事件也不在这里);DISTINCT ON 先把 KPI 压成每店最新一行再 LATERAL 聚合,关联条件用裸列吃 `store_events_store_idx` |

⚠ `v_store_profile` 里五个 `*_round` 事件码是**唯一一处字面量副本**(视图是 SQL,
取不到 Python 常量)。`tests/test_store_watch.py` 有一条用例把它们与常量对拍 ——
漏改的表现是那五列永远为空,不报错。
```

CREATE TABLE ops.perf_problem_orders (   -- 永久累积,首次发现日期不被覆盖
    id bigint, first_seen_date date, store text,
    sales_order_no / po_no / order_date / indicator(带 emoji 契约) /
    sub_category / accountable / description / item / carrier / tracking_no / note,
    raw jsonb,                           -- xlsx 原始行,对拍校准用
    UNIQUE (sales_order_no, indicator, sub_category, tracking_no, item)
);
-- description = **归因**(「承运商无扫描 · 承运商 FedEx / 单号 …」),2026-09-03 起
-- 由 services/perf_reason 生成;此前是把整行拍平成 "列名:值; …",与 raw 同义重复。
-- 原文一个字段都没少,全在 raw 里。缺陷桶名分布(校准词表用):
--   SELECT indicator, sub_category, count(*) FROM ops.perf_problem_orders
--   GROUP BY 1,2 ORDER BY 3 DESC;
-- 写入一律 INSERT ... ON CONFLICT DO NOTHING:天然实现旧系统"永久累积+全局去重+
-- 保留首次发现日期"语义,消掉旧系统清空飞书全表重写的丢数据风险

CREATE TABLE ops.audit_scrape (     -- 订单审核的按邮编采集台账(一个 ASIN×邮编一行)
    asin text, zip text,            -- zip = 5 位标准邮编
    batch_name text, state text,    -- pending / done / failed
    error_type text,                -- 采集侧失败类型,**单独成列不埋在 reason 文本里**:
                                    -- 判定链按它分流 —— RETRYABLE 换时段重采可能就好;
                                    -- variant_offset / parse_error / server_reject 重采
                                    -- 多少次都一样,给终局结论并停止重推(免得白烧配额)
    reason text, requested_at timestamptz, settled_at timestamptz,
    first_requested_at timestamptz, -- 这一轮重试从什么时候开始(重推不刷新)
    attempts integer,               -- 只作运维观察
    PRIMARY KEY (asin, zip)
);
-- 三个作用:① **先落 pending 再调接口**(铁律)——旧系统没有任何防重记录,
-- 提交中途一断就丢,重启后无从对账;② **一批混邮编,同一 ASIN 的多邮编拆批**
-- (采集侧 tasks 是 UNIQUE(batch_id, asin)):批次内一个 ASIN 只可能有一个邮编,
-- 所以 batch_name 同时是取图的隔离键(落盘 `<批次名>/<asin>.png`)和排障抓手;
-- ③ 落定三层判据,谁也替代不了谁:
--    快照真出现 → done。**只有它能证明数据到了我们库里** —— 批次 completed
--                 不等于落库,中间还隔着增量导出 + product_ingest 两跳。
--    批次已落定(tasks.open==0 且 screenshots.open==0)仍无快照 → 认账 failed,
--                 原因去 /api/batches/{batch_id}/failures 拿真值写进 reason
--                 (验证码可换时段重试,variant_offset 重试也没用,处置不同)。
--    兜底超时 20 分钟 → 只打在**批次已不在途**的组合上。在途批次不判超时:
--                 采集侧正干着我们又重推一遍 = 白烧一批配额。
-- 重试窗口见 refdata/schema.sql 里 first_requested_at 那段注释(可重试一天)。

### catalog.asin_blacklist(ASIN 黑名单,收集侧)

**只收永久禁止类 B/C/E/F/G/K**(`services/blacklist.PERMANENT`;13 类词表只是
飞书来源列的格式约定,不是入选范围——所有者拍板 2026-08-11)。入选按**当轮
=最新**类别(历史实证类别翻动频繁,"曾命中过"不能作数)。一次入选不更新
(DO NOTHING)。`biz_cn` 是独立维度(中国卖家专属禁售);`pushed_at` 自 2026-08-17
起**不再是待推水位** —— blacklist_push 已改成整表重写(库里有什么表里就是什么),
这一列现在只表示「这行投影过了」,给探针与对账用(投影到「黑名单ASIN」表,PG 权威)。
另收 **category='LEGACY'**(source='历史继承'):旧审核系统随迁的历史黑名单
ASIN,经 `asin_blacklist_import` 一次性导入(2026-08-13 黑名单中心统一)。
写入方 problem_scan 尾段(2026-08-14 批次 E 前是 problem_product_cleanup) + asin_blacklist_import(一次性);
消费方:上架拦截 + 审核 Phase0 ASIN 闸(全表,不分类别)。

**键的推导**(2026-09-02):实时侧 `blacklist.record_asins`、回填/重建侧
`blacklist._LATEST_CTE`,**两条都经 `catalog.listing_sources`(source_type='amz')
反查 `source_key`**,查不到回落 `product_events.asin` / 订货号原文并告警计数
(原文兜底口径见 sku_workplan batch_0b D-0b-1)。

⚠ **新码四列**(2026-09-03,工作流 `error_reclass` 回填;所有者「标准不统一,
审核误差很大」):`taxonomy_code` / `taxonomy_policy` / `taxonomy_version` /
`taxonomy_src`。

- **`category` 已按新码统一**(2026-09-04 所有者裁决:「不要做双轨,没有意义,
  以新规则统一」):`error_reclass` 复核出结论就把 `category` 改写成新码,
  `LEGACY`(历史继承)与判不出的两类不动。
  ⚠ **拦截行为仍然一个字没变**:判定链(Phase0 ASIN 闸)拦的是「这个 asin
  在不在表里」,`category` 只进提示文字。让新码改变拦截行为(把按
  `PT_WRONG`/`GATED` 拉黑的行放出来)是**另一次裁决** —— 黑名单的既定语义是
  「一次入选、永久禁止」,批量放行是破坏性动作,归 `blacklist_route`,
  不许在回填里顺手接上去。
- `taxonomy_src` 记原文从哪儿找到的,四级优先、**全文优先于样本**
  (唯一实现 `services/error_source.pick`):
  `records`(`audit.walmart_error_records.raw_reason`,全文)→ `events`
  (`catalog.product_events` 病历)→ `items`(`catalog.walmart_items` 当前值,
  先按 `src_sku` 精确对、再按 asin 兜底)→ `self`(本表 `reason`,
  **截 200 字符的样本**,判据串可能被切掉 ⇒ 这部分判出来的码是下限)→
  `none`(四处都没有 ⇒ `taxonomy_code` 留 **NULL**,不猜)。
- `taxonomy_version` 是增量谓词,同 `audit_runs.audit_version` 的套路。
- **日常进口也盖章**(2026-09-07):`blacklist.record_asins`(problem_scan 下架
  报错 / feed_track 上架回执违禁)写行时随手填 `taxonomy_code/term/version` 与
  `taxonomy_src`(`scan` / `feed`)。这里的码是当轮**全文**判的,与回填同等可信;
  不盖章的话 `blacklist_route` 每天把前一天新进的行报成「N 条还没回填」
  (2026-09-06 实见 348 条)。`taxonomy_policy` 留 NULL(政策名 join 要读政策表,
  日常进口不付这个代价;路由与上架闸都不读它)。
- ⚠ **`blacklist_push -p rebuild_asin=1` 只重灌有产品事件背书的行**(2026-09-04
  所有者定:「那 10,335 行没有产品事件背书的历史导入**需要保留**」)。重建的
  数据源只有 `product_events` 时间线,时间线里没有的行删了**再也回不来** ——
  `asin_blacklist_import` 那批一次性导入的历史 ASIN 压根没有事件。实测 32,716
  行里只有 22,381 行有事件背书;原先那句裸 `DELETE FROM catalog.asin_blacklist`
  会静默丢 10,335 行,而摘要只说「擦净 32,716 行 → 重灌 24,163 行」,看着像正常。

### ops.cleanup_seen_categories(问题商品历史:(sku, 类别) 唯一对)

旧 `seen_sku_categories.json`(20.1 万对)的落点,「错误统计」报表累计数的
唯一真值来源——报表(旧 Step 3/4/5)迁移前必须先导入,否则累计口径当场跳变。
写入方:`cleanup_history_import`(历史)+ 未来 cleanup 报表尾段(增量);
`category` 是 A~L/Z 类别码。主键 (sku, category),ON CONFLICT DO NOTHING。

**改码不迁这张表**(2026-09-02 批次 3 决策 G,零代码):全仓只有
`cleanup_history_import` 写它、**零读者**(2026-09-02 grep 复核),而它是「错误
统计」累计数的真值来源 —— 复制一份到新码会多算 N 对;重命名(UPDATE sku)在跨店
同串时会偷走另一家店的历史(表没有 store 维度)。将来接报表消费方时,正解是改按
登记簿 `source_key` 读写,而不是在改码时搬键。


-- ⚠ **改码不迁这张表**(2026-09-02 批次 3 决策 G,零代码):`maintenance:submitted`
-- 的键含 sku(services/maintenance_intents),改码后旧键失配,但窗口只有
-- SUPPRESS_HOURS=20h、短于一轮观测期 ⇒ **自然过期**,最坏是定案后多发一次同值
-- 维护意图(可能收到 0101198 stale update,非破坏)。`cleanup:brand_asin` /
-- `cleanup:brand_scrape` 两个 scope 的键是 ASIN,不受影响;catalog.claims 的
-- claim_key 是 ASIN 或品牌归一键,同理不受影响。顺手 UPDATE 这张表:多一处写,
-- 收益只是省一次 stale update,不值。
CREATE TABLE ops.dedupe (           -- 通用防重记录(替代旧 cache/*.json)
    scope       text NOT NULL,      -- 如 'cleanup:submitted_sku'
    key         text NOT NULL,
    meta        jsonb,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, key)
);
```

本节未逐张列出、但**确实在库里也在用**的 ops 表与视图(DDL 与注释在
`refdata/schema.sql`,别再当成「没有」而重复建表):`ops.scrape_batches`
(采集推送批次台账,product_refresh 与 order_audit 共用一张,超时口径按批次名
前缀各圈各的)、`ops.scrape_failures`(批次落定时拉 `/api/batches/{id}/failures`
的逐 ASIN 真失败,与 `snapshots.outcome` 互补)、`ops.feed_item_errors`(一条
ingestionError 一行,字段级报错聚合的燃料)、只读聚合视图 `ops.v_feed_error_stats`
与 `ops.v_scrape_failure_stats`(**零程序读者是设计如此**,留给人与 AI 排障)、
`ops.report_requests`(On-request 报表请求台账,见下一小节)。

### ops.report_requests(On-request 报表请求台账,2026-09-07)

`item_id_sync` 用沃尔玛 ITEM 报表补 `catalog.walmart_items.item_id` 的「先落台账再调
接口」记录:每店每次 POST `/v3/reports/reportRequests` 一行。存在的理由是创建报表
**每店每类型每小时只能一次**(墨西哥站/1P 页原话;美国站未列;2026-08-05 测试期 429
实证),而报表要等 15–45 分钟 —— requestId 不落库的话一次崩溃/超时就丢掉一份 30 天内
本可复用的报表,下一轮又吃一次创建额度。

```sql
CREATE TABLE ops.report_requests (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    store            text NOT NULL,
    report_type      text NOT NULL,      -- ITEM(别的报表类型将来也走这张表)
    report_version   text NOT NULL,      -- v6
    request_id       text,               -- 沃尔玛 requestId(POST 成功后回填)
    status           text NOT NULL,      -- pending / submitted / ready / applied / error
    workflow         text NOT NULL,      -- item_id_sync
    submitted_at timestamptz, ready_at timestamptz, downloaded_at timestamptz, applied_at timestamptz,
    rows_total integer, rows_matched integer, rows_filled integer,
    rows_overwritten integer,            -- 已有值 ≠ 报表 → 报表为准(所有者定稿 2026-09-07)
    rows_unmatched integer,              -- 在架但报表里没有
    rows_no_id integer,                  -- 报表里 Item ID 为空(未 published 的新品)
    note text, created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now()
);
CREATE INDEX report_requests_open_idx ON ops.report_requests (store, report_type, status, created_at DESC);
```

状态机 `pending → submitted → ready → applied | error`。崩溃恢复:下一轮先取本店最近
一条未终态行接着等 / 接着下载,不重建;`pending` 无 requestId 超 15 分钟判 orphan、
未终态超 30 天判 expired(都转 error,note 记原因)。**只记本仓自己 POST 的请求**:
不复用后台(Seller Center)或 Scheduler 生成的报表(所有者定稿 2026-09-07)。
读写只在 `services/item_reports.py`;`docs` 之外的判据(表头守门 / 两列互校 / 报表为准)
也在那里。

### ops.node_validations(受管仓校验记忆,2026-09-19)

多仓 §3 所有者原句「校验结果缓存一天(节点不会天天变)」的落地——此前只有进程内
lru,每天每进程从零校验,而校验 = 经该店代理换 token 再 `GET shipnodes` 的一次
**零重试**远程读,读不到就被判成"不认识"、整店改走默认节点(2026-09-17 三家店
SSL EOF、09-18 代理账号错,库存全写到了旧节点,`docs/multi_node_plan.md` 2026-09-19 节)。

```sql
CREATE TABLE ops.node_validations (
    store         text NOT NULL,
    node          text NOT NULL,          -- 「维护仓库」填的 FC ID(shipNode)
    validated_at  timestamptz NOT NULL,   -- 最近一次被 shipnodes 列表认过的时刻
    known_nodes   jsonb,                  -- 当时列表里的全部 shipNode(排障用)
    PRIMARY KEY (store, node)
);
```

**唯一读写者 `services/store_limits._resolve`**(各链经 `managed_nodes()` 进入)。
判定四档:保鲜期内(`NODE_VALIDATION_TTL_HOURS`=24)直接用记忆、不调沃尔玛;过期
才调 shipnodes,认识 ⇒ upsert 刷新;读不到 ⇒ 沿用 ≤`NODE_VALIDATION_MAX_AGE_DAYS`
(30)天内的旧记忆并**计数进摘要**(兜底三要件);只有「200 且列表非空且不含该 ID」
才 DELETE 行并判配置错。配置值变了 = 新 (store, node) 无行 = 必须真校验。
两个常量只在 `store_limits` 出生。排障:`SELECT * FROM ops.node_validations ORDER BY validated_at`
看每家配置店最近一次被认过的时间;行不存在 = 从没认过(新填 / 填错被抹)。

### ops.ship_node_requests(建仓请求台账,2026-10-24)

`node_create` 的防重状态(所有者定稿 2026-10-24 建仓转正,`docs/multi_node_plan.md` 同日节)。
`POST shipnodes` 不幂等(重发 = 重名建两个仓),所以**先 INSERT pending 再调接口**。

```sql
CREATE TABLE ops.ship_node_requests (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    store           text NOT NULL,
    ship_node_name  text NOT NULL,        -- 防重键(同店同名不重建)
    payload         jsonb NOT NULL,       -- 发出去的 shipNode[] 元素原文
    status          text NOT NULL,        -- pending / created / failed
    ship_node       text,                 -- 沃尔玛生成的 FC ID(created 时有)
    note            text,                 -- 被拒原文 / 反查结论
    created_at      timestamptz NOT NULL DEFAULT now(),
    settled_at      timestamptz
);
CREATE INDEX ship_node_requests_open_idx ON ops.ship_node_requests (store, ship_node_name, status);
```

状态机:`pending → created | failed`。200 ⇒ created;4xx ⇒ failed(确认未达);网络中断 /
5xx / 200 读不出节点 ⇒ **留 pending**。下次对同店同仓名重跑:先 `GET shipnodes` 反查,在册 ⇒
收编 created;不在且超 `services/ship_nodes.PENDING_GRACE_MINUTES`(10 分钟)⇒ failed
「反查未见」后才允许重发;期内 ⇒ 该店本轮按兵不动。**唯一读写者 `services/ship_nodes`**。
排障:`SELECT * FROM ops.ship_node_requests ORDER BY id DESC` —— 一家店建过几次仓、哪次被拒
为什么,全在 note。

### ops.dispositions(处置建议台账:「建议」与「执行」的分界面)

两条链共用一张表:`maintenance_scan`/`problem_scan` 写建议,
`maintenance`/`problem_product_cleanup` 领取执行。DDL 与状态机注释在
`refdata/schema.sql`,交界处的五条纪律在 `services/dispositions.py` 头注,
全案在 `docs/production_cutover.md` §六·三。这里只记**读这张表时最容易读错的
三列**(2026-08-24 路由器改造后):

| 列 | 答的问题 | ⚠ |
|---|---|---|
| `source` | 谁**首先**建议的(maint/scan/audit/tro) | **不是执行者**。拿它反推谁干的,就会读出 08-19 那条「维护链执行 + 审核链原因」的记录 |
| `action` | **该谁干**:delete/retire/relist → `problem_product_cleanup`;title/price/inventory → `maintenance` | 执行件按它领取(`claim(actions=…)`),与 source 无关 |
| `executed_by` | 最终**是谁**提交的 feed | 2026-08-24 新增;此前只能靠 source 猜 |
| `detail->>'ship_node'` | 这条建议要写**哪个发货节点**(多仓批次 2) | 未配置「维护仓库」的店**不带这个键**(建议行与改造前逐字节一致,执行件走 legacy 路径)。带了就决定两件事:写通道(分节点 PUT / MP_INVENTORY feed)与落定判据(按 `catalog.item_node_inventory` 而非 `walmart_items.avail_qty`) |
| `detail->'atoms'` | 这条建议的逐原子归类 `[{code, policy_name, text}]`(2026-09-10,problem_scan 写) | 与 `problem_categorized` 事件同款;`category` 列只是主码,复合原文还带哪些原子(「End Date 过期; 禁售」)看这里。维护链的建议行不带这个键 |
| `sources` | 每个支撑来源各一格:`{来源: {action, code, reason, at}}` | 展示用的 reason/category 由 `claim()` 按它现算(单来源逐字不变,多来源拼成「维护:… \| 审核:…」);`reason`/`category` 两列是**首次建议**的病历,不再被后写方覆盖 |
| `detail->>'settled_by'` | **是谁判的**这条落定 | 破坏类三种来源(2026-09-09):`delete_verified`/`delete_not_effective` = 观测判;`receipt_gone` = 回执码 ∈ `registry.resources.WALMART_ERR_ITEM_GONE`(沃尔玛说这个 SKU 已经不在了 ⇒ confirmed,**不论回执 status** —— QARTH「No matching record」是 status=success 带回来的);`receipt_failed` = 回执 failed/missing(含 WFS 不许删等永久拒)⇒ ineffective;`receipt_none`(2026-09-25)= 回执**没给结论**(overdue / unrecognized / unreadable)⇒ ineffective 关单,不是失败。维护三类是 `observed`/`value_unchanged`,超期放行是 `expired`。同时并进 `detail` 的还有 `receipt_status`/`error_code`/`error_desc`(截 300),查账不用再回 `ops.feed_items` 翻 |
| `detail->>'withdrawn_reason'` | **为什么撤**这条建议 | `withdraw_stale` 调用方传的原因原文:「本轮扫描不再建议(限 X)」= 商品自己恢复正常了;「店铺不维护(凭证未启用 / 店铺已终止)」(2026-10-22,维护链)/「店铺不处置(…)」(同日,问题商品链 scan / audit 来源)= 整店不维护。两个分支都写(空 keep 分支此前漏写)。⚠ 合并行只撤掉自己那一格、仍为 suggested 时也带这个键 —— 它不代表 status=withdrawn |

改码(批次 3)只准经两个积木碰这张表:`dispositions.open_executing_count`
(前置闸:改码前该店必须无 `executing` 行 —— 它等的观测判决会随身份列一起换掉,
从此永远等不到)与 `dispositions.rekey_open`(把旧码名下**未落定**的行搬到新码,
`asin` 列 coalesce 补上、`detail` 留 `rekeyed_from`/`rekeyed_at`;新码名下已有同动作
未落定行的**不迁不删只点名**)。⚠ 迁的面 2026-09-08 扩了一次(原名
`rekey_suggested`,docs/sku_plan.md §9.15):**全部 `suggested` + 维护组
(title/price/inventory)的 `executing`** —— 改码是同一个 item 上原地换码(同 wpid),
维护三类的判决对象就是新码那一行;**破坏组(delete/retire)的 `executing` 仍一概不碰**
(它们等的是「这个 SKU 不见了」,改码后旧码正好消失)。`executed_at` **不刷新**。工作流里裸写 `UPDATE ops.dispositions SET sku = …`
即违规:它绕过状态机、撞得上下面那条部分唯一索引、还漏掉 asin 列。

⚠ **回执落定是 2026-09-09 补的第二、三条路**(`dispositions._SETTLE_RECEIPT_SQL`)。
此前破坏类**只有观测一条落定路径**,而观测流的起点是**成功**回执 —— 失败的回执
一条都进不去,全船队约 800 条 delete/retire 停在 executing 数周,下面那条部分唯一
索引又挡住同 SKU 再建议 ⇒ 永不重删(诊断与码表 `docs/backlog.md` §十三)。
`receipt_gone` 只是**处置账的收尾,不是身份层的结论**:那条 SQL 不弃码、不改
`catalog.walmart_items`、不记 `catalog.product_events`。「还建不建议」是另一个问题,
由 `problem_scan` 按**最近一次**回执码判(`services/feed_track.receipt_blocked`)。

索引(2026-09-26 补 `dispositions_feed_sku_idx`):主键 `id`;`dispositions_open_uidx (store, sku, action)`
部分唯一(未落定);`dispositions_status_idx (status, suggested_at)`;`dispositions_feed_sku_idx (feed_id, sku)
WHERE feed_id IS NOT NULL` —— 按 feed 反查处置行(实际结果取目标值等)。⚠ 没有它时每次反查都把整张表扫一遍:
当天生产实见 1.88 万个候选逐条全表扫 65.8 万行,日报链卡 44 分钟不报错。**这张表只增不删,凡是逐行 / 逐候选
反查它的 SQL,先确认过滤列有索引。**

未落定唯一性是 `(store, sku, action)` 的部分唯一索引 —— **动作在键里不能去掉**:
`problem_scan` 对顽固件同时建议 retire 与 delete(双 feed 齐发),合成一条会让
其中一个的落定结果覆盖另一个。「破坏类存在即压制同 SKU 的维护类」不靠索引,
靠 `claim()`(索引管不了跨行的条件,而且压制必须与两个扫描件谁先跑无关)。

⚠ **这条索引决定了落定必须在写建议之前**(2026-10-19):同键已有 `executing` 行时
`suggest_many` 的 upsert 是 no-op(`ON CONFLICT … DO UPDATE … WHERE status='suggested'`)。
维护三类的落定(`settle_maintenance` + `expire_executing`)因此在 **`maintenance_scan`
写建议之前、同一事务内**调;此前放在执行件 `maintenance` 开头(链序在扫描件之后),
天天要改的 SKU 被砍成隔天一次(D 日提交 → D+1 扫描撞 executing 写不进 → 执行件才落定
→ D+2 才重新建议)。破坏类的落定(`settle`)仍在 `problem_product_cleanup` 开头 ——
删除不需要天天重发,观测核验期限内(删除 72h / 停用 48h,`feed_track` 期限表)挡住
重复建议正是想要的;最坏只是把重删推迟一天(拿不准就不删)。

## audit — 审核域(2026-08-13 批次 A,迁自 walmart-audit-system)

审核系统迁入的落库形态(全案见 `docs/audit_migration_plan.md`)。结论权威在
`catalog.products.audit_*` 五列;本 schema 存规则字典与逐次明细。

| 表 | 用途 | 数据来源/维护方 |
|---|---|---|
| `blacklist_brands` | ⚠ **退役历史快照**(2026-08-13 黑名单中心统一):品牌闸改读 catalog.brand_blacklist,本表不再被读取,留档不删 | audit_import 首灌(终态) |
| `walmart_category_map` | Amazon 类目 → Walmart PT 映射(L1 快速通道) | audit_import 首灌;后续同步链批次 B 定 |
| `phase0_blacklist_sellers/asins/amazon_cats` | ⚠ **退役历史快照**(2026-08-13):卖家/ASIN/类目三闸改读 catalog.{seller_blacklist, asin_blacklist, amazon_cat_blacklist},留档不删 | audit_import 首灌(终态) |
| `blacklist_brand_ip_stats` | 品牌 IP precision 分层(**含人工 override 三列,重算永不覆盖**) | audit_import 搬入(不可重算) |
| `violation_groundtruth` | 打标真值(批次 B 双跑校准黄金集) | audit_import 搬入 |
| `walmart_error_records` | 错误商品日报 97k 行(precision 证据 + 实证类目反哺源) | audit_import 搬入;增量同步链批次 B 定 |
| `walmart_pt_meta` / `walmart_pt_spec` | PT 元数据 7033 / 官方 spec 摘要 6942 | ⚠ 反推表(旧仓无 DDL):列类型按 sync 脚本推定,audit_import dry-run 与生产实表对照后才准导入。⚠ **`walmart_pt_meta` 已不是死快照**:risk_sync 每次同步 TRUNCATE + 全量重灌(services/risk_gate.sync_pt_meta,空读拒绝重灌 + 骤缩护栏),它是 R1 准入闸 / R3 认证闸唯一查的表,改前先看下面 `pt_meta_change_log` 那行;`walmart_pt_spec` 由 pt_spec_sync 重建,2026-08-21 起 R3 已不再读它 |
| `walmart_prohibited_policy` | 沃尔玛禁售政策(L3 的 S4 政策块 `ORDER BY id` 渲染**官方英文全文**;S2 候选块与 L3 的类别枚举也出自它;归类报告的政策名 join 也查它)。旧仓一次性搬入 37 行,**整个武器族缺失** —— 2026-09-01 起由 `policy_sync` 按官方类别同步(2026-09-02 起 44 篇:42 类禁售 + 内容族两页) | ⚠ 反推表(旧仓无 DDL),且**一表两区,维护方不同**(定稿 `docs/policy_sync.md` §二/§八.1):<br>**① policy_sync 同步列(机器区,程序写,人别手改)**:`category_en`(**= 全链唯一键**,2026-09-02 §十.7 定稿:**表内名一律改为官方拼写** —— 对上但拼写不同的行由独立一条 `_RENAME_SQL` 改名,**id 不变**;存量缩写名(`Drugs & Paraphernalia`、`Electronics & RF` 一族)2026-09-02 真跑时靠 `registry.resources.POLICY_LEGACY_NAMES` 认领改名,**该映射与那一级对行 2026-09-03 C 批已退役** —— 今后对行只认词形,改名走报告的「疑似改名对」人工裁决;新增行同样用官方拼写,`id = max(id)+1` 起。⚠ 旧口径「存量行不改名」已作废)、`full_policy`(官方英文全文,来源 `refdata/policy_pages/en/*.md` 转录件)、`official_url`、`policy_updated_at`(官方页 Last Updated;抽不到置 NULL,原文留 `raw.last_updated_raw`,**不拿抓取日顶替**)、`synced_at`、`raw`(jsonb:source/file/content_sha256/chars/last_updated_raw/header_fetched_at)。<br>**② 人工列(中文/运营区,policy_sync 一律不读不写)**:`category_zh`、`overall_status`、`preapproval`、`zh_seller_risk`、`prohibited_items`、`conditional_items`、`preapproval_items`、`legal_refs`、`zh_seller_notes` —— 英文要点句填进去会中英混列,新增行留 NULL 等人工。<br>⚠ **表里有、官方没有的行不删**(只进报告)。<br>⚠ **改名的下游**:`category_en` 是 L3 的类别枚举(`audit_l3.policy_enum`,= 表内全部 + 两条非政策类别)、规则自报类别的装配期守门(`audit_rules.check_rule_policies`)与报错文本 join(`error_taxonomy.policy_join`)的同一个来源 —— 三处都吃 `ctx.known_policies`(`SELECT category_en FROM audit.walmart_prohibited_policy`),表改名后一起变,不会掉队。存量 reject 行的 `catalog.products.audit_reason` 仍挂着旧缩写名,按 `AUDIT_RULES_VERSION = c.2026-09-03.2` 重审刷新(所有者定稿 §六.8:以 `audit_sheet` 按需重审为主,批量走 `mode=stale`)。<br>⚠ **dry-run 必须人眼核对两处**:①「将改名」清单;②「未对上」清单(先看报告的「疑似改名对」有没有点到它 —— 那是改名的人工入口)。<br>⚠ **真跑连带后果两条**(摘要逐条提醒,都不会自己发生):①**内容变了 = L3 判定输入变了**,`AUDIT_RULES_VERSION` **已随本批递增**,首跑无需再手动提版(⇒ L3 的 system prompt 逐字节变化,`catalog.llm_cache` 那一批**全量未命中**;与全量重审叠加 = **全额重付**,见 `docs/policy_sync.md` §十.7 成本口径);②新增行若 `full_policy` 为空,**S4 整条跳过并计数**(2026-09-02 B1:空壳标题给 LLM 等于没给,却会让它以为"这一类看过了";它仍在 S2 候选里,那正是要人去补全文的信号,计数进 `product_audit` 摘要)。<br>喂 LLM 的"机器喂入版"**不落库**,由 `services/policy_feed.render_feed_text` 从 `full_policy` 渲染时派生 —— **2026-09-02 第三步 B1 已接线 S4**(人工中文列不再进提示词)|
| `walmart_error_records` | 沃尔玛后台报错记录(飞书报表同步进来的历史账本,`raw_reason` **NOT NULL**——所有者 2026-09-03 说的"报错原文是有的"就是这一列)。⚠ **新列 `taxonomy_code` / `taxonomy_policy` / `taxonomy_version`**(2026-09-03,工作流 `error_reclass` 回填):老列 `error_code char(1)` 是旧 A-L 码,**保留不删**——它是拉黑那批行的历史依据,删了就没法对照"当初按什么拉的黑"。`taxonomy_version` 是**增量谓词**(同 `audit_runs.audit_version` 的套路):`IS DISTINCT FROM 当前 ERROR_TAXONOMY_VERSION` 天然分页,跑一半中断直接重跑 | 飞书报表同步;`error_reclass` 回填新码 |
| `audit_runs` / `audit_hits` | 逐次审核结论 + 逐条规则命中(reject 永久短路的依据)。⚠ **两列语义 2026-09-02 B1 收窄、列名不改**:`l3_reason_category` = **类别**枚举、`l3_reason_text` = **具体内容**(改名要连百万级存量行一起迁,不值;新写入的行按新语义,老行按 `audit_version` 分辨)。硬拒规则的类别在 `audit_hits.detail` 的 `category` 键里自报;**L3 的 reject 行 detail 是七键定序**(2026-09-03 `c.2026-09-03.2` 把 `product_is` / `policy_quote` 追加在末尾 —— 前者是「本体」、后者是触发判定的那句政策原文逐字,**都不参与判定,只为排查**:判错时分得清是本体认错还是条款引错;老行少这两键,取不到即 `None`。⚠ **pass 不落 hit**,本体在库里没有落点,只在 `logs/<workflow>.log` 的 `L3 <asin> …` 那行 INFO 里)。⚠ **新列 `audit_version`**(2026-09-02 B2):这一行是哪一版判据判的,由 `services/audit_store._RUN_SQL` 写入 `AUDIT_RULES_VERSION`。存在的理由是**回放评估分不清新旧链** —— 表里原本没有版本痕迹,`mode=stale` 一跑,每个 asin 的「最近一次 run」就变成新链自己的结论,拿它当旧链基线就是自己跟自己比而且数字看着正常;存量行为 NULL = 旧链(`audit_replay` 的基线谓词是 `audit_version IS DISTINCT FROM <当前版本>`)| audit_import 搬历史;product_audit 批次 B 起追加 |
| `replay_results` | **回放评估结果**(2026-09-02 B2,规格 `docs/audit_step3_spec.md` §3.8):反例=沃尔玛已裁决的下架品、正例=在架在售品,重跑**当前生产链**并与沃尔玛裁决 / 旧链最近一次 `audit_runs` 三方对照。主键 `(run_tag, asin)`,同 tag 重跑覆盖(改完提示词再回放一次,对同一批样本比)。`expected_category` 为 NULL = 只比判定不比类别(BRAND / PROHIBITED_FINAL 那两类沃尔玛没给可对表的政策名);内容族两名互认(`registry.resources.AUDIT_CONTENT_POLICIES`)。⚠ **这是 `audit_replay` 唯一写的表** —— 结论权威仍在 `catalog.products` / `audit_runs`,回放一个字都不碰它们 | audit_replay(手动跑,不进调度)|
| `amazon_taxonomy` / `amazon_node_paths` | 亚马逊类目树:节点级属性按 node_id 一行 / **路径级**关系按 (node, parent, full_path) 三元组 —— browse tree 是 DAG,同一 node 可挂多个父,按 ID 去重会静默丢掉多路径 | taxonomy_import(文件段)+ taxonomy_derive(中间层反推,source=derived_products) |
| `category_path_alias` | 类目路径别名(叶子相等 + 顶级相等 + 段集重叠 ≥0.5):映射精确匹配未命中时折到 canonical 再查 | catmap_align |
| `category_map_suggestions` | 类目映射缺口建议 —— **纯建议、零消费**,人工确认后升级进 walmart_category_map 才生效 | catmap_suggest / catmap_mine |
| `pt_meta_change_log` | **PT 判据变更台账**(2026-08-21 加,只追加):`sync_pt_meta` 每次全量重灌**前**逐 PT 比对 `access_state` / `zh_can_do` / `requirements` 三列,只落真变了的(前后值都记)。存在的理由:飞书类目表一改,R1 准入闸与 R3 认证闸的判据整批换掉,而 `products.audit_version` 是**仓库侧**的规则版本号,不会因为数据变了而递增 —— 于是 `rerule` / `mode=nonpass` 那两条带版本谓词的通道对数据变更完全无感(所有者 2026-08-21 实遇:全量扫过一遍之后双双报「共 0 个」)。有了它,`product_audit -p repts=1` 按`changed_at > products.audited_at` 精确取候选,既不依赖版本号也不用人记得加开关 | risk_sync(每次重灌时写) |

**历史实证 PT 不设边表**(所有者定稿 2026-08-13):PT 是产品属性,直接回填
`catalog.products.walmart_pt`(pt_backfill 工作流:删除历史 error_items
41.7 万行 + 报错日报双源、每 ASIN 取最新、**只填空不覆盖**;库中没有的
ASIN 建占位行,title 空不进审核候选,待采集摄取填充)。审核 L1 ①b 级
直接读产品行,不查证据边表。**按 `products.pt_source` 分道**(所有者定稿
2026-08-14):`walmart_confirmed`(沃尔玛回执实证)→ L1 记
`historical_confirmed`/置信高;其余(含上一轮 LLM 结论、NULL 存量)→ 记
`audit_cached`/置信中,仍直出但不冒充实证。`catmap_mine` 只数
`walmart_confirmed` 的票——否则 LLM 猜一个 PT 会被自己反复确认,再被挖进
映射表放大到整个类目。

与旧仓的有意差异(理由见 schema.sql audit 节头注):audit_runs 不挂
products 外键;三个自增主键 GENERATED BY DEFAULT(带原 id 搬入后 setval 续接)。
不迁:products / llm_cache / sync_runs / llm_usage / llm_route_events。

## 角色与备份

```sql
CREATE ROLE readonly LOGIN PASSWORD '...(在 .env)';
GRANT USAGE ON SCHEMA catalog, listing, orders, ops, audit TO readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA catalog, listing, orders, ops, audit TO readonly;
ALTER DEFAULT PRIVILEGES IN SCHEMA catalog, listing, orders, ops, audit
    GRANT SELECT ON TABLES TO readonly;
```

备份:`backup` 工作流每日 `pg_dump -Fc walmart_data` 到 `<DATA_ROOT>/backups/`,
保留 14 天,完成/失败均发飞书通知。

> 注:`...` 处的列清单由执行 AI 在实现对应工作流时,按旧系统实际字段补全并回写本文档。


## catalog.audit_listing_conflicts(2026-08-14 新增)

**审核结论 × 上架现状的冲突面。** 所有者要求"病历里一眼看到审核结论",
让「审核拒了但还在架」「刚上架就被拒」一条 SQL 出来。

两个标志的口径差别(**别混用**):

| 标志 | 看的是 | 用途 |
|---|---|---|
| `rejected_still_listed` | **现状**:当前结论 reject 且商品此刻在架 | problem_scan 按它建"删除"建议 |
| `rejected_after_listing` | **时序**:最近一次判拒晚于最近一次上架 | 上架时那道闸没拦住(或当时还没审)= **审核链漏拦线索** |

⚠ 两件事,别当成一件:前者问"该不该下架",后者问"我们的闸为什么没拦住"。

⚠ **「在架」= 目录里还见得到 且 `published_status = 'PUBLISHED'`**(2026-09-07
所有者定「改」)。首版只判 `missing_since IS NULL`,于是一个被沃尔玛下架、但
目录里还在的品也算"仍在架",审核链与问题扫描链同轮各建议一次删除,处置行拼出
「审核:审核判拒仍在架:… | 问题:This item is unpublished because the End Date
has passed…」两条互相矛盾的理由(实见 B0FHPSYT8N)。收窄后已下架的归问题链
(一律删除),审核链只管「审核判拒、但还在卖」的。覆盖面不变。
⚠ 改的是 `DROP VIEW … CREATE VIEW`,拉代码后要 `python cli.py db_init` 才生效。

**为什么不能只看 product_risk**:审核事件的 `store` 是 NULL(审核不分店铺),
所以它们进得了全局 `product_risk`,却进不了 `product_risk_store`
(`WHERE store IS NOT NULL`)。店铺维度的问题必须 JOIN 现状表。

**为什么本视图不依赖 product_risk**:`product_risk` 是 DROP+CREATE
(列改名的历史遗留),而 PG 不允许 DROP 一个还有依赖者的视图 —— 依赖它
等于给 `db_init` 埋一个"第二次跑就报错"的雷。所以时间线就地聚合。

### ⚠ 首版查询挂死的教训(2026-08-14 生产实遇,已修)

首版写完当天就把生产库查挂了。两个错叠在一起:

1. **表达式关联没有对应索引**。LATERAL 用 `coalesce(ev.asin, ev.sku) = ...`
   关联,而 `product_events` 当时只有 `(sku, occurred_at)` 与 `(store, sku)`
   两个建在**裸 sku** 上的索引 —— 表达式匹配不上,于是对外层每一行做一次
   几百万行的全表扫描。
   **已补** `product_events_identity_idx ON (coalesce(asin, sku), occurred_at DESC)`。
   ⚠ 表达式索引必须与查询里的表达式**逐字一致**才会被用上,改一边就得改另一边。
   本表的身份键 2026-08-11 就定稿为 `coalesce(asin, sku)`,索引却一直建在裸 sku
   上 —— 这个缺口在本视图之前没人踩到,因为别的消费方都是**一次**全表聚合
   (product_risk 那种 GROUP BY),不是逐行关联。
2. **外层 WHERE 引用了 LATERAL 的产出**(`... OR e.last_rejected_at IS NOT NULL`)
   ⇒ PG 必须先为每一行算完 LATERAL 才能过滤,一行都剪不掉。
   现在改成先用 CTE 把基集缩到"在架 且 当前判拒"(小),再去碰事件表。

顺带一个**语义收紧**:只看**当前**结论是 reject 的。曾经拒过、现在已经过了的
不是冲突(那是审核改判,正常)——首版把它们捞进来既慢又答非所问。

### ⚠ 同款第二次:日报链卡 44 分钟(2026-09-26 生产实遇,已修)+ 全仓排查

`services/feed_effect` 的候选查询对 1.88 万个候选逐个 `LATERAL (… FROM ops.dispositions WHERE feed_id = …
ORDER BY id DESC LIMIT 1)`,`feed_id` 上没有索引 ⇒ 每个候选把 65.8 万行扫一遍;库里没设查询超时,
44 分钟不报错。与上面 08-14 那次**同一个形状**:逐行 / 逐候选去探一张大表,而探的列没有索引。
当天全仓四路排查,按同一形状补修(沙箱按生产量级造数实测):

| 位置 | 问题 | 修法 |
|---|---|---|
| `services/feed_effect`(catalog_sync) | 逐候选全表扫 `ops.dispositions` | 整批一次 join + `dispositions_feed_sku_idx (feed_id, sku)`;单店 5.0 秒 → 全部 100 店 0.6 秒 |
| `list_new._SQL_ATTEMPTS`(每天) | 逐候选 LATERAL 按 store 扫该店整段事件史(event、detail 都没索引) | 最近一次弃码整批聚合一次(g CTE)+ `product_events_event_idx (event, occurred_at DESC)` |
| `upc_pool.burn / retag_sku / claim`、撞库探查(catalog_sync、feed_poll、sku_migrate) | 按 (店, ASIN) 找号没有索引,烧号**逐对**调 ⇒ 一批几千次整池扫描 | `upc_pool_store_asin_idx (store, asin) WHERE status IN ('claimed','used')`;单次 35 ms → 0.3 ms |
| 维护链 `_SQL_AMZ_JOIN`、上架链 `amz_source`、分配两处(product_pool / alloc_survey) | 逐行 LATERAL 读 `latest_snapshot` 视图 = 每行把该 ASIN 全部历史快照读出来排序(维护链 09-03 实测单条 2 分半) | 直接读 `catalog.snapshots` 走 `snapshots_mkt_asin_scraped_idx`,结果逐行相同 |
| `order_audit._SNAP_SQL`(每小时) | 视图的新鲜度条件压不进去,每 ASIN 读全部历史 | 窗口放进 DISTINCT ON 之内直接读表,结果逐行相同 |
| 维护链「连续 N 天缺货」(近 15 天全部观测) | 按时间窗扫快照没有可用索引 ⇒ 每天整表扫 | `snapshots_scraped_at_brin`(BRIN,几十 KB) |
| `list_new._SQL_UNEXPLAINED`(每天) | 为几百行提示把整本事件账本按身份键聚合一遍 | 只问本轮待上架 ASIN,条件压进视图走 `product_events_identity_idx` |
| `problem_scan._SQL_LAST_CAT`(每天) | 对全部历史归类事件逐条拆 atoms 再挑最新 | 先挑最新再拆;200 万事件 3.2 秒 → 0.8 秒 |
| `sku_migrate._SQL_OBSERVE` | 逐行 EXISTS 按 store 扫目录(last_seen_at 无索引) | 整店最新观测时刻只算一次 |
| `dispositions.destructive_executed_today`(每次清理) | 近 20 小时按 executed_at 取,无索引整表扫 | `dispositions_executed_at_idx` |

兜底(防"不报错的慢"再次无声卡死):`registry/db` 每条连接带单条 SQL 超时 30 分钟、连接名
`walmartapi:<工作流>`(`pg_stat_activity` 里认得出是谁的查询);附属步骤自带更紧的 `SET LOCAL`;
`db_init` 不限语句时长但等锁 30 秒即退。**写逐行 / 逐候选关联之前,先确认被探的列有索引**;
不许在 LATERAL 里读 `latest_snapshot` 视图(直接读 `catalog.snapshots`)。


### 2026-11-15 日报订单历史修正（无 schema 变更）

`ops.store_kpi_daily` 的 orders_count、sales_amount 允许由 daily_report 的
orders_reconcile 阶段或每日最近 7 天复核校正。仅当完整 API 窗口与补齐后的
orders.order_lines 汇总一致时更新，比较旧两列防并发覆盖，其余 KPI 原样保留。
日期沿用报告日 06:30 截止的 24 小时窗口，详见 schedule_plan.md。

`ops.dedupe(scope='order_audit:screenshot')` 的 gone 标记可在采集端同批次同
ASIN 恢复 done 且图片成功上传后升级为 file_token；已存在 file_token 不覆盖。

## eBay 扩展(2026-12-10;设计 docs/ebay_design.md §五)

**隔离原则**:eBay 的表全部新建、名字都带 `ebay_`;eBay 代码自己的写入 SQL 只碰
这些表,沃尔玛侧的表一张不写(唯一例外是从 UPC 池领号,且只经
`services/upc_pool` 的 `claim` / `mark_used` / `release`)。反过来,沃尔玛侧
代码不读写这些表。建表语句在 `refdata/schema.sql` 的「eBay 扩展」段,该段不动
任何已有对象;表名清单的唯一出处是 `registry/ebay.py` 的 `TABLES`
(守门:`tests/test_ebay_schema.py`、`tests/test_ebay_isolation.py`)。

所有带数据的表都有 `env` 列(`sandbox` / `production`):沙箱的行不占生产的位置。

| 表 | 一行是什么 | 要点 |
|---|---|---|
| `ebay_auth.ebay_tokens` | 一个应用在一个环境下的一枚令牌 | 主键 (app, account, env, token_kind);应用令牌的 account 是空串。**含机密**:所在 schema 不在 `db_init` 给只读角色的授权列表里,只读角色读不到。刷新时的 UPDATE 不许带 `refresh_token` 列(刷新响应里没有它) |
| `ops.ebay_api_usage` | 一个应用某天对某个接口族的调用次数 | 主键 (app, env, bucket, day);`day` 是 eBay 的配额日(`registry.ebay.quota_day`),不是库所在时区的日期 |
| `catalog.ebay_accounts` | 一个卖家账号在 eBay 侧的户口 | 主键 (account, env)。只存从 eBay 拿回来或程序建出来的东西(三份政策 id、仓位键、权限与额度原样、探活结论);启用、所属应用、容量这些配置在飞书账号表 |
| `catalog.ebay_listings` | 一条刊登 | **登记簿**,见下 |
| `catalog.ebay_brand_claims` | 一个品牌归哪个账号 | (env, brand_key) 在 `status='active'` 上唯一;释放只改状态不删行 |
| `ops.ebay_calls` | 一次对 eBay 的写调用 | **流水**,见下 |

### catalog.ebay_listings(刊登登记簿)

一张表承担三件事,避免三处各记一份对不上:

- **SKU 身份**:`sku` 是 eBay 自己的码(`E` + 11 位随机,不含 ASIN;与沃尔玛的
  12 位码是两套,首位就分得开),主键。发码唯一
  出口 `services/ebay_listings.mint`,抽码与登记同一事务。
- **产品占用**:`(env, asin)` 在 `status <> 'released'` 上唯一 —— 一个产品在 eBay
  全平台同时只有一行,换账号也撞。**被 eBay 拒绝(`rejected`)的行照样占着**:
  同一个产品不会被换个账号自动再试,要重上由人工释放。
- **进度与已发送值**:`status`、`offer_id`、`listing_id`,以及最近一次**确认送达**
  的 `sent_price` / `sent_qty` 与那次确认的时刻 `sent_at`。`ebay_sync` 拿它算差异,
  eBay 确认收下之后才写、只写那次发了的那一项(`ebay_listings.confirm_sent`);
  上架表的「eBay价格」「eBay数量」「最近同步时间」三列是它们的投影。

`status` 只有确认过的阶段:`reserved → item_ok → offer_ok → published`,外加
`rejected`(终态)与 `released`(只有人工命令能写)。**「结果不明」不是这里的
状态**,它记在 `ops.ebay_calls`。行永不 DELETE。

账号已用容量 = 该账号 `reserved / item_ok / offer_ok / published` 的行数
(`registry.ebay.LISTING_CAPACITY_STATUSES`)。

### ops.ebay_calls(写操作流水)

每次写调用**之前**先落一行(`status='pending'`),请求真正发出前写
`post_started_at`,拿到响应后落定:

| 状态 | 含义 | 能否重发 |
|---|---|---|
| `pending` 且 `post_started_at` 为空 | 确定没发出 | 可以直接重发 |
| `pending` 且 `post_started_at` 有值 | 发出去了没拿到响应,**结果不明** | 不许重发,等对账 |
| `success` / `failed` | eBay 给了结论(`failed` 留错误码与原文) | — |
| `no_verdict` | 对账也读不到 | 不许重发,等人看 |
| `unconfirmed` | **只用于改价改库存(`step='price_qty'`)**:发出去了,没拿到这一条的明确结果 | 不需要对账(那个接口设的是绝对值);下一轮 `ebay_sync` 照目标值再发 |

「还在途吗」只有一个判据:该 SKU 有 `pending` / `no_verdict` 的流水行
(`registry.ebay.CALL_OPEN_STATUSES`)。首次落定即定稿,落定的 UPDATE 带旧状态条件。
`unconfirmed` 是落定了的,不算在途。

`settled_by` 记这行是怎么落定的:`response`(当场拿到 eBay 的答复)/ `not_sent`
(请求确定没发出)/ `reconcile`(对账反查)/ `manual`(人工)/ `no_response`
(发出后没拿到这一条的结果,只配 `unconfirmed`)。

**改价改库存的流水**(`step='price_qty'`,`ebay_sync` 写):一次请求带多条,同批的行
同一个 `batch_id`、在一个事务里落 pending。`target` 记这次要送达的值,**只写这次发了的
项**(`price` 和/或 `qty`,另有 `offer_id`)。同步靠这张表回答两个问题
(`ebay_listings.syncable`):① 某条刊登的价格 / 数量最近一次发出去有没有得到确认 ——
最近一条带这一项、发出过(`post_started_at` 有值且不是 `not_sent`)的行不是 `success`,
这一项下一轮就不比差异、照目标值再发;② 最近 24 小时发出过几次(官方有每日修订上限)。

### 类目树与类目属性(audit schema)

数据来自 eBay,可重拉;沙箱与生产的树可能不同,所以三张表也带 `env`。
写入方只有 `services/ebay_taxonomy`(`ebay_taxonomy_sync` 工作流)。

| 表 | 一行是什么 | 要点 |
|---|---|---|
| `audit.ebay_category_trees` | 一个站点当前在用的树 | 主键 (env, marketplace_id);存树 id、版本、节点数、叶子数。同步时先比版本,变了才重拉 |
| `audit.ebay_categories` | 一个类目节点 | 主键 (env, marketplace_id, category_id)。只存当前版本:换版时该站点的行在同一事务里整体替换。`is_leaf` 是硬闸(eBay 只许把 listing 挂在叶子上);`path` 形如「A > B > C」给人和 LLM 看 |
| `audit.ebay_category_aspects` | 一个类目的属性要求 | 主键 (env, marketplace_id, category_id)。`aspects` 是 eBay 响应里那个数组**原样**(约束与取值不折算);`tree_version` 与当前树版本不同即视为过期,读方拿不到(`ebay_taxonomy.aspects_of` 回 None) |

**残缺的树拒绝写入**:响应自报的树 id 对不上、不属于该站点、没有叶子、或节点数不到
旧树的一半,同步都报错并保留旧树(带 `-p force=1` 才越过最后一条)。

### 类目映射(audit schema,2026-12-10)

亚马逊类目(`browse_node_id`)→ eBay 叶子类目(设计 §一 D7、§八)。写入方只有
`services/ebay_catmap`;对亚马逊侧的 `catalog.products`、`audit.amazon_taxonomy`、
`audit.amazon_node_paths` 只读。两张表都带 `env`,行不物理删除。

| 表 | 一行是什么 | 要点 |
|---|---|---|
| `audit.ebay_category_map_suggestions` | 一个亚马逊节点**最近一次**的 LLM 建议 | 主键 (env, marketplace_id, browse_node_id),重出建议覆盖本行。写入方 `ebay_catmap_suggest`。`status`:`picked`(选出且过了机器闸)/ `no_pick`(LLM 说没有合适的)/ `gated`(选了但被机器闸拦下:不在候选集、不是当前树叶子、置信度不认识;`category_id` 为空,原因在 `gate_note`)/ `no_candidate`(没检索到候选,没调 LLM)。LLM 调用失败**不写行**(不覆盖旧建议)。`candidates` 是当时给 LLM 看的候选及来源(`local` / `api` / `local+api`),留作证据。`tree_version` 是出建议时的本地树版本,缺省范围按它跳过「当前版本已出过建议」的节点 |
| `audit.ebay_category_map` | 一条放行记录 | 写入函数只有 `services/ebay_catmap.promote`,入口两个:`ebay_catmap_promote`(人工逐条点名)与 `ebay_catmap_promote_file`(把所有者认可的全量映射文件整份装入)。(env, marketplace_id, browse_node_id) 在 `status='approved'` 上唯一;重新放行时旧行置 `retired`、新行 `approved`,同一事务。写入事务里会再核一遍类目树版本、目标类目仍是叶子且路径没变、已放行行没被别的运行改过,任何一样变了整批回滚。`source` = `suggestion`(按建议)/ `manual`(人工指定了与建议不同的类目)/ `owner_file`(所有者认可的映射文件)。`owner_file` 的行一律 `confidence='高'`(所有者 2026-12-15:「中和低也算数」),文件里原来标的档留在 `suggested_confidence`,文件里的类目在 `suggested_category_id`,`notes` 记文件名、认可日期与内容哈希前 16 位;`approved_run` / `approved_by` 取自那次运行的 `ops.runs` 行 |

**读方只有一个判据**(`services/ebay_catmap.category_for` / `category_verdicts`):
`status='approved'` **且** `confidence='高'` **且**目标类目在 `audit.ebay_categories`
(当前树)里仍是叶子,**且**节点所在的亚马逊根类目没被排除。结论五种:可用 / 没有映射 /
映射不是高 / 目标类目已不是叶子(含换版后已不在树里)/ 所在的亚马逊根类目不上 eBay
(压过前四种,哪怕库里留着一条已放行的映射)。库读不到、库里没有该站点的类目树,一律抛错 —— 读不到不是
「没有映射」。

eBay 官方的美站类目结构原件另存在 `refdata/ebay_categories/`(出处见同目录
`SOURCES.tsv`),**只给测试与离线查看用,代码不把它灌进 `audit.ebay_categories`**
(开发用的沙箱库里手工灌过一棵版本标 `DRYRUN` 的,只为没有密钥时空跑;真环境里不该有)。
