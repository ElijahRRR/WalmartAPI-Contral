-- walmart_data 建库脚本(幂等,可重复执行)。
-- 事实来源是 docs/db_schema.md:改表先改文档,再同步本文件。
-- 执行方式:python cli.py db_init(唯一入口;也可 psql -d walmart_data -f 本文件)
-- orders.returns / orders.settlement 两表按文档约定留待对应工作流迁移时补全。

CREATE SCHEMA IF NOT EXISTS catalog;
CREATE SCHEMA IF NOT EXISTS listing;
CREATE SCHEMA IF NOT EXISTS orders;
CREATE SCHEMA IF NOT EXISTS ops;
CREATE SCHEMA IF NOT EXISTS audit;

-- ── catalog:产品主数据(身份与观测分离)─────────────────────────────────────

CREATE TABLE IF NOT EXISTS catalog.products (
    marketplace     text NOT NULL DEFAULT 'US',
    asin            text NOT NULL,
    title           text,
    brand           text,
    amazon_category text,
    image_url       text,
    slow_hash       text,        -- 慢变字段哈希:变了才需要重审
    audit_status    text,        -- pending / approved / rejected
    audit_reason    text,        -- **类别**(官方政策名 / 内部黑名单 / 类目准入)
    audit_detail    text,        -- **具体内容**(原文片段 + 条款要点 / 规则人话)
    walmart_pt      text,        -- 映射的沃尔玛 Product Type
    -- PT 的来源(所有者定稿 2026-08-14):这一列原来混装两种东西——
    --   walmart_confirmed = 沃尔玛真接受过(在架/报错回执/删除历史回填)
    --   audit_llm         = 审核链第三级 LLM 推断出来的
    -- 混在一起会洗白:LLM 猜一个 → 下轮当"高置信历史实证"直出 → catmap_mine
    -- 当实证票投进映射表 → 整个类目按这个猜测直出。分开后 catmap_mine
    -- 只数 walmart_confirmed,回路在造成伤害的那一环被切断。
    pt_source       text,
    audited_at      timestamptz,
    audit_version   text,        -- 审核规则版本,规则升级后可按版本批量重审
    -- (assigned_upc/listing_attrs/last_feed_id/store/owner 五列 2026-08-12
    --  退役:零读写,职责已被 catalog.upc_pool / catalog.llm_cache /
    --  ops.feed_log / 飞书上架表接管;audit_* 五列保留 = 二期审核接缝)
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (marketplace, asin)
);

CREATE TABLE IF NOT EXISTS catalog.snapshots (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    marketplace   text NOT NULL DEFAULT 'US',
    asin          text NOT NULL,
    scrape_params jsonb NOT NULL DEFAULT '{}',  -- 邮编等采集参数,参与"最新值"分组
    price         numeric,
    stock_state   text,
    buybox        jsonb,
    raw           jsonb,          -- 采集器原始载荷(裁剪后)
    scraped_at    timestamptz NOT NULL,
    source_id     text            -- 采集器侧记录 ID,幂等去重用
);
CREATE UNIQUE INDEX IF NOT EXISTS snapshots_source_id_uidx ON catalog.snapshots (source_id);

-- 迁移块(2026-08-06 拍板:products 主键 asin → (marketplace, asin);对已部署空表幂等生效)
-- ⚠ 必须先于下面依赖 marketplace 列的索引执行:旧库表已存在(CREATE IF NOT EXISTS 跳过),
--   列要靠这里补;先建索引会 UndefinedColumn(2026-08-06 生产实证)
ALTER TABLE catalog.products  ADD COLUMN IF NOT EXISTS marketplace text NOT NULL DEFAULT 'US';
-- 采集 slow 段全量留存(2026-08-09):bullet_points/description/weight/
-- dimensions/variant 都在这里。契约的 raw 是**裁剪过的**(去掉已在 slow 给过的
-- 大文本),只存 raw 会丢卖点与重量 —— 上架文案(keyFeatures minItems)与
-- ShippingWeight 都指着它。
ALTER TABLE catalog.products  ADD COLUMN IF NOT EXISTS slow jsonb;
ALTER TABLE catalog.snapshots ADD COLUMN IF NOT EXISTS marketplace text NOT NULL DEFAULT 'US';
DO $$
BEGIN
  IF (SELECT count(*) FROM information_schema.key_column_usage
      WHERE table_schema='catalog' AND table_name='products'
        AND constraint_name='products_pkey') = 1 THEN
    ALTER TABLE catalog.products DROP CONSTRAINT products_pkey;
    ALTER TABLE catalog.products ADD PRIMARY KEY (marketplace, asin);
  END IF;
END $$;

-- 契约 v1 纯追加(采集侧 2026-08-09;contract_version 仍是 1):fast 段新增
-- stock_count / delivery_days。⚠ 两列的 NULL 与 0 **不是一回事**:
-- NULL = 本次没采到;0 = 采到了且确实是 0(stock_count=0 即缺货)。
-- 下游一律不得 `or 0` 兜底(与 price 同一条原则)。
ALTER TABLE catalog.snapshots ADD COLUMN IF NOT EXISTS stock_count integer;
ALTER TABLE catalog.snapshots ADD COLUMN IF NOT EXISTS delivery_days integer;
-- 运费(采集侧 2026-08-10 纯追加,contract_version 仍是 1;存量事件也拿得到,
-- 不需要回填)。FREE→0.0 是"确认免运费"这条真信息,N/A→NULL 是"这次没采到"
-- ⇒ **落地价算不出来**。与 stock_count 同一条不变量:NULL ≠ 0,下游禁止 or 0
-- (把没采到当免运费,落地价照样算得出来、看着正常,只是偏小,两侧都不报错)。
-- shipping_raw 存原始串:出现新形态(如满额免邮门槛)时不必等契约改版。
ALTER TABLE catalog.snapshots ADD COLUMN IF NOT EXISTS shipping numeric;
ALTER TABLE catalog.snapshots ADD COLUMN IF NOT EXISTS shipping_raw text;
-- 存量行回填:两列是新加的,历史快照全是 NULL,而定价链已改成"运费没采到
-- 就不定价"⇒ 不回填的话上线当天全线停改价、停上架,直到下一轮全量重采完。
-- 值本来就在 raw.buybox_shipping 里(采集侧 _RAW_DROP 没裁它),所以能就地补。
-- 映射与采集侧 export_incremental._shipping **逐条对齐**:
--   FREE(大小写不敏感)→ 0.0 确认免运费;$5.99 → 5.99;其余(N/A/空)→ 保持
--   NULL = 没采到。**只认 'free' 这一个词**——想再认 'free shipping'/'$0.00'
--   得先去采集侧确认它真会产出,放宽的代价是把没采到的算成 0。
UPDATE catalog.snapshots SET
    shipping_raw = btrim(raw ->> 'buybox_shipping'),
    shipping = CASE
        WHEN lower(btrim(raw ->> 'buybox_shipping')) = 'free' THEN 0
        WHEN btrim(raw ->> 'buybox_shipping') ~ '^\$?[0-9]+(\.[0-9]+)?$'
            THEN replace(btrim(raw ->> 'buybox_shipping'), '$', '')::numeric
        ELSE NULL END
WHERE shipping IS NULL AND shipping_raw IS NULL
  AND raw ? 'buybox_shipping';

-- 采集结局(契约扩展字段;2026-08-09 补存):outcome ∈ ok/not_found/blocked/
-- parse_failed/stale。此前只在摄取时计数不落库,导致"这个产品为什么没数据"
-- 查不了——而这正是维护/上架链遇到数据缺口时第一个要问的问题。
ALTER TABLE catalog.snapshots ADD COLUMN IF NOT EXISTS outcome text;
ALTER TABLE catalog.snapshots ADD COLUMN IF NOT EXISTS completeness_ok boolean;
CREATE INDEX IF NOT EXISTS snapshots_outcome_idx
    ON catalog.snapshots (outcome, scraped_at DESC) WHERE outcome <> 'ok';

CREATE INDEX IF NOT EXISTS snapshots_mkt_asin_scraped_idx ON catalog.snapshots (marketplace, asin, scraped_at DESC);
-- 按时间窗扫快照(2026-09-26 全仓慢查询排查补):维护链「连续 N 天缺货」要近 15 天的全部观测、
-- 分配链抽样等按 scraped_at 取一段,上面那个索引以 (marketplace, asin) 打头用不上 ⇒ 每天整表扫
-- (全库最大最宽的表)。快照按采集时间追加写入,BRIN 几十 KB 就能把扫描缩到窗口内的数据块。
CREATE INDEX IF NOT EXISTS snapshots_scraped_at_brin ON catalog.snapshots USING brin (scraped_at);

CREATE OR REPLACE VIEW catalog.latest_snapshot AS
  SELECT DISTINCT ON (marketplace, asin, scrape_params) *
  FROM catalog.snapshots ORDER BY marketplace, asin, scrape_params, scraped_at DESC;

-- 沃尔玛侧在线商品:每 (店铺, SKU) 一行,catalog_sync 全量扫店 upsert
-- (替代旧飞书「在线产品总表」的沃尔玛列;amz 侧数据在 products/snapshots,
--  按 extract_asin(sku) 归一后关联——sku=asin 全局约定已废 2026-08-11,
--  规则唯一出处 services/sku_asin)
CREATE TABLE IF NOT EXISTS catalog.walmart_items (
    store        text NOT NULL,
    sku          text NOT NULL,
    wpid         text,
    item_id      text,               -- walmart.com 数字商品ID(邮件/工单定位用);
                                     -- 来源:On-request ITEM 报表(Item ID 列/Item Page URL);
                                     -- 其余路径实证排除:GET /v3/items 与 catalog/search
                                     -- 无此字段,全站搜索按 gtin/upc 召回率 3/131;
                                     -- 行缺席后复现时重置为 NULL 触发重查(下架重上可能换 ID)
    upc          text,               -- 必须 text:前导零(旧事故教训)
    gtin         text,
    product_name text,
    shelf        text,               -- 已美化为 'A > B' 路径
    product_type text,
    variant_group_id   text,         -- 变体组 ID(同组共享;listing 工作流复用)
    variant_group_info jsonb,        -- 变体组详情(isPrimary/分组维度等,原样存)
    price        numeric,
    currency     text,
    avail_qty    integer,            -- GET /v3/inventories **全节点合计**
    published_status    text,
    lifecycle_status    text,
    unpublished_reasons text,
    last_seen_at  timestamptz NOT NULL,   -- 最近一次全量扫描见到它的时间
    missing_since timestamptz,            -- 连续缺席起点;NULL=最近一轮仍在
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (store, sku)
);
CREATE INDEX IF NOT EXISTS walmart_items_sku_idx ON catalog.walmart_items (sku);
-- 已建库的存量表补列(幂等)
ALTER TABLE catalog.walmart_items ADD COLUMN IF NOT EXISTS item_id text;
ALTER TABLE catalog.walmart_items ADD COLUMN IF NOT EXISTS variant_group_id text;
ALTER TABLE catalog.walmart_items ADD COLUMN IF NOT EXISTS variant_group_info jsonb;
CREATE INDEX IF NOT EXISTS walmart_items_item_id_idx ON catalog.walmart_items (item_id);

-- ── ITEM 报表行(2026-09-08 所有者定稿:报表兜底真正在线的品)──────────────────
-- item_id_sync 真跑时整店替换(一店只留最近一份);catalog_sync 扫店后拿这里
-- publish_status='PUBLISHED' 而本轮没扫到的 SKU 单查补入 —— 报表对在线品的覆盖
-- A109 实证 3355/3358,GET /v3/items 列表反而会把已删品当在售返回(单查 404)。
CREATE TABLE IF NOT EXISTS catalog.item_report_rows (
    store            text NOT NULL,
    sku              text NOT NULL,
    item_id          text,                   -- 报表「Item ID」列(与 URL 尾段互校后的值)
    lifecycle_status text,                   -- 报表 Lifecycle Status(ACTIVE / RETIRED …)
    publish_status   text,                   -- 报表 Publish Status(PUBLISHED / UNPUBLISHED …)
    request_id       text NOT NULL,          -- 来自哪份报表(ops.report_requests.request_id)
    reported_at      timestamptz NOT NULL,   -- 报表提交时刻;兜底只认 48 小时内的
    PRIMARY KEY (store, sku)
);

-- ── 产品事件账本(2026-08-06 所有者需求:产品全生命周期追踪)────────────────
-- 一个 SKU(=ASIN,业务约定贯通)一生的病历:何时上架/何时下架及官方原因/
-- 何时提交删除/删除是否真生效/报了什么错。只追加永不改。
-- 事件码唯一出处 = services/product_events.py 的常量与 EVENTS 集合
-- (record_many 对未登记码抛错)。**本文件不再维护事件码清单**——
-- 三处清单曾各漂各的,导览请直接看那份代码。
CREATE TABLE IF NOT EXISTS catalog.product_events (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sku         text NOT NULL,
    store       text,               -- 平台级事件可空
    event       text NOT NULL,      -- 合法值见 services/product_events.EVENTS
    source      text NOT NULL,      -- 来源工作流
    error_code  text,
    detail      jsonb,
    occurred_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS product_events_sku_idx ON catalog.product_events (sku, occurred_at DESC);
CREATE INDEX IF NOT EXISTS product_events_store_sku_idx ON catalog.product_events (store, sku);
-- 2026-08-11 所有者定稿:sku=沃尔玛侧订货号原文,asin=产品源头侧标准码
-- (sku≠asin 是常态:三段式订货号/纯数字 item id 实证)。asin 由
-- services/sku_asin 规则清洗得出,提不出存 NULL;消费方 coalesce(asin, sku);
-- 存量补填/规则扩充后重洗走 sku_normalize 工作流(幂等,只补 NULL)。
ALTER TABLE catalog.product_events ADD COLUMN IF NOT EXISTS asin text;
-- 身份键索引(2026-08-14 补):本表的身份是 **coalesce(asin, sku)**(2026-08-11
-- 定稿),而上面两个索引都建在裸 sku 上 —— 按身份键查会退化成全表扫描。
-- ⚠ 建它的直接原因是一次生产事故:audit_listing_conflicts 视图的 LATERAL
-- 用 `coalesce(ev.asin, ev.sku) = ...` 关联,对外层每一行做一次几百万行的
-- 全表扫描,查询挂死。表达式索引必须与查询里的表达式**逐字一致**才会被用上。
-- 首次建索引在几百万行的表上要跑一会儿,db_init 会慢一次,之后不再。
CREATE INDEX IF NOT EXISTS product_events_identity_idx
    ON catalog.product_events ((coalesce(asin, sku)), occurred_at DESC);
-- 按事件类型取数(2026-09-26 全仓慢查询排查补):上架链的「最近一次弃码」「退役冷却 24h」、
-- problem_scan 的归类 / 顽固史、删除核验、报错重分类都是 `WHERE event = …`,上面三个索引
-- 都用不上 ⇒ 每轮把几百万行的账本整张扫一遍,list_new 的弃码查询更是逐候选扫。
CREATE INDEX IF NOT EXISTS product_events_event_idx
    ON catalog.product_events (event, occurred_at DESC);

-- 类目 browse_node(所有者定稿 2026-08-14;采集契约 v1 纯追加
-- slow.category_id_chain,与 stock_count/delivery_days 同款先例)。
-- **类目名会漂,ID 不会**:Amazon 的 URL slug / 面包屑 / Best Sellers 导航
-- 三套名称不一致,按路径字符串匹配会把同一类目误判成缺口;ID 链最后一段
-- = 当前最细类目,直查 walmart_category_map.browse_node_id 精确命中。
-- 审核 L1 ②级优先用它,字符串路径与 category_path_alias 降级为无 ID 老行兜底
ALTER TABLE catalog.products ADD COLUMN IF NOT EXISTS browse_node_chain text;
ALTER TABLE catalog.products ADD COLUMN IF NOT EXISTS browse_node_id text;
CREATE INDEX IF NOT EXISTS products_browse_node_idx
    ON catalog.products (browse_node_id);

-- PT 来源分道(2026-08-14):存量行按证据反推——pt_backfill 写过的(在
-- walmart_cleanup/审核报错两源里出现过的 ASIN)是实证,其余审核写的算推断。
-- 存量无从区分的一律留 NULL,由下一轮审核按新口径补写(NULL 视同推断,
-- 保守:不把来历不明的 PT 当实证喂给挖掘)。
ALTER TABLE catalog.products ADD COLUMN IF NOT EXISTS pt_source text;

-- 审核三段输出分列(2026-09-02 第三步 B1 批,docs/audit_step3_spec.md §3.4):
-- 判定结果 audit_status / **类别** audit_reason / **具体内容** audit_detail。
-- 此前两样东西挤在 audit_reason 一列里(拒绝时是政策名、待定时是一句中文),
-- 于是"按类别统计被拒原因"这件事永远做不了,飞书上架表也只能塞一格人话。
-- audit_reason 从此只装类别枚举(官方政策名 / 内部黑名单 / 类目准入),
-- pass 与 pending 一律 NULL;audit_detail 装那一句具体内容(L3 给的原文片段
-- + 条款要点,或规则命中翻成的人话,或待定原因)。
-- ⚠ 存量行不迁移:老行的 audit_reason 里还混着中文句子/旧政策名,被重审前
--   原样留着(飞书投影按"有 audit_detail 用新格式,没有就用老格式"渲染)。
ALTER TABLE catalog.products ADD COLUMN IF NOT EXISTS audit_detail text;

-- ── 产品来源登记簿(2026-08-07 所有者定稿)─────────────────────────────────
-- 每个上架产品登记"出身":sku=asin 约定只对 amz 搬运品成立,跟卖/自建/1688
-- 各有身份。谁上架谁登记;自动化按出身路由(路由铁律:由"源数据缺失"驱动的
-- 自动破坏动作必须限定 source_type 匹配,unknown 一律不自动动),
-- 手动通道(product_clear 表等)不受限全格式通吃。调整=UPDATE 一行数据。
-- 弃码三列(2026-09-02,SKU 改造批次 0a):列名故意用 abandoned 不用 retired ——
-- 「码弃用 ≠ 沃尔玛 lifecycle RETIRED ≠ product_clear 停用」是三个同名异义。
-- 行**永不 DELETE**(旧码带着订单/售后回来必须还查得到);abandoned_at /
-- abandoned_reason / replaced_by 三列只准由 services/sku_codec 写(abandon;
-- 批次 3 的 mint_replacement),本表的 INSERT 只有 services/listing_sources.register
-- 与 services/sku_codec.mint 两个合法出口(守门 tests/test_sku_guard.py)。
CREATE TABLE IF NOT EXISTS catalog.listing_sources (
    store       text NOT NULL,
    sku         text NOT NULL,
    source_type text NOT NULL,      -- amz / match(跟卖) / self(自建) / 1688 / unknown
    source_key  text,               -- amz=asin;match=匹配 GTIN;1688=offer_id;…
    workflow    text,               -- 登记来源工作流(backfill=格式回填)
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (store, sku)
);
-- 反查索引(2026-08-30 补,风险追溯 services/risk_trace ②号证据源):主键是
-- (store, sku),**按 source_key 反查"这个 ASIN 被哪些店登记过"用不上它**,
-- 原本是全表扫。TRO/钓鱼波及展开要按 ASIN 反查,故补此索引;
-- 局部条件 source_key IS NOT NULL 是因为 self/自建行这一列本来就空(索引更小)。
CREATE INDEX IF NOT EXISTS listing_sources_key_idx
    ON catalog.listing_sources (source_key) WHERE source_key IS NOT NULL;
-- 弃码三列(SKU 改造批次 0a):全部可空无默认;写侧接线在批次 2,落地时全库为 NULL。
ALTER TABLE catalog.listing_sources ADD COLUMN IF NOT EXISTS abandoned_at     timestamptz;
ALTER TABLE catalog.listing_sources ADD COLUMN IF NOT EXISTS abandoned_reason text;
ALTER TABLE catalog.listing_sources ADD COLUMN IF NOT EXISTS replaced_by      text;
-- 改码两列(2026-09-02,SKU 改造批次 3 地基):同样可空无默认,落地时全库为 NULL
-- (写侧唯一入口是 services/sku_codec.mint_replacement / settle_replacement,
--  接线在批次 3 的 workflows/sku_migrate.py;地基这一块零调用 ⇒ 零行为变化)。
--   replaces    —— **新码行**指回被它替换的旧码,与旧行的 replaced_by 互为反向指针;
--   replaced_at —— **旧行**进入在途改码(pending)的时刻,定案超时判据的唯一时间源。
-- 三列的读法(全仓唯一口径):replaced_by 非空 = 该行正在被替换(在途 pending);
-- abandoned_at 非空且 abandoned_reason='sku_update' = 改码已定案(旧行退休)。
ALTER TABLE catalog.listing_sources ADD COLUMN IF NOT EXISTS replaces         text;
ALTER TABLE catalog.listing_sources ADD COLUMN IF NOT EXISTS replaced_at      timestamptz;
-- 全局 sku 唯一:**只对不透明新码生效**。存量 sku=asin 跨店重复是既成事实,
-- 无条件唯一在存量上一定建不起来,而 db_init 是把整份 schema.sql 一次 execute
-- (workflows/db_init.py),一条索引建失败整份回滚 ⇒ 生产建库直接停摆。
-- 字符类必须与 services.sku_codec._ALPHABET 逐字一致(守门测试钉住);末尾
-- sku ~ '[A-Z]' 与 sku_codec.is_opaque 的「至少一个字母」同口径,防 12 位纯数字
-- 沃尔玛 item id 混进「新码」索引。⚠ 名字与条件由批次 0a 定死,后续批次一律引用、
-- 不许 DROP/CREATE。
CREATE UNIQUE INDEX IF NOT EXISTS listing_sources_opaque_sku_uidx
    ON catalog.listing_sources (sku)
    WHERE sku ~ '^[23456789ABCDEFGHJKMNPQRSTVWXYZ]{12}$' AND sku ~ '[A-Z]';
-- 活码键唯一:拦并发双 mint。同样只对新码生效 —— 存量 match 行同一 GTIN 可能挂过
-- 多个人工号,存量 amz 行也可能因旧回填截断撞键;mint 只 INSERT 不透明码,限定形态
-- 后对 mint 的保护是完整的。**replaced_by IS NULL 本批就带上**(该列全库 NULL,
-- 谓词恒真,零行为变化),这样批次 3 一条索引都不必重建,只核验 indexdef。
CREATE UNIQUE INDEX IF NOT EXISTS listing_sources_live_uidx
    ON catalog.listing_sources (store, source_type, source_key)
    WHERE abandoned_at IS NULL AND replaced_by IS NULL AND source_key IS NOT NULL
      AND sku ~ '^[23456789ABCDEFGHJKMNPQRSTVWXYZ]{12}$' AND sku ~ '[A-Z]';
-- mint 的复用查询用(要能看见**存量活行**,故不限形态);局部条件与
-- services/sku_codec.mint 的 WHERE 逐字对齐,不对齐 = 用不上索引。
CREATE INDEX IF NOT EXISTS listing_sources_live_key_idx
    ON catalog.listing_sources (store, source_type, source_key)
    WHERE abandoned_at IS NULL AND replaced_by IS NULL;
-- ⚠ 这里曾有 `listing_sources_abandoned_idx`(部分索引,(store, source_type,
-- source_key) WHERE abandoned_at IS NOT NULL),**只为 list_new 的换码代际上限闸
-- 的每轮 GROUP BY 计数而建**。所有者 2026-09-06 删掉了那道闸(上架表在不断更新,
-- 不设代数上限;上不去就拿 feed 返回的具体原因去优化上架方法),索引随之失去
-- 唯一消费方,从本 schema 移除。
-- **本文件不写任何 DROP 语句**(仓规:DROP 未连库核对一律不执行;守门测试也
-- 逐字拦):存量库里那条索引还在,由所有者手动删 —— 手续记在 docs/db_schema.md。
-- 改码两个反查索引(SKU 改造批次 3 地基)。两条都是**局部**索引:改码前
-- replaced_by / replaces 全库为 NULL,零行为命中,建索引不会被存量脏数据卡住
-- (db_init 一次 execute 整份 schema.sql,一条失败整份回滚)。
-- ⚠ 本批**不动**上面那条活码部分唯一索引:它由批次 0a 一次建成最终条件
-- (已含 replaced_by IS NULL),这里只核验 indexdef、不 DROP 不重建
-- (索引名与条件全文只出生一次,守门测试按"名字只出现一次"钉住)。
-- 第一条(replaced_by 反查):mark_missing / diff_catalog / problem_scan 每轮都要问
--   「这行是不是在途被替换」,没有它就是每轮全表扫登记簿。
-- 第二条(replaces 唯一):**唯一**堵住「两个**活着的**新码抢同一个旧码」——
--   这种脏状态只在并发重跑里出现,出现之后无法自动分辨哪个码才是真的。
--   ⚠ 条件必须带 `abandoned_at IS NULL`:改码回滚(sku_update_failed)之后,那个
--   作废的新码行**保留 replaces 作为病历**(行永不 DELETE),但它不该再占着旧码的
--   认领位 —— 不带这一条,同一个旧码这辈子只能改一次码,回滚之后再改必然撞唯一
--   索引,而 mint_replacement 会把它误诊成"随机撞码"连抽 5 次后报错
--   (2026-09-02 沙箱 PG 实测到,已修)。
-- 两条的名字与条件同样**一处定死**,后续批次一律引用、不许 DROP/CREATE。
CREATE INDEX IF NOT EXISTS listing_sources_replaced_by_idx
    ON catalog.listing_sources (store, replaced_by) WHERE replaced_by IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS listing_sources_replaces_uidx
    ON catalog.listing_sources (store, replaces)
    WHERE replaces IS NOT NULL AND abandoned_at IS NULL;
-- ⚠ 这里曾有一条随 db_init 每轮执行的**存量按 SKU 格式回填** INSERT
-- (`CASE WHEN sku ~ '^B0…$' THEN 'amz' ELSE 'unknown'`),**2026-09-06 所有者
-- 定稿整段删除**:一次性回填早就做完了,留着只会把尚未登记的新码抢先登成
-- unknown ——「有新行没归类」的信号登记一次之后就永久沉默。db_init 从此
-- 不写任何业务行。新出现的未登记在架行由 workflows/sources_backfill 登成
-- unknown(只登记不猜,不参与任何自动破坏动作),人工经
-- workflows/sources_reclassify 归类。**不要复活这条 INSERT。**

-- 代际继承的**唯一出处**(2026-09-02,SKU 改造批次 3 地基):
-- 「这个新码继承那个旧码的历史」只在这里定义。改码之后新码在 product_events /
-- ops.feed_items / orders.order_lines 里一条历史都没有,五处按 (store, sku) 读历史
-- 的判据会同时失明(顽固件代际、问题归类最近类别、WFS 删除拦截、在途防重、
-- 分配链销量归属)。消费方一律经本视图取别名,**不许各自现写 replaces 的 JOIN**
-- (conventions §六:判据只能有一处出生;守门 tests/test_sku_guard.py 钉住)。
-- ⚠ 只继承**一跳**,前提是「旧码改码后立即弃码、永不再改码」。若将来允许对同一个
--   品连续改两次码,本视图必须改成递归 CTE,否则第二跳静默断链。
-- ⚠ 它是视图不是表:改码前恒为空集,所有消费方的 UNION ALL / LEFT JOIN 在改码前
--   都是「加一个空集」⇒ 结果集逐行不变(批次 3 零行为变化论证的地基)。
-- ⚠ 只出**活着的**认领(abandoned_at IS NULL):改码回滚作废的新码行保留 replaces
--   当病历,但它没有历史可继承。不排除它,同一个旧码会在本视图里出现多行,
--   而消费方的 LEFT JOIN 会因此把同一笔历史**算两次**(alloc_survey 的销量归属
--   首当其冲,且不报错)。条件与上面那条「replaces 认领唯一索引」同源 ⇒ 本视图里
--   (store, alias_sku) 至多一行,这是消费方可以放心 LEFT JOIN 的前提。
CREATE OR REPLACE VIEW catalog.sku_aliases AS
  SELECT store, sku, replaces AS alias_sku
  FROM catalog.listing_sources
  WHERE replaces IS NOT NULL AND abandoned_at IS NULL;

-- ── 变体组登记簿(2026-09-07 所有者定稿三条,docs/sku_plan.md §9.13)───────────
-- 为什么要有这张表:变体组 ID 从 `vg_<父 ASIN>` 改成不透明组号之后,「同族分批
-- 上架的兄弟怎么进同一个组」不再能靠各自派生同一个串 —— **必须查表**。
-- (不用「ASIN 取哈希」当组号:ASIN 空间公开可枚举,哈希等于没藏。)
-- family_key 是 services/variant_group.family_key 的产出(父 ASIN,或父落在家族内时
-- 取 min(家族)),**只进库当查表键,永不发给沃尔玛**;发出去的只有 group_code。
-- 三条纪律:
--   ① 本表的 INSERT **只有 services/sku_codec.mint_group_code 一个出口**
--      (守门 tests/test_sku_guard.py),组号与 SKU 同一套编码规则、同一个之家;
--   ② 行**永不 DELETE**:组号发出去就挂在沃尔玛侧那一族上,删行 = 下一个兄弟
--      重新发号 = 同一族被劈成两组,而且不报错;
--   ③ 存量家族**不回改**:已在架成员现有的 `vg_…` 由 mint_group_code 原样登记进
--      group_code 列(所有者定稿第 2 条),登记之后这一族的延续不再依赖那个成员
--      是否还在架。
-- 唯一索引是 **(store, group_code) 而不是全局**:存量 `vg_<ASIN>` 号在两家店可能
-- 重复(同一个 ASIN 被两家店上过),全局唯一在存量登记那一刻就会建不起来/插不进;
-- 而"一个组号在一家店只能属于一族"才是我们真正要防的(两族共号 = 沃尔玛侧两族并成
-- 一组)。⚠ **本表故意不加 12 位字符集条件**:存量沿用的 `vg_…` 根本不是 12 位码,
-- 加了条件它们一条都进不来;而那个正则在本文件里只准出现两次(listing_sources 的
-- 两条部分唯一索引),守门 test_no_second_opaque_regex_in_the_repo 逐字钉住。
CREATE TABLE IF NOT EXISTS catalog.variant_groups (
    store       text NOT NULL,
    family_key  text NOT NULL,   -- 家族键:variant_group.family_key 的产出,只进不出
    group_code  text NOT NULL,   -- 发给沃尔玛的 variantGroupId:新家族 = G+11 位
                                 -- 不透明码;存量家族 = 沿用在架成员的 vg_… 原样登记
    workflow    text,            -- 发号来源工作流(今天只有 list_new)
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (store, family_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS variant_groups_code_uidx
    ON catalog.variant_groups (store, group_code);

-- ── UPC 池(L2a,2026-08-07 所有者定稿:PG 权威,飞书表=注入口+投影)────
-- 领号并发安全靠单事务 FOR UPDATE SKIP LOCKED(旧系统文件锁/本地声明簿/
-- server 集中分配三层补丁全部消灭)。状态机照搬旧实证语义:
--   ''(未用)→ claimed(已领:分配未提交)→ used(已用:feed 已提交,永久消耗)
--   回收仅三类(提交前失败/双确认未达/4xx 被拒)claimed→'';Unknown 永不回收
--   conflict(全站已存在)/bad_prefix(首位非 016789 白名单)永久弃用
--   burned_delete(DELETE 经观测核验后弃码同时烧号)/ burned_lock(SKU_LOCKED
--   自愈退役后烧号)—— 2026-09-02 SKU 改造批次 0a 登记。与 conflict 的分工:
--   **conflict 只表示「全站已存在该 UPC」(撞库)**,主动烧号不再复用这个语义,
--   否则池表投影与 pool_stats 里永远分不清「这号是撞库废的」还是「我们烧的」。
--   写入点在批次 2 随 sku_codec.abandon 接线一起改(0a 只登记取值,不改写入)。
CREATE TABLE IF NOT EXISTS catalog.upc_pool (
    upc         text PRIMARY KEY,           -- 规范化 12 位(zfill 补前导零)
    status      text NOT NULL DEFAULT '',   -- ''/claimed/used/conflict/bad_prefix/burned_delete/burned_lock
    asin        text,                       -- 领用归属
    store       text,
    sku         text,                       -- 已用时的沃尔玛 SKU
    put_date    text,                       -- 运营注入日期(表格 B 列原样)
    claimed_at  timestamptz,
    used_at     timestamptz,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS upc_pool_status_idx ON catalog.upc_pool (status);
-- 按 (店, ASIN) 找号(2026-09-26 全仓慢查询排查补):领号复用、烧号(burn,弃码一对烧一次)、
-- 改码改标(retag_sku)、撞库探查全是 `store = … AND asin = … AND status IN ('claimed','used')`,
-- 此前只有主键 upc 与 status 两个索引 ⇒ 每次都整池扫描,而 burn 在 catalog_sync / feed_poll /
-- sku_migrate 里是**逐对**调的(删除核验一批几千对 = 几千次整池扫描,还在同一个事务里)。
-- 部分索引的条件与四处查询的 status 条件逐字一致才会被用上。
CREATE INDEX IF NOT EXISTS upc_pool_store_asin_idx
    ON catalog.upc_pool (store, asin) WHERE status IN ('claimed', 'used');

-- ── LLM 缓存(L2c;旧 llm_cache.sqlite 462MB 的 PG 化,旧数据不迁——
-- key 含 model 名,换模型即失效)────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS catalog.llm_cache (
    input_hash  text PRIMARY KEY,    -- sha256(model+messages+温度+tokens)[:32]
    model       text NOT NULL,
    response    jsonb NOT NULL,
    hit_count   int NOT NULL DEFAULT 0,
    created_at  timestamptz NOT NULL DEFAULT now(),
    last_hit_at timestamptz
);
-- 二级复用元数据(2026-08-18 所有者定稿,详见 db_schema.md llm_cache 节):
-- hash miss 时按 (asin, pt) 反查最近出参,reuse_sig 相等 + 新旧标题规格
-- token 验证通过才复用。仅 list_new 出参路径写入,其它用途留 NULL。
ALTER TABLE catalog.llm_cache ADD COLUMN IF NOT EXISTS asin      text;
ALTER TABLE catalog.llm_cache ADD COLUMN IF NOT EXISTS pt        text;
ALTER TABLE catalog.llm_cache ADD COLUMN IF NOT EXISTS src_title text;
ALTER TABLE catalog.llm_cache ADD COLUMN IF NOT EXISTS reuse_sig text;
CREATE INDEX IF NOT EXISTS llm_cache_asin_pt_idx
    ON catalog.llm_cache (asin, pt) WHERE asin IS NOT NULL;

-- ── 风控库(L2b,2026-08-07 所有者定稿:两张飞书表镜像入 PG,闸门读库
-- 不读表——表格随时会停用;同步只增改不删,未来产品中心黑名单增量以
-- 脚本跑库,清理来源数据入库须清洗对应产品/店铺,归黑名单建设批次)──
CREATE TABLE IF NOT EXISTS catalog.risk_product_types (
    product_type text PRIMARY KEY,   -- Walmart Product Type
    category text, ptg text,
    admit_status text,               -- 准入状态('禁售' → 拦截)
    cn_seller text,                  -- 中国卖家可做(以'否'开头 → 拦截)
    cert_required text, note text,
    field_total text, field_required text, field_list text,
    synced_at timestamptz NOT NULL DEFAULT now()
);
-- ASIN 黑名单(收集侧,2026-08-11 所有者拍板"收"):**只收永久禁止类**
-- B/C/E/F/G/K(services/blacklist.PERMANENT),可修复类(A/D/H/I/J/L/Z)进了
-- 会误杀重上架拦截——13 类词表只是「来源」列的格式约定,不是入选范围。
-- 写入方 problem_product_cleanup 尾段(按**当轮=最新**类别入选,历史里类别
-- 翻动频繁,"曾经命中过"不能作数);消费方:上架拦截(黑名单建设批次接)。
-- pushed_at 是飞书投影水位:NULL=待推(投影到「黑名单ASIN」表,PG 权威)。
CREATE TABLE IF NOT EXISTS catalog.asin_blacklist (
    asin        text PRIMARY KEY,
    category    text NOT NULL,       -- 入选时的类别码(B/C/E/F/G/K)
    source      text NOT NULL,       -- 「沃尔玛-<类名>」,与飞书来源列同款
    reason      text,                -- 命中原因**全文**(2026-09-04 起不截;
                                     -- 原来截 200 而判据串常在句尾,
                                     -- 见 services/blacklist 头注)
    src_store   text,                -- 溯源:在哪个店铺撞的
    biz_cn      boolean NOT NULL DEFAULT false,  -- BIZ-CN 独立维度(中国卖家
                                     -- 专属禁售,legacy_survey:2077 要求单列)
    created_at  timestamptz NOT NULL DEFAULT now(),
    pushed_at   timestamptz
);
-- 2026-08-11:asin 列改存清洗后的标准码(sku_normalize + rebuild_asin 重建),
-- src_sku 保留沃尔玛侧订货号原文溯源;提不出源头码的行 asin=原文。
ALTER TABLE catalog.asin_blacklist ADD COLUMN IF NOT EXISTS src_sku text;
-- 新码回填四列(2026-09-03,所有者定稿「重新按新标准归类」;工作流 error_reclass)。
-- ⚠ **`category` 2026-09-04 起统一到新码**(所有者裁决:「旧 A-L 码入选然后按
--   新码复核过,那么现在库里保留的应该就只有新码,没有旧码残留……不要做双轨,
--   没有意义,以新规则统一」)。`error_reclass` 复核出结论就同步改写它。
--   两条不动:`LEGACY`(历史继承,保留原样)与判不出的(code 为 NULL)。
--   ⚠ **拦截行为一个字没变**:上架闸拦的是「这个 asin 在不在表里」,`category`
--   只进提示文字;飞书「来源」列也不变(source_label 经 _NAMES 映射回旧中文标签)。
-- taxonomy_src 记原文是从哪儿找到的,四级优先(全文优先于样本):
--   'records'=audit.walmart_error_records.raw_reason(全文,最新一条)
--   'events' =catalog.product_events.detail->>'reasons'(病历,最新一条)
--   'items'  =catalog.walmart_items.unpublished_reasons(当前值,按 src_sku 对)
--   'self'   =本表 reason 列(**截 200 字符的样本**,判据串可能被切掉)
--   'none'   =四处都没有 ⇒ taxonomy_code 留 NULL,不猜
ALTER TABLE catalog.asin_blacklist ADD COLUMN IF NOT EXISTS taxonomy_code text;
ALTER TABLE catalog.asin_blacklist ADD COLUMN IF NOT EXISTS taxonomy_policy text;
ALTER TABLE catalog.asin_blacklist ADD COLUMN IF NOT EXISTS taxonomy_version text;
ALTER TABLE catalog.asin_blacklist ADD COLUMN IF NOT EXISTS taxonomy_src text;
CREATE INDEX IF NOT EXISTS asin_blacklist_taxcode_idx ON catalog.asin_blacklist(taxonomy_code);
CREATE INDEX IF NOT EXISTS asin_blacklist_taxver_idx  ON catalog.asin_blacklist(taxonomy_version);
-- 2026-09-03 换轨:`OTHER` 是混装桶(显式杂项 + 兜底),所有者只让
-- `business decision` / `trust & safety` 两个词条算永久拉黑 ⇒ 光有主码
-- 判不了,得把**赢下主码那个原子命中的词条**一起存下来。存的是事实
-- (哪个词条),不是结论(该不该拉黑)—— 裁决改了重跑路由即可,不用重判。
ALTER TABLE catalog.asin_blacklist ADD COLUMN IF NOT EXISTS taxonomy_term text;

CREATE TABLE IF NOT EXISTS catalog.brand_blacklist (
    brand_key text PRIMARY KEY,      -- casefold 匹配键
    brand text NOT NULL,             -- 品牌名原文
    source text,                     -- 来源(产品清理报错扫描+商标库比对)
    added_date text,                 -- 入库日期(表格原样)
    synced_at timestamptz NOT NULL DEFAULT now()
);
-- 收集侧补列(2026-08-11 过渡遗留):src_sku/biz_cn/pushed_at 当天曾用于
-- "自产行投影"方案,同日被渠道独立表 brand_err_hits 取代(见下)。
-- ⚠ 2026-08-14 逐列复核订正:原注释说"三列不再被任何代码消费"——**src_sku 是活的**,
--    在 services/risk_gate.py:59-65 的 INSERT 列清单里。真正零消费的只有两列:
--      biz_cn    —— 全仓命中都在 catalog.asin_blacklist / brand_err_hits,没一处触及本表
--      pushed_at —— 真实读写全在 workflows/blacklist_push.py 的另两张表
--    这两列**未删**:DROP COLUMN 不可回滚,而它们的存在成本近乎零
--    (一个恒 false 的 boolean + 一个恒 NULL 的 timestamp)。要删先连库自证:
--      SELECT count(*) FILTER (WHERE biz_cn IS TRUE),
--             count(*) FILTER (WHERE pushed_at IS NOT NULL), count(*)
--      FROM catalog.brand_blacklist;   -- 前两个为 0 才谈删
-- 本表回归单一职责:
-- 总清单镜像(risk_sync 飞书→PG)+ 否决闸数据源 + cleanup 自产品牌补进闸门。

-- 黑名单中心补全两维(所有者定稿 2026-08-13:黑名单只维护一份——审核的
-- 卖家/类目/ASIN/品牌四闸全部直读本中心,旧审核系统那张独立三列表退出
-- 本仓链路;audit schema 的 phase0_* 三表与 blacklist_brands 退役为历史快照)
-- 卖家店铺黑名单:飞书黑名单 wiki 子表(registry.SELLER_BLACKLIST_SHEET)
-- → risk_sync 全量重灌(空读/骤缩护栏)
CREATE TABLE IF NOT EXISTS catalog.seller_blacklist (
    seller_id  text PRIMARY KEY,     -- Amazon 卖家店铺 ID
    synced_at  timestamptz NOT NULL DEFAULT now()
);
-- 亚马逊类目黑名单:同 wiki 子表(registry.AMZCAT_BLACKLIST_SHEET)
-- → risk_sync 全量重灌;存归一化键(audit_phase0.normalize_amazon_category)
CREATE TABLE IF NOT EXISTS catalog.amazon_cat_blacklist (
    category_norm text PRIMARY KEY,  -- 归一化:去空白 + '>'/'->'/'/' → '->'
    category_raw  text,              -- 飞书原文(调试用)
    synced_at     timestamptz NOT NULL DEFAULT now()
);
-- 类目闸判据全部住在这张表(所有者定稿 2026-08-20「代码里面的类目可以拿到
-- 数据库里来」):原 audit_phase0.FORBIDDEN_AMAZON_TOPS 四个硬编码顶级已迁进来。
--   match_type='node_subtree' + browse_node_id → **拦整棵子树**(首选)
--     产品的 catalog.products.browse_node_chain(根→叶 ID 链)里出现该 ID 即拦。
--     解决两个老毛病:①父级不覆盖子级(名单写 Puzzles 拦不住 3-D Puzzles,
--     1.18 万条名单里 56% 是为补这个洞逐层枚举的);②名字会漂(名单写
--     Wall Art,官方树叫 Wall Décor,按名字一条都拦不住)。
--   match_type='top_name'     → 按顶级类目名(亚马逊顶级 browse node 无 ID)
--   match_type='path_exact'   → 归一化完整路径等值(飞书镜像的历史行)
-- source 记来源('feishu' / 'cleanup' / 'seed')。⚠ 2026-08-20 起飞书那张五列
-- 表是本表的**唯一维护面**(所有者定稿),risk_sync 是**整表镜像**:表里有什么
-- 库里就是什么,不再按 source 分家——分家会让"飞书里删了库里还在拦"的幽灵长期
-- 存在。代价:category_blacklist_import 灌的行会被下次同步覆盖,那个工作流从此
-- 只作首次灌种 / 应急。
ALTER TABLE catalog.amazon_cat_blacklist ADD COLUMN IF NOT EXISTS match_type text NOT NULL DEFAULT 'path_exact';
ALTER TABLE catalog.amazon_cat_blacklist ADD COLUMN IF NOT EXISTS match_value text;
ALTER TABLE catalog.amazon_cat_blacklist ADD COLUMN IF NOT EXISTS browse_node_id text;
ALTER TABLE catalog.amazon_cat_blacklist ADD COLUMN IF NOT EXISTS category_zh text;
ALTER TABLE catalog.amazon_cat_blacklist ADD COLUMN IF NOT EXISTS reason text;
ALTER TABLE catalog.amazon_cat_blacklist ADD COLUMN IF NOT EXISTS walmart_policy text;
ALTER TABLE catalog.amazon_cat_blacklist ADD COLUMN IF NOT EXISTS enabled boolean NOT NULL DEFAULT true;
ALTER TABLE catalog.amazon_cat_blacklist ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'feishu';
CREATE INDEX IF NOT EXISTS idx_amzcat_node ON catalog.amazon_cat_blacklist(browse_node_id)
    WHERE browse_node_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_amzcat_type ON catalog.amazon_cat_blacklist(match_type) WHERE enabled;
ALTER TABLE catalog.brand_blacklist ADD COLUMN IF NOT EXISTS src_sku text;
ALTER TABLE catalog.brand_blacklist ADD COLUMN IF NOT EXISTS biz_cn boolean NOT NULL DEFAULT false;
ALTER TABLE catalog.brand_blacklist ADD COLUMN IF NOT EXISTS pushed_at timestamptz;

-- 品牌·后台报错渠道表(beyKyi 投影的数据源,PG 权威):完整记录"沃尔玛
-- 后台问题商品拿到过哪些品牌"。渠道内按品牌去重(brand_key PK),
-- **不与总清单去重**——品牌已在总表不挡渠道入账(所有者厘清 2026-08-11:
-- 渠道表是归拢总表的原料,挤在 brand_blacklist 里按品牌冲突会让"总表已有
-- 的品牌"永远进不了渠道)。added_date 存报错发生日(历史重建取时间线
-- occurred_at,实时取当天)。
CREATE TABLE IF NOT EXISTS catalog.brand_err_hits (
    brand_key  text PRIMARY KEY,             -- casefold/lower 品牌键
    brand      text NOT NULL,                -- 品牌名原文
    source     text,                         -- 沃尔玛-品牌 / 沃尔玛-知产
    added_date text,                         -- 报错发生日 YYYY-MM-DD
    src_sku    text,                         -- 溯源:来自哪个 SKU
    src_store  text,                         -- 溯源:该报错发生在哪个店铺
    biz_cn     boolean NOT NULL DEFAULT false,
    pushed_at  timestamptz,                  -- 飞书投影水位(NULL=待推)
    created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE catalog.brand_err_hits ADD COLUMN IF NOT EXISTS src_store text;

-- 占用台账(分配 A1,docs/allocation_plan.md §五):品牌与产品的排他归属。
-- **占用是决策不是观测**:只有「分配」和「释放」两个显式动作能改它,
-- 在线快照怎么抖都不影响(店铺暂停、商品下架、从没上架成功,占用都不动)。
-- 排他性由**部分唯一索引**保证,不靠代码自觉——并发分配时后到的那条直接
-- 撞索引失败,调用方顺延次优店(与 UPC 池同款事务纪律)。
-- released 行永久保留:它是"这个品牌当初属于谁、什么时候为什么放出来"的
-- 唯一答案,删了就再也回答不了。
CREATE TABLE IF NOT EXISTS catalog.claims (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind       text NOT NULL,              -- brand / product
    claim_key  text NOT NULL,              -- brand=services/brand_key 归一键;product=ASIN
    store      text NOT NULL,
    status     text NOT NULL DEFAULT 'active',   -- active / released
    -- 决策时快照(2026-08-15):映射表是活表、重采会把 approved 翻 pending,
    -- 不快照就回答不了"当初按什么把它分给这家店的"
    walmart_pt text, pt_source text, audit_version text,
    source     text NOT NULL,              -- 落它的工作流(alloc_backfill / allocate)
    note       text,
    claimed_at timestamptz NOT NULL DEFAULT now(),
    released_at timestamptz,
    released_reason text
);
-- 一个品牌/一个 ASIN 全局只能有一条 active
CREATE UNIQUE INDEX IF NOT EXISTS claims_active_uniq
    ON catalog.claims (kind, claim_key) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS claims_store_idx
    ON catalog.claims (store) WHERE status = 'active';
-- 历史归属索引(2026-08-30 补,风险追溯 services/risk_trace ④号证据源):
-- ⚠ 上面两个索引**都是 `WHERE status='active'` 的局部索引**,查 released 行
-- 一条都用不上。而 released 行正是"这个品牌当初属于谁"的唯一答案,
-- 波及展开必须读它 —— 这条全量索引就是为读历史建的。
CREATE INDEX IF NOT EXISTS claims_key_all_idx ON catalog.claims (kind, claim_key);

-- 风险档案:人工/AI SELECT 查询入口。**不是拦截条件**(所有者口径
-- 2026-08-12:防呆=黑名单,按拉黑类别拦,不按删除史拦——因产品问题删过
-- 的重上是正常经营);list_new 仅消费 unexplained_missing 做报警(不拦截)。
-- 2026-08-11 sku≠asin 定稿后身份键 = coalesce(asin, sku)(按产品聚合,
-- 订货号原文聚合会把同一产品拆散)。列名 sku→asin 属列改名,
-- PG 的 REPLACE 不允许,须 DROP 重建(幂等:每次 db_init 重建同一定义)。
DROP VIEW IF EXISTS catalog.product_risk;
CREATE VIEW catalog.product_risk AS
  SELECT coalesce(asin, sku) AS asin,
         count(*) FILTER (WHERE event = 'item_appeared')         AS listed_times,
         count(*) FILTER (WHERE event IN
             ('list_submitted', 'match_submitted'))              AS submit_times,
         count(*) FILTER (WHERE event = 'delete_submitted')      AS delete_times,
         count(*) FILTER (WHERE event = 'retire_submitted')      AS retire_times,
         count(*) FILTER (WHERE event = 'item_missing')          AS missing_times,
         count(*) FILTER (WHERE event = 'delete_not_effective')  AS delete_not_effective_times,
         -- 不明原因消失:从目录消失过、且我们从没提交过删/停 = 疑似平台强制
         -- 下架。所有者口径 2026-08-12:list_new 只提示不拦截(积累观察后再定)
         (count(*) FILTER (WHERE event = 'item_missing') > 0
          AND count(*) FILTER (WHERE event IN
              ('delete_submitted', 'retire_submitted')) = 0) AS unexplained_missing,
         max(occurred_at) FILTER (WHERE event IN
             ('delete_submitted', 'retire_submitted', 'item_missing')) AS last_removed_at,
         -- 改码维度(2026-09-02,SKU 改造批次 3 地基):所有者要能答"这个 ASIN 在
         -- 这家店用过哪些码、为什么换"。身份键已是 coalesce(asin, sku),新旧码经
         -- 登记簿都解析到同一个 ASIN,所以改码天然落在同一条时间线上。不加这两列,
         -- sku_replaced 就是"写了没人看"——与 2026-08-14 audit_passed/audit_rejected
         -- 零读者是同一个坑(教训写在下面那段注释里)。
         -- ⚠ 一次改码在同一 ASIN 上留**两条** sku_replaced:旧码一条(sku_codec.abandon
         --   带 replaced_by 时记)、新码一条(settle_replacement 给新码的出生事件)。
         count(*) FILTER (WHERE event = 'sku_replaced')          AS sku_replaced_times,
         max(occurred_at) FILTER (WHERE event = 'sku_replaced')  AS last_sku_replaced_at,
         -- 审核维度(2026-08-14 接消费端):在此之前 audit_passed/audit_rejected
         -- **零读者** —— 全库 119 万条事件写了没人看,而"审核拒了但还在架"
         -- 这类跨域问题却要靠 JOIN 两张表现拼。病历的价值本就是把审核结论、
         -- 上架动作、平台观测串在**一条时间线**上,这几列就是兑现它。
         count(*) FILTER (WHERE event = 'audit_passed')          AS audit_pass_times,
         count(*) FILTER (WHERE event = 'audit_rejected')        AS audit_reject_times,
         max(occurred_at) FILTER (WHERE event = 'audit_passed')  AS last_passed_at,
         max(occurred_at) FILTER (WHERE event = 'audit_rejected') AS last_rejected_at,
         -- 上架时点:与上面两个比大小就能答"审核在上架之前还是之后"
         max(occurred_at) FILTER (WHERE event IN
             ('item_appeared', 'list_submitted', 'match_submitted')) AS last_listed_at,
         max(occurred_at) AS last_event_at
  FROM catalog.product_events GROUP BY 1;

-- 店铺维度风险档案:"这个产品在哪些店被删过几次"(2026-08-11 所有者要求
-- 能答)。store 为空的平台级/部分历史导入事件挂不到店,只出现在全局视图。
CREATE OR REPLACE VIEW catalog.product_risk_store AS
  SELECT coalesce(asin, sku) AS asin, store,
         count(*) FILTER (WHERE event = 'item_appeared')         AS listed_times,
         count(*) FILTER (WHERE event IN
             ('list_submitted', 'match_submitted'))              AS submit_times,
         count(*) FILTER (WHERE event = 'delete_submitted')      AS delete_times,
         count(*) FILTER (WHERE event = 'retire_submitted')      AS retire_times,
         count(*) FILTER (WHERE event = 'item_missing')          AS missing_times,
         count(*) FILTER (WHERE event = 'delete_not_effective')  AS delete_not_effective_times,
         (count(*) FILTER (WHERE event = 'item_missing') > 0
          AND count(*) FILTER (WHERE event IN
              ('delete_submitted', 'retire_submitted')) = 0) AS unexplained_missing,
         max(occurred_at) FILTER (WHERE event IN
             ('delete_submitted', 'retire_submitted', 'item_missing')) AS last_removed_at,
         max(occurred_at) AS last_event_at
  FROM catalog.product_events WHERE store IS NOT NULL GROUP BY 1, 2;

-- status_changed 的读侧(此前只写不读):平台状态迁移平铺成列,官方下架
-- 原因不必再拆 jsonb。查"谁被平台下架、为什么":WHERE new_status <> 'PUBLISHED'
CREATE OR REPLACE VIEW catalog.status_changes AS
  SELECT store, coalesce(asin, sku) AS asin, sku,
         detail->>'old' AS old_status, detail->>'new' AS new_status,
         detail->'reasons' AS reasons, occurred_at
  FROM catalog.product_events WHERE event = 'status_changed';

-- 审核结论 × 上架现状的冲突面(2026-08-14 所有者要求:"病历里一眼看到
-- 审核结论",让「审核拒了但还在架」「刚上架就被拒」一条 SQL 出来)。
--
-- 为什么不能只看 product_risk:审核事件的 store 是 **NULL**(审核不分店铺,
-- 一个 ASIN 一个结论),所以它们进得了全局 product_risk,却进不了
-- product_risk_store(那个视图 WHERE store IS NOT NULL)。要回答"哪个店里
-- 哪些产品拒了还挂着",必须拿全局审核结论去 JOIN 店铺维度的现状表。
--
-- ⚠ 本视图**不依赖 product_risk**,时间线自己就地聚合。理由是 db_init 幂等:
-- product_risk 是 DROP+CREATE(列改名的历史遗留),而 PG 不允许 DROP 一个
-- 还有依赖者的视图 —— 依赖它就等于给 db_init 埋一个"第二次跑就报错"的雷。
--
-- 两个标志的口径差别(**别混用**):
--   rejected_still_listed  = 当前结论是 reject 且商品此刻在架。看的是**现状**,
--                            problem_scan 就按这个建"删除"建议。
--   rejected_after_listing = 最近一次判拒发生在最近一次上架**之后**。看的是
--                            **时序**:先上了架、后来才被判拒 ⇒ 上架时的闸没拦住
--                            (或当时还没审)。这类是审核链本身的漏拦线索,
--                            与"该不该下架"是两个问题。
-- ⚠ 本视图 2026-08-14 重写过一次(首版查询挂死,生产实遇)。首版的两个错:
--   ① LATERAL 对 walmart_items 的**每一行**扫一遍 product_events —— 关联条件
--      写成 `coalesce(ev.asin, ev.sku) = ...`,而当时表上只有裸 sku 的索引,
--      表达式匹配不上 ⇒ 每行一次几百万行全表扫描。已补表达式索引
--      product_events_identity_idx(见上),表达式与这里**逐字一致**才生效。
--   ② 外层 WHERE 里写了 `... OR e.last_rejected_at IS NOT NULL`,OR 引用了
--      LATERAL 的产出 ⇒ PG 必须先为每一行算完 LATERAL 才能过滤,一行都剪不掉。
-- 现在先用 CTE 把基集缩到"在架 且 当前判拒"(小),再去碰事件表。
-- 顺带一个语义收紧:只看**当前**结论是 reject 的。曾经拒过、现在已经过了的
-- 不是冲突(那是审核改判,正常),首版把它们捞进来既慢又答非所问。
DROP VIEW IF EXISTS catalog.audit_listing_conflicts;
CREATE VIEW catalog.audit_listing_conflicts AS
  WITH live_rejected AS (
      SELECT w.store, w.sku, w.published_status, w.last_seen_at,
             p.asin, p.audit_status, p.audit_reason, p.audited_at, p.audit_version
      FROM catalog.walmart_items w
      -- 身份键收口(2026-09-02 批次 0a):SKU 不再恒等 ASIN,amz 行的身份在登记簿。
      -- 保留 source_type='amz':match 行的 source_key 是 GTIN,拿它去撞 products.asin
      -- 是语义更弱的写法。存量下 amz 行 source_key = sku、未登记/非 amz 行回落
      -- w.sku ⇒ 逐行同集合。
      LEFT JOIN catalog.listing_sources ls
             ON ls.store = w.store AND ls.sku = w.sku AND ls.source_type = 'amz'
      JOIN catalog.products p ON p.asin = coalesce(ls.source_key, w.sku)
                            AND p.marketplace = 'US'
      WHERE w.missing_since IS NULL            -- 目录里还见得到(最近一轮全量扫描)
        AND w.published_status = 'PUBLISHED'   -- 且真的在卖。2026-09-07 所有者定:
                                               --   已被沃尔玛下架的不算「仍在架」——
                                               --   那是问题扫描链的事(一律删除),审核链
                                               --   再建议一次只会拼出「审核:… | 问题:…」
                                               --   两条互相矛盾的理由(实见 B0FHPSYT8N)
        AND p.audit_status = 'rejected'
  )
  SELECT lr.store, lr.sku, lr.asin,
         lr.published_status, lr.last_seen_at,
         lr.audit_status, lr.audit_reason, lr.audited_at, lr.audit_version,
         e.last_rejected_at, e.last_passed_at, e.last_listed_at,
         coalesce(e.audit_reject_times, 0)              AS audit_reject_times,
         true                                           AS rejected_still_listed,
         (e.last_rejected_at IS NOT NULL
          AND e.last_listed_at IS NOT NULL
          AND e.last_rejected_at > e.last_listed_at)    AS rejected_after_listing
  FROM live_rejected lr
  LEFT JOIN LATERAL (
      SELECT max(occurred_at) FILTER (WHERE event = 'audit_rejected') AS last_rejected_at,
             max(occurred_at) FILTER (WHERE event = 'audit_passed')   AS last_passed_at,
             max(occurred_at) FILTER (WHERE event IN
                 ('item_appeared', 'list_submitted', 'match_submitted')) AS last_listed_at,
             count(*) FILTER (WHERE event = 'audit_rejected')         AS audit_reject_times
      FROM catalog.product_events ev
      WHERE coalesce(ev.asin, ev.sku) = lr.asin   -- 与身份键索引逐字一致
  ) e ON true;

-- *_feed_failed 的读侧(此前只写不读):五类 feed 的逐 SKU 失败回执,
-- kind ∈ delete/retire/maintenance/match/list
CREATE OR REPLACE VIEW catalog.feed_failures AS
  SELECT store, coalesce(asin, sku) AS asin, sku,
         split_part(event, '_feed_', 1) AS kind,
         source, error_code, detail, occurred_at
  FROM catalog.product_events WHERE event LIKE '%_feed_failed';

-- ── listing:上架域 ────────────────────────────────────────────────────────

-- SKU_LOCKED 自愈链状态(sku_locked_heal 工作流;旧 retire_and_relist 等价物)。
-- 旧实证:ERR_EXT_DATA_0101211 = SKU 绑死旧 UPC,不先 RETIRE 换 UPC 重发也失败;
-- 链路 = RETIRE_ITEM → 24h 冷却 → 清列 → list_new 当新行领新 UPC 重上。
-- 状态权威在库(先落库再清列),飞书列只是展示。status:pending(冷却中)/
-- cleared(已清列重上)/ failed(RETIRE 回执失败,人工处置)
CREATE TABLE IF NOT EXISTS listing.retire_cooldown (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    store      text NOT NULL,
    sku        text NOT NULL,
    feed_id    text NOT NULL,           -- RETIRE_ITEM 的 feed
    retired_at timestamptz NOT NULL DEFAULT now(),
    status     text NOT NULL DEFAULT 'pending',
    cleared_at timestamptz
);
-- 同 (店铺,SKU) 只允许一条在途冷却,防重复退役
CREATE UNIQUE INDEX IF NOT EXISTS retire_cooldown_open_uk
    ON listing.retire_cooldown (store, sku) WHERE status = 'pending';

-- 改码过程台账(2026-09-02,SKU 改造批次 3;写侧是 workflows/sku_migrate.py)。
-- **分工写死**:身份权威在 catalog.listing_sources(replaces / replaced_by /
-- abandoned_at),本表只是 sku_migrate 的**过程账** —— feed_id、提交时刻、失败原因、
-- 重跑幂等键、飞书同步态,这四样都不属于一张被十几个消费方 JOIN 的身份表。
-- 两者的状态迁移必须在**同一事务**里完成(与 listing.retire_cooldown 之于
-- catalog.upc_pool 同款分工,见上面那张表)。
-- 状态(2026-09-07 起五个):pending(已落库,可能已发 feed)→ confirmed(catalog_sync 观测到"新码在架
-- 且旧码缺席")/ rolled_back(回执失败或观测反证)/ stalled(超期判不准,点名人工)/
-- double(**同店双挂**:新码与旧码同时在架。2026-09-07 所有者定稿,原话「双挂的就让
-- 他继续挂着,等到我其他的处理完了,我再回头处理他,中途不重复提交这种双挂的就可以」——
-- 它**不进节奏闸的 open**(后续改码照发)、**不许再开第二条台账**,但每轮仍参与定案:
-- 所有者回头把旧码删掉、catalog_sync 记了缺席,下一轮自动转 confirmed。**不是终态**,
-- 不写 settled_at;身份层 catalog.listing_sources 一个字不动。见 docs/sku_plan.md §9.14)。
-- sheet_synced_at:**2026-09-06 起不再使用**——改码不回写上架表(所有者定稿:
-- 「我们批量修改在线产品的 sku 无需回填上架表行,上架表我经常会清理,我们的 sku
-- 和对应的来源码已经填写到在线产品表格中了。上架表中的 sku 列由上架的填写即可。」)。
-- 身份映射的出口是 catalog.listing_sources + 在线产品总表「来源码」列;上架表 SKU 列
-- 只由上架链写。列**保留只为不动存量库**(不 DROP、不 ALTER),新行**恒 NULL**。
CREATE TABLE IF NOT EXISTS listing.sku_migrations (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    store          text NOT NULL,
    old_sku        text NOT NULL,
    new_sku        text NOT NULL,
    source_type    text NOT NULL,
    source_key     text,
    feed_type      text NOT NULL,    -- MP_MAINTENANCE(形态 A)/ MP_ITEM(形态 B)
    feed_id        text,             -- 提交成功后落;NULL = 还没发出去
    status         text NOT NULL DEFAULT 'pending',  -- pending/confirmed/rolled_back/
                                     -- stalled/double(double = 同店双挂,2026-09-07
                                     -- 所有者定稿,见下面的状态说明与 sku_plan §9.14)
    submitted_at   timestamptz,
    settled_at     timestamptz,
    sheet_synced_at timestamptz,     -- 2026-09-06 起不再使用,恒 NULL(见上面头注)
    error          text,
    detail         jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at     timestamptz NOT NULL DEFAULT now()
);
-- 同 (店, 旧码) 只允许一条在途改码:崩溃重入的防重键(先落库再调接口)。
-- ⚠ 2026-09-07 起本索引**不再覆盖 double 行**(它们的 status 已不是 pending):
-- 双挂行的"不许开第二条台账"改由候选判据「无未了结改码台账」(含 'double')把关,
-- 见 workflows/sku_migrate._CONDS 与 docs/sku_plan.md §9.14。
CREATE UNIQUE INDEX IF NOT EXISTS sku_migrations_open_uidx
    ON listing.sku_migrations (store, old_sku) WHERE status = 'pending';
-- 新码全表唯一:一个不透明码这辈子只允许被用来替换一次
CREATE UNIQUE INDEX IF NOT EXISTS sku_migrations_new_uidx
    ON listing.sku_migrations (new_sku);
CREATE INDEX IF NOT EXISTS sku_migrations_status_idx
    ON listing.sku_migrations (status, created_at);

-- ── 退役清理(2026-08-12 所有者批准:确认无用即清;证据=全仓零代码引用)──
-- listing.tasks:上架状态权威在飞书上架表 + catalog.upc_pool + retire_cooldown,
--   从未经过此表。listing.upc_pool:在用的是 catalog.upc_pool,两者状态机定义
--   冲突,留着会误导(UPC 池已拍板不迁,有用号所有者手动写入)。
-- orders.order_center 视图:push 直连明细表,零读者(视图无数据,删除零风险)。
-- orders.orders:po 级旧表,由 order_lines 取代,DDL 注释本就写"待确认后删";
--   防手滑:仅确认为空表才删。
-- catalog.products 五死列:见 products 表注释。
DROP TABLE IF EXISTS listing.tasks;
DROP TABLE IF EXISTS listing.upc_pool;
DROP VIEW IF EXISTS orders.order_center;
DO $$
BEGIN
  -- 嵌套 IF 是幂等的关键:PL/pgSQL 逐语句惰性计划,表已删时外层判空跳过,
  -- 内层的表引用永不进计划;平铺 AND 会在计划期解析表名——首跑删表成功、
  -- 重跑必炸 UndefinedTable(2026-08-13 生产实证,db_init 重跑被它卡死)
  IF to_regclass('orders.orders') IS NOT NULL THEN
    IF NOT EXISTS (SELECT 1 FROM orders.orders) THEN
      DROP TABLE orders.orders;
    END IF;
  END IF;
END $$;
ALTER TABLE catalog.products DROP COLUMN IF EXISTS assigned_upc;
ALTER TABLE catalog.products DROP COLUMN IF EXISTS listing_attrs;
ALTER TABLE catalog.products DROP COLUMN IF EXISTS last_feed_id;
ALTER TABLE catalog.products DROP COLUMN IF EXISTS store;
ALTER TABLE catalog.products DROP COLUMN IF EXISTS owner;

-- ── orders:订单域(行级统一建模,2026-08-06 v3 定稿)──────────────────────────
--   order_line_id = 'ol_' + sha256(po_id + \x1f + sku)[:24]
-- 店铺不参与身份:PO 是沃尔玛发的、平台全局唯一;店铺名是我方标签,改名/换人
-- 会作废含店铺的哈希(订单中心v1 的半成品决策,已弃)。店铺存列只做归属过滤。
-- 用 SKU 而非行号做身份(v3,项目所有者定稿):同一 PO 内同一 SKU 必合并为一行,
-- (PO,SKU) 与 (PO,行号) 同样唯一;绩效报表只给 PO+SKU 不给行号,SKU 身份使绩效
-- 事件可直接建键(订单不在库也成立)。行号存列做展示/对账。
-- 生成函数唯一出处 services/order_lines.py。

-- 一次性守卫:v2 形态(UNIQUE (po_id, line_number),行号参与哈希)→ 重建为 v3。
-- 订单/售后/对账数据窗口重拉即回(45d/90d/账期快照);perf_events 逐周期历史
-- 不可重拉,故保表不删,仅置空旧哈希的 order_line_id,由 backfill 按 v3 重算
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.constraint_column_usage
             WHERE table_schema = 'orders' AND table_name = 'order_lines'
               AND constraint_name = 'order_lines_po_id_line_number_key') THEN
    DROP VIEW IF EXISTS orders.perf_event_spans, orders.settlement_by_line;
    DROP TABLE IF EXISTS orders.order_lines, orders.return_lines,
                         orders.settlement_lines;
    UPDATE orders.perf_events SET order_line_id = NULL;
  END IF;
END $$;

CREATE TABLE IF NOT EXISTS orders.order_lines (   -- 销售明细(订单域锚点表)
    order_line_id  text PRIMARY KEY,
    store          text NOT NULL,
    po_id          text NOT NULL,      -- purchaseOrderId
    line_number    text NOT NULL,      -- 官方行号,text 存(与哈希输入一致)
    customer_order_id text,
    sku            text,
    product_name   text,
    qty            integer,
    sale_status    text,               -- Created/Acknowledged/Shipped/Delivered/Cancelled
    status_date    timestamptz,
    order_date     timestamptz,
    est_ship_date  timestamptz,        -- 已发货订单回退取 trackingInfo.shipDateTime(实证)
    est_delivery_date timestamptz,     -- 回退取 fulfillment.pickUpDateTime(实证)
    product_amount numeric,
    shipping_amount numeric,
    cancel_reason  text,
    refund_amount  numeric,
    refund_comments text,
    carrier        text,
    tracking_no    text,
    tracking_url   text,
    ship_name      text, phone text, address1 text, address2 text,
    city text, state text, postal_code text, country text,
    -- 审核结论(order_audit 工作流写;判定链明细进 audit_detail)
    audit_status   text,               -- 通过/拒绝/钓鱼/待人工
    audit_detail   jsonb,
    audited_at     timestamptz,
    raw            jsonb,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (po_id, sku)                -- 真正的身份锚点(PO 全局唯一,店铺/行号不参与)
);
CREATE INDEX IF NOT EXISTS order_lines_store_idx ON orders.order_lines (store);
CREATE INDEX IF NOT EXISTS order_lines_po_idx    ON orders.order_lines (po_id);
CREATE INDEX IF NOT EXISTS order_lines_sku_idx   ON orders.order_lines (sku);
CREATE INDEX IF NOT EXISTS order_lines_date_idx  ON orders.order_lines (store, order_date DESC);
CREATE INDEX IF NOT EXISTS order_lines_audit_idx ON orders.order_lines (audit_status);
-- 行的来源(2026-08-15):NULL/空 = order_sync 从 Walmart API 拉的完整行;
-- '历史数据' = order_history_import 从旧汇总表导入的**残缺行**(只有下单时间/
-- 店铺/PO/SKU/品名/数量/金额,无物流地址、无 raw、销售状态一律填 Delivered)。
-- 两个消费方按它区分:order_center_push 不把历史行推去飞书(运营看到的会是
-- 一批半截行)。⚠ 本列在 _ORDER_LINE_COLS 里,order_sync 覆盖同一行时会把它
-- 写回 NULL —— 那正是想要的:API 拉到真行之后它就不再是历史行,自动回到推送流。
ALTER TABLE orders.order_lines ADD COLUMN IF NOT EXISTS source text;
CREATE INDEX IF NOT EXISTS order_lines_source_idx ON orders.order_lines (source)
    WHERE source IS NOT NULL;

-- 源头 ASIN(A1.5,2026-08-15):分配引擎要"这个产品/这个品牌在全公司卖得
-- 怎么样",而 order_lines 只有沃尔玛侧的订货号 sku。没有这一列,产品分的
-- 销量信号只能退到最粗的"大类基线"那一级。
-- 由 `order_asin_normalize` 补填,规则走 services/sku_asin 唯一出处;
-- **提不出的留 NULL**(所有者 2026-08-15:少量拿不到没关系),消费方按
-- `asin IS NOT NULL` 过滤,**绝不拿 sku 原文当 asin 用**——三段式与纯数字
-- 两种形态直连采集库会永远查空。
ALTER TABLE orders.order_lines ADD COLUMN IF NOT EXISTS asin text;
CREATE INDEX IF NOT EXISTS order_lines_asin_idx ON orders.order_lines (asin)
    WHERE asin IS NOT NULL;

-- 下单时间定稿状态(2026-09-02 事故后,所有者定稿"下单时间不应该被修改"):
-- 沃尔玛 GET /v3/orders 的 orderDate **单次读取不可信**(偶发给出别的订单的
-- 时间、甚至未来日期;本仓从解析到 upsert 全程按名取值,不存在串位通道),
-- 拉取这一步改为"观测→定稿"两段:首见只写候选,**连续两轮一致才定稿**,定稿后
-- 锁死不再改。语义唯一出处 services/order_lines._ORDER_DATE_GUARD / _ORDER_DATE_STATE_SQL。
--   order_date_seen       最近一轮拉取观测到的 orderDate(定稿判据的对照值)
--   order_date_confirmed  连续两轮观测一致后置 true;此后 order_date 写一次不再动
--   order_meta            首见时的订单级信封摘要(orderDate 原值 / customerOrderId /
--                         预计发货送达 / 各行状态时间),事故取证用;只在插入时写
ALTER TABLE orders.order_lines ADD COLUMN IF NOT EXISTS order_date_seen timestamptz;
ALTER TABLE orders.order_lines ADD COLUMN IF NOT EXISTS order_date_confirmed boolean NOT NULL DEFAULT false;
ALTER TABLE orders.order_lines ADD COLUMN IF NOT EXISTS order_meta jsonb;
--   order_date_streak     已定稿后,连续多少轮观测到**同一个**与定稿值不同的值
--                         (探针 3 实证:沃尔玛每轮约 2% 的订单回错,错值不粘、下轮就变;
--                         若同一异值连续三轮不变,几乎可断定是定稿值错了)。到 3 即在
--                         order_sync 摘要首行报「疑错」并给出修复命令;定稿值本身不动
ALTER TABLE orders.order_lines ADD COLUMN IF NOT EXISTS order_date_streak smallint NOT NULL DEFAULT 0;
--   order_date_source     定稿依据:'detail' = 详情接口 GET /v3/orders/{po} 给的
--                         (探针 4 实证可信,定稿即锁死);'list' = 只靠列表连续两轮
--                         一致定稿(详情当时不可用),之后详情给出不同值可改判为详情值
ALTER TABLE orders.order_lines ADD COLUMN IF NOT EXISTS order_date_source text;

-- 订单双算体检的**唯一判据**(2026-09-02,SKU 改造批次 3 地基)。
-- orders.order_lines 的主键是 order_line_id = sha256(PO + SKU),唯一约束是
-- (po_id, sku):改码之后,若沃尔玛对**改码之前的 PO** 返回新码,那一行会被当成
-- 新行插入而旧行不删 ⇒ 同一笔销售算两次(销量、产品分、日报、对账全受影响),
-- **而且不报错**。官方没有一个字说改码后旧 PO 会返回哪个码,所以只能用体检兜住。
-- 口径取 count(DISTINCT order_line_id) 而不是 count(*):要问的正是"同一个 PO 行
-- 底下有几个不同的行 id"。
-- **谁都不许再写一遍这段 GROUP BY/HAVING**:services/order_lines.duplicate_po_lines、
-- catalog_health、手工 psql 全部读本视图(判据只有一处出生)。窗口不在这里 ——
-- 由消费方自己加 `WHERE first_order_date > …`。
CREATE OR REPLACE VIEW orders.v_order_line_dupes AS
  SELECT store, po_id, line_number,
         count(DISTINCT order_line_id)   AS n,
         array_agg(sku ORDER BY sku)     AS skus,
         min(order_date)                 AS first_order_date
  FROM orders.order_lines
  WHERE line_number IS NOT NULL
  GROUP BY store, po_id, line_number
  HAVING count(DISTINCT order_line_id) > 1;

CREATE TABLE IF NOT EXISTS orders.return_lines (  -- 售后单行(一条 returnOrderLine 一行)
    return_order_id text NOT NULL,     -- RMA 号
    order_line_id   text NOT NULL,
    store text NOT NULL, po_id text NOT NULL, line_number text NOT NULL,
    customer_order_id text,
    sku            text,
    return_status  text,               -- INITIATED/DELIVERED/CLOSED…(行级,实证不在顶层)
    refund_status  text,               -- NOT_REFUNDED/REFUNDED
    return_method  text,               -- SHIPPED_TO_RETURN_CENTER/KEEP_ITEM…
    refund_mode    text,               -- FIRST_SCAN/POST_DELIVERY(订单级)
    is_keep_it     boolean,
    refund_total   numeric,            -- 订单级总退款金额
    return_reason  text,
    return_comment text,
    return_by      timestamptz,
    return_created timestamptz,
    last_modified  timestamptz,
    customer_name  text,
    customer_email text,
    qty integer, refunded_qty integer,
    carrier text, tracking_no text,    -- 实证在 returnLineGroups[].labels[].carrierInfoList[]
    raw jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (return_order_id, order_line_id)   -- 同行可多次售后,同 RMA 可多行
);
CREATE INDEX IF NOT EXISTS return_lines_line_idx ON orders.return_lines (order_line_id);

CREATE TABLE IF NOT EXISTS orders.perf_events (   -- 绩效问题订单(逐周期累积)
    store    text NOT NULL,
    po_id    text NOT NULL,
    metric   text NOT NULL,            -- otd/vtr/cancellations/returns/negativeFeedback/refunds/itemNotReceived/srr
    period   text NOT NULL,            -- 报表统计周期(数据日期);同一违规多周期出现=多行,影响范围按周期查
    order_line_id text,                -- 带 SKU 的事件写入时直接按 PO+SKU 建键(v3);
                                       -- 无 SKU 的老版报表行 NULL,单行订单可回填
    sku      text,
    accountable boolean,               -- 计入绩效
    status   text,                     -- 违规/达标
    detail   jsonb,                    -- 报表原始行
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (po_id, metric, period)    -- PO 全局唯一,店铺只做归属
);
-- 报表 sheet 名 = 沃尔玛的缺陷桶(No carrier scan / Out of stock…),**是原因本身**,
-- 不在行里、只在 sheet 标题上;2026-09-03 前解析完就丢,于是「问题描述」只能拍平
-- 整行 ⇒ 与「明细」一字不差。留下来供 services/perf_reason 归因(加列后须 db_init)
ALTER TABLE orders.perf_events ADD COLUMN IF NOT EXISTS sub_category text;
CREATE INDEX IF NOT EXISTS perf_events_store_idx ON orders.perf_events (store, metric, period);
CREATE INDEX IF NOT EXISTS perf_events_line_idx ON orders.perf_events (order_line_id);
-- 口径:当期状态取 period 最新一行;历史累计 COUNT(DISTINCT (po_id,metric))
--(2026-08-26 所有者定稿:一单只属一店、PO 全局唯一,store 不进去重键)

-- 影响范围视图:每条违规的存续区间。still_active = 该违规出现在此(店铺,指标)
-- 最近一次报表周期中,即"仍在拖当前绩效分";消失即代表滚出官方统计窗口——
-- 各指标窗口长短官方未一一公开,以报表自身是否还包含该单为准,不自行推算窗口
CREATE OR REPLACE VIEW orders.perf_event_spans AS
  SELECT e.store, e.po_id, e.metric,
         min(e.order_line_id) AS order_line_id,
         min(e.period)  AS first_period,
         max(e.period)  AS last_period,
         count(*)       AS periods_seen,
         bool_or(e.accountable) AS ever_accountable,
         (max(e.period) = m.latest_period) AS still_active
  FROM orders.perf_events e
  JOIN (SELECT store, metric, max(period) AS latest_period
        FROM orders.perf_events GROUP BY store, metric) m
    USING (store, metric)
  GROUP BY e.store, e.po_id, e.metric, m.latest_period;

CREATE TABLE IF NOT EXISTS orders.settlement_lines (  -- 对账明细(行级×账期聚合)
    order_line_id text NOT NULL,
    period        text NOT NULL,       -- 账期 MMDDYYYY
    store text NOT NULL, po_id text NOT NULL, line_number text NOT NULL,
    net_amount     numeric,            -- 该账期该行全部类型金额合计(round6 吸浮点误差)
    gross_amount   numeric,            -- 各行 |Amount| 之和:区分"净0=全额退款"与"净0=无金额"
    product_amount numeric,            -- Amount Type = 'Product Price'
    commission_amount numeric,         -- Amount Type = 'Commission on Product'(负值)
    commission_rate numeric, original_commission numeric, commission_saving numeric,
    incentive     text,
    settle_date   date,
    raw           jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (order_line_id, period)
);
CREATE INDEX IF NOT EXISTS settlement_lines_store_idx ON orders.settlement_lines (store, period);

-- 跨账期合并视图:入账状态由净额+交易额判定(订单中心v1 实证规则:
-- net>0 已入账;net<0 已冲销;net=0 且 gross>0 已退款(Sale/Refund 相消);其余待入账)
CREATE OR REPLACE VIEW orders.settlement_by_line AS
  SELECT order_line_id,
         min(store) AS store, min(po_id) AS po_id, min(line_number) AS line_number,
         round(sum(net_amount), 6)     AS net_amount,
         round(sum(gross_amount), 6)   AS gross_amount,
         round(sum(product_amount), 6) AS product_amount,
         round(sum(commission_amount), 6) AS commission_amount,
         count(*)          AS periods,
         max(settle_date)  AS last_settle_date,
         CASE WHEN sum(net_amount) > 0 THEN '已入账'
              WHEN sum(net_amount) < 0 THEN '已冲销'
              WHEN sum(gross_amount) > 0 THEN '已退款'
              ELSE '待入账' END AS settle_status
  FROM orders.settlement_lines GROUP BY order_line_id;

-- (orders.order_center 主视图与 po 级旧表 orders.orders 已于 2026-08-12 退役,
--  见「退役清理」节——push 直连三张明细表 + 两个在用视图,主视图零读者)

-- ── ops:运行域(状态与业务同库,可同事务修改)────────────────────────────

-- 跨进程限速事件(api/_client 稀缺桶专用,2026-08-12;判据 window≥600s 或
-- limit≤10:feeds.post.* / prices.put / reports.create/status/download / insights 等)。
-- 事件表=真滑动窗口(与进程内 deque 同构);插入时顺手清 2 天前旧行,自清理。
-- 高频大配额桶不落库(进程内窗口 + 429 退避足够)。PG 不可达时稀缺桶
-- fail hard 不降级(所有者拍板 2026-08-12,写操作永不自动兜底)。
CREATE TABLE IF NOT EXISTS ops.rate_events (
    client_id  text        NOT NULL,
    bucket     text        NOT NULL,
    called_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS rate_events_key_idx
    ON ops.rate_events (client_id, bucket, called_at);

CREATE TABLE IF NOT EXISTS ops.feishu_sync_state (
    -- 飞书投影同步状态:键 → record_id + 上次写入指纹(order_center_push)
    -- 日常同步零拉表:本地比指纹定位要写的行;状态缺失/写失败时全量拉表重建
    table_id    text NOT NULL,          -- 飞书 table_id;审核列指纹用派生键 <table_id>#audit
                                        -- (order_center.update_audit_columns,2026-09-07)
    row_key     text NOT NULL,          -- 行去重键(order_line_id / 唯一键 / perf_key)
    record_id   text NOT NULL,          -- 飞书行内部编号(更新按它定位)
    pushed_hash text,                   -- 上次写入飞书时的载荷指纹
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (table_id, row_key)
);

CREATE TABLE IF NOT EXISTS ops.runs (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workflow    text NOT NULL,
    params      jsonb,
    started_at  timestamptz NOT NULL,
    finished_at timestamptz,
    status      text NOT NULL,      -- running / success / failed
    summary     text,               -- run() 返回的结果摘要
    operator    text                -- launchd / manual / web / mcp
);

CREATE TABLE IF NOT EXISTS ops.feed_log (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    workflow    text NOT NULL,
    store       text NOT NULL,
    feed_type   text NOT NULL,      -- DELETE_ITEM / MP_MAINTENANCE / MP_ITEM ...
    payload_key text NOT NULL,      -- 内容指纹(如 SKU 集合哈希),防重复提交
    feed_id     text,               -- 提交成功后回填
    status      text NOT NULL,      -- pending / submitted / done / failed
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS feed_log_dedupe_uidx ON ops.feed_log (feed_type, store, payload_key);
-- pending 对账(所有者 2026-09-25 批):POST 结局不确定的行,feed_poll 每轮只读反查,
-- 查到收编、到期查不到落 failed「提交未确认」,**不自动补交**(services/feed_track.reconcile_pending)。
--   item_count      本片条数(反查按沃尔玛列表的 itemsReceived 精确匹配)
--   skus            本片 SKU 列表(候选 feed 的明细 SKU 集合必须与它完全一致才收编;收编后补落 feed_items)
--   post_started_at 请求真正发出前落的时刻;pending 行上为空 = 确定没发出
--   recon_count     反查过几次(收口依据里要报)
--   close_basis     落 failed 的依据(请求没发出 / 沃尔玛拒收 HTTP 码 / 提交未确认…),重占时清空
-- 存量行这几格为 NULL(09-25 之前 claim 的,不回填;对账器按"无法反查"处理)
ALTER TABLE ops.feed_log ADD COLUMN IF NOT EXISTS item_count integer;
ALTER TABLE ops.feed_log ADD COLUMN IF NOT EXISTS skus text[];
ALTER TABLE ops.feed_log ADD COLUMN IF NOT EXISTS post_started_at timestamptz;
ALTER TABLE ops.feed_log ADD COLUMN IF NOT EXISTS recon_count integer NOT NULL DEFAULT 0;
ALTER TABLE ops.feed_log ADD COLUMN IF NOT EXISTS close_basis text;
-- 在途口径(services/feed_track.IN_FLIGHT_SQL,2026-09-25)按 feed_id 反查 feed_log 是否已收口:
-- problem_scan / sku_migrate 每轮对成千上万行做 EXISTS,普通索引(非唯一:存量有无
-- feed_id 的 pending 行)
CREATE INDEX IF NOT EXISTS feed_log_feed_id_idx ON ops.feed_log (feed_id);

CREATE TABLE IF NOT EXISTS ops.feed_items (
    -- feed 的 SKU 级台账(所有 feed 操作共用):提交时落行,feed_poll 轮询落终态。
    -- SKU 级状态的权威在此,飞书各驱动表的"结果"列只是投影(2026-05-07 教训)
    feed_id     text NOT NULL,
    sku         text NOT NULL,
    workflow    text NOT NULL,
    store       text NOT NULL,
    feed_type   text NOT NULL,
    status      text NOT NULL,     -- submitted / success / failed / missing(汇总终态、明细里查无此 SKU)
                                   -- / overdue(到落定期限仍未处理完)/ unrecognized(到期时状态值不认识)
                                   -- / unreadable(到期后读不到明细);后三个 = 沃尔玛没给结论,不是失败
    error_code  text,
    error_desc  text,               -- 沃尔玛给的人话描述(+字段名):光有数字码
                                    -- 无法诊断(2026-08-09 首跑 DATA_ERROR 教训)
    submitted_at timestamptz NOT NULL DEFAULT now(),
    resolved_at  timestamptz,
    PRIMARY KEY (feed_id, sku)
);
ALTER TABLE ops.feed_items ADD COLUMN IF NOT EXISTS error_desc text;
-- 落定的事实依据(所有者 2026-09-25:每种结局都要有有事实依据的终态;feed 按 feedType
-- 落定期限收口,见 services/feed_track.FEED_DEADLINE_MINUTES)。首次落定即定稿,之后不改。
--   raw_status  沃尔玛原始 ingestionStatus(SUCCESS / DATA_ERROR / INPROGRESS / 不认识的原值);
--               明细里查无记「明细缺席」,读不到记归类(沃尔玛404 / 代理波动 / 店铺不可调用…)
--   settled_by  head = 汇总终态时落 / deadline = 到期强制落 / unreadable = 到期后读不到
--   存量行两列为 NULL(09-25 之前落定的,不回填)
ALTER TABLE ops.feed_items ADD COLUMN IF NOT EXISTS raw_status text;
ALTER TABLE ops.feed_items ADD COLUMN IF NOT EXISTS settled_by text;
-- 实际结果按提交时刻回看一周(services/feed_effect.LOOKBACK_DAYS),给它一条索引
CREATE INDEX IF NOT EXISTS feed_items_submitted_at_idx ON ops.feed_items (submitted_at);

-- feed 明细的**实际结果**(所有者 2026-09-25 定稿:feed 结果与实际结果分开)。
-- 一行 = 某个 feed 里某个 SKU 的一次判定,只有 生效 / 未生效,**判一次不回头改**。
-- 写入方唯一:services/feed_effect.judge(catalog_sync 刷新观测之后调)。只判过了落定
-- 期限的明细、用期限之后的观测;同一 (店, SKU, feedType) 之后又提交过的旧明细不判。
-- 不挂任何自动化:复核清单(feed 成功 ∧ 未生效)给人看,
-- `python cli.py feed_poll -p review=1`。
CREATE TABLE IF NOT EXISTS ops.feed_effects (
    feed_id     text NOT NULL,
    sku         text NOT NULL,
    store       text NOT NULL,
    feed_type   text NOT NULL,
    workflow    text NOT NULL,
    feed_status text NOT NULL,     -- 判定时的 feed 结果:success / missing / overdue /
                                   -- unrecognized / unreadable(failed 不判)
    effect      text NOT NULL,     -- effective(生效)/ not_effective(未生效)
    want        text,              -- 目标值(改价 / 改库存 / 改标题才有,取自处置建议行)
    observed    text,              -- 观测到的:现值 / 在架 / 缺席 / RETIRED
    observed_at timestamptz,       -- 那次观测的时刻(观测与实际可能错开,人看时对时刻)
    basis       text NOT NULL,     -- 判据(人话)
    judged_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (feed_id, sku)
);
CREATE INDEX IF NOT EXISTS feed_effects_review_idx
    ON ops.feed_effects (judged_at) WHERE effect = 'not_effective';

-- 采集推送批次台账(所有者定稿 2026-08-09)。**两条工作流共用一张表**:
-- product_refresh 的全量重推批次(`wm-refresh-*`)与 order_audit 的按邮编
-- 批次(`wm-audit-<邮编>-*`)。两边超时口径不同(1 小时 vs 20 分钟),
-- 所以**查在途必须按批次名前缀圈自己的**——不过滤的话,维护链的 check
-- 会拿 1 小时口径把订单审核那些还在跑的批次标成 timeout。
-- 推送前先落账,**确认推上去了(拿到 batch_id)才开始计时**;batch_id 必须
-- 当场记下:/api/batches/{id}/failures 只认 id 不认名字,漏记就再也查不出
-- "这个 ASIN 为什么没采到"。
-- 落定判据统一在 services/scrape_batches.is_settled(采集侧 2026-08-10 实测):
--     completed ⇔ tasks.open == 0 AND screenshots.open == 0   (failed 算终态)
CREATE TABLE IF NOT EXISTS ops.scrape_batches (
    batch_name  text PRIMARY KEY,
    batch_id    text,               -- 采集侧 ID(200 新建 / 409 既有,都记)
    asin_count  integer NOT NULL,
    status      text NOT NULL,      -- pushed / running / completed / failed / timeout
    done        integer, failed integer,   -- 采集侧 stats 快照
    submitted_at timestamptz NOT NULL DEFAULT now(),
    finished_at  timestamptz,
    note        text
);
CREATE INDEX IF NOT EXISTS scrape_batches_status_idx
    ON ops.scrape_batches (status, submitted_at DESC);

-- 订单审核的按邮编采集台账(order_audit 用;一个 (ASIN, 邮编) 一行)。
-- 存在的三个理由:
-- ① **先落 pending 再调接口**(CLAUDE.md 铁律)——旧系统完全没有防重记录,
--    提交/回填中途一断就丢,重启后没有 pending 可对账(legacy_survey 明列此洞);
-- ② **一批可以混不同 ASIN 的不同邮编**(采集侧 items[].zip_code 逐 ASIN 带),
--    只有**同一 ASIN 的多个邮编**必须拆批(tasks 是 UNIQUE(batch_id, asin),
--    同批会回 400 conflicting_zip_for_asin)。所以批次内一个 ASIN 只可能有
--    一个邮编,(batch_name, asin) 已唯一定位一个 (ASIN,邮编)——batch_name
--    因此既是取图的抓手(落盘 <批次名>/<asin>.png)也是排障的抓手。
--    取数与批次无关,只走 /api/export/incremental 按 scrape_params.zipcode 分组。
-- ③ 落定三层判据(见 workflows/order_audit._settle_ledger):快照真出现 → done;
--    批次已落定仍无快照 → 认账 failed 并去 /failures 拿真实原因;
--    兜底超时 20 分钟只打在批次已不在途的组合上(在途批次不判超时,
--    否则采集侧正干着我们又重推一遍 = 白烧一批配额)。
--    **批次 completed 不等于我们库里有数据**:中间隔着增量导出 + product_ingest
--    两跳,所以"这条到没到"只能看快照,批次状态只回答"还要不要等"。
CREATE TABLE IF NOT EXISTS ops.audit_scrape (
    asin        text NOT NULL,
    zip         text NOT NULL,      -- 5 位标准邮编
    batch_name  text,
    state       text NOT NULL,      -- pending / done / failed
    reason      text,
    requested_at timestamptz NOT NULL DEFAULT now(),   -- 最近一次推送
    settled_at  timestamptz,
    PRIMARY KEY (asin, zip)
);
-- error_type 单独成列(不埋在 reason 文本里):判定链要按它分流——
-- RETRYABLE 的换时段重采可能就好了;variant_offset / parse_error /
-- server_reject 这类重采多少次都一样,这个 ASIN 的数据**永远拿不到**,
-- 该给终局结论(建议拒绝)并且不再重推。靠 LIKE '%variant_offset%' 去猜
-- 文本迟早对不上,而对不上的后果是每轮为一个采不出来的 ASIN 白烧一次配额。
ALTER TABLE ops.audit_scrape ADD COLUMN IF NOT EXISTS error_type text;
CREATE INDEX IF NOT EXISTS audit_scrape_state_idx
    ON ops.audit_scrape (state, requested_at);
-- 重试窗口(所有者定稿 2026-08-10「可重试一天」):有快照但缺关键信息的组合
-- 会被反复重采,得有个头——first_requested_at 记这一轮重试**从什么时候开始**
-- (重推时不刷新),超一天仍拿不到可用数据就放弃,免得一个采不出来的 ASIN
-- 每小时白烧一次配额。**新需求会开新一轮**:上次推送已过期(超新鲜度窗口)
-- 说明不是同一轮死磕,窗口重置;上次请求已落定(done)再被请求也是新一轮
-- (2026-10-17 新鲜规则:同对来了新订单要重新采)。attempts 只作运维观察用。
ALTER TABLE ops.audit_scrape
    ADD COLUMN IF NOT EXISTS first_requested_at timestamptz;
ALTER TABLE ops.audit_scrape
    ADD COLUMN IF NOT EXISTS attempts integer NOT NULL DEFAULT 0;
UPDATE ops.audit_scrape SET first_requested_at = requested_at
    WHERE first_requested_at IS NULL;

-- 采集失败明细(product_refresh 批次落定时拉;与 feed_item_errors 同款思路:
-- **拉详情是标准动作**)。采集侧 /api/batches/{id}/failures 的落库形态:
-- 真失败(captcha/404/timeout/blocked)在这里,降级采集(outcome≠ok)在
-- snapshots.outcome —— 两者互补,前者"根本没采到",后者"采到了但不完整"。
CREATE TABLE IF NOT EXISTS ops.scrape_failures (
    batch_name  text NOT NULL,
    asin        text NOT NULL,
    status      text,
    error_type  text,               -- captcha / not_found / timeout / blocked …
    error_detail text,
    retry_count integer,
    occurred_at timestamptz,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (batch_name, asin)
);
CREATE INDEX IF NOT EXISTS scrape_failures_asin_idx
    ON ops.scrape_failures (asin, recorded_at DESC);
CREATE INDEX IF NOT EXISTS scrape_failures_type_idx
    ON ops.scrape_failures (error_type, recorded_at DESC);

-- 采集失败排行 + 顽固失败(连续多批采不到的 ASIN = 该下架或人工看的信号)
-- ⚠ **零程序读者是设计如此**(2026-08-14 盘点登记,防下次被判死):与
-- catalog.product_risk_store / status_changes / feed_failures、ops.v_feed_error_stats
-- 同性质——留给人工与 AI 排查用的聚合面,不是给代码 SELECT 的。
-- 判它死之前先连库:SELECT query, calls FROM pg_stat_statements
--   WHERE query ILIKE '%v_scrape_failure_stats%';  "代码不读" ≠ "没人 SELECT"。
CREATE OR REPLACE VIEW ops.v_scrape_failure_stats AS
  SELECT error_type,
         count(*) AS 次数, count(DISTINCT asin) AS 影响ASIN数,
         max(recorded_at) AS 最近, min(error_detail) AS 明细样本
  FROM ops.scrape_failures GROUP BY error_type ORDER BY count(*) DESC;

-- feed 报错明细:一条 ingestionError 一行。**拉详情是标准动作,不是排障时才做**
-- (所有者定稿 2026-08-09):报错是系统自我优化的燃料——哪个字段最常被拒、
-- 哪个 PT 最难过、改完有没有变好,全靠这张表聚合;只存一个错误码等于把线索扔了。
CREATE TABLE IF NOT EXISTS ops.feed_item_errors (
    feed_id     text NOT NULL,
    sku         text NOT NULL,
    seq         integer NOT NULL,   -- 同一 SKU 的第几条报错(沃尔玛一次可给十几条)
    error_type  text,               -- DATA_ERROR / SYSTEM_ERROR / TIMEOUT_ERROR
    code        text,
    field       text,               -- 出错字段名(聚合分析的主维度)
    description text,
    feed_type   text,
    store       text,
    workflow    text,
    occurred_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (feed_id, sku, seq)
);
CREATE INDEX IF NOT EXISTS feed_item_errors_field_idx
    ON ops.feed_item_errors (field, occurred_at DESC);
CREATE INDEX IF NOT EXISTS feed_item_errors_code_idx
    ON ops.feed_item_errors (code, occurred_at DESC);

-- 报错排行:改哪个字段收益最大,一眼可见
CREATE OR REPLACE VIEW ops.v_feed_error_stats AS
  SELECT feed_type, field, code,
         count(*)                      AS 次数,
         count(DISTINCT sku)           AS 影响SKU数,
         min(occurred_at)              AS 首次,
         max(occurred_at)              AS 最近,
         min(description)              AS 描述样本
  FROM ops.feed_item_errors
  GROUP BY feed_type, field, code
  ORDER BY count(*) DESC;
CREATE INDEX IF NOT EXISTS feed_items_store_sku_idx ON ops.feed_items (store, sku);
CREATE INDEX IF NOT EXISTS feed_items_status_idx ON ops.feed_items (status);

-- 两类行,别混:
--   'product_ingest'          增量导出游标(只在有新数据时前进)
--   'product_ingest:last_run' 摄取水位线(**每轮跑完都刷,哪怕 0 条**)
-- 分开是因为 order_audit 要问的不是"取到第几条",而是
-- **"我有没有资格说'这条数据没到'"**:采集侧批次 completed 只说明它干完了,
-- 数据还在增量流里。摄取没追上就断言"无快照 ⇒ 采集失败",会把采成功的整批
-- 冤枉掉(2026-08-10 实测:127 个组合全判失败,紧接着一次 product_ingest
-- 就把这 127 条全摄了进来),而 failed 不挡重推 ⇒ 下一轮再采一遍,每小时白烧。
CREATE TABLE IF NOT EXISTS ops.cursors (
    name        text PRIMARY KEY,   -- 如 'order_sync:A085' / 'catalog_sync'
    value       jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

-- ── 受管仓校验记忆(2026-09-19,多仓 §3「校验结果缓存一天」的落地)──────────
-- 「维护仓库」填的 FC ID 被该店 GET shipnodes 认过一次就记一行;配置值不变
-- 就按 TTL 复用(期内不调沃尔玛),接口读不到时沿用旧记忆(有上限)。
-- 根因:此前每天每进程从零校验、经代理零重试的一次远程读决定整店路由,
-- 2026-09-17 三家店 SSL EOF / 09-18 代理账号错,库存全写到了默认节点。
-- 唯一读写者 services/store_limits._resolve;只有「200 且列表非空且不含该 ID」
-- 才 DELETE(真填错);配置值变了 = 新 (store, node) 无行 = 必须真校验。
-- TTL/上限两个常量只在 store_limits 出生。
CREATE TABLE IF NOT EXISTS ops.node_validations (
    store         text NOT NULL,
    node          text NOT NULL,          -- 「维护仓库」填的 FC ID(shipNode)
    validated_at  timestamptz NOT NULL,   -- 最近一次被 shipnodes 列表认过的时刻
    known_nodes   jsonb,                  -- 当时列表里的全部 shipNode(排障用)
    PRIMARY KEY (store, node)
);

-- 建仓请求台账(node_create,2026-10-24 所有者定稿:建仓改由 cli 手动执行)。
-- POST shipnodes 不幂等(重发 = 重名建两个仓),所以**先 INSERT pending 再调接口**:
--   200 ⇒ created(ship_node 填生成的 FC ID);4xx ⇒ failed(确认未达);
--   网络中断 / 5xx / 200 读不出节点 ⇒ 留 pending,下次按仓名 GET shipnodes 反查:
--   在册 ⇒ 收编 created;超宽限期(services/ship_nodes.PENDING_GRACE_MINUTES)
--   仍不在 ⇒ failed「反查未见」后才允许重发。唯一读写者 services/ship_nodes。
CREATE TABLE IF NOT EXISTS ops.ship_node_requests (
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
CREATE INDEX IF NOT EXISTS ship_node_requests_open_idx
    ON ops.ship_node_requests (store, ship_node_name, status);

-- 店铺日报 KPI:每 (店铺, 日期) 一行,32 列语义对齐旧飞书「店铺KPI」表
CREATE TABLE IF NOT EXISTS ops.store_kpi_daily (
    store            text NOT NULL,
    data_date        date NOT NULL,
    seller_name      text,           -- 影刀前台抓取(可 stale 补);无则空
    partner_id       text,
    seller_id        text,
    store_status     text,
    payment_status   text,
    sales_status     text,           -- 影刀前台抓取;不新鲜宁可留空不回填(旧事故规则)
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
    prev_payout      numeric,        -- **已停用**(所有者 2026-08-31:「这个字段
                                     -- 不需要」)。原口径 = 严格 -14 天那一期的
                                     -- Total Payable。列**不删**(DROP 不可回滚,
                                     -- 且历史行里的值仍是当时的真实观测);
                                     -- daily_report 不再写它,看板不再投影它。
    total_payout     numeric,        -- **累计回款**:沃尔玛总共已付的钱
                                     -- = ops.store_settlements 该店各账期之和。
                                     -- 由 settlement_sync 维护台账,本表只存快照
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (store, data_date)
);
-- 押款两列(2026-10-11):沃尔玛压着不放的钱 + 压款区间原文。
-- ⚠ 与两个余额列的关系(卖家中心账单页实证,推导见 services/kpi.extract_settlement):
--   期末余额 closing_balance **已经扣过**备用金,**没有扣**押款
--   ⇒ payout(回款)= closing_balance − hold_amount。
-- hold_dates 是 "2026-09-13 to 2026-10-03" 这样的**区间原文**,不是单个日期,
-- 所以是 text 不是 date,看板也不按日期格式化。
ALTER TABLE ops.store_kpi_daily ADD COLUMN IF NOT EXISTS hold_amount numeric;
ALTER TABLE ops.store_kpi_daily ADD COLUMN IF NOT EXISTS hold_dates  text;

-- ── On-request 报表请求台账(2026-09-07,item_id_sync)────────────────────────
-- 「先落台账再调接口」:POST /v3/reports/reportRequests 每店每种报表**每小时一次**
-- (墨西哥站/1P 页原话;美国站未列;08-05 测试期 429 实证),requestId 不落库的话
-- 一次崩溃/超时就丢掉一份 30 天内本可复用的报表,下次又吃一次创建配额。
-- 状态:pending(行已写、POST 未确认)→ submitted(拿到 requestId,等生成)→
-- ready(沃尔玛 READY)→ applied(item_id 已写库,终态)| error(终态,note 记原因)。
-- 崩溃恢复:下一轮先取本店最近一条未终态行接着等/接着下载,不重建;
-- pending 无 requestId 超 15 分钟判 orphan、submitted 超 30 天判 expired(都转 error)。
-- ⚠ 不复用后台(Seller Center)或 Scheduler 生成的报表(所有者定稿 2026-09-07):
-- 台账里只有本仓自己 POST 出去的请求。
CREATE TABLE IF NOT EXISTS ops.report_requests (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    store            text NOT NULL,
    report_type      text NOT NULL,          -- ITEM(将来别的报表类型也走这张表)
    report_version   text NOT NULL,          -- v6
    request_id       text,                   -- 沃尔玛 requestId(POST 成功后回填)
    status           text NOT NULL,          -- pending / submitted / ready / applied / error
    workflow         text NOT NULL,          -- 谁发起的(item_id_sync)
    submitted_at     timestamptz,
    ready_at         timestamptz,
    downloaded_at    timestamptz,
    applied_at       timestamptz,
    rows_total       integer,                -- 报表行数
    rows_matched     integer,                -- 报表 ∩ 本店在架行
    rows_filled      integer,                -- NULL → 值
    rows_overwritten integer,                -- 已有值且与报表不同 → 报表为准(所有者定稿)
    rows_unmatched   integer,                -- 在架但报表里没有
    rows_no_id       integer,                -- 报表里 Item ID 为空(未 published 的新品)
    note             text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS report_requests_open_idx
    ON ops.report_requests (store, report_type, status, created_at DESC);

-- ── 店铺事件账本(2026-08-30 所有者需求:店铺维度病历,TRO 封店预警)────────
-- 与 catalog.product_events 同构不同表:三条纪律照搬(只追加永不改、事件码
-- 唯一出处在 services/store_events.py、record_many 对未登记码抛错),但身份键
-- 是 store 不是 coalesce(asin, sku),消费方式也不同(预警扫描 + 店铺档案)。
-- 与 ops.store_kpi_daily 的分工:KPI 表是**日粒度截面**(当下是什么样),
-- 本表是**变化流**(发生了什么)——事件里绝不重复存 KPI 数值,状态类事件只记
-- {old,new},要看当时全貌按 (store, occurred_at::date) 回查 KPI 表。
CREATE TABLE IF NOT EXISTS ops.store_events (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    store       text,               -- NULL = 全局源头事件(如 TRO 品牌命中本体,
                                    -- 波及店由追溯引擎展开成逐店行)
    event       text NOT NULL,      -- 合法值见 services/store_events.EVENTS
    severity    text NOT NULL,      -- high/mid/info;写入时按迁移方向定级
                                    -- (同一事件码两个方向级别不同,必须落行)
    source      text NOT NULL,      -- 来源工作流
    detail      jsonb,
    occurred_at timestamptz NOT NULL DEFAULT now(),
    notified_at timestamptz         -- store_watch 已推送标记;NULL=待扫描
);
CREATE INDEX IF NOT EXISTS store_events_store_idx
    ON ops.store_events (store, occurred_at DESC);
CREATE INDEX IF NOT EXISTS store_events_event_idx
    ON ops.store_events (event, occurred_at DESC);
-- 预警扫描的专用局部索引:store_watch 只看"高危且未通知",全表越大越划算
CREATE INDEX IF NOT EXISTS store_events_unnotified_idx
    ON ops.store_events (severity, occurred_at DESC) WHERE notified_at IS NULL;

-- 店铺时间线:一事件一行,把 jsonb 里最常看的三个键(old/new/data_date)摊平。
-- 回答的是「**这家店身上按时间顺序发生过什么**」(定稿 2026-08-30):封店那天
-- 前后它在干什么、配置是谁改的、上一次恢复是什么时候 —— 一条 WHERE 店铺=… 即可。
-- ⚠ **零程序读者是设计如此**(防下次盘点被判死):与 ops.v_feed_error_stats /
-- v_scrape_failure_stats / catalog.product_risk_store 同性质——留给人工与 AI
-- 排查用的展开面,不是给代码 SELECT 的。判它死之前先连库:
--   SELECT query, calls FROM pg_stat_statements
--     WHERE query ILIKE '%v_store_timeline%';   "代码不读" ≠ "没人 SELECT"。
-- 踩坑注:
--   ① 三个键**摊平但不丢原文**:`明细` 列照旧给整个 jsonb —— TRO/钓鱼/治理
--      三族的 detail 里根本没有 old/new(它们记的是 brand/field/order_line_id),
--      只留摊平列的话那几族在这个视图里会显示成一片空,像是数据坏了。
--   ② store 为 NULL 是**全局事件**(TRO 品牌源头、规划范围变更),不是缺数据。
--      渲染成 '(全局)' 而不是留空:留空在表格里与"这一格没取到"长得一模一样。
--   ③ CREATE OR REPLACE 且**不依赖任何 DROP+CREATE 的视图**(db_init 幂等:
--      PG 不允许 DROP 一个还有依赖者的视图,依赖它们等于埋"第二次跑就报错")。
CREATE OR REPLACE VIEW ops.v_store_timeline AS
  SELECT coalesce(store, '(全局)')  AS 店铺,
         occurred_at                AS 时间,
         severity                   AS 级别,
         event                      AS 事件,
         source                     AS 来源,
         detail->>'old'             AS 旧值,
         detail->>'new'             AS 新值,
         detail->>'data_date'       AS 数据日期,
         detail                     AS 明细,
         notified_at                AS 已推送
  FROM ops.store_events
  ORDER BY occurred_at DESC;

-- 店铺档案:一行一店,把「当下什么样」(KPI 最新截面)与「最近发生过什么」
-- (事件聚合)并到一行。回答的是**开会/出事时那一屏**(定稿 2026-08-30):
-- 这家店此刻是不是好的、身上压着几条高危、有没有还没推出去的、五条运营链
-- 上一次动它是什么时候。
-- ⚠ **零程序读者是设计如此**,同上；判死前先查
--   SELECT query, calls FROM pg_stat_statements
--     WHERE query ILIKE '%v_store_profile%';
-- 口径(**看之前必须知道**):
--   · **店铺全集来自 ops.store_kpi_daily** —— 没跑过 daily_report 的店不出现
--     在这里。新登记但还没进过日报的店、以及只在事件表里露过面的店(比如刚
--     被 store_config 记了一条"凭证表新增"),在本视图里查不到,去
--     v_store_timeline 查。选它当左表是因为"店铺全集"这个概念本仓只有 KPI 表
--     答得上来(凭证表在飞书上,不在库里)。
--   · store 为 NULL 的全局事件不属于任何一家店,本视图看不到它们(同上)。
-- 踩坑注(两条都来自 catalog.audit_listing_conflicts 2026-08-14 那次查询挂死):
--   ① **先把基集缩小再去碰事件表**:DISTINCT ON 先把 KPI 表压成"每店最新一行"
--      (几十行),LATERAL 才对这几十行各查一次。反过来写(先 JOIN 全部 KPI
--      历史再聚合)就是几万行 × 一次事件扫描。
--   ② **LATERAL 的关联条件必须与索引表达式逐字一致**:这里写裸列
--      `ev.store = k.store`,吃的是 store_events_store_idx (store, occurred_at DESC)
--      的首列。包一层 coalesce/upper/btrim 都会让索引失效,而表现只是"慢",
--      不报错。
--   ③ 五个 round 码在这里是**字面量副本**(视图是 SQL,取不到 Python 常量)。
--      唯一出处仍是 services/store_events.py 的常量;
--      tests/test_store_watch.py 有一条用例把这五个字面量与常量对拍,漏改会红。
CREATE OR REPLACE VIEW ops.v_store_profile AS
  WITH latest_kpi AS (
      SELECT DISTINCT ON (store)
             store, data_date, store_status, payment_status, sales_status,
             items_online, orders_count
      FROM ops.store_kpi_daily
      ORDER BY store, data_date DESC
  )
  SELECT k.store                          AS 店铺,
         k.data_date                      AS 数据日期,
         k.store_status                   AS 店铺状态,
         k.payment_status                 AS 支付状态,
         k.sales_status                   AS 销售状态,
         k.items_online                   AS 在线商品,
         k.orders_count                   AS 近日订单,
         coalesce(e.high_n, 0)            AS 高危累计,
         coalesce(e.mid_n, 0)             AS 中危累计,
         coalesce(e.unnotified_high, 0)   AS 待推高危,
         e.last_high_at                   AS 最近高危时间,
         e.last_high                      AS 最近高危事件,
         e.last_at                        AS 最近事件时间,
         e.last_event                     AS 最近事件,
         e.last_list                      AS 最近上架轮,
         e.last_maint                     AS 最近维护轮,
         e.last_cleanup                   AS 最近清理轮,
         e.last_clear                     AS 最近下架轮,
         e.last_match                     AS 最近跟卖轮
  FROM latest_kpi k
  LEFT JOIN LATERAL (
      SELECT count(*) FILTER (WHERE ev.severity = 'high')            AS high_n,
             count(*) FILTER (WHERE ev.severity = 'mid')             AS mid_n,
             count(*) FILTER (WHERE ev.severity = 'high'
                              AND ev.notified_at IS NULL)            AS unnotified_high,
             max(ev.occurred_at) FILTER (WHERE ev.severity = 'high') AS last_high_at,
             max(ev.occurred_at)                                     AS last_at,
             (array_agg(ev.event ORDER BY ev.occurred_at DESC)
              FILTER (WHERE ev.severity = 'high'))[1]                AS last_high,
             (array_agg(ev.event ORDER BY ev.occurred_at DESC))[1]   AS last_event,
             max(ev.occurred_at) FILTER (WHERE ev.event = 'list_round')    AS last_list,
             max(ev.occurred_at) FILTER (WHERE ev.event = 'maint_round')   AS last_maint,
             max(ev.occurred_at) FILTER (WHERE ev.event = 'cleanup_round') AS last_cleanup,
             max(ev.occurred_at) FILTER (WHERE ev.event = 'clear_round')   AS last_clear,
             max(ev.occurred_at) FILTER (WHERE ev.event = 'match_round')   AS last_match
      FROM ops.store_events ev
      WHERE ev.store = k.store
  ) e ON true
  ORDER BY coalesce(e.unnotified_high, 0) DESC, e.last_high_at DESC NULLS LAST,
           k.store;

-- 结算账期台账(2026-08-31,所有者要「累计回款」):**一个账期一行,只增不改**。
-- 累计回款 = SUM(total_payable),不是把每天的 payout 加起来(那是"当前待打款"
-- 快照,天天重复计同一笔)。
-- ⚠ 台账存在的另一半理由是**沃尔玛只保留有限期的对账文件**:
-- availableReconFiles 里的账期会随时间滚出去。落到本表之后就永远留下,
-- 所以这份累计**会随运行时间越来越完整**,而不是随沃尔玛的保留期缩水。
-- 首次同步要把全部可下载账期拉一遍(每期一个 ZIP);之后每两周才多一期。
CREATE TABLE IF NOT EXISTS ops.store_settlements (
    store         text NOT NULL,
    report_date   text NOT NULL,      -- 官方账期标识 MMDDYYYY(原样存,不转 date)
    total_payable numeric NOT NULL,   -- 该期 PaymentSummary 行的 Total Payable
    fetched_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (store, report_date)
);

-- 绩效问题订单:永久累积,五字段唯一键,首次发现日期永不被覆盖(ON CONFLICT DO NOTHING)
CREATE TABLE IF NOT EXISTS ops.perf_problem_orders (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    first_seen_date date NOT NULL,
    store           text NOT NULL,
    sales_order_no  text NOT NULL DEFAULT '',
    po_no           text,
    order_date      text,
    indicator       text NOT NULL DEFAULT '',   -- 带 emoji 前缀(下游匹配契约)
    sub_category    text NOT NULL DEFAULT '',
    accountable     text,                        -- "✅ 是" / "⚪ 否"
    description     text,
    item            text NOT NULL DEFAULT '',
    carrier         text,
    tracking_no     text NOT NULL DEFAULT '',
    note            text,
    raw             jsonb,                       -- xlsx 原始行(对拍校准用)
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (sales_order_no, indicator, sub_category, tracking_no, item)
);
CREATE INDEX IF NOT EXISTS perf_problem_orders_store_idx
    ON ops.perf_problem_orders (store, first_seen_date DESC);

-- 问题商品历史:(sku, 类别) 唯一对 —— 旧 seen_sku_categories.json(20.1 万对)
-- 的落点,是「错误统计」报表累计数的唯一真值来源。报表(旧 Step 3/4/5)迁移
-- 前必须先导入,否则累计口径当场跳变。写入方 cleanup_history_import(历史)
-- + 未来 problem_product_cleanup 的报表尾段(增量);category 是 A~L/Z 类别码。
CREATE TABLE IF NOT EXISTS ops.cleanup_seen_categories (
    sku         text NOT NULL,
    category    text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sku, category)
);

CREATE TABLE IF NOT EXISTS ops.dedupe (
    scope       text NOT NULL,      -- 如 'cleanup:submitted_sku'
    key         text NOT NULL,
    meta        jsonb,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, key)
);

-- ── 处置建议(批次 E,批复 #8:问题商品链"建议"与"执行"分离)────────────
-- 为什么要这张表:原来 problem_product_cleanup 一个工作流里既做"查库归类决定
-- 该怎么处置",又做"发 feed 真删真补"。两件事的风险等级差着数量级——前者只读
-- 可以随便跑,后者 DELETE_ITEM 不可逆。合在一起的后果是:想看看该删哪些,就得
-- 跑一个 DANGEROUS 工作流;而建议本身没有留痕,事后无从追"当初为什么删它"。
--
-- 拆开后:problem_scan(只读,随时可跑)产出 suggested 行;
--         problem_product_cleanup(危险,--execute)只消费 suggested,不自己决策。
--
-- 状态机 suggested → executing → confirmed / ineffective:
--   suggested    扫描件给出的建议,还没动手
--   executing    执行件已提交 feed(feed_id 落在本行),等观测/等回执
--   confirmed    生效(delete_verified / 反补后重新 PUBLISHED / 回执说该 SKU 已不存在)
--   ineffective  没生效(delete_not_effective:回执说成了但商品还在架 —— 所有者
--                实证过的真实故障模式;或回执 failed/missing),下轮重新建议
--   withdrawn    扫描件本轮**不再建议**它了(问题自己好了 / 不再命中闸)。
--                建议是有时效的:昨天建议删 A、今天 A 恢复正常,那条 suggested
--                还挂着的话执行件照样会删。撤销只动 suggested,executing 不碰
--                (feed 已经在沃尔玛队列里,撤销无意义,归 settle 按观测/回执判)
-- 生效判定**不自己实现**:直接读 catalog.product_events 里 catalog_sync 经
-- services/product_events.verify_deletions 落的 delete_verified /
-- delete_not_effective ——"不信回执信观测"那套已经在跑,再写一份只会两份漂移。
--
-- detail->>'settled_by' 记**是谁判的**(2026-09-09 起破坏类有三种来源):
--   delete_verified / delete_not_effective  观测判(catalog_sync 核验)
--   receipt_gone     回执码 ∈ registry.resources.WALMART_ERR_ITEM_GONE ——
--                    沃尔玛说这个 SKU 已经不在了(删了/退役了/停用了/匹配库里
--                    查无),破坏动作的目的已达成 ⇒ confirmed。**不论回执 status**
--                    (QARTH「No matching record」那个码是 status=success 带回来的)
--   receipt_failed   回执 failed/missing(含 WFS 不许删等永久拒)⇒ ineffective
--   value_unchanged / observed   维护三类按现值比对(settle_maintenance)
--   expired          超期放行(expire_executing,只对维护三类)
-- 补 receipt_* 之前**回执失败没有任何落定路径**:观测流的起点是成功回执,
-- 失败的回执一条都进不去 —— 全船队约 800 条 delete/retire 停在 executing 数周,
-- 而下面那条部分唯一索引挡住同 SKU 再建议 ⇒ 永不重删(docs/backlog.md §十三)。
-- ⚠ receipt_gone 是**处置账的收尾,不是身份层的结论**:落它的那条 SQL 不弃码、
-- 不改 catalog.walmart_items、不记 product_events。
CREATE TABLE IF NOT EXISTS ops.dispositions (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    store        text NOT NULL,
    sku          text NOT NULL,
    asin         text,                  -- 有则记,便于与产品中心/黑名单对齐
    source       text NOT NULL,         -- scan / audit / tro(预留) / maint
    action       text NOT NULL,         -- 问题商品链:relist / delete / retire
                                        -- 维护链(source=maint):title / price /
                                        -- inventory / delete(delete 两链共用)
    category     text,                  -- services/problem_products 归类码
    reason       text,                  -- 依据(人读:沃尔玛给的 unpublished_reasons 等)
    status       text NOT NULL DEFAULT 'suggested',
    feed_id      text,                  -- executing 起有值
    suggested_at timestamptz NOT NULL DEFAULT now(),
    executed_at  timestamptz,
    settled_at   timestamptz,
    detail       jsonb NOT NULL DEFAULT '{}'
);
-- 执行者(2026-08-24):建议按动作分工之后,"这条最终是谁干的"必须在库里有
-- 答案。此前只能从 source 反推执行件,而 source 是"谁先建议"不是"谁执行"
-- ——08-19 生产实见一行维护链执行、审核链原因的记录,就是这么来的。
ALTER TABLE ops.dispositions ADD COLUMN IF NOT EXISTS executed_by text;

-- ── 多来源支撑(2026-08-24 路由器)────────────────────────────────────────
-- 一条未落定建议可以同时被多条链支撑(同一个 SKU,维护链说"标题对不上该删"、
-- 审核链说"判拒了还在架该删")。**必须把每个来源各自的依据都留住**:
--   {"maint": {"action":"delete","code":"title_mismatch","reason":"…","at":…},
--    "audit": {"action":"delete","code":null,"reason":"审核判拒仍在架:…","at":…}}
-- 为什么不能只留一个 source 标量(旧形态):
--   ① 查"当初为什么删它"只看得到后写的那一方(08-19 生产实见);
--   ② withdraw_stale 每条链只撤自己建的 —— 一行只有一个 source 时,另一条链
--      既撤不掉它、也不知道自己那条理由还成不成立。
-- 撤销时只删自己那一格,**全空才 withdrawn**。
ALTER TABLE ops.dispositions ADD COLUMN IF NOT EXISTS sources jsonb
    NOT NULL DEFAULT '{}'::jsonb;
-- 存量行一次性回填(幂等):按旧的标量 source 造出单来源的那一格
UPDATE ops.dispositions
SET sources = jsonb_build_object(
        source, jsonb_build_object('action', action, 'code', category,
                                   'reason', reason))
WHERE sources = '{}'::jsonb AND status IN ('suggested', 'executing');

-- 同一 (店铺,SKU,动作) **同时只能有一条未落定的建议**:扫描件每轮重跑要幂等,
-- 不能每跑一次就堆一行;而已落定(confirmed/ineffective)的行是病历,必须留着,
-- 所以用**部分**唯一索引只约束未落定态。
--
-- ⚠ **动作在键里,不能去掉**(2026-08-24 复核)。所有者提的"破坏组一 SKU 一条"
-- 会打掉一条现存的有意设计:problem_scan 对**顽固 SKU**(上一轮 delete 观测到
-- 没生效)同时建议 retire 与 delete —— 停用+删除双 feed 齐发,"能删的删,
-- 删不掉的至少停用"。两条是两个 feed、两次独立的生效判定,合成一条会让其中
-- 一个的落定结果覆盖另一个。
-- 「破坏组存在即压制该 SKU 的维护组」不靠索引实现,靠 dispositions.claim()
-- ——索引管不了跨行的条件,而且压制必须与两个扫描件谁先跑无关。
CREATE UNIQUE INDEX IF NOT EXISTS dispositions_open_uidx
    ON ops.dispositions (store, sku, action)
    WHERE status IN ('suggested', 'executing');
-- ── 分节点库存(2026-08-24,多仓批次 1)────────────────────────────────────
-- walmart_items.avail_qty 是**全节点合计**,这张表是它的明细。为什么要分开
-- 而不是把 avail_qty 改成分节点:合计有几十个消费方(日报/KPI/分配/审核/
-- 三个库存 provider),动主键会牵动全仓;而真正需要"某个节点多少货"的只有
-- 维护链的受管仓那一条判据。合计留原样、明细另开一张,是改动面最小的切法。
--
-- ⚠ 本轮没扫到的行**不删**(与 walmart_items 的 missing_since 同精神):
-- 沃尔玛分页漏 SKU 是常态,删了下轮又建,中间那一轮维护链会读到"该节点没货"
-- 而把库存重推一遍。要判"这个节点还在不在",看 seen_at 跟不跟得上本轮。
CREATE TABLE IF NOT EXISTS catalog.item_node_inventory (
    store       text NOT NULL,
    sku         text NOT NULL,
    ship_node   text NOT NULL,       -- 官方 shipNode;空串 = 响应未带节点身份
    avail_qty   integer,
    seen_at     timestamptz NOT NULL,
    PRIMARY KEY (store, sku, ship_node)
);
CREATE INDEX IF NOT EXISTS item_node_inventory_node_idx
    ON catalog.item_node_inventory (store, ship_node);

-- 多仓探测(2026-08-24,批次 0):这个 SKU 的库存分布在几个发货节点上。
-- 现状全店单节点(每店一个 Virtual Node),所以这一列**恒 1** —— 它的价值全在
-- "什么时候不再是 1":所有者自建第二个仓之后,catalog_sync 第一轮就会把它变成 2,
-- 摘要里那行告警随即出现。没有它的话多仓是**静默**发生的:avail_qty 变成合计、
-- 维护链按合计比对却只写单仓,一路错到底都不报错(见 docs/multi_node_plan.md §1)。
-- 本轮没拿到库存时保留上一轮值(与 avail_qty 同款 COALESCE),不刷成 NULL。
ALTER TABLE catalog.walmart_items ADD COLUMN IF NOT EXISTS node_count smallint;

CREATE INDEX IF NOT EXISTS dispositions_status_idx
    ON ops.dispositions (status, suggested_at);
-- 按 (feed_id, sku) 找处置行(2026-09-26):实际结果取值比对的目标值(services/feed_effect)
-- 等按 feed 反查处置的地方。没有它时每次反查都把整张表(生产 65.8 万行)扫一遍 ——
-- 当天生产实见 1.88 万个候选逐条全表扫,日报链卡 44 分钟。部分索引:只有执行过的行
-- 才有 feed_id(PUT 路由记 'sync')。
CREATE INDEX IF NOT EXISTS dispositions_feed_sku_idx
    ON ops.dispositions (feed_id, sku) WHERE feed_id IS NOT NULL;
-- 按执行时刻取一段(2026-09-26):problem_product_cleanup 每次执行前数「近 20 小时已放行的
-- 破坏类」(destructive_executed_today,下架限制按天),没有它就整表扫。
CREATE INDEX IF NOT EXISTS dispositions_executed_at_idx
    ON ops.dispositions (executed_at) WHERE executed_at IS NOT NULL;

-- ── audit:产品审核域(2026-08-13 批次 A,迁自 walmart-audit-system
--    db/schema.sql@a565d95;批次 A 只建表搬数据,判定引擎批次 B/C 接线)──
-- 与旧仓的有意差异:① audit_runs 去掉对 products(asin) 的外键——本仓身份表
--   catalog.products 是 (marketplace, asin) 复合主键,且旧 runs 含未入库 ASIN,
--   硬挂 FK 导入即炸;② 三个自增主键用 GENERATED BY DEFAULT(非 ALWAYS):
--   audit_import 要带原 id 整体搬入(hits 靠 run_id 关联),导入后 setval 续接;
--   ③ walmart_pt_meta / walmart_pt_spec / walmart_prohibited_policy 三表旧仓
--   无 DDL,列类型按 sync 脚本反推——audit_import dry-run 会拿系统目录
--   (pg_attribute/format_type,含精度)与生产实表逐列对照,不符先改这里再导入。
-- ⚠ 最终基准是生产实表的 pg_dump -s,不是旧仓 schema.sql——后者已知滞后
--   (category_map 5 列、ip_stats 2 列是当年手工/脚本 ALTER 的,评审 2026-08-13
--   按 sync 脚本证据补齐);执行 audit_import 前先在生产核对一遍。
-- 不迁的旧表:products(catalog.products 取代)、llm_cache(catalog.llm_cache
--   已有)、sync_runs(ops.runs 取代)、llm_usage / llm_route_events(批次 C
--   可选重建)。

-- ⚠ 退役为历史快照(所有者定稿 2026-08-13 黑名单中心统一):本表与下方
-- phase0_* 三表是批次 A 从旧审核库搬来的快照,审核四闸已改读 catalog 黑名单
-- 中心(brand_blacklist / asin_blacklist / seller_blacklist /
-- amazon_cat_blacklist),本表零消费、不再同步,保留仅作迁移对账。
CREATE TABLE IF NOT EXISTS audit.blacklist_brands (
    brand    text PRIMARY KEY,
    source   text,               -- '飞书' / 'TRO' / 'USPTO'
    added_at timestamptz DEFAULT now(),
    raw      jsonb
);
CREATE INDEX IF NOT EXISTS idx_blacklist_source ON audit.blacklist_brands(source);

-- Amazon 类目 → Walmart PT 映射(L1 快速通道;15,770 行映射明细的库内形态)
CREATE TABLE IF NOT EXISTS audit.walmart_category_map (
    amazon_category      text NOT NULL,
    walmart_product_type text NOT NULL,
    confidence           text,        -- '高' / '中' / '低'
    requires_certificate boolean DEFAULT false,
    zh_seller_forbidden  boolean DEFAULT false,
    requirements         text,
    notes                text,
    synced_at            timestamptz DEFAULT now(),
    raw                  jsonb,
    -- 下五列旧仓 schema.sql 缺失、生产实表存在(sync_category_map.py INSERT
    -- 无条件写入,当年手工 ALTER 的产物;评审 2026-08-13 补齐)
    amazon_leaf          text,
    browse_node_id       text,
    rank_in_pt           integer,     -- 该 PT 下排序(L1 候选排序用)
    match_type           text,        -- a2w_agent / 人工 / *_unmapped 等匹配来源
    source_batch         text,
    PRIMARY KEY (amazon_category, walmart_product_type)
);
CREATE INDEX IF NOT EXISTS idx_catmap_pt ON audit.walmart_category_map(walmart_product_type);
CREATE INDEX IF NOT EXISTS idx_catmap_forbidden ON audit.walmart_category_map(zh_seller_forbidden) WHERE zh_seller_forbidden = TRUE;
CREATE INDEX IF NOT EXISTS idx_catmap_cert ON audit.walmart_category_map(requires_certificate) WHERE requires_certificate = TRUE;

-- ⚠ Phase0 三表退役为历史快照(2026-08-13,同上注):消费与同步均已迁到
-- catalog.seller_blacklist / asin_blacklist / amazon_cat_blacklist
CREATE TABLE IF NOT EXISTS audit.phase0_blacklist_sellers (
    seller_id text PRIMARY KEY,
    synced_at timestamptz DEFAULT now()
);
CREATE TABLE IF NOT EXISTS audit.phase0_blacklist_asins (
    asin      text PRIMARY KEY,
    synced_at timestamptz DEFAULT now()
);
CREATE TABLE IF NOT EXISTS audit.phase0_blacklist_amazon_cats (
    category_norm text PRIMARY KEY,  -- 归一化:去空格 + '>' → '->'
    category_raw  text,
    synced_at     timestamptz DEFAULT now()
);

-- 黑名单品牌 IP 侵权 precision 统计(含人工 override 三列——必须搬数据
-- 不能重算;override 优先于自动 severity,重算永不覆盖)
CREATE TABLE IF NOT EXISTS audit.blacklist_brand_ip_stats (
    brand             text PRIMARY KEY,
    total_hits        integer DEFAULT 0,
    e_hits            integer DEFAULT 0,
    precision_pct     numeric(5,2),
    -- c_* 两列是 analyze_brand_multi_class.py --write 运行时 ALTER 加的
    -- (生产实表有;评审 2026-08-13 补齐)
    c_hits            integer DEFAULT 0,
    c_precision_pct   numeric(5,2) DEFAULT 0,
    severity          text,            -- auto: hard / c_hard / medium / soft
    override_severity text,            -- 人工覆盖(优先)
    override_note     text,
    override_by       text,
    last_analyzed_at  timestamptz
);
CREATE INDEX IF NOT EXISTS idx_bbs_severity
    ON audit.blacklist_brand_ip_stats(COALESCE(override_severity, severity));
CREATE INDEX IF NOT EXISTS idx_bbs_precision
    ON audit.blacklist_brand_ip_stats(precision_pct DESC);

-- 回测 ground truth(批次 B 双跑校准的黄金集)
CREATE TABLE IF NOT EXISTS audit.violation_groundtruth (
    asin            text NOT NULL,
    source_sheet    text NOT NULL,
    raw_reason      text,
    reason_category text,
    labeled_by      text DEFAULT 'keyword_filter',
    labeled_at      timestamptz DEFAULT now(),
    PRIMARY KEY (asin, source_sheet)
);
CREATE INDEX IF NOT EXISTS idx_gt_category ON audit.violation_groundtruth(reason_category);
CREATE INDEX IF NOT EXISTS idx_gt_source ON audit.violation_groundtruth(source_sheet);

-- 沃尔玛错误商品日报(97k 行,precision 规则证据源 + 实证类目反哺来源之一)
CREATE TABLE IF NOT EXISTS audit.walmart_error_records (
    id           bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    source_sheet text NOT NULL,
    sheet_id     text,
    report_date  date,
    shop         text,
    asin         text,
    sku          text,
    title        text,
    walmart_pt   text,
    status       text,
    status2      text,
    price        numeric,
    raw_reason   text NOT NULL,
    error_code   char(1),
    recorded_at  timestamptz,
    feed_id      text,
    synced_at    timestamptz DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_werror_asin   ON audit.walmart_error_records(asin);
CREATE INDEX IF NOT EXISTS idx_werror_code   ON audit.walmart_error_records(error_code);
CREATE INDEX IF NOT EXISTS idx_werror_pt     ON audit.walmart_error_records(walmart_pt);
CREATE INDEX IF NOT EXISTS idx_werror_date   ON audit.walmart_error_records(report_date);
CREATE INDEX IF NOT EXISTS idx_werror_src    ON audit.walmart_error_records(source_sheet);
CREATE INDEX IF NOT EXISTS idx_werror_status ON audit.walmart_error_records(status);
-- 新码回填三列(2026-09-03,所有者定稿「重新按新标准归类」;工作流 error_reclass)。
-- ⚠ **老列 error_code(char(1))原样保留**:它是旧 A-L 码,是拉黑那批行的历史
--   依据,删了就没法对照"当初按什么拉的黑"。新旧同列并存,查询按需要挑。
-- taxonomy_version 是**增量谓词**(同 audit_runs.audit_version 的套路):
--   码表一改就递增 ERROR_TAXONOMY_VERSION,`IS DISTINCT FROM 当前版本` 天然分页,
--   跑一半中断直接重跑,已盖章的自动退出候选集。
ALTER TABLE audit.walmart_error_records ADD COLUMN IF NOT EXISTS taxonomy_code text;
ALTER TABLE audit.walmart_error_records ADD COLUMN IF NOT EXISTS taxonomy_policy text;
ALTER TABLE audit.walmart_error_records ADD COLUMN IF NOT EXISTS taxonomy_version text;
CREATE INDEX IF NOT EXISTS idx_werror_taxcode ON audit.walmart_error_records(taxonomy_code);
CREATE INDEX IF NOT EXISTS idx_werror_taxver  ON audit.walmart_error_records(taxonomy_version);
-- 2026-09-03 换轨:`OTHER` 是混装桶(显式杂项 + 兜底),所有者只让
-- `business decision` / `trust & safety` 两个词条算永久拉黑 ⇒ 光有主码
-- 判不了,得把**赢下主码那个原子命中的词条**一起存下来。存的是事实
-- (哪个词条),不是结论(该不该拉黑)—— 裁决改了重跑路由即可,不用重判。
ALTER TABLE audit.walmart_error_records ADD COLUMN IF NOT EXISTS taxonomy_term text;

-- 类目映射缺口建议(catmap_suggest 产出,2026-08-13:映射表缺口 7,512 路径
-- 覆盖 55 万产品)。**纯建议,零消费**——审核链只读 walmart_category_map;
-- 人工确认后经批准通道(编辑权威待所有者定:飞书「映射明细」或 PG)升级
-- 进映射表才生效。status:inherited(兄弟继承,免 LLM)/ok/unknown/excluded/no_candidate/llm_failed

-- 亚马逊类目树(所有者对账版 2026-08-14;taxonomy_import 灌入)。
-- **以 browse_node_id 为主键**——与产品侧 products.browse_node_id、映射表
-- walmart_category_map.browse_node_id 三方 JOIN,名称漂移在此不成问题
-- (2026-08-13 撤掉的那棵 Best Sellers 名称树正因只有名字才对不上)。
-- 用途:①缺口工作面(树 3.2 万 node vs 映射 1.57 万,差集即未映射类目)
-- ②规范名(人工复核/LLM 提示词用它,不用产品侧漂移面包屑)③祖先回退
-- 迁移:2026-08-13 那版名称树(主键 path、有 parent_path 列)与本表结构
-- 不兼容,且它**从未被填充过**(预览即撤,库内 0 行)——检出旧形态直接
-- 丢弃重建。判据用 information_schema 精确到列,不误伤新表(生产实测:
-- CREATE TABLE IF NOT EXISTS 遇旧表静默跳过,后面建索引才炸)
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'audit' AND table_name = 'amazon_taxonomy'
                 AND column_name = 'parent_path') THEN
        DROP TABLE audit.amazon_taxonomy;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS audit.amazon_taxonomy (
    node_id         text PRIMARY KEY,
    name            text NOT NULL,     -- 类目名(路径末段)
    path            text,              -- 完整路径(官方口径)
    depth           integer,
    parent_node_id  text,              -- 父 node;根级为 NULL
    is_leaf         boolean,
    root_name       text,              -- L1 根类目名
    product_samples integer,           -- 树自带的样本数(采集侧统计,仅参考)
    source          text,              -- leaves / verified_added_paths /
                                       -- unverified_new_nodes(未验证新 node)
                                       -- derived_products = taxonomy_derive 从
                                       -- (ID 链 × 面包屑)反推的中间层补层:
                                       -- 文件只发叶子,父链靠它才走得通。
                                       -- taxonomy_import 重灌只删文件段的行
    imported_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS amztax_parent_idx ON audit.amazon_taxonomy (parent_node_id);

-- 类目**路径**关系(所有者定稿 2026-08-14):Amazon 的 browse tree 是 DAG
-- 不是树——同一个 node 可以挂在多个父下、有多条完整路径(Belts 挂在男装
-- 配件、汽车皮带、工业传动…)。按 browse_node_id 简单去重会**静默丢掉
-- 多路径关系**,父链回退就只剩其中一条,回退到错误的祖先。
-- 分工:节点级属性(名称/是否叶子)在 amazon_taxonomy 按 ID 一行;
--       路径级属性(父/完整路径/深度/L1 根)在本表,键是**三元组**。
-- amazon_taxonomy.parent_node_id / path / depth / root_name 保留为「代表路径」
-- 的取值(展示与 1:1 JOIN 用,**不是唯一真相**);要走父链一律查本表。
-- parent_node_id 用 '' 表示根级(PK 不收 NULL),读的时候 NULLIF(parent,'')。
CREATE TABLE IF NOT EXISTS audit.amazon_node_paths (
    node_id        text NOT NULL,
    parent_node_id text NOT NULL,     -- '' = 根级
    full_path      text NOT NULL,
    depth          integer,
    root_name      text,
    source         text,              -- 与 amazon_taxonomy.source 同口径
    imported_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (node_id, parent_node_id, full_path)
);
CREATE INDEX IF NOT EXISTS amzpath_parent_idx
    ON audit.amazon_node_paths (parent_node_id);
CREATE INDEX IF NOT EXISTS amzpath_path_idx
    ON audit.amazon_node_paths (full_path);

-- 类目路径别名(catmap_align 产出;所有者发现 2026-08-13:Amazon 的 slug /
-- 面包屑 / Best Sellers 导航三套名称不完全一致,中间层节点名有别名漂移
-- 'Home Décor Products' vs 'Home Décor'、'Outdoor Power Tools' vs
-- 'Mowers & Outdoor Power Tools'——按完整路径精确等值会把已映射路径误判
-- 成缺口)。对齐三闸:叶子相等 + 顶级相等 + 段集重叠且唯一(services/catpath)。
-- 消费:audit_rules ②级映射精确匹配未命中时,经本表折到 canonical 再查
CREATE TABLE IF NOT EXISTS audit.category_path_alias (
    path           text PRIMARY KEY,   -- 产品侧面包屑原文(btrim)
    canonical_path text NOT NULL,      -- 映射表里的等价路径
    score          numeric NOT NULL,   -- 段集重叠分(≥0.5 才落)
    aligned_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS audit.category_map_suggestions (
    amazon_category text PRIMARY KEY,
    suggested_pt    text,
    confidence      text,
    status          text NOT NULL,
    sample_asin     text,
    sample_title    text,
    product_count   integer,
    created_at      timestamptz NOT NULL DEFAULT now()
);
-- 挖掘家族补列(catmap_mine,2026-08-13):support=支持该 PT 的产品数,
-- distribution=该路径下全部 PT 分布(分流时人工核对的依据)
ALTER TABLE audit.category_map_suggestions
    ADD COLUMN IF NOT EXISTS support_count integer;
ALTER TABLE audit.category_map_suggestions
    ADD COLUMN IF NOT EXISTS pt_distribution jsonb;
-- node 键挖掘(2026-08-14)必须留 ID:建议表主键是代表路径,不存 ID 的话
-- 复核清单看不到 node、catmap_fix 也无从圈定(生产实测所有者反馈)
ALTER TABLE audit.category_map_suggestions
    ADD COLUMN IF NOT EXISTS browse_node_id text;

-- PT 元数据(7033 行;L2 R1 双白名单闸:access_state + zh_can_do)
-- ⚠ 反推表:列类型待 audit_import dry-run 与生产实表对照
CREATE TABLE IF NOT EXISTS audit.walmart_pt_meta (
    walmart_product_type text PRIMARY KEY,
    walmart_category     text,
    walmart_ptg          text,
    access_state         text,
    zh_can_do            text,
    zh_seller_forbidden  boolean,
    requirements         text,
    notes                text,
    total_fields         integer,
    required_count       integer,
    -- ⚠ text 不是 jsonb:pt_meta 的 required_fields 是飞书 J 列自由文本
    -- (' | ' 分隔),sync_pt_meta.py 裸 %s 写入;与 pt_spec 同名列不同型,
    -- 批次 B 消费时勿按 jsonb 语义查(评审 2026-08-13 纠正)
    required_fields      text,
    raw                  jsonb,
    synced_at            timestamptz DEFAULT now()
);

-- PT 元数据变更台账(2026-08-21 加):`sync_pt_meta` 每次全量重灌前逐 PT 比对
-- access_state / zh_can_do / requirements 三列,只把**真的变了**的落进来。
--
-- 为什么需要它:飞书类目表一改,R1 准入闸与 R3 认证闸的判据就整批换掉,而
-- `products.audit_version` 是**仓库侧**的规则版本号,不会因为数据变了而递增。
-- 于是 `rerule` / `mode=nonpass` 那两条带 `audit_version IS DISTINCT FROM` 的
-- 通道对数据变更完全无感 —— 所有者 2026-08-21 手改类目表后实遇:全量扫过一遍
-- 之后两条通道双双报「共 0 个」,没有任何现成路径能重判受影响的存量。
-- 有了这张台账,`product_audit -p repts=1` 就能按「PT 的判据在我判过之后变过」
-- 精确取候选,既不依赖版本号,也不需要人记得加开关。
--
-- ⚠ 只追加,不清理:它同时是"这个类目什么时候被谁改成什么样"的审计轨迹。
CREATE TABLE IF NOT EXISTS audit.pt_meta_change_log (
    id                   bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    walmart_product_type text NOT NULL,
    change_kind          text NOT NULL,   -- 'added' / 'removed' / 'changed'
    before_access        text,
    after_access         text,
    before_zh            text,
    after_zh             text,
    before_req           text,
    after_req            text,
    changed_at           timestamptz NOT NULL DEFAULT now()
);
-- 取候选的主查询是「某 PT 在某时刻之后变过没有」,复合索引正好覆盖
CREATE INDEX IF NOT EXISTS pt_meta_change_pt_at_idx
    ON audit.pt_meta_change_log (walmart_product_type, changed_at DESC);

-- PT 官方 spec 摘要(6942 行;R3a 硬认证字段判定)
-- ⚠ 反推表:列类型待 audit_import dry-run 与生产实表对照;
--   源文件即旧 erpAPI 的 pt_templates_full.json(304MB),本仓 spec 链可重生成
CREATE TABLE IF NOT EXISTS audit.walmart_pt_spec (
    walmart_product_type text PRIMARY KEY,
    total_fields         integer,
    required_count       integer,
    required_fields      jsonb,
    real_cert_fields     jsonb,
    has_real_cert        boolean,
    soft_cert_fields     jsonb,
    has_soft_cert        boolean DEFAULT false,   -- 源仓运行时 ALTER 带此默认
    fields               jsonb,
    synced_at            timestamptz DEFAULT now()
);

-- 沃尔玛禁售政策(L3 理由映射与 policy 提示行来源;官方实解 42 类)
-- ⚠ 反推表:列类型待 audit_import dry-run 与生产实表对照
-- ⚠ 一表两区,维护方不同(定稿 docs/policy_sync.md §二,列注见 docs/db_schema.md):
--    ① 机器区 category_en / full_policy / official_url / policy_updated_at /
--      synced_at / raw —— workflows/policy_sync 从 refdata/policy_pages/en 同步;
--    ② 人工区 category_zh / overall_status / preapproval / zh_seller_risk /
--      prohibited_items / conditional_items / preapproval_items / legal_refs /
--      zh_seller_notes —— 运营维护,policy_sync 一律不读不写。
CREATE TABLE IF NOT EXISTS audit.walmart_prohibited_policy (
    id                integer PRIMARY KEY,
    category_en       text,
    category_zh       text,
    overall_status    text,
    preapproval       text,
    zh_seller_risk    text,
    prohibited_items  text,
    conditional_items text,
    preapproval_items text,
    legal_refs        text,
    zh_seller_notes   text,
    full_policy       text,
    official_url      text,
    policy_updated_at date,   -- sync_prohibited.py 传 datetime.date(评审纠正)
    raw               jsonb,
    synced_at         timestamptz DEFAULT now()
);

-- 审核结论(一 ASIN 可多次,run_id 区分;历史 runs 是"reject 永久短路"的
-- 依据与 force_rerun 对照,必须随迁)
CREATE TABLE IF NOT EXISTS audit.audit_runs (
    run_id               bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    asin                 text NOT NULL,   -- 不挂 FK,理由见本节头注
    walmart_product_type text,
    pt_confidence        text,
    pt_source            text,            -- map_direct / llm / walmart_confirmed(批次 C 新增值)
    score_start          integer DEFAULT 100,
    score_final          integer,
    verdict              text,            -- pass / reject / pending
    stage_stopped_at     text,
    l3_verdict           text,
    l3_reason_category   text,
    l3_reason_text       text,
    l4_verdict           text,
    l4_issues            jsonb,
    created_at           timestamptz DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_audit_asin    ON audit.audit_runs(asin);
CREATE INDEX IF NOT EXISTS idx_audit_verdict ON audit.audit_runs(verdict);
CREATE INDEX IF NOT EXISTS idx_audit_stage   ON audit.audit_runs(stage_stopped_at);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit.audit_runs(created_at);
-- 判据版本(2026-09-02 B2 补列):这一行是哪一版规则判的。
-- 存在的理由是**回放评估分不清新旧链**:这张表原本没有任何版本痕迹,
-- `product_audit -p mode=stale` 一跑,每个 asin 的"最近一次 run"就变成新链
-- 自己的结论,再拿它当"旧链基线"就是自己跟自己比,而且数字看着完全正常。
-- 存量 204 万行为 NULL = 旧链;`workflows/audit_replay` 取基线的谓词是
-- `audit_version IS DISTINCT FROM <当前 AUDIT_RULES_VERSION>`(NULL 也算旧)。
-- 写入方唯一出处 services/audit_store._RUN_SQL。
ALTER TABLE audit.audit_runs ADD COLUMN IF NOT EXISTS audit_version text;

-- 逐条规则命中明细(理由码账本)
CREATE TABLE IF NOT EXISTS audit.audit_hits (
    hit_id     bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    run_id     bigint NOT NULL REFERENCES audit.audit_runs(run_id) ON DELETE CASCADE,
    stage      text NOT NULL,     -- L0 / L1 / L2 / L3 / L4
    rule_code  text NOT NULL,
    penalty    integer DEFAULT 0,
    detail     jsonb,
    created_at timestamptz DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_hits_run   ON audit.audit_hits(run_id);
CREATE INDEX IF NOT EXISTS idx_hits_rule  ON audit.audit_hits(rule_code);
CREATE INDEX IF NOT EXISTS idx_hits_stage ON audit.audit_hits(stage);

-- 回放评估结果(2026-09-02 第三步 B2,规格 docs/audit_step3_spec.md §3.8)。
-- `workflows/audit_replay` 拿沃尔玛已裁决的下架品(反例)与在架在售品(正例)
-- 重跑**当前生产链**(services.audit_rules.audit_one),与沃尔玛裁决、旧链
-- 最近一次 audit_runs 三方对照。**这张表是回放工作流唯一写的表** ——
-- 结论权威仍在 catalog.products / audit_runs,回放一个字都不碰它们。
-- 一次回放 = 一个 run_tag(缺省 <日期>-<AUDIT_RULES_VERSION>);同 tag 重跑
-- 按 (run_tag, asin) 覆盖,便于"改完提示词再回放一次"对同一批样本比。
-- expected_category 为 NULL = 只比判定不比类别(BRAND / PROHIBITED_FINAL:
-- 沃尔玛没给出可对表的政策名);内容族两名互认见 registry.AUDIT_CONTENT_POLICIES。
CREATE TABLE IF NOT EXISTS audit.replay_results (
    run_tag           text NOT NULL,   -- 一次回放的标签(同 tag 重跑覆盖)
    asin              text NOT NULL,
    expected_verdict  text,            -- 沃尔玛裁决推出的期望:reject / pass
    expected_category text,            -- 期望类别(政策表原拼写);NULL=只比判定
    got_verdict       text,            -- 本次新链判定:pass / reject / pending
    got_category      text,            -- 本次类别(audit_reason.compute_final_reason)
    got_detail        text,            -- 本次具体内容(audit_store.conclusion_detail)
    stage_stopped_at  text,            -- 停在哪一层(L0/L1/L2/L3)
    old_verdict       text,            -- 旧链最近一次 audit_runs 的判定(历史,不重跑)
    old_category      text,            -- 同上的 l3_reason_category(只有 L3 判过的行才有)
    confidence        text,            -- L3 自报置信 high/medium/low(没走 L3 为 NULL)
    created_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_tag, asin)
);


-- ══ eBay 扩展 开始 ═══════════════════════════════════════════════════
-- 设计:docs/ebay_design.md §五。隔离原则:eBay 的东西全部是新表,**本段不动
-- 任何已有的表、索引、视图**;eBay 代码的写入 SQL 也只碰本段建的这些表
-- (守门:tests/test_ebay_isolation.py、tests/test_ebay_schema.py)。
-- 表名清单的唯一出处是 registry/ebay.py 的 TABLES,加表时两边一起改。
-- 所有带数据的表都有 env 列:沙箱的行不许占住生产的位置。

-- 令牌单独一个 schema。db_init 给只读角色的授权只覆盖
-- catalog/listing/orders/ops/audit,放在外面只读角色就读不到,不必改 db_init。
CREATE SCHEMA IF NOT EXISTS ebay_auth;

-- 令牌(设计 §4.4)。一行 = 一个应用在一个环境下的一枚令牌。
-- 卖家令牌:account = 卖家账号名,存长期令牌(refresh)与当前短期令牌(access)。
-- 应用令牌:没有卖家,account = 空串,只有短期令牌。
-- ⚠ 刷新响应里**没有** refresh_token:刷新时的 UPDATE 不许带这一列,否则写空。
CREATE TABLE IF NOT EXISTS ebay_auth.ebay_tokens (
    app                text NOT NULL,             -- 开发者应用名(飞书 eBay 应用表)
    account            text NOT NULL DEFAULT '',  -- 卖家账号名;应用令牌为空串
    env                text NOT NULL,             -- sandbox / production
    token_kind         text NOT NULL,             -- user / application
    scopes             text NOT NULL,             -- 这枚令牌的授权范围(排序后空格连接)
    access_token       text,
    access_expires_at  timestamptz,
    refresh_token      text,
    refresh_expires_at timestamptz,
    updated_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (app, account, env, token_kind)
);

-- 每日调用计数(设计 §4.5)。上限在 registry/ebay.py 的 QUOTAS;
-- day 是配额日(registry.ebay.quota_day),不是数据库所在时区的日期。
CREATE TABLE IF NOT EXISTS ops.ebay_api_usage (
    app    text NOT NULL,
    env    text NOT NULL,
    bucket text NOT NULL,              -- 接口族
    day    date NOT NULL,
    calls  integer NOT NULL DEFAULT 0,
    PRIMARY KEY (app, env, bucket, day)
);

-- 账号在 eBay 侧的户口(设计 §5.1)。启用、所属应用、容量这些**配置**在飞书
-- 账号表;这里只存程序从 eBay 拿回来或自己建出来的东西。
CREATE TABLE IF NOT EXISTS catalog.ebay_accounts (
    account                 text NOT NULL,
    env                     text NOT NULL,
    app                     text NOT NULL,
    marketplace_id          text NOT NULL DEFAULT 'EBAY_US',
    payment_policy_id       text,
    return_policy_id        text,
    fulfillment_policy_id   text,
    merchant_location_key   text,
    opted_in_at             timestamptz,   -- 业务政策开通时刻
    privileges_json         jsonb,         -- 权限与额度,eBay 响应原样
    privileges_sampled_at   timestamptz,
    health                  text,          -- alive / revoked;NULL = 没探过
    health_checked_at       timestamptz,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (account, env)
);

-- 刊登登记簿(设计 §5.2)。一张表承担三件事:SKU 身份、产品占用、进度与
-- 最近一次**确认送达**的价格数量。行永不 DELETE;释放只有人工命令能写。
-- status 只有确认过的阶段:reserved → item_ok → offer_ok → published,
-- 以及 rejected(eBay 明确拒绝,终态)、released(人工释放)。
-- 「结果不明」不是这里的状态,它记在 ops.ebay_calls。
CREATE TABLE IF NOT EXISTS catalog.ebay_listings (
    sku             text PRIMARY KEY,       -- eBay 自己的码:E + 11 位随机,不含 ASIN
    env             text NOT NULL,
    account         text NOT NULL,
    marketplace_id  text NOT NULL DEFAULT 'EBAY_US',
    asin            text NOT NULL,
    upc             text,                   -- 从 UPC 池领的号(池里的归属键是 (account, asin))
    brand_key       text,
    category_id     text,
    status          text NOT NULL DEFAULT 'reserved',
    offer_id        text,
    listing_id      text,
    payload_sig     text,                   -- 「标题 + 落地属性」签名,同载荷检测用
    attempts        integer NOT NULL DEFAULT 0,
    last_error      jsonb,                  -- 最近一次失败的错误码与原文
    sent_price      numeric(12, 2),         -- 最近一次确认送达的价格
    sent_qty        integer,                -- 最近一次确认送达的数量
    sent_at         timestamptz,
    workflow        text,                   -- 占位的工作流
    created_at      timestamptz NOT NULL DEFAULT now(),
    published_at    timestamptz,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    released_at     timestamptz,
    released_reason text
);
-- 产品占用:一个产品在 eBay 全平台同时只有一行,换账号也撞。
CREATE UNIQUE INDEX IF NOT EXISTS ebay_listings_asin_live_uidx
    ON catalog.ebay_listings (env, asin) WHERE status <> 'released';
-- 账号容量计数、同步选行。
CREATE INDEX IF NOT EXISTS ebay_listings_account_idx
    ON catalog.ebay_listings (env, account, status);
-- 同载荷检测。
CREATE INDEX IF NOT EXISTS ebay_listings_sig_idx
    ON catalog.ebay_listings (env, account, payload_sig) WHERE payload_sig IS NOT NULL;

-- 品牌归属(设计 §5.3):一个品牌在 eBay 同时只归一个账号。
CREATE TABLE IF NOT EXISTS catalog.ebay_brand_claims (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    env             text NOT NULL,
    brand_key       text NOT NULL,          -- services/brand_key 的归一键
    account         text NOT NULL,
    status          text NOT NULL DEFAULT 'active',   -- active / released
    workflow        text,
    claimed_at      timestamptz NOT NULL DEFAULT now(),
    released_at     timestamptz,
    released_reason text
);
CREATE UNIQUE INDEX IF NOT EXISTS ebay_brand_claims_active_uidx
    ON catalog.ebay_brand_claims (env, brand_key) WHERE status = 'active';

-- 写操作流水(设计 §6.4)。**每次写调用前先落一行**,请求真正发出前再写
-- post_started_at,拿到响应后落定。
--   pending 且 post_started_at 为空 = 确定没发出,可以直接重发;
--   pending 且 post_started_at 有值 = 发出去了没拿到响应,结果不明,不许重发;
--   success / failed = eBay 给了结论;no_verdict = 对账也读不到,等人看。
-- 首次落定即定稿,落定的 UPDATE 要带旧状态条件。
CREATE TABLE IF NOT EXISTS ops.ebay_calls (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    env             text NOT NULL,
    account         text NOT NULL,
    sku             text NOT NULL,
    step            text NOT NULL,          -- item_put / offer_create / offer_publish / price_qty
    status          text NOT NULL DEFAULT 'pending',  -- pending / success / failed / no_verdict / unconfirmed(只用于 price_qty)
    batch_id        text,                   -- 批量调用同批同值
    target          jsonb,                  -- 这次要送达的值(price_qty:价格与数量)
    workflow        text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    post_started_at timestamptz,
    finished_at     timestamptz,
    http_status     integer,
    error_ids       text[],                 -- eBay 错误码
    raw             jsonb,                  -- eBay 响应原文(截断)
    settled_by      text,                   -- response / not_sent / reconcile / manual / no_response
    close_basis     text                    -- 落定的事实依据(人话)
);
CREATE INDEX IF NOT EXISTS ebay_calls_sku_idx ON ops.ebay_calls (sku, id DESC);
-- 「还在途吗」的选行面:未落定的行。
CREATE INDEX IF NOT EXISTS ebay_calls_open_idx
    ON ops.ebay_calls (env, account, step) WHERE status IN ('pending', 'no_verdict');
-- ── 类目树与类目属性(设计 §八)。数据来自 eBay,可重拉;沙箱与生产的树可能
-- 不同,所以也带 env。

-- 每个站点当前在用的树版本。同步时先比版本,变了才重拉整棵树。
CREATE TABLE IF NOT EXISTS audit.ebay_category_trees (
    env             text NOT NULL,
    marketplace_id  text NOT NULL,
    tree_id         text NOT NULL,
    tree_version    text NOT NULL,
    node_count      integer NOT NULL,
    leaf_count      integer NOT NULL,
    fetched_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (env, marketplace_id)
);

-- 类目节点。只存当前版本:换版时该站点的行在同一事务里整体替换。
-- eBay 的类目树是严格的树(每个节点一个父),**只有叶子能挂 listing**。
CREATE TABLE IF NOT EXISTS audit.ebay_categories (
    env             text NOT NULL,
    marketplace_id  text NOT NULL,
    category_id     text NOT NULL,
    name            text NOT NULL,
    parent_id       text,                   -- 根节点为 NULL
    level           integer NOT NULL,
    is_leaf         boolean NOT NULL,       -- 硬闸:类目映射只许指向叶子
    path            text NOT NULL,          -- 「A > B > C」,给人和 LLM 看
    tree_version    text NOT NULL,
    PRIMARY KEY (env, marketplace_id, category_id)
);

-- 各类目的属性要求(哪些必填、是否限定取值、允许值)。aspects 是 eBay 响应里
-- 那个数组**原样**:约束与取值不折算,折算过的东西换个规则就得重拉。
-- tree_version 记拉取时的树版本;与当前版本不同即视为过期。
CREATE TABLE IF NOT EXISTS audit.ebay_category_aspects (
    env             text NOT NULL,
    marketplace_id  text NOT NULL,
    category_id     text NOT NULL,
    tree_version    text NOT NULL,
    aspects         jsonb NOT NULL,
    fetched_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (env, marketplace_id, category_id)
);

-- ── 类目映射(设计 §一 D7、§八):亚马逊类目(browse_node_id)→ eBay 叶子类目。
-- 对亚马逊侧的表只读;这两张表的写入方只有 services/ebay_catmap。行不物理删除。

-- LLM 建议。一行 = 一个亚马逊节点**最近一次**的建议(重出建议覆盖本行)。
-- LLM 只写这里,永不写放行表。candidates 是当时给 LLM 看的候选及来源
-- (local / api / local+api),必须留:事后要能看出它是在什么里面挑的。
-- status:picked(选出且过了机器闸)/ no_pick(LLM 说没有合适的)/
-- gated(选了但被机器闸拦下,category_id 为空,原话在 gate_note)/
-- no_candidate(没检索到候选,没调 LLM)。LLM 调用失败不写行(不覆盖旧建议)。
CREATE TABLE IF NOT EXISTS audit.ebay_category_map_suggestions (
    env             text NOT NULL,
    marketplace_id  text NOT NULL,
    browse_node_id  text NOT NULL,          -- 亚马逊类目节点
    status          text NOT NULL,
    category_id     text,                   -- 选出的 eBay 叶子类目;没选出来为空
    category_path   text,
    confidence      text CHECK (confidence IN ('高', '中', '低')),
    reason          text,                   -- LLM 给的理由
    gate_note       text,                   -- 机器闸拦下的原因
    candidates      jsonb NOT NULL,
    amazon_name     text,
    amazon_path     text,                   -- 多条路径(DAG)用「 | 」连接
    sample_titles   jsonb,
    product_count   integer,                -- 出建议时挂在该节点上的产品数
    listable_count  integer,                -- 其中可上架的近似数(排序用,不是准入判据)
    model           text,
    tree_version    text NOT NULL,          -- 出建议时的本地类目树版本
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (env, marketplace_id, browse_node_id)
);

-- 已放行的映射。写入函数只有 services/ebay_catmap.promote;入口两个:ebay_catmap_promote
-- (人工逐条点名)与 ebay_catmap_promote_file(所有者认可的全量映射文件整份装入)。
-- 上架链只认 status='approved' 且 confidence='高' 且目标类目在当前树里仍是叶子。
-- 重新放行同一节点:旧行置 retired、新行 approved,同一事务。
CREATE TABLE IF NOT EXISTS audit.ebay_category_map (
    id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    env                   text NOT NULL,
    marketplace_id        text NOT NULL,
    browse_node_id        text NOT NULL,
    category_id           text NOT NULL,
    category_path         text,             -- 放行时的路径,给人看
    confidence            text NOT NULL CHECK (confidence IN ('高', '中', '低')),
    status                text NOT NULL DEFAULT 'approved'
                          CHECK (status IN ('approved', 'retired')),
    tree_version          text NOT NULL,    -- 放行时的类目树版本
    source                text NOT NULL,    -- suggestion(按建议)/ manual(人工指定类目)/ owner_file(所有者认可的映射文件)
    suggested_category_id text,             -- 放行所凭的那条建议里的类目(owner_file:文件里的类目),留证据
    suggested_confidence  text,             -- 那条建议的置信度(owner_file:文件里原来标的 高 / 中 / 低)
    approved_run          bigint,           -- ops.runs.id(放行的那次运行)
    approved_by           text,             -- 那次运行的操作者
    approved_at           timestamptz NOT NULL DEFAULT now(),
    retired_at            timestamptz,
    retired_run           bigint,
    notes                 text
);
CREATE UNIQUE INDEX IF NOT EXISTS ebay_category_map_approved_uidx
    ON audit.ebay_category_map (env, marketplace_id, browse_node_id) WHERE status = 'approved';
-- ══ eBay 扩展 结束 ═══════════════════════════════════════════════════
