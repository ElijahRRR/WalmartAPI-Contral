# 迁移总计划

> 角色分工:**架构 AI**(云端,本文档作者)负责技术栈、框架、规范、计划与评审;
> **执行 AI**(本地)负责真实编码、联网测试、打通各处连接。本文档是两者的共同契约。
> 状态标记请执行 AI 随进度更新:`[ ]` 未开始 / `[~]` 进行中 / `[x]` 完成并已对拍验收。

## 0. 技术栈(定稿,不再讨论)

| 项 | 选择 | 理由 |
|---|---|---|
| Python | ≥ 3.12 | 旧项目生产机已是新版;不用任何 <3.10 兼容写法 |
| HTTP | httpx | 同步为主;订单拉取等需要并发的地方用其 async |
| 数据库 | PostgreSQL 17(本机已有)+ psycopg 3 | 业务数据;SQLite 仅用于可重建缓存 |
| 配置/密钥 | python-dotenv 读 `<DATA_ROOT>/.env` | 密钥不进 git |
| CLI | argparse(标准库) | 不引入额外框架;cli.py 是薄分发器 |
| 飞书 | 直连开放平台 HTTP(tenant_access_token) | 多维表格为主;不再依赖 lark-cli 二进制 |
| 调度 | launchd 调 `python cli.py <workflow>` | 与触发方式解耦,未来网页/MCP 走同一入口 |
| 依赖管理 | uv + pyproject.toml,`uv pip install -e .` | 消灭旧项目的 sys.path hack |

不引入:ORM(直接写 SQL,psycopg 3 参数化)、消息队列、容器。这个量级用不上。

## 迁移进度总览(2026-08-17 定格:**迁移完成,已在生产按调度运行**)

> 一句话:**功能侧与运维侧都已收官**。全部业务工作流代码完成、生产验收通过;
> 调度 2026-08-17 全部上线并跑通首轮(11 条自动任务:电脑 launchd 2 条 +
> 智能体定时任务 9 条),旧系统冲突调度已停。
>
> **本文件从"任务派活单"转为"迁移过程留档"。** 想知道系统现在是什么样、
> 有哪些工作流、怎么跑 —— 看 **`README.md`**;想知道调度现状 ——
> 看 `docs/schedule_plan.md`;想知道某条判据当初为什么这么定 —— 看本文件的
> Phase 2 矩阵行与 `docs/production_cutover.md`。
>
> 下表的「剩余」列里那些"挂调度"**已经全部完成**,原文保留是为了留下
> "当时卡在哪"的记录,不要再照着它派活。

### 2026-08-17 上线后的现状(一句话版)

| 维度 | 现状 |
|---|---|
| 工作流 | 72 条(`workflows/*.py`),22 条进调度、50 条手动/一次性 |
| 调度 | launchd 3 条(feed_poll 每 30 分 / 订单链每小时 :20 / product_ingest 每小时 :50)+ 智能体 9 条(每日/每周);验收记录见 `production_cutover.md` §九 |
| 并发 | 跨店统一 `services.stores.STORE_WORKERS=24`;审核默认 128 worker(按 PG 连接余量自动钳);飞书电子表格写按表加锁 |
| 数据库 | PostgreSQL 17 `walmart_data`,五 schema、52 表、10 视图 |
| 测试 | 1975 passed, 1 skipped |
| 仍在跑的旧链路 | 旧上架 / 审核 worker(所有者 2026-08-17 判定:不写表,留作备用) |

| 工作流 | 生产验收 | 剩余 |
|---|---|---|
| product_query | ✅ 2026-08-05 | — |
| returns_sync | ✅ 单店+全店 | 挂调度 |
| daily_report | ✅ 对拍/历史导入/看板/全店 | problems 列映射对拍校准;订单列双算对拍收口;挂调度 |
| order_sync + order_audit | ✅ 151 行全链 2026-08-10 | 挂调度(收敛旧双重调度) |
| order_center_push | ✅ 全店建库 | 挂调度;Lookup 列人工关联 |
| perf_problems | ✅ 明细已映射飞书(运营在用) | 挂独立调度 |
| maintenance | 🟡 三 provider 实跑过;**清零链路未生产验证** | 清零验证(⚠ FEISHU_LIMITS_* 已于 2026-08-17 配好,前置解除,可以验了);涨跌幅闸暂不做;~~挂调度~~✅ |
| product_clear | ✅ 2026-08-07 | RETIRE_ITEM 动作实测;切旧 15:00 cron;挂调度 |
| problem_scan | ✅ 2026-08-14(批次 E 拆出) | 只读定性,产 ops.dispositions 建议行。**2026-09-09 加两道回执闸**:最近一次 DELETE/RETIRE 回执码命中「已死档」(沃尔玛说这个 SKU 已不在了)或「永久拒」(WFS 不许删 / RETIRE 通用异常)的 (店,SKU) 不再建议,两桶分开计数并在摘要点名(判据 registry 两个码集 + `services/feed_track.receipt_blocked`,原散落的 `_WFS_BLOCKED_CODE` 字面量已删) |
| problem_product_cleanup | ✅ 2026-08-07(21 店真跑) | 停旧每 6h cron;挂调度。⚠ 批次 E 后改为**纯执行件**:只消费建议行,自己不做决策。**2026-09-09 起 `settle` 多两种落定来源**:回执码说「该 SKU 已不存在」⇒ confirmed(`settled_by=receipt_gone`)、回执 failed/missing ⇒ ineffective(`receipt_failed`),摘要单独一行报。补它之前失败回执**没有任何落定路径**,全船队约 800 条 delete/retire 卡在 executing 数周、同 SKU 永不重删(docs/backlog.md §十三) |
| catalog_sync | ✅ 47 店全量 | 每日并跑对拍;挂调度 |
| product_ingest / product_refresh | ✅ 生产实跑(2026-08-13 所有者确认) | VPS 后配 EXPORT_TOKEN;挂调度 |
| settlement_sync | ✅ 首跑 | 挂调度(双周账期) |
| **listing / list_new** | ✅ **端到端 2026-08-13**(3/3 SUCCESS,六轮错误账收官);**变体分组 2026-08-15 接线完成**(所有者四条批复:增量归组/只查本店/沿用在架组 ID/家族>20 退单品) | 变体分组生产验收;挂调度+停旧切换 |
| match_listing(跟卖) | 代码完;试点后置(所有者:暂不用) | 启用前单店试点 |
| feed_poll / 反哺器×5 | ✅ 生产在用 | 挂高频调度(30 分钟) |
| sku_locked_heal / heal_unknown | 代码完+测试 | 等首个真实场景;随调度上线 |
| risk_sync / upc_sync / blacklist_push / brand_scrape | ✅ 均已生产验证 | 挂调度 |
| **backup** | ✅ **生产首跑完成**(2026-08-13,1554.5 MB 过校验——生产库第一份备份) | 挂每日调度 |

**功能侧代码余项**(全部非阻塞):~~变体分组(唯一业务大项)~~ **代码已落地**(2026-08-15 决策层+载荷层,2026-08-17 补多维/错位重映射/组内标题差异化),只余 list_new 生产验收 /
产品中心黑名单增量脚本(飞书表停用后才需要)/
llm_cache 清理器(暂不做,上量后再议;审核批次 C 上量时按约重议)/
~~审核迁入批次 B~E~~ **B/C/D/E 均已落地**(B:`services/audit_l1_llm.py`+`audit_models.py`;C:`workflows/product_audit.py` 全链含 LLM 层,并已进 `product_chain`/`audit_sheet` 调度;D:`workflows/audit_import.py` 一次性迁库;E:`problem_scan` / `problem_product_cleanup` 扫描件与执行件拆分),明细见 docs/audit_migration_plan.md 第十一节。
**已明确不做**(所有者拍板 2026-08-13 增补):update_listed 五字段集、
upc_audit、cli.py health、UPC 造号、退款、涨跌幅闸(暂)、erp-core 相关、
历史数据迁移(整批关闭)。**等外部**:二期审核服务(入库/审核事件接缝)、
TRO 跨仓边界(暂放)。
**运维战役**(见 backlog 第六/八节与 docs/legacy_schedules.md):生产取证 →
配 env 三件 → 挂全部调度(顺序:catalog_sync→product_refresh→product_ingest→
maintenance/list_new)→ 按域停旧切换。
**✅ 2026-08-17 全部完成** —— 验收记录见 `docs/production_cutover.md` §九。

### 2026-12-24 上架文案清洗:改字就能卖的不拒(已实施)

所有者原话:「上架文案清洗:去掉 premium quality、"到亚马逊联系我们"这类话……改字就能卖,不用拒商品」。
每月约 93 条下架是文案措辞惹的。判据一份(`services/listing_copy`),只在上架出口用;审核照旧读原文,
同批把 L3 对 `for heavy people` 的判拒放开。细节与读数见 `docs/backlog.md` §20.2。

### 2026-12-22 上架被拒的理由进产品事件与黑名单 + PFAS 类「不含」宣称拦在上架前(已实施)

所有者报两件事:「被沃尔玛拒绝上架并给出具体理由时仍然继续重新上架,被拒绝原因没有进入
产品事件,这个地方的逻辑需要调整」;「发现 PFAS 禁售违规,需要优化审核」。

- **上架被拒**:上架链只认三个写死的错误码,而沃尔玛对同一条政策每次给不同的码,其余政策拒
  都当普通失败重试(门牌 B0D8HZNG29 同一理由被拒两次,第三次照样提交)。归类函数
  2026-09-01 就写好了,没接生产。改为看该 SKU 全部报错归类 → `problem_categorized` 事件
  (带 `feed_id`)→ 够格的进 ASIN 黑名单、IP/品牌类收品牌 → 上架表终态 PROHIBITED。一处实现:
  `feed_track.record_rejects`。历史账由一次性工作流 `feed_reject_backfill` 补。
- **PFAS**:政策禁的是「PFAS-Free」这句话本身。判据一份(`services/pfas_claims`),用在审核 L0、
  上架前的源文案、LLM 写的属性、组装完的整份载荷。
  **此刻在架的品命中它只报数不判拒**(`product_audit._LISTED_REPORT_ONLY`):判拒等于次日删除,
  存量清不清由所有者看过数再定。
- **L3 提示词加「D 类」**(同日所有者拍板「加上这一类」):写的话、印的字本身违禁,本体合规也拒
  (粗口、辱骂、仇恨符号、治病宣称)。只改提示词,规则版本 `c.2026-12-22.2`。
  所有者同日定口径:部落名(Aztec / Navajo 等)当花纹名用也拒。
  **还没用生产模型验过**,合并前按 `docs/audit_step3_spec.md` §8.15 验收。
- 没做的(粗口 / Made in USA 扩词、食用粉笔、图片宣称)在 `docs/backlog.md` 第十六节。

### 2026-11-25 上架链撤掉产品占用闸与品牌占用闸(所有者定稿)

所有者:「产品占用和品牌占用已由其他流程做,取消这个限制」。`list_new` 此前在按店闸里拦
「产品占用:已属于 X」、在按行闸里拦「品牌占用:K 已属于 X」(读 `catalog.claims`,规划外店豁免)。
现在归属只在分配链写上架表之前判一次,**行上了上架表就照上**。分配链实际查的范围(对抗审查逐处核过):
`alloc_plan` 落占用时查产品 + 品牌;`alloc_push` 写上架表时**只查产品占用,不查品牌**。
撤掉的东西:`_GateState.owned_asin / owned_brand` 两个字段、`_load_gate_state` 里两次
`claims.load_active`、两道闸与 `claimed` 计数、list_new 对 `claims / brand_key / alloc_survey`
的 import。没动的:`catalog.claims` 台账本身与分配链对它的读写、本店去重闸、黑名单品牌闸
(`risk_gate`,与品牌占用是两回事)。后果要知道(对抗审查点出,所有者知情):
① 手工贴进上架表、或没走 alloc_plan/alloc_push 就 `list_new -p from_csv` 的行,没人查占用;
② **上架表上的存量行不再复核**:归属后来换了店(点释放后重分、定向清单 pair_dedup 有意保留的旧店
行)而旧店那行还开着口的,会在旧店照上 —— 上线首轮,表上「未上架理由」是「产品占用:…」
「品牌占用:…」的开口行会一次性放行(只受日配额管),上线前先筛出来过目;
③ 品牌排他在分配之后没有第二道:台账里「产品占用在 B、品牌占用在 A」的行(alloc_backfill 两个
归属独立判、`store_release -p brand=` 只放品牌行都会产生)B 店一旦不在架,alloc_push 会再派给 B;
④ 表上旧的「产品占用/品牌占用」理由文字不会自动清,超配额没轮到的行会继续挂着它。

### 2026-10-31 影刀 1.22.x 删了 `shadowbot:Run` → 改走客户端本地任务接口

**症状**:影刀升到 1.22.20 后定时任务调不动影刀 —— launchd 那条命令发出去了,
`latest.json` 却停在 10-25 10:16,日报天天「等待超时,沿用旧值」。

**根因(有证据,不是推断)**:官方公开下载的 1.22.20 / 1.22.18 安装包(arm64 与 x64)
主进程里,协议处理函数只认 `shadowbot:Homework` / `View` / `Feedback`,`Run` 分支
没了;1.21.9 还有。客户端收到 `shadowbot:Run?robot-uuid=…` 只记一行日志就返回。
官方没发过废弃公告;官方 GitHub 的 yingdao_mcp_server(2025-04)用的也正是这个写法 ——
**是入口换代,不是本仓写错**。触发这一步就失败了,所以加长超时没用。
(所有者在 Mac 上让另一个 AI 做的现场分析,四条判断全部被安装包代码印证。)

**定稿**:
- launchd 代理**只负责拉起客户端**:plist 只写主程序;只在本地接口探活不通时
  `kickstart`,**去掉 -k**(-k 会连影刀手上的任务一起杀)。
- 运行改走客户端**本地任务接口**(新 `api/yingdao`):发现文件
  `~/Library/Application Support/Shadowbot/shadowbot-cli/instance.json` 里取端口与
  令牌(每次重读,不缓存、不打印)→ 预检(探活 / 登录 / 模式 / 有没有别的任务)→
  `POST /api/v1/tasks` 拿 taskId → 轮询 `GET /api/v1/tasks/{id}` 到终态 →
  **completed 且 latest.json 新鲜才算成**(流程内部吞掉的错误也会以 completed 收尾)。
- 失败分十几类原样进摘要(没开 / 未就绪 / 未登录 / 调度模式 / 客户端忙 / 额度拒绝 /
  任务被拒 / 结果不明 / 执行失败 / 被停止 / 超时 / 完成但未写出 / 任务丢失 / 接口不匹配),
  归类词唯一出处 `services/yingdao` 的 `V_*` 常量。
- **结果不明绝不重提**:客户端回 "did not respond in time" 时渲染进程不会被取消,任务
  可能已经建好在跑 —— 只对账(看客户端正在跑的是不是这一单,再看 latest.json)。
  只有能证明没送达的(连不上、"still starting"、令牌已换、503)才同一方法再提,≤3 次。
- 超时只报不停(停止接口是异步的、没有截止时间);下一轮预检会看见它还在跑,报「客户端忙」,
  不会叠加提交。
- `shadowbot:Run` **整条删掉,不留回退**(双轨禁止;守门测试拦运行期字符串里再出现它)。
  官方 `shadowbot-cli` 在 1.22.20 安装包里根本没带可执行文件,所以不走 CLI;将来带了
  再评估**整条**换过去,不与接口直连并存。
- 新增只读体检 `yingdao_probe`(`-p run=1` 才真提交,走日报同一条路径)。
- **不加防重表**:客户端自己就拒绝并发(有任务在跑时提交直接被拒、且在扣额度之前),
  预检也看得见上一单还在跑;剩下的"顺序重跑"本来就是人要的重试。

**契约来源与可信度**:接口没有官方公开文档,端点 / 鉴权 / 信封 / 状态枚举全部读自
官方 OSS 上的 1.22.20 安装包 JS(两路独立复核;Windows 版那套 42500 端口、无令牌、
PascalCase 字段是另一套实现,**不能套用**)。**只能在那台 Mac 上核实的**:
① 应用类型用 `subscribed` 还是 `developed`(缺省 subscribed = 旧协议跑的发布版;
体检会说在哪个列表里查得到)② 账号等级与额度(社区版 / 创业版**每提交一次扣一次**
每日额度,官方口径个人版每天 5 次;旧协议从不计额度)③ 冷启动后会不会自动切进调度模式、
有没有开启动后自动登录 ④ 智能体上下文里能不能读到发现文件、连得上 127.0.0.1 ⑤ 一次真跑的
总耗时(定 `YINGDAO_TIMEOUT_SEC`)。上线步骤见 `docs/production_cutover.md` §3.1。

**✅ 2026-11-01 生产验证**(所有者在 Mac 上实跑):体检全 ✓ —— 1.22.20、端口 5000、
社区版账号(**每提交一次扣一次每日额度**)、设计器模式、机器人 UUID 在 subscribed /
developed 两个列表里都查得到;`yingdao_probe -p run=1` 按 subscribed 提交 → completed、
latest.json 新鲜,**57 店约 2.5 分钟**(`YINGDAO_TIMEOUT_SEC` 缺省 600 够用)。
上面 ①⑤ 已定,②是社区版;④还待 06:40 智能体上下文里的第一轮日报来证。
体检原先的「应用详情」一项已删:subscribed 的详情接口会额外下载发布包、读包里的
`.dev/main.flow.json` 列入参,发布包没这个文件就回 5000,而同一时刻真提交照样成功
(提交只做两项在线核对,不读包)—— 留着它只会天天报一个与提交无关的 ✗。

### 2026-10-25 变体组内取值组合撞了 → 改按单品上架(所有者定稿)

起因(所有者看换版后的预检):81刘何秀 B0GTT2Q5CX(Bed Runners)亚马逊是 color×size,
沃尔玛这个 PT 的变体属性只有 character/color/multipackQuantity/pattern/theme,size 映不上被剔,
只按 color=Rich Gold 进组 GP4GVR4B42EB —— 组里已在架一条 Rich Gold,另有 Blue Flora 3 条、
Red Flora 2 条、Red 2 条,同色不同尺寸在变体选择里一模一样。全店铺量出 860 个组、1576 个
重复成员(Bookcases / File Cabinets / Laundry Baskets / Benches 居多)。`_drop_degenerate_dims`
只管「某维度组内全同」,管不到「剔掉映不上的维度后剩下的组合撞了」,也不看在架兄弟。

所有者定:① 新上架时同一变体组里每个取值组合只留一条,撞了的**改按单品上架**(不进组,
商品照常上);② 存量 860 个组**先不动**(要动时 MP_MAINTENANCE 有 `removeVariantGroup`)。
实现 `list_new._drop_dup_combos`(跑在重映射之后、主变体去重之前),按**发出去的值**比
(`mp_conform.variant_sent_pairs`,与载荷层同一份逐属性校验):与在架兄弟比值的多重集(沃尔玛
回传 groupingAttributes 的属性名与我们的对不上),与本轮同族比 (属性名, 值);相同或互相包含即撞,
改 `mode=single, code=dup_combo`。本轮同族维度多的先、再按 ASIN 字母序先到先留。对抗审查
另修三处:单品的自占位组号(组号 = 自己 SKU)不再被当成变体组;已有在架兄弟的家族不再凭本轮
数据剔「全同」维度、映不上的维度照样送重映射;`check_spec` 预检改用最终决策,不再重算;
'00'/'0'/'000' 这类尺码不按数字并。已知边界:① 同一天先后两次上架,前一次刚提交、还没被
catalog_sync 收进 walmart_items 的兄弟看不见 —— 小批量试跑后要等 catalog_sync 再全量;
② 先到先留的那条若在预备期掉队或被沃尔玛拒,被它挤下的兄弟仍按单品上,不回补。

### 2026-10-25 MP_ITEM / MP_MAINTENANCE spec 换版 20260608 → 20260829

所有者原话:「我认为应该先升级最新版再做兼容修复」。起因是 10-24 那批 `is not a valid field`
放行前的核对 —— 报错字段几乎全是 `fabricContent` 子字段名(LLM 编的),与规范版本无关;
但核对时发现在用的 0608 已从官方版本表整版消失(推荐 0829 / 上一版 0803 / 不推荐 0703),
MP_MAINTENANCE 的 header 也是 0608。两个 feed 同日换到 0829。数字与换版步骤见 registry
`FEED_SPEC_VERSIONS` 注释和 `docs/api_blueprint.md` §5.1。所有者机器实测 0608→0829:PT 6951→6973
(+22、零消失),Orderable 23/5 不变,新增必填只涉及 5 个 PT(size 2、汽配 vehicleType 1、
Precious Metals 2 个字段),判定可以切。顺序是**先拆后切**:新版目录没拆好就
拉到改了版本串的代码,`pt_spec` 抛 FileNotFoundError、上架链全停(真遇上了:`spec_split -p base=<旧目录>`
直接拆进 registry 指着的空目录,不手改 registry)。回退:MP_ITEM 改回 0608 一个串只作短期应急 ——
0608 与 MP_MAINTENANCE 一样已不在官方表上,长期回退版是表上的 0803;MP_MAINTENANCE 不回退(维护载荷
用到的字段 0829 一字未变)。
顺带两道换版防呆(`spec_split`):源文件名是别的 feed(同版本号的 MP_MAINTENANCE 原件结构路径
相同,拆它会成功)直接拒;文件名版本串不在原件 header 的 version enum 里直接拒。**这两道从下一次换版
起才生效**:这一次在生产机上是拉代码前用旧 spec_split 拆的,文件名与「Orderable 23 / 5」靠人工核。
兼容修复(第二个提交,详见 `docs/listing_plan.md`「2026-10-25 换 spec 0829 的兼容修复」):
`mp_conform.evaluate_if` 补 anyOf/allOf/not —— 顺带查出 2026-08-12 起每个商品都多带了
releaseDate(预售才需要);新字段 `condition_notes` 不交给 LLM;条件必填在类型/枚举纠正后按
最终形态再判一遍(判对 anyOf 之后露出来的工序缺口,对抗审查实证)。三件都与版本无关,回退旧版
也不用撤。LLM 缓存:代理口径 1104 个 PT 的提示词随新版字段块变化、各重打一次,系统提示词不变。

### 2026-10-24 上架「对象数组」字段子字段名靠猜 → 连拒三次;重提后表上回执卡旧值

起因(所有者在上架表看到 feed查询日期 10-04 早于 上架日期 10-06,A109黄威威
B0H59WHW42 装饰枕套):台账里这一行 10-04/05/06 提交三次,三次同拒
`EXT_DATA_ERROR_72600149546850`。官方 spec(0703、0829 两版一致)里 `fabricContent`
是对象数组,元素子字段 `materialName` / `materialPercentage` 必填;我们给 LLM 的字段块
只写了 `items.type=object`,LLM 照标题编出 `fabricMaterialName`;mp_conform 也不看元素
内部。同一载荷走缓存原样重发,三次烧光重试上限。官方 spec 里带 `fabricContent` 的 PT
有 724 个。表上那一格则是另一个缺陷:重提只写 feedid/上架日期,回执三列留着第一次的
FAILED,反哺器只跟「上架结果」为空/处理中的行,后两次回执一条没写回。

四处修复:
- `mp_mapper._field_block`:数组元素是对象时送上子字段(`items.object_properties` /
  `items.object_required`,键名与 object 字段同款)。提示词正文不改;**Orderable 段不送**
  (所有 PT 共用,送了就全量缓存作废,且 externalProductIdentifier 的填法等于教 LLM 交出
  ASIN)。按 0829 spec 实测:6973 个 PT 里只有 1761 个(Visible 里含这类字段的)提示词
  变化、缓存失效一次,其余 5212 个逐字节不变。
- `mp_mapper.build_orderable`:LLM 出参里的 `externalProductIdentifier` 一律丢弃并告警
  (来源隐藏;只丢出参、不动提示词,不触发缓存失效)。
- `mp_conform.fix_array_items`(工序 5a):元素 schema 封闭时剔 spec 外子字段;缺元素
  必填的元素删掉;删光了非必填整字段删、必填(**含条件必填**,如 upholstered=Yes ⇒
  fabricContent)进缺失清单不提交。
- `listing_sheet.write_submit_cols`:写 是否上架=Yes/Unknown(新 feed 在途)时同一次清空
  上架结果/报错/feed查询日期,新回执照常落表(即 feed_ledger_v2_design C21 的那一条,先行落地)。
  ⚠ Unknown 行的回执仍可能被 heal_unknown 用**上一次**提交的回执回填(既有缺口,
  C22,本次未动)。
- `list_new`:open_rows 与重试通道在「No / 无 feedid / FAILED」行上重叠,同一行进两次
  队列 ⇒ 去重,保留新行那份(既有问题,一次性放行会多一条命中路径)。
- `list_new -p requeue_invalid_field=1`:**一次性放行**。重试已达上限、且台账里最近一次
  list_new 提交的报错含「is not a valid field」的行再给一轮;只认最近一次,换了错误就不再
  命中,不会无限重试。先 `--dry-run` 看摘要首行「含达上限后一次性放行 N」。

### 2026-10-24 建仓转正:`node_create` 给店铺账户新建物流中心(所有者定稿)

**所有者原话**:「我需要一个给账户添加物流中心的功能」;追问定稿:「建仓是在我有需要的
时候给信息并手动执行创建的」「国内仓收的」。推翻 `docs/multi_node_plan.md` §8「不自动建仓、
人工 runbook」与蓝图预留段的「不自动化」—— 但**不是自动化**:仍是人触发、人给信息
(`-p` 参数,不建飞书表),只是从 Seller Center 点鼠标换成 `python cli.py node_create`。
**运费模板绑定、「维护仓库」切换仍人工**,摘要提醒顺序(配模板 → 等 4 小时 → 填 FC ID)。

落地:`api/settings.create_ship_node` / `list_carrier_methods`(#38/#39,各 8/min 持久桶,
POST 不重试、三种结局三种信号)、`services/ship_nodes`(载荷纯函数 + 台账
`ops.ship_node_requests`:先 pending 再 POST、同名不重建、不明留 pending 下次反查收编、
宽限 10 分钟按兵不动)、`workflows/node_create`(DANGEROUS,永不进调度,店维失败标准)、
事件码 `ship_node_created`。守门 `tests/test_node_create.py`(载荷键集合对官方原件
`refdata/specs/ship_node_create_1.2_sample.json`)。官方文档三处空白(shippingDetails 是否
必带 / customNodeId 唯一性 / 国家码)待第一次真建实测回填 multi_node_plan 同日节。

### 2026-10-22 点名新品先审核后分配 + 定向清单落占用

`product_audit -p asins=<逗号分隔ASIN> -p refresh=1` 复用已有同轮补采闭环，
把缺资料或快照超过12小时的点名商品先采集、摄取、审核，不必先写入待上架表。只接受有效的
明确 ASIN，不与 from_sheet 混用；不修改审核标准，不绕过现有采集冷却，
未采回/未通过的仍不能进入分配池。缺省行为不变，`--dry-run` 不推送采集。

`alloc_plan -p from_csv=<店铺,ASIN 清单>`:已明确店铺的清单只登记占用(品牌 + 产品),
不写上架表、不发 feed、不自动释放;任一行不过闸整批拒绝。细则见
`docs/allocation_plan.md`「2026-10-22 定向清单落占用」。

同日复核补正:`-p from_csv=` 给空值(如 `$PLAN` 没展开)原先静默掉进**全库分配**
(缺省真跑、落几千条占用)—— 改为按键分派、空值即炸;`days / sales_days / as_of /
export` 在这条路上不起作用,带上就炸;dry-run 报「将落品牌 N + 产品 M 条」(只数真会
新落的)并点名品牌排他落到哪家;不过闸的**一次报全**(不在池的带原因:不在库 / 未审核 /
落地价…);CSV 坏行报行号、非 UTF-8 明说怎么另存。refresh=1 仍采不回的逐个原因进摘要
(原先写给空表,算完就扔),摘要与原因里不再承诺"写表 / 下轮重试"(点名刷新没有下一轮,
下一步是人重跑本命令)。

### 2026-10-22 不在营 / 已终止的店整店不维护(所有者定稿)

**所有者原话**:「有些店已经终止且凭证不启用,但维护仍然每天在跑……店铺终止则不应该
维护,凭证不启用也不应该维护」。

**机制**:`maintenance_scan` 从不按店过滤。catalog_sync 只扫能调 API 的店,停用店的
`walmart_items` 行冻结成"在架"(只有 `store_release` 会标缺席);缺席避让
(`store_absence`)又只看在营店,停用店不进缺席名单 ⇒ 扫描件天天拿冻结的旧现值对
新采的亚马逊值算差异、写建议,执行件以「凭证缺失」跳过,维护记录表天天一批「未执行」。

**修**:`maintenance_scan` 对本轮出现的店**顺序判断**(所有者 2026-10-22 纠正:「不是命中
任一条,而是先判断凭证是否启用,然后判断店铺是否终止来取定维护还是不维护」;与凭证表
连接规则同一种结构):① 凭证启用了没有(`stores.enabled_names()`,唯一在营判据)——
没启用 ⇒ 不维护、到此为止,原因只记「凭证未启用」;② 启用了再看终止了没有
(`kpi.terminated_stores`:`ops.store_kpi_daily` 每店最新一行为 TERMINATED)—— 终止 ⇒
不维护,否则维护。不维护的店:意图与截断顺延剔除、存量 suggested 整店撤销并记原因,
不混进通用撤销(那里的原因是「商品自己恢复正常了」)。①判不出(名录读不到)按启用
往下走②。
SUSPENDED 不剔(可能恢复)。名录读不到(飞书)不剔、首行喊(与缺席探测同向)。
摘要多一行「整店不维护:凭证未启用 N 店(…);店铺已终止 M 店(…)」。顺带:
`withdraw_stale` 空 keep 分支此前把 `why` 静默丢掉,补记 `detail.withdrawn_reason`。
⚠ 冻结的在架行本身不动 —— 在线表投影 / list_new 去重闸仍会看见它们。标下线照旧是
`store_release -p dead=1`,但它**只认「启用」**:已终止却还勾着的店它不处理,要先在
凭证表取消勾选,再 `--dry-run` 看名单(dead=1 缺省真跑,还会释放占用)。
**配套守门**(对抗核验):名录读不到只接 `feishu.FeishuError`(编程错误照炸);名录读回
**空集**也当读不到(「启用」整列没返回时不至于全船队停维护、存量建议全撤);不维护的店
不再在「缺席避让」「受管仓校验失败」名单里重复点名;空 keep 撤销 SQL 提成模块级常量
`_WITHDRAW_ALL_SQL`(参数铸型守门扫得到);「每店最新一行」状态的 Python 侧唯一公开取数口
`kpi.latest_store_status`,终局取值 `kpi.TERMINATED_STATUS` 与店铺事件账本共用。

**扩到另外两条链**(所有者 2026-10-22 追加:「也按同样两条规则排除」「要一起排除」):
- `problem_scan`:同一道顺序判断,不维护的店**整店不处置**(扫描来源与审核来源都剔;
  存量建议两个来源各自整店撤销,原因「店铺不处置(…)」;通用撤销排除它们)。9-10 定稿
  「非 ACTIVE 店照扫照建议」对 SUSPENDED 等**未终止**的店不变。只挡处置建议,观察面
  (归类事件、黑名单收集、K 类信号)与缺席避让同款不连坐。
- `product_refresh`:凭证未启用的店的在架 ASIN 不再推采集(冻结行推了只是白耗采集
  预算);首行报「凭证未启用的店独有的 ASIN N 个不推」;原有的「店铺非 ACTIVE 不推」
  不变(它就是这里的第②步,比"终止"更严)。①判不出时不剔、首行喊。
- 判据收成一份:`services/stores.enabled_or_note` / `closed_verdict` / `closed_names`。
  两个扫描件整套共用;推采集只共用第①步。workflow 里不再各写一遍。

### 2026-10-21 连不连、怎么连只由凭证表决定:勾了启用才连 → 填了代理必走、没填即直连、半配拒跑(所有者定稿)

**所有者原话**:「我需要修改连接凭证的规则,填写了代理的,必须使用代理连接,
填写了代理但是代理连不上的按原逻辑处理,如果只填写了沃尔玛 api 凭证但是没有
填写代理的,就走直连」;追加:「半配排除并点名,多店直连只告警不拦,还有一点,
如果我多个凭证使用同一个代理,也是需要允许的」。

**这条取代原「严禁直连」红线。** 原规则的来历是旧仓的安全缺口(`load_stores`
的过滤是唯一防线,api 层本就接受 `proxy=None` 并正常直连,见
`docs/legacy_survey.md:93`),背景与改写全文进了 `docs/conventions.md` §一。

**判据唯一出处 `services/stores.proxy_of`**,三岔:

| 代理三件套(类型 / IP / 端口) | 判定 | 产出 |
|---|---|---|
| 填齐(账号密码可选) | 走代理 | 代理 URL;**连不上不许退成直连** |
| 五个字段全空 | 直连 | `proxy=None` |
| 只填了一半 | **整店拒跑 + 点名** | —— |

1. **半配这一档是代码加的**(所有者批):填了一半说明本来要走代理,只是端口
   打错 / IP 填成 `0`。当「没填」处理 = 拿真实店铺凭证裸连 = 店铺关联封号那条
   红线。判不准就不跑 —— 猜错的那个方向不可逆。八种半配形状有参数化回归钉着。
2. **连不上照旧**(所有者明确要求「按原逻辑处理」):`StoreProxyError` →
   `diagnose` 归「代理无效/代理波动」→ 串行补试 → 缺席点名 → 链尾重赛(§四)。
   **不许加"代理 ping 不通就改直连"的兜底** —— 换条链路重试 = 用裸连替代理。
3. **多店共用一个代理:允许,零改动即支持**。配额按 `(store, endpoint)` 计,
   `api/_client` 的令牌桶按 `(client_id, bucket)` 记,共用代理的店**不抢配额**;
   共用的只是那条出口的带宽与连接池(`_client_pool` 按代理 URL 池化,握手还能
   复用)。⚠ 顺带改掉了三处把「每店有自己的固定出口代理,店铺之间不共享出口」
   当 `STORE_WORKERS=24` 论据的注释/文档(stores.py 头注、README 并发表、
   production_cutover §并发)—— **结论不变、理由换成令牌桶的键**。
4. **只告警不拦**(所有者定):`_log_egress` 每轮点名"直连几家(多于一家额外
   警告共享出口)/ 半配被排除几家 / 哪几家共用一个代理"。代理口令**不进日志**,
   标签只到 `host:port`。共享出口的关联风险由所有者承担,代码负责忠实执行 +
   看得见 —— 2026-09-19「未启用店被拉取」就是靠人眼从日志发现的。
5. **api 层只执行不判**:`proxy=None` 即直连写进 `api/_client` 文件头契约;
   新增 `_norm_proxy` 把空串/空白归一成 `None`(`httpx.HTTPTransport(proxy="")`
   会抛 `ValueError: Unknown scheme for proxy URL`,与 `None` 只差一个空串,
   却是 transport 构造期崩掉)。`StoreProxyError` 加 `direct` 标记:**仍然
   子类化 `httpx.ProxyError`**(全仓 `except httpx.ProxyError` 分支必须照样接住,
   否则重演 2026-08-26 整链停摆),只有归类词按它分流 —— 直连店归「网络未达」,
   不报成「代理无效」把人指去改一个不存在的代理。

6. **「启用」的缺省翻成"不启用"**(所有者同日追加:「要根据是否勾选启用来决定
   是否连接,没有被勾选的是不允许连接凭证的」「这应该是顺序判断,勾选了启用才会
   连接,连接的时候按照我定的规则来」)。**只有明确勾了才算启用**,判据仍是
   `services/stores.is_enabled` 这一处(不拆成"连接一套、在营一套",那是双轨)。

   **为什么必须和上面五条同批上**:第 1-5 条扩大了拉取名单(此前「有 ClientId
   但没填代理」的店被整店过滤,改完全部变成"能调 API"),而凭证表 530 行里有
   431 行「启用」是空的 —— 飞书对**从未勾过**的复选框**整个字段不返回**(勾过
   又取消的会老实回 `False`),原口径"缺省视为启用"把"查无此字段"当成了启用。
   2026-09-19 谭总1/谭总3 被拉去跑就是这么来的,所有者当时只能手工把复选框点
   两下。只改出口规则而不翻这个默认值,等于让那 431 行里"填了凭证、没填代理"
   的店自动开始直连。翻了之后:**没勾启用的,连都不连。**

   原口径的理由是"旧 xlsx 无此列" —— 列在表上、所有者在用它,理由已不存在。

   ⚠ **连带:治理 diff 会误报 431 条 high。** `store_config` 的配置快照里存着
   旧口径下的 `enabled=True`,新口径读成 `False`,`store_watch`(调度表里唯一的
   消费方)下一轮会把这 431 家报成「启用 True→False」,而 True→False 是 high。
   凭证表一个字没动,只是解释变了。**解法用该模块本来就为这件事设计的机制**:
   `SNAPSHOT_VERSION` 提到 **v3** ⇒ 版本不同那一轮当首次快照(不产事件、覆盖
   快照、摘要明说"没有可比的上一版"),下一轮起正常比对。代价是那一轮的限额表
   改动少比一次,是该机制自带且有文案告知的既定代价。
   顺带把 `test_version_migration_...` 的断言改成照 `sc.SNAPSHOT_VERSION` 取值、
   不写死版本号 —— 每次提版本都要改测试的话,改的人会倾向于不提版本。

   ⚠ **手动链此后把这 431 家当停用**:`claim_audit` / `alloc_plan` / `alloc_push`
   / `alloc_backfill` / `alloc_stores` / `store_release` / `sku_migrate`。逐个核过,
   **它们全都不在调度表里,不会自动跑**。但 `store_release -p dead=1`(批量清
   死店)会把它们算进死店,而那条命令**缺省即真跑** —— 跑之前必须 `--dry-run`
   把名单看一遍。没有任何代码会自动释放占用(allocation_plan §六),这条不变。

**配套只读闸 `python cli.py egress_preview`**:把这套**顺序判断**原样摆出来 ——
勾了启用 → 才连接 → 按代理规则;每一步被挡下来的店逐个点名(「没勾启用」还分
"从未勾过"与"勾过又取消",前者是最容易被当成"开着的"那种)。只读一次凭证表,
不调沃尔玛、不写库、不写表、不碰快照。判据直接调 `is_enabled` / `proxy_of`,
判据一改输出跟着变。

### 2026-10-19 维护落定前移:同一产品的价格/库存不再隔一天才维护一次

**所有者发现**:「同一个产品的价格、库存的维护总是隔一天才有一次」。生产实证:谭总23 /
A9NV2CGP689D 的库存建议 suggested_at 恰为 09-09、09-11、09-13、09-15、09-17、09-19。

**机制**:`ops.dispositions` 的部分唯一索引只允许同 (店铺,SKU,动作) 有一条未落定行,
`suggest_many` 撞上 `executing` 行是 no-op;而维护三类的落定(`settle_maintenance` +
`expire_executing`)此前在执行件 `maintenance` 开头,链序是 `maintenance_scan` →
`problem_scan` → `maintenance`。于是 D 日提交 → executing;D+1 扫描件按今天的现值
算出意图,撞昨天的 executing 写不进(摘要「写入 N < 意图 M」就是它);执行件随后才把
昨天那行落定,但今天的建议已经没写进去 ⇒ D+1 不动;D+2 才重新建议。凡是亚马逊侧
天天在变的 SKU,维护频率被砍半。判据其实藏在调度顺序里(违反"调度顺序不许承载判据")。

**修**:落定 + 超期放行移到 `maintenance_scan` **写建议之前、同一事务**;执行件不再落定
(双轨禁止)。preview / --dry-run 不落定(它连建议行都不写)。落定按全船队判(不按
`-p store=` 收敛):判据只看观测(`last_seen_at > executed_at + 2h`),单店重跑时别的店
的行判了也是对的;没观测到的(缺席店)照旧 executing。摘要「上一轮落定」「超期放行」
两行随之从执行件移到扫描件,数字并进扫描件**首行**(链通知只发首行)。破坏类的落定
不动(删除不需要天天重发)。
**配套修正**(对抗核验发现的阻断项):执行件摘要原先靠「上一轮落定」那行占住首行;
落定移走后,`TITLE_SYNC=False` 下首行会变成「⛔ 标题维护已整路停闸」,而 cli 约定首行
以 ⛔ 开头 = 前提不成立、什么都没做 ⇒ 判 refused、链停、problem_product_cleanup 被跳过、
链尾重赛不触发(feed 却已发出)。改为 ⚠ 并排在结论行之后,守门用例钉住三种情形
(真跑 / dry-run / 无建议)首行都不以 ⛔ 开头。
**上线后要盯**:持续改不生效的 SKU(判 ineffective 后又重建议)从隔天重发变成天天重发,
配额与维护记录行数随之上升;看扫描件首行「未生效」数是否长期居高。

### 2026-10-14 product_chain 的 L0 扫描面:在架即扫,不看是不是 pass(所有者定稿)

**所有者原话**:「此刻仍挂在沃尔玛目录上就需要扫,不一定 pass,因为有时产品有些
变化,数据库会把该产品翻为 pending」。`product_audit -p mode=online` 的候选谓词从
`audit_status = 'approved'` 改为 `audit_status IS DISTINCT FROM 'rejected'`:在架的
approved / pending / 从没审过(NULL)都进 L0。此前 product_ingest 在 slow_hash 变了
时把 approved 翻回 pending,这批仍在架的品整整漏在每日黑名单扫描面外。
**只排 rejected**:已是终判、problem_scan 按 `rejected_still_listed` 本就建删除建议;
且它命中后 status 不变 ⇒ 永不退出候选,每天重命中一次就重写一次 runs/hits/events
—— 还会把 `audited_at` 天天推到 now(),让 `repts` 通道的候选谓词
(`c.changed_at > p.audited_at`)永远查空,并让视图 `rejected_after_listing` /
`audit_reject_times` 被每日事件污染。rejected 行要刷黑名单理由走专用通道
`-p rerule=<规则码> -p stages=L0`。
L0 未命中仍不落结论、不盖版本、不写 pass(approved 仍 approved,pending/未审仍无
结论;它们的全链重审仍走缺省谓词 —— 调度里只有 audit_sheet 18:10 跑缺省谓词且只对
上架表里的 ASIN,其余靠人工 `mode=pending` / 缺省跑)。`mode=pass`(全库 approved
的人工通道)不变。

### 2026-09-25 每店单品最大库存 + 维护补回门槛 5 + node_clear 改为库内数据批量清旧仓(所有者定稿)

**需求**:按店限制在线商品的库存。限额表新建「最大库存」列(**不复用「库存特殊
要求」**:那一格的 "0" 是整店停售开关,数值规则混进去改一个数就可能误触停售)。
留空或 0 = 不限。

**门槛与最大库存各管一件事**(所有者定稿,同日纠正了头一版"≥N 写 N、<N 写 0"
的口径 —— 那一版把"亚马逊库存要多"这件门槛的事错算到了 N 头上):
- **门槛决定卖不卖**:全局常量 `amz_source.MIN_INVENTORY` = 5。亚马逊库存低于
  门槛:上架侧不上架,维护侧写 0;
- **最大库存 N 决定卖多少**:过了门槛,写 min(亚马逊库存, N);没设 N 写原数。
- 所有者的两个例子:门槛 5、N=3 → 0~4 件为 0,5 件及以上为 3;门槛 3、N=5 →
  0~2 件为 0,3 → 3,4 → 4,5 件及以上为 5。

**其余定稿**:
1. 新列「最大库存」,读列唯一口 `store_limits.stock_caps`。
2. 门槛保持全局常量 5,不做按店配置。
3. **维护也补回门槛 5**:亚马逊 <5 写 0,**所有店**(此前 1~4 件照写原数,
   是旧系统「同步时 <5 推 0」没迁过来的漏项)。
4. 上架低于门槛 = **不上架**,理由「亚马逊库存不足5」(数字跟常量走)。
5. 「页面显示有货但没数量」不单独处理:所有者确认采集侧(amazon-scraper-v4)
   有货时都拿得到数量,不为它造额外的分支。
6. 跟卖品铺货不管。7. 非 amz 来源 / 未发布的在架行不管。8. 低于门槛被写 0 的
   商品先不删(长期缺货删除窗口不变)。
9. **改码不封顶**:`sku_migrate` 给新码带的仍是旧码最后观测的沃尔玛库存,
   超过 N 的由下一轮维护纠正(所有者定稿,不是漏做)。

**实现**:换算唯一实现 `store_limits.stock_for(stock, cap)`(先门槛、后封顶,
判定码 no_count / below_min / store_cap),上架 `list_new` 与维护
`maintenance_intents.inventory_intents` 同调一个函数;维护侧判定码直接作原因码
(此前"没采到写 0"原因码为空,摘要里混在「-」一栏);扫描首行加「封顶 N」,
预览按店摊开;上架闸门行加「按本店最大库存上架 N 行」。
配置留痕:「最大库存」设上/撤掉记 high,调数值记 mid。

**多仓店**:维护链只往受管仓写 N,旧仓存量还在,可售 = 两者之和,上限被绕过。
`node_clear` 改为**只用库里的数据、批量发 feed**(所有者定稿):不调接口读库存、
不逐条写,从 `catalog.item_node_inventory`(catalog_sync 每轮按「SKU × 仓」刷新)
查出要清的「SKU × 旧仓」,按「店 × 旧仓」分批用 MP_INVENTORY feed 写 0,结果由
feed_poll 回写。**判断条件(所有者定稿)**:维护仓以外有货就清,不看维护仓里有没有
这个 SKU。同日先试过"维护仓有记录才清"(8 月 31 日那道「只清已接管」闸的库内版),
空跑发现它会让两类商品永远清不掉:维护链判目标为 0、所以从不写维护仓的亚马逊
商品(旧仓的货继续卖),以及没有任何链管的非亚马逊商品 —— 所有者定稿去掉这层
限制。维护仓还没有记录的商品清完在所有仓都是 0:亚马逊来源目标 >0 的与跟卖的
由下一轮维护往维护仓补货,非亚马逊来源的就此停售(所有者知情接受);为缩短空窗,
先跑维护链、等第二天早上的同步,再跑 node_clear。受管仓必须校验过;维护仓
永不清;同步时没给 shipNode 的数量不碰;不带 `-p store` 即所有配置店一起跑,店间
并发、失败店串行补试一遍。用 feed 给 Virtual 节点写 0 没有实测记录,第一次真跑先
只跑一家店看回执。

**上线须知**:首轮维护会把各店亚马逊 1~4 件的在架品一次性写 0(所有店),摘要
「清零合计」里的 below_min 就是这批;0 库存是否会被沃尔玛转成未发布(那样
problem_scan 会删)仍只有代码注释、无生产记录,真跑前先按 PR 说明的 SQL 核一遍。

### 2026-09-26 实际结果新口径:只判期限后第一次观测、同参数又改过不判、库存不判(所有者批,已实施)

所有者:「合并 pr,新口径下,库存不观测结果」。`services/feed_effect.judge` 改为每店窗口
(上一次观测, 这一次观测]:只判落定期限落在窗口里的明细,错过这一次的不再补判;上一次观测记在
`ops.cursors` 'feed_effect:observed'(与判决同事务,空跑一起回滚),某店第一次出现只记基线(不补判
存量);观测前同一参数又改过(后续同参数 feed、单品 PUT 改价)不判;**库存(inventory / MP_INVENTORY)
一律不判**。判定暂停解除,「回看 7 天」删除。上线后第一轮 catalog_sync 只记基线,第二轮起出判定。

### 2026-09-26 日报链卡 44 分钟:实际结果查询逐条全表扫 → 修复 + 全仓同类排查;实际结果判定暂停(新口径同日批,见上条)

生产 06:40 daily_report 链的 catalog_sync 在「实际结果」一步跑了 44 分钟不报错:候选查询对 1.88 万个
候选逐个 LATERAL 捞 `ops.dispositions`,feed_id 无索引、每个候选扫 65.8 万行,库里没设查询超时。
已修:整批 join + `dispositions_feed_sku_idx`、本步 5 分钟超时、连接缺省 30 分钟超时、连接名带工作流。
所有者要求全仓排查同类问题:四路审查 + 沙箱按生产量级实测,修了 list_new 弃码计数、UPC 池逐对扫描、
四处 LATERAL 读 latest_snapshot 视图、order_audit 每小时快照查询、维护链 15 天窗口整表扫、上架链
整本账本聚合、problem_scan 归类签名、sku_migrate 新鲜度、清理链当日计数(清单见 db_schema.md
「同款第二次」)。所有者同时指出「回看 7 天」口径判不准(同一参数一周内可能改过多次)⇒ **判定暂停**,
复核与新口径提案写在 feed_ledger_v2_design.md「〇.8」,待拍板。

### 2026-09-25 pending 对账:只读反查,查到收编、到期落 failed,不自动补交(所有者批,已实施)

所有者:「pending 按你的建议做」—— 推翻 2026-08-16「pending 不做对账器,遇到了再说」。pending =
POST 结局不确定、没拿到 feedId,**不等于没提交上**。feed_poll 每轮先跑
`services/feed_track.reconcile_pending`:原工作流还在跑的不碰(它可能正在当场结算,这时收编会让
它自己的反查判未达去补交);发送标记为空 ⇒ failed「未发出」;反查(只读 GET /v3/feeds,按发送
时刻开窗、翻页,条数精确 + 明细 SKU 集合完全一致、恰好一条)查到 ⇒ 收编,下轮起按落定期限追踪;
落定期限内查不到 ⇒ failed「提交未确认」;查不动 / 核不清 / 店不可调用 ⇒ 期限 + 24 小时后同上;
09-25 之前的存量 pending(没记条数)⇒ 期限 + 24 小时后同上。**不自动补交**:落 failed 只是解锁
载荷,再发由原工作流下一轮按原方法。feed_log 加 5 列(item_count / skus / post_started_at /
recon_count / close_basis),每种 failed 都带依据。顺带修正反查候选只排除同类已记账 feedId 的
缺口(改为按店、不分 feedType)。上线:`db_init` → `feed_poll --dry-run` 看「pending 对账」三档。

### 2026-09-25 feed 结果按官方期限收口 + 实际结果分表 + 观测驱动的自动重做改交人工(已实施;pending 同日另批,见上条)

所有者拍板(docs/feed_ledger_v2_design.md「〇.6」):期限「按官方值、不加余量……不猜测,不凭记忆
回答」—— 当天逐页抓官方原文重核(refdata/walmart_slas.tsv):改价 15 分钟、库存 4 小时、建品/改品/
跟卖 24 小时、停用 48 小时、删除 72 小时;**跟卖从 72 改 24**(美国站页面已无「无法导入时 72 小时」)。
读不到明细:404 到期即「无法查询」,其他错误宽限 24 小时。七处观测驱动动作按建议:顽固双击停用改交
人工、改码观测超期改 stalled、维护表 3 天时钟删除、在途闸去 48 小时上限(改为 feed 未收口)。实际
结果第一版覆盖改价/库存/标题/上架/跟卖/停用/删除,复核清单 `feed_poll -p review=1`。
**pending**:所有者问「说明可能没提交上?现在的逻辑是什么样子的」,已答(pending ≠ 没提交上;
现行只告警、永不老化),建议只读反查 + 到期落 failed「提交未确认」+ 不自动补交 —— 同日批准,见上条。
实施:b4b8b67(①)、9563d61(③)与实际结果那一提交(②);上线前 `db_init` + `feed_poll --dry-run`
看首轮收口条数。

### 2026-09-25 所有者修正 v2 方向:feed 结果与实际结果分开(待拍板,未实施)

所有者:「以前的设计……把 feed 结果和实际结果混在一起了,但实际上是两个东西,应该分开」。
**feed 结果**只答"沃尔玛说它执行了什么":按 feedType 官方期限追踪,汇总终态后读明细落定,
最迟到期限读明细强制落定。**实际结果**只答"线上变没变",只有生效 / 未生效,给人看
(feed 成功 ∧ 未生效进复核清单),不挂新的自动化(「目前来说没有必要」)。修正方案写在
`docs/feed_ledger_v2_design.md` 顶部「〇」节:期限表、每轮规则、新终态词(超期未完成 /
未知状态 / 无法查询 / 提交未确认)、实际结果表、现有 7 处观测驱动自动动作的留 / 停建议、
09-24 草案作废清单(effect 维度、lapsed / 可重开、观测核验入账)、5 个待拍板项。**拍板前不动代码。**

### 2026-09-24 feed 台账 v2 设计草案(待拍板,未实施)

所有者:「提交 feed 后,每种 feed 的查询和落账……每种可能在数据库里都要有有事实依据的终态」。
两轮只读工作流(读码 + 对抗复核 → 29 个根因簇 → 三方案评审合成 + 完整性审查)产出
`docs/feed_ledger_v2_design.md`:现状表、29 簇、状态模型(回执维度 / 观测维度分开,新增
终态 `lapsed` =「回执不会再来」、每次提交尝试一行 `ops.feed_attempts`)、表结构草案、
9 批落地顺序、17 个待拍板项(D1 推翻 08-16「pending 不做对账器」)。**拍板前不动代码。**

### 2026-09-24 feed 汇总停更:超 1 小时仍非终态的改读明细,全部有结论就按明细收口

**所有者实证(09-23)**:A131吕灿荣 改价 feed(71 SKU,09-22 14:22 提交)汇总 31 小时
停在 `INPROGRESS / 成功 0 / 失败 0 / 处理中 71`,`modifiedDtm` 不动;**明细 71/71
SUCCESS**,71 个价格 09-23 13:01 已观测到、14:08 判定生效。同轮 16 条跨店改价 feed
(1,960 SKU)同样。**价格早已生效,卡住的只是沃尔玛的 feed 汇总/收口。**
本地一直挂 `submitted`,因为 `poll_feed` 汇总不终态就不翻明细;`-p probe=1` 还按汇总
计数判「沃尔玛确实还在跑(全部待处理)」,09-23 那次排查被它带偏成"一条都没处理"。

已改:`poll_feed` 对提交超 `feed_track.HEAD_STALE_HOURS`(1h)汇总仍非终态的翻明细 ——
终态 SKU 落账(不标 missing、不重写已落定行);台账 SKU 全部有终态 ⇒ **按明细收口**
(feed_log done),摘要首行「按明细收口 N:沃尔玛汇总停更」。闸只由 feed_poll 全局轮询开,
product_clear / sku_locked_heal 的即时轮询不变。`_verdict` 不再按未终态汇总的计数下结论。
这就是 09-11 挂着待拍板的「缺口 ②」,本次实证等于给了答案(`docs/feed_closure_audit.md` §三.4)。

**仍待拍板(不变)**:明细里一个结论都没有的 SKU 等多久判死、判死后防重闸开不开。
旁记(所有者提):改价走的旧版 `feedType=price`(PriceFeed 1.7)属已 Deprecated 的
Price Management 族(sunset 只写 2026),迁 `PRICE_AND_PROMOTION` 另排(backlog §十五);
不能断定它是本次的直接原因。

### 2026-09-19 多仓生产缺陷:校验失败整店跳过只跳了摘要,意图照发到默认节点

所有者发现配置了「维护仓库」的店同一 SKU 两个节点都有货(含配置后才上架的
商品,旧节点按设计不该有货)。取证:谭总23 / A9NV2CGP689D 09-17 的库存建议
`detail.ship_node` 为 NULL、走 legacy 通道写到默认节点(受管仓值没变 ⇒
ineffective),当天该店 235 条无节点建议全部执行,而同日扫描摘要写着
「校验失败整店跳过:…谭总23」。根因:`managed_nodes()` 的 `skipped` 只被
摊进摘要,`maintenance_scan` 没剔意图,`_node_of()` 对不在 `managed` 里的店
返回空 ⇒ 意图不带节点 ⇒ 执行件按未配置店走 legacy。修两道闸:扫描侧整店
剔除 + 首行点名 + withdraw 护住存量行;执行侧 `_hold_nodeless()` 重读配置,
配置店的库存建议缺节点就扣下不发(留 suggested、表上「未执行」)。存量双节点
货按 runbook 跑 `node_clear`。全文 `docs/multi_node_plan.md` 2026-09-19 节。

**追问根因(所有者:「治标不治本」)**:日志 15 条失败全是校验链第一跳(经代理换
token)断了 —— 09-17 三家 3 秒内同报 SSL EOF(出口抖动窗)、09-18 A131 代理账号错、
A085/A156 Malformed reply;09-06 三家走的是「不在可调用店铺列表里」无日志分支。
根子是"每天每进程从零来一次经代理、零重试的远程读,读不到当不认识,结果不落
记忆"。根治(所有者选 B+C):校验记忆落库 `ops.node_validations`(§3 原句「缓存
一天」的落地,保鲜 24h 不调沃尔玛;读不到沿用 ≤30 天旧记忆并计数;只认沃尔玛的
明确否定)+ NodeConfigError 拆「填错/读不到」两类 + 读不到走 `serial_second_pass`
补试 + 200 空解析抛错不缓存 + 摘要首行「店(归类词)」+ 无日志分支补日志。
`get_token` 加重试未做(全局锁内,所有者未拍板)。
### 2026-09-23 点名模式缺省不设淘汰线(所有者定稿)

**起因**:所有者问「我选的产品可能评论很少,这个计算公式会导致很多产品无法
过闸」。算了一遍:点名的品从没在我们店上过架,销量加分(40 分)恒为 0,上限
只剩口碑 60 分;评论数占 4 成、1000 条才记满 —— 无销量时 4.5 分要 20 条评论、
4.3 分要 100 条才过 40,**4.8 分零评论也只有 36 分**。这条线量的是"证据多不多",
不是"品好不好",而点名的品是所有者亲手挑的,挑选本身就是质量判断。

**定稿**:「点名模式默认不设淘汰线」。`alloc_plan -p from_sheet=1` 缺省
`cutoff=0`,要筛就 `-p cutoff=30` 这样临时加;硬闸(落地价 / 库存)与四道店铺闸
照旧;产品分照算照写,只管发牌顺序。**公式与全库模式的 40 一字不动** ——
那条线的松紧是跟着 60/40 权重一起调的,改公式全库几十万个品的排序会一起变。
取代 09-17 条目里「缺省仍 40,到时候再考虑」那一句。

### 2026-09-17 点名分配:只分「产品分配表」里点名的 ASIN(所有者定稿)

**所有者原话**:「现在分配策略是用整个库来做的,我有新的需求,有时候我会选
一些品,然后我需要对这些品进行分配。大的限制用原来的那一套,但是我只对表格中
的产品做分配」。规则全文见 `docs/allocation_plan.md` 口径 #19;这里只记决策。

1. **同一个工作流,不新开**:`alloc_plan -p from_sheet=1`。同一个引擎、同一套闸
   (四道闸 / 容量 / 配额 / 品牌排他),只换候选池 —— 新开一条工作流就是第二套
   分配口径。候选池在 SQL 里筛(`product_pool.load(asins=)`),不拉全库。
2. **驱动表** = 飞书「产品中心」文件里的「产品分配」工作表(`registry.ALLOC_SHEET`,
   与在线产品总表同一文件,token 复用,.env 只加 `FEISHU_ALLOC_SHEET_ID`,值由
   所有者手填不进代码)。17 列,**运营只填 ASIN**,其余 16 列脚本写满;按表头名
   定位列 —— 认列算法从 `listing_sheet` 搬到 `services/sheet_layout` 一份共用。
3. **四条所有者拍板**:分配即占位、上架仍手动搬(不用 alloc_push);已在架的品
   店铺列写它在架的店 + 「是否在线」写 是;品牌/ASIN 已被别店占 → 定向回占用店
   算成功;「流别」只写 自由流 / 定向流 / 未分配,细节全在「未分配原因」;「店铺」
   已填的行重跑跳过(所以 dry-run 不回写表)。
4. **发牌序走甲1**:`fit` = 缺口比例、梯队拍平。起因是所有者追问「店的顺序是
   怎么算的」—— 复盘发现 §7.5 设计的店铺适配分从未落地(`fit` 恒 0),全库模式
   第一圈按店名字母序;点名池小、一圈发完,第一圈就是全部结果。全库模式一字
   不动(`_build_stores` 一个开关)。
5. **两道新闸**:`-p batch=` 不许与 from_sheet 连用;**不认识的 -p 参数一律炸**
   (`fromsheet` 打错一个字若被静默吞掉 = 全库分配并真落几千条占用,而占用撤不回)。
6. **先落库再回写表**(防重纪律):回写失败首行点名、占用已在,重跑按定向流
   补写不重占。

### 2026-09-14 维护链接入二手/翻新:清零 + 沿用 15 天窗口删除(所有者定稿)

**所有者原话**:「maintenance_scan 需要增加功能,对于二手商品,库存设置为 0,
然后沿用 15 天无货就删除的逻辑」。

**判据来源**:采集侧 amazon-scraper-v4 commit `9c70ce0`(2026-09-14)新增
`offer_condition`,随采集载荷落 `snapshots.raw`(与 `is_customized` / `is_fba` /
`stock_status` 同款:契约字段表未列为一等字段,但导出的 `_raw()` 是"裁剪后的
原样载荷",本键不在剔除清单里)。键名登记 `registry.AMZ_OFFER_CONDITION_KEY`。

1. **判据反着写**(`services/maintenance_intents.used_offer`,唯一出处):除
   `N/A` / 空 / `New` 之外的任何取值都算非全新。采集契约钉死两件事 —— 取值域
   (Used 四档 / Open Box / Collectible / Renewed / Refurbished)全是非全新;
   **全新品也是 `N/A` 而不是 `New`**,所以 `N/A` = 未知 ≠ 全新。反着写才对新增
   档位免疫;正着列白名单会静默漏掉新档位,而漏掉的方向是"当成全新继续卖"。
   ⚠ **未采到一律不算二手**(与 `is_fba`、定制品闸同向):把未知当二手会让无辜
   商品先被清零、再被窗口删掉,而删除不可逆。
2. **清零**:`classify` 加一档,返回 `("inventory", "used_offer", …)`,排在
   渠道不符与无货三档**之前**(三条都命中时动作一样,但处置完全不同,排在后面
   会被天天几百条的缺货盖住)。删除仍压过一切。
3. **15 天不用另写**:`_SQL_LONG_OOS` 的判据本来就是"窗口内有没有一条本店卖得了
   的观测",二手接成**第三类观测**即可,与 2026-08-25 加渠道那一维同一种改法。
   ⚠ 最容易漏且漏了不报错的一处:二手 offer 通常**有货**,必须从 `sellable_obs`
   里剔掉,否则每条观测都算"卖得了"、窗口永远熬不满 ⇒ 清零了却永远删不掉。
   删除原因码分三档:`二手 N 天` > `渠道不符 N 天` > `连续无货 N 天`。
4. **顺带挡住改价**(超出所有者字面要求的一处,已在 PR 里点名):`price_intents`
   此前只在 classify 判 **delete** 时跳过,而二手返回的是 `inventory` —— 只看
   delete 拦不住它。而采集契约原话是「二手 offer 的 current_price 是二手价,与
   全新价不可混用」(实例 B0G449YVHD 采到 $20.70,卖家 Amazon Resale),改价链的
   落地价正是 amz 现价 + 运费。不挡的结果是把全新品的售价改成二手价那一档,
   算得出来、看着也正常、没有任何一侧报错。与"配送方式未知就不改价"同一条纪律。
5. **首轮验证**:采集侧该功能自称**未经真实页面验证**(开发环境没有 Amazon 通道、
   无可回放语料),DOM 若已变则**静默全部返回 N/A**。在我们这侧的表现就是
   "一条二手都判不出来",所以**一直是 0 不等于没有二手**,首轮真跑要对着
   `registry.AMZ_OFFER_CONDITION_KEY` 头注那条探针 SQL 核命中数,别只看摘要没报错。

### 2026-09-11 feed 轮询摘要口径修正(卡死的在途 feed 不再谎称"已落定"、不再逐轮复读)

**所有者实见**:飞书里五行 feed 明细每 30 分钟原样再来一遍,「似乎是固定文案」。

查因:`poll_feed` 只在残留为 0 时调 `mark_feed_done` —— feed 自己终态了、但明细
里还有 SKU 卡在 `INPROGRESS` 或枚举没认出来(unknown),行就留在 `ops.feed_log`
里下轮重查。而摘要只看 `feedStatus` 就写"已落定",`落定 N` 每轮把同一个 feed
重数一次。**在途行永不老化 + feed_poll 挂 0/30 分两班 ⇒ 同一段明细一天播 48 遍。**
GET feeds 是 5000/min 的大桶,不烧配额;伤在防重闸 —— 在途行拒绝同载荷重提,
那批 SKU 的那个动作再也发不出去(与 `pending` 卡死同构,
见 `docs/feed_closure_audit.md` §三.4)。

已改(**纯摘要口径,零业务判断变更**):收工判据收口到 `feed_track.unresolved()`
一处(`poll_feed` 与 `poll_all` 共用);终态有残留时改报「已终态,但 N 个 SKU
未落定,保持在途下轮重查」且不计入 `落定`,残留含 unknown 时点破"枚举可能已扩";
在途超 `FEED_QUIET_HOURS`(2h)的折成一行点名(几个/最久多久/怎么查),
不再逐轮复读;`_FEED_LABEL` 补齐八个 feedType(裸 `MP_INVENTORY` 不再出现),
守门测试拦遗漏。

摘要里的 feed_id 是截断的(头 18 位),而人手上再没有别处能拿到完整码
(所有者:「我找不到这些 feed 的完整的码了」)⇒ `-p feed_id=` 改为认**前缀**
(撞多条摊开候选,绝不拿半截码去问沃尔玛),并新增 `-p stuck=1` 列在途清单
(完整码 + 卡了多久 + 每条现成命令,只读台账)。

**待所有者拍板**:在途 feed 等多久判死、判死后残留台账行落什么状态、防重闸
开不开(删除/停用重发无实害,`MP_ITEM_MATCH` 对可能已成功的 SKU 重发会新建
listing,不能一刀切)。拍板前系统**不自动放弃任何在途 feed**。

### 2026-09-10 问题商品链改为「按原子归类处置」+ 次要原子落库 + GATED 类目前置封禁(所有者定稿)

**所有者原话**:「扫描面不再限制,按分类结果处置,即所有状态的产品都需要扫描,
可恢复与不可恢复需要区分,但在我们的系统内,报错原因是单独的 End Date 或者 Stage
等待 alive 的,不删除,其他的都删除」;「次要原子要落库」。

1. **扫描面** = 目录里一切未缺席的行(`problem_scan._SQL_ITEMS` 不再看
   published_status / lifecycle;在途改码的旧码仍排除)。取代 08-28「非 PUBLISHED
   一律删除」与 09-06「RETIRED 全豁免」两条状态口径。
2. **走向由原子集合判**:⊆ {EXPIRED, STAGE}(唯一出处
   `services/error_taxonomy.RECOVERABLE_CODES`,判据 `is_recoverable_only`)→ 不删;
   无原因 → 不是候选(在售行的常态,非 PUBLISHED 而无原因的也不删,判不准就判活);
   其余一律删,含 OTHER 未识别(摘要 `_unknown_note` 告警)。看集合不看主码:主码序里
   EXPIRED/STAGE 垫底,复合原文永远赢不了主码,只有集合能表达「单独才留」。
   在途 48h / 死档与永久拒回执闸(#123)/ 顽固双击三道操作层预筛不变。
   **非 ACTIVE 店不再整店跳过**(所有者同日追加:「非 ACTIVE 店也需要在扫描范围内」):
   `plan()` 与审核判拒行都不再读店铺状态,摘要用 `_inactive_note` 按店点名这批建议。
3. **逐原子落库**:`Result.atoms`(码/政策名/原文)→
   `product_events.problem_categorized.detail.atoms` + `recoverable`,
   `ops.dispositions.detail.atoms`。归类事件"变没变"从主码改为原子码集合签名
   (`_SQL_LAST_CAT`:有 atoms 用 atoms,存量退回 category;单原子行签名 = 主码,
   不会整库重记,复合行补记一次)。
4. **依据变化**:09-09 沃尔玛把 GET /v3/items 列表可见性改回去(A109 在册
   6858 → 3371,3487 行当轮判缺席),08-28 翻回来的死档随 missing_since 出了扫描面,
   RETIRED 豁免的依据(死档删不掉)消失。RETIRED 行照扫:退市 = Site End Date 设成
   过去,通常只带 EXPIRED 一个原子,按可恢复留;带政策原子的照删。
5. **GATED 盘点与前置封禁**(同日,数据侧,不改代码)。撞 GATED 的原文三种:
   ① 命名受限类目「listed in a cosmetics / medical device / dietary supplement /
   OTC drug / pet / baby category, restricted to certain sellers」—— 整类只对资质
   卖家开放,全船队同类型在售 0;② 通用「falls under a restricted category that
   requires pre-approval」—— 单品级(Bar Stools 撞 1 售 1029),按类型禁不了;
   ③ 珠宝 Covered Goods —— 材质宣称,Precious Metals/Coins/Loose Beads 零在售。
   所有者已在飞书类目表标禁售:①的 27 个撞击类型 + 8 个整组(OTC & Pain
   Management / Nutritional Supplements / Fragrances / Hair Care / Health Monitors &
   Thermometers / Sun Care & Tanning / Animal Health / Skin Care)+ 7 个混合组
   (Animal Grooming / Bath & Body / Hearing & Vision Aids / Massage & Relaxation /
   Nails / Oral Care / Pet Training)里 63 个配方/器械类型 + Baby 整个大类;
   `risk_sync` 后 63 个核对全部生效,审核 L2 R1 闸(白名单 {普通商品, 附条件允许})
   前置拒绝。GATED 同时在 PERMANENT_CODES(运营语义拉黑)与 NOT_A_PRODUCT_BAN
   (非官方禁售)是有意的,两者答的不是一个问题。
6. **排查记录**:B08HM9K36L / B08WLHYB1Q / B08HM8B7BH / B08HJ382VJ / B08HMC66N5
   (82杨乾良,Plant Seeds):旧审核 06-30 L0 判拒,新审核 08-21/08-24 放行 →
   08-25~29 上架 → 即 SYSTEM_PROBLEM「Prohibited Product Policy: Plants & Seeds」
   → 逐 ASIN 拉黑删除。黑名单只按单 ASIN,同类型第五个 08-29 照上;B08HJ382VJ
   08-28 product_clear 删除回执 success 带 0101198(等于没动)、当晚 delete_verified
   误判,次日回到扫描面,删了三轮。
7. **遗留待议**:`currently under review`(序 16 显式 OTHER,自愈态)未列入可恢复码,
   现按「其他」删;RETIRED 行带政策原子被建议删除后若回执「已停用」
   (60706056565050),由 09-09 的死档/永久拒两道回执闸兜住不再重发(#123,
   `feed_track.receipt_blocked`),不必另加闸;审核链为什么放行 Plant Seeds
   (`audit_why -p asins=… -p runs=3`)与类目表要不要给 Plants & Seeds 之类政策
   加类型级闸。

### 2026-09-08 catalog_sync 扫店定稿:offset 补漏撤销、按 totalItems 动态切片、ITEM 报表兜底在线品(所有者定稿)

**背景**:item_id_sync 探针把两件事实打出来了 —— ① ITEM 报表对**真正在线**的品覆盖
3355/3358(A109);② GET /v3/items 列表会把已删品当在售返回(库里 235 行
"ACTIVE/PUBLISHED" 单查 232 行 404),而 offset 上限 10000 之外的行这一路根本翻不到。
所有者定稿:「catalog_sync 里那串 GET /v3/items/{sku} 的 404 是 offset 截断补漏,平常不
需要,与需求不沾边;用已知的去查没什么作用。响应里的 totalItems 在第一页就告诉了这个查询
有多少条,超过一万就按生命周期分片,然后用 ITEM 报表兜底真正在线的产品即可。」

**改法**:
- `api/items.list_items` 首页读 totalItems,超 `bail_over` 就让位(首页留用);
  `iter_all_items` fast 模式:某轮超 `OFFSET_CAP` 就换成按 lifecycleStatus(ACTIVE /
  RETIRED / ARCHIVED)逐个扫,某个生命周期仍超再按 publishedStatus 扫;切过的组合不重扫;
  切到最细仍超才算 truncated。full 模式不切片(备用对拍)。
- catalog_sync:「截断 → PG 已知 SKU 单查补漏」整段撤线(`walmart_catalog.known_skus` 删);
  新增**报表兜底**:最近 48 小时的 ITEM 报表里 PUBLISHED 而本轮扫描没见到的 SKU 单查补入,
  404 只计数(报表生成后又删了)。摘要点名切片 / 真截断 / 兜底补入数。
- 新表 `catalog.item_report_rows`(item_id_sync 真跑整店替换,探针不写),读者只有兜底。
  **加表后须 `python cli.py db_init`**。
- item_id_sync **缺口与覆盖率只算在售行**(在架且 ACTIVE / PUBLISHED):报表不给 RETIRED /
  SYSTEM_PROBLEM,再把它们算进分母就是每天为存档白建报表;写入仍按全部在架行。
- **幽灵行(列表说在售、单查 404)本轮不处理**:标缺席会牵动弃码规则(删除经观测核验),
  单独立项;报表兜底不碰它们。

### 2026-09-07 itemId 补齐:独立工作流 item_id_sync(所有者定稿)

**需求**:`catalog.walmart_items.item_id` 一直是空的;数字 itemId 只有沃尔玛 On-request
ITEM 报表批量给(GET /v3/items 与 catalog/search 都不返回,2026-08-05 实证)。第一次
全店全量,之后上架了新品只需再拉报表补齐。

**调研结论**(官方 developer.walmart.com,逐页核对,来源列在 skills 外的方案页):创建
`POST /v3/reports/reportRequests?reportType=ITEM&reportVersion=v1…v6`,不传 body 即整个
目录(日期范围参数只对 ITEM_PERFORMANCE 生效);状态 RECEIVED → INPROGRESS → READY | ERROR;
生成典型 15–45 分钟,保留 30 天;限额 seller 级:Get All 200/min、单查 20/hour、下载
20/hour;创建限额美国站未列,墨西哥站/1P 页「每种报表每小时一次」。仓里 08-05 那次
「报表配额极低」的真相:轮询桶配成 55/min、20 秒轮询一次打 20/hour 的单查。

**决定**:
- 独立工作流 `item_id_sync`(DANGEROUS=False,SUPPORTS_STORE),每天 **05:00** gpt 调度,
  缺省只为「在架行 item_id 为空」的店各拿一份报表;首轮手动 `-p all=1`;探针
  `-p store=X -p probe=1`。catalog_sync 的 `-p item_ids=1` 接线摘掉(双轨禁止)。
- **不复用**后台(Seller Center)/ Scheduler 生成的报表:台账 `ops.report_requests`
  只记本仓自己 POST 的 requestId,先落 pending 再调接口,崩溃/超时接着等不重建。
- **冲突以报表为准**:库里已有 item_id 与报表不同,按报表改并计数点名。
- 轮询只用 200/min 的列表接口找自己的 requestId(先睡 2 分钟再查,上限 60 分钟);
  桶按官方页登记 `reports.create` 1/hour、`reports.list` 180/min、`reports.status` 与
  `reports.download` 18/hour。
- 全量靠对账不靠参数:报表 SKU 集合 × catalog_sync 扫回的在架集合,覆盖率 < 95% 在
  首行点名「疑似不全」,当轮照填已匹配的;表头守门以所有者贴的 55 列后台导出为原件
  (`refdata/specs/item_report_header.txt`),SKU / Item ID / Item Page URL 缺一即拦。
- 飞书「在线产品总表」的 itemId 列仍由 catalog_sync 投影(06:40 日报链那次就带上)。
- **首次生产探针(C021,当天 19:55)两条修正**:① 不带 body 沃尔玛回 415(要求
  Content-Type: application/json),创建缺省发 `{}`;② 创建失败进串行补试后在一小时
  一枚的创建桶里睡了 3595 秒 —— 创建改走 `rate_try_acquire`(有就占、没有立刻当
  quota 结局),请求形状被拒的 4xx 把令牌还回去,5xx / 网络未达才交补试。
- **探针第二轮(21:16)**:创建通了(200,拿到 requestId);列表接口按官方参考页格式
  `YYYY-MM-DDTHH:mm:ssZ` 带 requestSubmissionStartDate 回 400 —— 轮询改为不带日期
  参数(每店 30 天内只有几十条,按 requestId 匹配);GET 的 400 正文从此进日志。
- **探针第三轮(21:46)**:列表接口通了,但翻页写错 —— nextCursor 是完整 query 串
  (`reportType=ITEM&page=2&limit=10`),官方参考页「use nextCursor value instead of
  query params」即直接拼 URL;当成 `nextCursor=` 参数传被服务端忽略、原样回第一页,
  同一 cursor 连回三次、第四次 429(orders/returns 早有「同 cursor 重复立即停」的闸,
  reports 漏抄)。那次 429 的 X-Next-Replenishment-Time 在 142 秒后:官方 Rate limiting
  页说桶按固定速率连续补令牌,200/min 的桶下枚 0.3 秒就到,142 秒只能是小时级桶 ——
  **官方表的 200/min 与生产不符**。改法:列表改生成器、找到即停、cursor 拼 URL、同
  cursor 重复即停;列表与单查共用 `reports.query` 18/hour 持久桶(`reports.list` /
  `reports.status` 撤销);轮询间隔 2 → 5 分钟(60 分钟 12 次 + 兜底单查 ≤2 次 < 18);
  报表族每次响应的 x-current-token-count / x-next-replenishment-time 进日志,真实桶
  大小以它为准、拿到实证再改登记。
- **探针第四轮(22:05)**:下载通了(downloadReport 限速头:令牌 19 ⇒ 20/hour 桶属实),
  55 列与 specs 原件一致,但**只解析出 1 行**(在架 1490 行,覆盖率 0%)。分不清是
  沃尔玛只给了 1 行还是解析吞了:探针改为把原件留存到
  `<DATA_ROOT>/reports/item_report_<店>_<requestId>.zip`,并打印体检行(zip 成员 /
  CSV 换行数 / 解析行数 / 首行最长字段),换行数远大于行数即引号没闭合把文件吞进了
  一个字段。**所有者判断(22:2x)**:后台拿报表不设时间同样只显示很少,1 行大概率是真的
  —— 官方参数 dataStartTime/dataEndTime(body 字段,ISO 8601,上限 730 天)**按近一年
  带上**;`-p data_days=` 可覆盖;`-p renew=1` 把台账在途行作废重建(改了请求形状,
  旧那份没用了);范围记进台账 note。范围按哪个日期列筛官方没写,老品掉出窗口会
  体现为「疑似不全」,那时把天数放到 730。
- **探针第五轮(22:52)**:renew 作废旧行、重新创建 —— 沃尔玛 400
  `Date parse exception - Text '2025-09-07T14:52:02Z' could not be parsed at index 19`:
  参考页写的 `YYYY-MM-DDTHH:mm:ssZ` 不被接受,第 19 位就是 Z,解析器要毫秒;
  ITEM_PERFORMANCE 指南 cURL 示例正是 `…T20:11:24.000Z`,改为带 `.000Z`。同一条日志
  的限速头:**400 之后 x-current-token-count=0** —— 被拒的请求沃尔玛照样计数、桶容量
  就是 1,#117「请求形状被拒的 4xx 还令牌」的前提不成立,撤销(`rate_release` 三件套
  连同唯一调用者一起删);任何结局都不还,本地比沃尔玛宽只会换来下一枚 429。
- **探针第六轮(22:58,A109黄威威)—— 链路全通**:创建 200(限速头令牌 0 ⇒ 桶容量 1)
  → 5 分钟一问、五次轮询(列表限速头每次令牌 19 ⇒ 20/hour 桶坐实,requestId 在列表
  第 1 条)→ 25 分钟 READY → 下载 zip 871KB(单 CSV 2.97MB,3360 换行 / 3359 行,首行
  最长字段 128 字符,解析健康)→ 55 列一致,PUBLISHED 3355 / UNPUBLISHED 4,ACTIVE
  3356 / RETIRED 3。**近一年范围拿到 3359 行,覆盖在架 3359/6864 = 49%**:范围确实在
  筛,但筛的是哪个日期列官方没写。探针加打印 Item Creation Date / Item Last Updated
  的最早/最晚/按年分布(`date_span`):哪列的最早值贴着 dataStartTime 就是按哪列筛;
  按年分布决定放到 730 天够不够、还是要分段多拿(每段一小时一份)。
  **所有者不认可「老品掉出窗口」的猜想**:更可能是 catalog_sync 名单里的僵尸 / RETIRED
  存档(08-28 起 GET /v3/items 把删除后的存档也列出来);拿报表 SKU × catalog_sync 名单
  直接对账才知道。探针加对账明细(`reconcile_breakdown` + `in_catalog_profile`):
  在架不在报表的行按库里 lifecycle/published 与首次入库年分组 + 样本,报表有但名单没有
  的行按报表状态分组 + 样本 —— 这就是「全量靠对账不靠参数」的对账本身。
  **对账结果(A109,所有者本地跑)**:在架 6864 / 报表 3359 / 报表 ⊂ 在架(报表不在
  在架 0);缺口 3505 = RETIRED/UNPUBLISHED 1532 + RETIRED/SYSTEM_PROBLEM 1109(合计
  2641,**75%,所有者判断成立**)+ ACTIVE/SYSTEM_PROBLEM 601 + ACTIVE/PUBLISHED 235 +
  ACTIVE/UNPUBLISHED 25 + ACTIVE/IN_PROGRESS 3。报表里 RETIRED 只有 3 行、SYSTEM_PROBLEM
  0 行 ⇒ 报表基本不带这两类;真正待解释的是 235 行 ACTIVE/PUBLISHED。待定:缺口与
  覆盖率的分母是否只算 ACTIVE(且 PUBLISHED),以及 730 天范围能否收回那 235 行。
  **2026-09-08 10:29 试 730 天被拒**:400 "Max lookback date range for DataStartTime
  '2024-09-08T02:29:37.000Z' cannot be more than 2 years from now - 2024-09-08 02:29:41.7" ——
  沃尔玛按它收到请求那一刻算两年,我们的起点在请求前 4 秒算出来就出界;被拒的 400 又
  吃了一枚创建令牌。代码夹到 `MAX_RANGE_DAYS = 729`。

### 2026-09-02 SKU 身份改造立项 + 批次 0a 落地

**立项**(所有者 2026-09-02):沃尔玛 SKU 从今天的「就是 ASIN / 三段式含 ASIN」
改成 **12 位不透明码**(来源字母 + 11 位随机段),让沃尔玛侧的订货号不再泄露
亚马逊货源。设计与决策 `docs/sku_plan.md`;逐批次执行工作包
`docs/sku_workplan.md` + `docs/sku_workplan/`;身份口径规范
`docs/conventions.md` §九。分五批合:**0a → 0b → 1 → 2 → 3**,只有批次 2
(写侧切换)是有行为变化的那一批。

**为什么先做读侧**:全仓**没有一处会抛异常** —— 「拿 SKU 当 ASIN 用」的地方
切码后一律是"不报错、摘要看起来正常、功能悄悄没了"(维护链不改价不清零、
去重闸失效导致同店重复上架烧配额、已在架的品被重新派工、订单判定全走人工)。
所以读侧收口必须走在写侧切换前面,而且**整块一起合**:拆开会出现「一半按
登记簿、一半按裸 sku」的中间态,那是最难发现的一类。

**批次 0a 落地**(零行为变化,两个 PR):

- **PR-0a-1「积木 + schema + 守门」**(commit `4e27789`):`services/sku_codec.py`
  新建(mint / abandon / is_opaque / source_of;**12 位码编码规则的唯一之家**,
  本批只建不接线,接线在批次 2)、`sku_asin.pick_asin/resolve/resolve_many`、
  `catalog.listing_sources` 加弃码三列 + **三条一次建到位的索引**
  (`listing_sources_opaque_sku_uidx` / `live_uidx`(含 `replaced_by IS NULL`)/
  `live_key_idx`;名字与局部条件由 0a 定死,批次 2/3 与横切包一律引用**不许
  重建** —— 原稿里三个包三个名字,批次 3 的 `DROP INDEX IF EXISTS` 会打空、
  接着裸建的无条件唯一索引会让 db_init 整份回滚)、`audit_listing_conflicts`
  视图身份键经登记簿、**db_init 存量回填正则右锚**(`^B0[A-Z0-9]{8}$` 并去掉
  `left(sku,10)`,与生产在跑的 `sources_backfill._ASIN_RE` 同口径 —— 不修的话
  0a 验收跑 db_init 当场就会把 `source_key ≠ sku` 的行造出来,那批行会第一次
  进入维护链的删除意图产出面)、`upc_pool` 两个烧号状态值、事件码
  `sku_abandoned` / `sku_replaced`、`registry.SKU_SOURCE_LETTERS`
  (`{amz: A, match: B, 1688: C, self: H}`,所有者定稿)。
- **PR-0a-2「十五处读侧收口」**:身份表达式统一成 **SQL 侧
  `coalesce(ls.source_key, w.sku)`**(ls = `source_type='amz'` 的 JOIN)、
  **Python 侧 `sku_asin.pick_asin(source_key, sku)`**,覆盖维护链四处、
  `product_audit` mode=online 候选、`risk_trace` ①号证据源、`product_refresh`
  采集目标、`audit_rules` 实证 PT、分配四件(`alloc_survey` / `alloc_push` /
  `alloc_plan` / `alloc_products`)、`list_new` 的去重闸 / 重试上限 / 变体同族。
  存量 amz 行 `source_key = sku`、未登记行回落裸 sku ⇒ 结果集逐行相同。

**本批定死的四条规矩**(后续批次只准引用,不许各写一份):

1. **身份表达式只有两条可复制字面量**(SQL / Python 各一条),写在 conventions §九。
2. **`abandoned_at IS NULL` 是危险谓词**:写进 resolve / 维护链 JOIN / 事件归并 /
   订单反查,就会让旧码带回来的订单查不到产品。只准出现在三处 —— `sku_codec.mint`
   的复用查询、`list_new` 去重闸、`alloc_push._SQL_ONLINE`(批次 3 起加
   `sku_migrate` 候选选取为第四处;schema.sql 的部分索引条件是 DDL,不计入)。
3. **编码规则的唯一之家是 `services/sku_codec.py`**,registry 只登记
   `SKU_SOURCE_LETTERS`(所有者要拍的取值才算外部配置,12 位码的字母表是内部
   编码规则)。schema.sql 两条唯一索引的字符类与它逐字对齐,守门测试钉住。
4. **守门只有一份 `tests/test_sku_guard.py`**(与既有 `test_feishu_guard.py`
   同族:白名单 dict + `test_the_whitelists_do_not_rot`)。0b/1/2/3 与横切包
   只准增删这里的白名单条目 —— 原稿四个包各建一份,同一张白名单重复三处、
   数目三种口径、字母表断言两条互斥,守门测试自己犯了它要守的规矩。

**两处有意保留(不是遗漏,各有守门反向钉着)**:
`product_audit` mode=online 的第一条腿保留 `w.sku = p.asin`(相关子查询,
写成 coalesce 就用不上 `walmart_items_sku_idx`,几十万行退化成全表扫);
`alloc_survey._SQL_ONLINE` 的 lifecycle 条件**不动**(它管占用与冲突口径,
不是派工口径,2026-08-15「退市行不算活货位」仍成立),`alloc_push` 的口径
对齐是真行为变化,随批次 2 上(决策 C 第二步)。

**合并前的两条硬闸**(需要连生产 PG):`listing_sources` 里
`source_type='amz' AND source_key <> sku` 的行数必须为 0(非 0 = 存在被旧回填
截断的行,收口后会扩大自动删除面);`ops.feed_items` 里同 (店, 身份键) 挂着
多个不同 sku 的组数必须为 0(否则重试计数会归并、原本还能重试的行提前触顶)。

### 2026-09-02 SKU 改造批次 3:存量改码(SkuUpdate 三态状态机 + 新工作流)

**做了什么**(三块,见 `docs/sku_plan.md` §7 批次 3 与 `docs/sku_workplan/batch_3.md`):
第一块地基(commit `cc08210`:schema 两列 / 过程账 `listing.sku_migrations` /
别名视图 `catalog.sku_aliases` / 订单双算体检视图 / `mint_replacement` +
`settle_replacement` + `OPAQUE_SQL_PREDICATE` / `retag_sku` / SkuUpdate 载荷);
第二块观测侧抑制与继承(commit `5565691`:改码期间不记假代际、旧码不记缺席、
四段历史判据经别名链继承一跳、销量归属继承、回执不入病历);
第三块**工作流** `workflows/sku_migrate.py`(本次)。

**决策日志在 `docs/sku_plan.md` §9**(plan.md 本身没有决策日志段,它的记录方式是
Phase 小节里的 `[x] + 日期`)。那里记着:三处与工作包/synthesis 的**有意出入**
(POST `outcome=unknown` 不回滚 / `cleanup_seen_categories` 不迁 / 活码唯一索引由
0a 一次建到位而非批次 3 收紧)、九个决策点 A~I 的默认取值与拍板留白、本次评审
**驳回或转出**的五条意见、以及四条已知缺口(其中「confirmed 之后没有撤销弃码的
代码路径」是所有者要知道的那一条)。

**上线注意**:`sku_migrate` **永不进调度**(`registry/schedule.py` 头注的手动清单
里点了名,守门测试钉住),`-p store=` 必填,节奏硬闸 1 → 10 → 一店 → 全店。
**六件单品实测(sku_plan §4)全部通过之前只许 `--dry-run`**;它与 13:00 的
`product_chain` 抢同一个 MP_MAINTENANCE 桶,不许并跑。本批**不跑就对生产零影响**。

### 2026-09-02 SKU 改造批次 2:写侧切换(唯一有行为变化的批次)

**做了什么**(两块,见 `docs/sku_plan.md` §7 批次 2 与 `docs/sku_workplan/batch_2.md`):
第一块 `list_new` 预备期 mint 真码 + 退役冷却 / 代际上限两道闸 + `-p limit=N`
试点闸(commit `50a76a4`);第二块 **四个弃码点接线 + 跟卖侧换 mint + 决策 C/D
落地 + feed_poll 认 --dry-run**。

**所有者决策的最终取值**:

- **A|停用(RETIRE)不弃码** —— 取默认。守门反向钉死 `product_clear` 不得调
  `abandon`;problem_scan 的豁免仍未拍板,`product_clear` 头注已写明「可恢复窗口
  ≈ 到下一轮 problem_scan 为止」,届时走弃码点 1 正常收尾。
- **B|UPC 撞库 0101119 时码与 UPC 一起换** —— 取默认「换」。
  `listing_sheet._mark_upc_conflicts` 一次 `abandon(reason=upc_conflict)`,拆掉
  「撞库 → 同 SKU 换 UPC → 0101211 SKU_LOCKED → 自愈链」这个死循环;代价最坏
  只是多耗一个免费的码(码空间 30^11),不换的代价是重演死循环 —— 代价不对称。
- **C|派工闸对齐去重闸** —— 取默认「对齐」,但**只改 `alloc_push`**
  (去掉 lifecycle 条件),`alloc_survey` 一个字不改(它答的是"有没有活货位",
  2026-08-15 定稿仍成立)。两处都有反向守门,防的是"顺手统一"。
- **D|烧号状态值与函数签名** —— 一次做完:`upc_pool.burn_for_retire` 与
  `mark_conflict` 删除,烧号唯一函数 `burn(conn, pairs, status)`,状态只由
  `sku_codec._BURN_STATUS` 给(delete_verified→`burned_delete`、
  sku_locked→`burned_lock`、upc_conflict→`conflict`)。

**顺手修掉的既有破口(定级最高的一条)**:`cli.py feed_poll --dry-run`
**此前会真的烧号**。链路:`feed_poll` 的 `DANGEROUS=False` ⇒ cli 恒传
`execute=True`;它另行透传的 `params["dry_run"]` 从来没人读;五个反哺器也没有
`execute` 形参。而本批还要往这条路上加**不可逆的弃码**。现在 `feed_poll` 自己读
`dry_run`,五个反哺器统一收 `execute` 关键字,空跑一行飞书、一行 PG 都不写
(守门 `test_every_reflector_takes_an_execute_flag` 拦"新增反哺器忘了加")。

**跟卖侧的两个结构改动**:① `match_listing` 分两趟 —— 第一趟逐行 SPEC 预检
(纯网络,**不开事务**),第二趟短事务里发码与登记、commit 早于 `submit_feed`
(原工作包要求把整个循环包进一个事务,那会把几百次沃尔玛往返吊在一个 PG 事务上,
mint 的行锁到整轮结束才释放);② B 列人工号**在提交前**登记 —— 提交成功才登记
会让被拒的人工号成为维护链眼里的孤儿(落进 unknown,而 unknown 不参与任何自动
动作 = 这批货永久退出自动化)。旧的 `PHUMWMT + 日期 + 序号` 生成器已删。

**上线注意**:本批**改变生产行为**,试点按 `sku_plan.md` §7 批次 2 的七步走
(先 `--dry-run` 人眼确认载荷,再 `list_new -p store=<店> -p limit=1` 真跑一个品);
`feed_poll --dry-run` 也要先跑一次确认输出全带 `[DRY-RUN]`、PG 与飞书零写。
新 DDL 一条:`listing_sources_abandoned_idx`(代际上限闸的 GROUP BY 用,幂等)。

## 1. 阶段划分

### Phase 0 — 地基(一次性)

- [x] 仓库骨架:cli.py / registry / api / services / workflows / refdata / docs
- [x] `<DATA_ROOT>` 目录初始化脚本(specs/ cache/ logs/ backups/,.env 模板,chmod 600)
      → `python cli.py init_data_root`(已容器内冒烟)
- [x] registry/paths.py(默认 DATA_ROOT + 环境变量覆盖;launchd 不读 shell 配置,
      所以默认值必须能独立工作)
- [x] Postgres:建五个 schema(见 db_schema.md;audit 为 2026-08-13 审核迁入批次 A 新增)+ 只读角色 `readonly`
      → `refdata/schema.sql` + `python cli.py db_init`(幂等)。
      生产机 PG17 验收通过(2026-08-05):4 schema / 9 表 / 1 视图,幂等回读正常。
      ⚠️ 保留项:readonly 角色口令(READONLY_DB_PASSWORD)尚未配置,配置后重跑
      db_init 即生效
- [x] registry/db.py:唯一连接入口(业务连 PG;cache 连 SQLite 时内置 WAL+busy_timeout)
- [x] cli.py:分发 + flock 单实例锁 + ops.runs 运行记录 + 飞书成败通知 +
      dangerous 工作流强制 dry-run(真跑需 `--execute`)(已容器内逐项冒烟)
- [x] api/feishu.py:多维表格客户端(查询/批量写≤500/单表串行/重试),字段名走 registry 常量
      (重试/退避/瞬时码参数照抄旧 lark_io 实测值;7 个单测覆盖)
- [x] api/_client.py:从旧 walmart_client.py 移植认证核心
      (token 缓存 900s、每店固定代理、401 自愈、429/5xx 自适应退避、连接池)
      **移植而非重写——这 498 行是旧项目质量最高、事故最少的代码**
      (逐行移植,仅 print→logging、店铺读取剥离到 services/stores.py;6 个单测覆盖)
- [x] 店铺凭证多维表格(用户在飞书建)→ registry 登记 → stores 读取 + 本地快照兜底
      (飞书故障时用最近一次快照,快照文件在 DATA_ROOT,不进 git)。
      → 已建表接通:ping_stores 经该表读取 49 家店铺凭证(2026-08-05 生产验收)
- [x] 核实 erp-core(外部工作区 `~/Projects/erp服务/erp-core`)的 celery beat
      是否在跑——它是唯一可能在新系统之外仍在写沃尔玛库存/feed 的进程
      (30s poll_pending_feeds、6h 推库存)。必须在 Phase 0 查清,不能拖到迁
      maintenance/listing 时
      → 用户已确认(2026-08-05):erp-core 未启用,亦不在迁移考虑范围。三方并跑风险解除
- [x] 端到端验证:`python cli.py ping_stores` —— 读凭证表 → 每店经代理调一个只读
      沃尔玛端点 → 结果写 ops.runs → 飞书发汇总。**此条通过 = 地基验收。**
      → 生产机实跑 46/49 连通(2026-08-05),其余 3 家为已知异常,项目所有者确认
      按此结果通过 Phase 0 验收。
      ⚠️ 保留项:运行通知 webhook(FEISHU_WEBHOOK_URL)尚未配置,当前通知降级为
      仅日志,填入 .env 即生效

### Phase 1 — api 层补齐(按需推进,不求一次全量)

每迁一条工作流,只补它需要的 api 域文件。必须一开始就做对的三件事
(旧项目 8 处旁路代码的根因):

- [~] api/feeds.py:统一 feed 提交/状态查询(蓝图 §5 定稿落地,2026-08-06):
      header 分发(DELETE_ITEM/RETIRE_ITEM/MP_MAINTENANCE)+ 条数×字节双约束切片
      + 三层防重(feed_log 抢占/反查三态/query_pending 启动对账)+ 明细 50/页翻页
      + 未知状态告警;版本字符串唯一出处 registry.FEED_SPEC_VERSIONS;
      feeds 限速桶登记(POST 各 feedType 独立,未登记默认拒绝)。
      errorReport 下载与其余 feedType 随 listing 补
- [x] api/reports.py:报告类下载(daily_report/perf_problems 在用:请求/轮询/下载三段 + CSV 解析)
- [x] async 支持(2026-08-13):`api/orders.fetch_orders_bulk` 同步门面,
      内部 asyncio + httpx.AsyncClient 跨店并发(默认 12,单店内翻页仍串行
      ——cursor 语义);`_get_async` 镜像 `_request_ex` 重试口径(429 按
      Retry-After / 5xx 与网络指数退避 / 401 刷 token 一次);持久化经
      handler 回调注入(api 不 import services);**测试缝与同步世界共用**
      `_build_transport`(MockTransport 双栈,async 路径绝不绕出桩真打
      沃尔玛——首版测试实测绕出去吃了真 401,已堵);order_sync 已接线,
      ThreadPoolExecutor 退役
- [x] **每店 per-(store, bucket) 令牌桶**(设计定稿见 docs/api_blueprint.md 第 3/6 节,
      官方 2026-08-05 核验):各 feedType **独立** 10/hour(MP_ITEM_MATCH 20/hour),
      唯一共享桶是价格三件套;未登记的 bucket **默认拒绝而非放行**(旧系统 RETIRE_ITEM
      零限速就是未知键放行漏的)。令牌桶做在 _client 层,跨 workflow 生效。
      ※ 此条修正 legacy_survey C6 的"共享桶"推断——官方表为准
      **2026-08-12 完成"跨进程"这一半**:稀缺桶(window≥600s 或 limit≤10:
      全部 feeds.post.*/prices.put/reports.request/insights/SPEC 日额度)限速
      状态落 ops.rate_events(advisory 事务锁 + PG now() 单一时钟),跨
      workflow 进程共享且跨运行不失忆;高频大配额桶留进程内(分钟窗自然
      重置)。**PG 不可达稀缺桶 fail hard 不降级**(所有者拍板;静默降级 =
      旧事故换马甲)。调用方零改动(rate_acquire 签名不变,内部分档路由)

### Phase 2 — 工作流逐条迁移(核心阶段)

顺序按"最独立→最复杂",每条走同一循环:
**实现 → dry-run 对拍(与旧系统输出比对,≥3 天或 ≥3 个周期)→ 切换(停旧→搬状态→起新)→ 观察一周 → 打勾**

| # | 新 workflow | 替代旧模块 | 危险 | 备注 |
|---|---|---|---|---|
| 1 | product_query | 产品ID查询产品详情 | 否 | 零状态零调度,练手验证 api 层。**[x] 完成**(2026-08-05 生产实跑通过,PR #3) |
| 2 | returns_sync | 售后订单同步 | 否 | **[~] 单店生产验证通过**(2026-08-06,10 售后行入库并挂上订单行);全店已跑(所有者确认 2026-08-13);待挂调度 |
| 3 | daily_report | 沃尔玛店铺日报 | 否 | 影刀 RPA 部分保持原样(仅 macOS),只改数据落点。**[~] kpi 阶段单店对拍通过**(2026-08-06,A085,绩效/订单/结算全列对齐;结算解析改递归查找修复)。**影刀已接入**(2026-08-08,-p yingdao=1):总览 A:H 影刀输入投影(空 sellerId 过滤,A147 防线)→ spawn → 新鲜度轮询 → 回填当日卖家名称/销售状态;默认关,**停旧 walmart-kpi-daily 前严禁开启**(双 spawn 互抢)。**历史数据导入就绪**(kpi_history_import):旧「店铺KPI」每店 sheet(72 张)按表头关键词映射入 ops.store_kpi_daily(七个真实中文表头 2026-08-08 预览实证补齐),ON CONFLICT DO NOTHING 绝不覆盖,默认预览 -p apply=1 真跑;卖家名称空白问题已修(跨日延续)。**问题订单摘出**(所有者定稿 2026-08-08):绩效问题订单明细(insights report 端点 xlsx,全 API 最脆一族)+ 订单中心 perf_events 独立为 `perf_problems` 工作流,由独立调度驱动;daily_report 只取指标比率(insights summary),不再被那条链拖慢。**KPI 看板定稿**(所有者 2026-08-08):新表格两页(总览=每店最新一行全 32 列;历史=全店合一近 90 天),phase=board 整表重写;旧表 72 张分页停更归档(仅剩导入源 + 影刀输入 A:H 两个角色)。kpi_history_import apply / 看板建表+首刷 / 全店跑已完成(所有者确认 2026-08-13);待:problems 列映射对拍校准、挂调度观察。**订单列去重复拉取**(所有者认可 2026-08-08):昨日出单/销售额改读 orders.order_lines,当前双算对拍期(API 权威,库算差异记日志+摘要计数),连续对平后摘 API 拉取、order_sync 成为调度前置——"一个外部源只有一个拉取方"审计后全项目最后一处重复拉取。**看板列序调整**(所有者定稿 2026-08-15):首列店铺、次列日期,两页均按店铺排序(历史页店内按日期降序)。**影刀衔接反转**(所有者定稿 2026-08-15,所有者已复制出独立的新影刀应用):不再「写飞书总览→影刀读飞书」,改为本仓写 `input.json`(paths.yingdao_input_file,原子写、空 sellerId 过滤、只含本轮真跑到的店)→ 影刀读文件 → 影刀写 latest.json → 本仓回填,两端都是文件、都归 registry 管;飞书「店铺KPI」表退为 kpi_history_import 的只读导入源,KPI_SHEET.columns 置空。⚠ 未做:latest.json 输出格式(sellerId 为键)**故意不动**,一次只改一端 |
| 4 | order_audit | 沃尔玛订单审核 | 否 | 收敛旧的双重调度(launchd 每小时 + skill 13:30 二选一);依赖采集服务。**[~] 取数前半生产验证通过**(order_sync,2026-08-06 单店 38 行;statusDate/trackingURL 按线上实证修正)。**审核后半已落地**(2026-08-09,所有者定稿口径):四道审核 = 钓鱼(**只匹配邮编**,旧的黑名单地址整套不迁)→ 采集完整性 → **配送时长 ≥9 天**(旧值 12,同日收紧)→ 采购方匹配(配送方式+单价区间+启用,多候选取最低汇率)→ 限价(限价 = 商品金额×0.75;成本 =(亚马逊单价×数量×**采购方汇率** + 运费)×1.08;旧的写死汇率 6.8 废除,改按采购方取);任一道给不出确定答案一律「待人工」,**绝不当通过**(null-0 铁律:采不到的配送时长不能当 0 天放行);钓鱼行不可覆盖语义保留。结论落 order_lines.audit_status/audit_detail,飞书审核列由 ORDER_SALES_AUDIT 独占写(**只更新不新建行**),截图经 feishu.upload_media 上传成附件、按 URL 哈希防重复上传。**范围到审核结论为止**(所有者定稿:不做自动下单,与旧系统一致只出建议)。**商品一致性已接**(所有者定稿 2026-08-09 要「标题相似度」列):沃尔玛商品名 vs 亚马逊标题归一化后相似度,阈值 0.9 沿旧值,低于阈值转待人工,数值另出一列给人看;排在配送时长与限价**之前**(采到的若不是同一个商品,拿它算的限价和货期全无意义)。**采集已接线**(2026-08-09):①`from_snapshot` 按契约 v1 取真实字段——邮编 `scrape_params.zipcode`、配送方式 `raw->>'is_fba'`(与 maintenance/list_new 同一处)、卖家 `buybox.buybox_seller`、标题两层 JOIN 取 products;`zip_verify='mismatch'` 的快照**直接判废**(切邮编失败拿回的是默认地区价格,拿它算限价等于按错地区审单);②按收件邮编推采集(逐 ASIN 带邮编,详见下);③台账 `ops.audit_scrape`(ASIN×邮编)**先落 pending 再调接口**,每轮开工先对账——这正是旧系统缺的那块(重启即丢);④推批次带 `needs_screenshot=true`。**采集侧 2026-08-10 追加已接**(amazon-scraper-v4#7,只增不改):**运费** `fast.shipping`(FREE→0.0 确认免运费 / N/A→NULL 没采到)落 `snapshots.shipping/shipping_raw` 两列,**NULL 即成本算不出来 → 转待人工,严禁 or 0**(当 0 则成本偏小、本该拒的单被放行,两侧都不报错);**截图**先用 `GET /api/screenshots?batch_name=` 拿整批清单、只对 `status == "done"` 的取图(逐 ASIN 试探要发一堆 409),取图端点的四状态码仍用于兜底(409 下轮再来 / 404·410 记墓碑 / 200 上传飞书),截图从不阻断结论;**批次编排口径 2026-08-10 定稿(经所有者两次纠正,以采集侧源码为准):一批混不同 ASIN 的不同邮编,只有同一 ASIN 的多个邮编才拆波次**。采集侧 `POST /api/batches` 邮编三档独立(`items[].zip_code` 逐 ASIN > 顶层 `zip_code` 批次级 > 服务端默认,见 server/api/batches.py 文档串),逐 ASIN 带邮编是一等能力;唯一硬约束是 `tasks` 的 `UNIQUE(batch_id, asin)`——同批给同一 ASIN 两个不同邮编回 `400 conflicting_zip_for_asin`(明确拒绝不静默取第一个),故 `plan_waves` 把同一 ASIN 的第 k 个邮编放进第 k 波,**所有波次同一轮内推完**。推送后校验响应的 `per_asin_zip_count`:对不上说明有 ASIN 的邮编没被采纳、会按**服务端默认邮编**采回价格(按错地区审单,两侧都不报错),必须告警。⚠ 中途我按"一个邮编一个批次"收紧过一版,两条理由查证后都不成立并已记进 brief:①截图不会串——批次内一个 ASIN 只可能有一个邮编(就是那条 400 保证的),`(批次名, asin)` 已唯一定位一个 (ASIN,邮编);②按批次取数分不出邮编属实但不相干——本侧取数只走 `/api/export/incremental` 按 `scrape_params.zipcode` 分组。实际代价是订单收件邮编两两不同,收紧后 134 行推出 127 个批次。**批次生命周期接完**(采集侧实测:`completed ⇔ tasks.open==0 且 screenshots.open==0`,failed 算终态):落定判据三层——快照真出现 → done(批次 completed 不等于落库,中间隔着增量导出 + product_ingest 两跳);批次已落定仍无快照 → 认账失败并去 `/api/batches/{batch_id}/failures` 拿**真实原因**写台账(验证码可换时段重试、variant_offset 重试也没用,处置不同;`error_type` 11 类 + unknown 封闭集登记在 `services/scrape_batches.ERROR_TYPES`,采集侧新增类型会告警);兜底超时 20 分钟且**只打在批次已不在途的组合上**(在途批次盲超时重推 = 白烧一批配额)。批次台账三件套提到 `services/scrape_batches`,与 product_refresh 共用,两边按批次名前缀(`wm-refresh-` / `wm-audit-`)各查各的在途批次。**有快照但缺关键信息的行改为重采**(outcome≠ok / 缺配送方式或时长 / 运费 N/A,由 judge 显式标 `rescrape`;无匹配采购方、标题不符不进——重采解决不了只是白烧配额),**重试三天封顶**(2026-08-22 由一天放宽,对齐 days=3 的审核窗口;台账加 first_requested_at+attempts,首次请求超 72h 仍拿不到可用数据就不再推;上次推送已过期——按快照新鲜度 24h 判——视为新需求、窗口重置)。**快照 24 小时新鲜度门槛**:超期视同没有(审单看的价格/库存/货期变得快);同一 (ASIN,邮编) 有多组 scrape_params(zip_observed/parse_engine 不同)时按 scraped_at 取最新,不让字典后写覆盖先写(那等于随机挑、无法复现)。**首跑通过**(2026-08-10 生产:两张配置表登记完成、54 行出结论、飞书审核列回写正常;登记 `FEISHU_SUPPLIER_TABLE_ID` 时误填了 `vew...` 视图 ID 会报飞书 1254004 WrongTableId,要取 URL 里的 `table=tbl...`)。**轮询已接且默认开**(所有者定稿 2026-08-10;`-p wait=0` 关):推采集 → 轮询批次到落定(20 分钟兜底,退避 3s→30s)→ **就地跑增量摄取** → 重新对账重判 → 回写飞书。顺序不能换:批次 completed 只说明采集侧干完了,数据还在增量流里,不先摄取就对账会把每条都判成「批次已采完但无快照」,一轮全军覆没。就地摄取**借 product_ingest 的 flock**(新增 `services/runlock`,cli.py 同源):增量游标独占推进,两个进程同推、后写的盖掉先写的,中间那段记录永不再拉——两侧都不报错。拿不到锁按「这轮跳过」处理(数据仍会由 product_ingest 摄入)。游标/翻页/落库实现提到 `services/product_ingest.pump`,workflows/product_ingest 变薄壳,两边共用同一份游标纪律(空页不推进 / 只认 next_cursor / 409 停在原地)并首次有了单测。默认开:忘了加开关只会看到上一轮结论**而且不报错**,这种「忘了就静默降级」的默认值不该留着;挂调度时在 plist 里显式写 `-p wait=0` 即可(参数本来就要逐条写,不会漏)。**2026-08-10 生产实跑修掉两个 bug**:① `_batch_names` 用 `(asin,zip) = ANY(%(pairs)s)` 传元组列表,PG 报 `FeatureNotSupported: input of anonymous composite types`——改两个平行数组 unnest;② **认账失败问早了**:批次 completed 只说明采集侧干完了,数据还在增量流里,结果 127 个组合全被判「批次已采完但无快照」,紧接着一次 product_ingest 就把这 127 条原样摄了进来。修法是新增**摄取水位线** `ops.cursors['product_ingest:last_run']`(每轮跑完都刷,哪怕 0 条),`_reap_batches` 拆两段:轮询落定归轮询落定,**只有水位线越过批次落定时刻才认账失败**。原设计的代价不止台账写错——failed 不挡重推,下一轮会把这些组合再采一遍,每小时白烧一轮配额而两侧都不报错。**采购方表已补全、轮询全链生产验收通过**(2026-08-10:151 行重判 → 通过 101 / 建议拒绝 31 / 待人工 19,台账全 done、截图 144 张已贴;剩余待人工均为标题不符/SKU 非 ASIN,需人工非代码)。**写放大治理**(所有者同意 2026-09-07,依据 ops.runs 七日实测:链三步合计最坏约 25 分钟,时长不是问题,烧的是飞书额度):①回写改走 `services/order_center.update_audit_columns`,复用销售投影的本地映射、按指纹只写变化行、日常零拉表(此前 `feishu.update_by_key` 每小时拉整张万行表换 record_id 再全量重写窗口内已判定行;该函数随之删除);②`_save` 只在 audit_status/audit_detail 真变时 UPDATE(此前无条件刷 updated_at ⇒ 销售投影把待人工行每小时重推一遍);`-p repush=1` 无视指纹全写。**新鲜数据 + 截图同源**(所有者 2026-10-17 定稿「每次的数据都是新鲜的」;事故:订单 10:20 进库,审核 10:21 借用旧系统 09:45 采的同邮编快照,价是 35 分钟前的,截图没有本链台账永远关联不上):快照查询 `_SNAP_SQL` JOIN 采集台账只收**本链请求之后**落地的快照,行级再要求那次请求晚于本行 created_at(`_fresh_for`)⇒ 没为这一单采过就待采集、本轮自己采;同对多份快照先认本链自己那批(采集原文 batch_name 对得上台账)再比新旧;judge 把 batch_name / source_id 落进 audit_detail,取图先按结论里的批次、老行回落台账;台账 first_requested_at 在上次请求已 done 时重置(新订单 = 新需求)。**批次收口漏洞修复**(所有者 2026-09-24 诊断):超 wait 上限的批次台账停在 running,下一小时组合先被标 done ⇒「只复查还有 pending 组合的批次」不再命中 ⇒ 永远 running ⇒ 取图门禁永不放行、远端现成的截图永不上传;`_OPEN_BATCHES_SQL` 改为并上「台账仍在途」的批次,在途超 24h 未落定按 timeout 收口(backlog §五之二)。待:挂调度观察 |
| 5 | upc_generator | 沃尔玛UPC生成器 | 否 | **[x] 不迁移**(所有者定稿 2026-08-07):旧版未上生产,不做迁移;新系统以后若需要此功能,按新架构新建脚本(UPC 池状态届时入 ops) |
| 6 | maintenance | 沃尔玛商品维护 | **是** | **[~] 管道就绪,清零链路做实**(2026-08-07):单一 workflow(旧三段式的 sync/poll 分别被 PG 数据源与 feed_poll 反哺器替代);意图 provider 可插拔——清零(限额表「库存特殊要求」=0 整店清零,不设二次确认,所有者定稿)已做实,**改价/改库存/改标题三 provider 已做实**(2026-08-09,采集接入后):从产品中心自动算(amz 现价×区间倍率 / stock_count / 处理后 amz 标题 vs 沃尔玛现值),**驱动方式与旧系统不同**——旧的读飞书运营决策列,新表是程序投影没有那些列;路由铁律只作用 source_type='amz' 且整店排除 stockzero;改价按**配送方式**选区间(FBA/FBM 两套边界),**定价输入是落地价 =(亚马逊单价 + 运费)× 倍率**(所有者指出 2026-08-10:此前漏了运费——旧系统读的是采集侧导出的虚拟列「总价」本就含运费,新链路改吃增量导出 fast 段后漏掉;区间也按落地价选,两处同一个数才自洽),**运费没采到(采集侧 N/A → NULL)一律不改价/不上架**,与「配送方式未知不定价」同口径(当 0 定出来的价偏低、越贵的运费亏得越多,而两侧都不报错);存量快照已从 `raw.buybox_shipping` 就地回填(否则上线当天全线停改价),配送方式取 latest_snapshot 的 `raw->>'is_fba'`(采集侧 parser 读 buybox 的 Ships from 行;契约 fast 段未列为一等字段,但 raw 未裁剪它)——**未知则不改价/不上架**(所有者定稿 2026-08-09:「这个是必须要获取的信息」,猜错一档 = 拿错倍率);改价阈值 ≥1分且≥1%,**价格出界按 300% 兜底定价**(所有者定稿 2026-08-09,此前是淘汰;只有区间内倍率未配置才不动),**库存 NULL 也写 0**(所有者定稿 2026-08-09:采不到就不卖;库里 NULL/0 仍分得清,只在决策层折叠;**2026-09-25 起亚马逊库存 <5 也写 0(所有店),过了门槛写 min(亚马逊库存, 限额表「最大库存」N)**,换算与上架同一个函数 `store_limits.stock_for`),**货期闸 >8 天清零**(同日从旧值 12 收紧,list_new 共用),标题复用上架文案处理;路由 改价≤5/改库存≤10 走单品 PUT 否则 feed(标题恒 feed);维护记录=在线产品总表内「维护记录」工作表(只追加,反哺器回填);**飞书只留近 7 天**(所有者定稿 2026-08-09:一天几千行,旧系统靠一天一个表格绕开;`-p prune_sheet=1` 手动裁,每轮提交后自动裁,删的只是展示面板——流水永久在 ops.feed_items),配套**超 3 天未落定判「未查到」并推进水位**(免得一行悬着把水位钉死、每轮重读整段)。**维护事件入账定稿**(所有者 2026-08-07):标题/价格/库存维护(含清库存)一律**不进** catalog.product_events——清库存是店铺维度运营操作,系统不设店铺维度病历;流水在 ops.feed_log/feed_items,状态后果由 status_changed 观测入账(配套闸:receipt_in_ledger 白名单 + 反补计数 source 过滤)。**删除类并入本工作流**(所有者定稿 2026-08-09:「variant_offset_cleanup 的功能也应该放进 maintenance,这属于一个工作流」):kind='delete' 第四类 provider——`variant_offset`(亚马逊把 /dp/<ASIN> 返回成兄弟变体页,parser 拒绝写入,采集侧列为不自动重试)⇒ 价格/库存永远拿不到新数据,留着只会被前三个 provider 拿陈旧快照一轮轮跟。三个原因:variant_offset(门槛 min_batches=1,所有者:偏移了就不会恢复,不设观察期)+ **商品不存在**(amz 标题占位符,旧系统只跳过标题维护,所有者 2026-08-09 改为删除)+ **连续无货 15 天**(`-p oos_days=N` 可调;三道判据:窗口内无任何有货观测 + 至少一条明确缺货观测(防全 unknown 误判)+ 窗口两端都有观测(防中间断采);⚠ 采集接线于 2026-08-08,历史攒够 15 天前这条恒空);唯一防呆:最后一次偏移后若有 outcome=ok 快照则移出名单;守路由铁律只删 source_type='amz';单店单轮上限取限额表「下架限制」列(与 product_clear 同一口径,缺该店退 300 并告警);dry-run 单独列名单;**删除名单从其余三类里剔除**(将死的行不值得再烧配额);删除是维护事件不入病历的**唯一例外**(生死类恒记 delete_submitted)。**重复提交抑制**(2026-08-09 生产实证):首轮真跑后 feed 报错排行里最大两组是 `ERR_EXT_DATA_0101198` stale update(删除 119 + 标题 89)——provider 比的是 amz 值 vs walmart_items 上次扫店快照,提交后本地快照不变 ⇒ 下轮重算出同样的意图重发同样的载荷。已加 ops.dedupe 抑制(店铺|SKU|类型|新值,20 小时窗口,值变了照样提交)。另 38 条改库存 + 30 条改价报 SKU not found ⇒ **调度顺序硬约束:catalog_sync → product_refresh → product_ingest → maintenance**。**意图上限按店化**(所有者定稿 2026-08-26):全局 5000/类闸废除 —— 08-25 倍率调整日它把 12,766 条合法改价截成 5,000(无 ORDER BY 物理序随机截、截断只进日志不进摘要、链一天一轮"下轮"="明天"),谭总 7 家店拖了三天。改为 `MAX_INTENTS_PER_STORE`(单店单轮,数字=按店速率桶×单 feed 切片:price (8−1)/时×8000 条/feed=56000(桶:官方 10/hour 三件套共享,四代理三源复核后从 6/天上调,6/day 确证只属本仓不用的 feedType=promo;切片:官方硬限 10000 条留两成,1000 条只是建议值——所有者定稿新鲜度优先,单店整量当轮连发,如 15000 条=8000+7000 两个 feed 连续提交)、inventory 7×4000=28000、title 7×1000=7000;**−1 是补交余量**(feeds 的"双确认未达→补交一次"每次多烧一个桶名额,吃满桶时一次补交就抱锁睡一小时),三个数均远超单店目录、纯属失控护栏,三处连同窗口一致有测试钉住);delete 不设扫描期闸(执行件 cap_destructive 是唯一闸,08-24 归一)。截断按店进飞书摘要,超限组内按优先级截(价格保大偏差、库存保清零)。⚠ 代价(两侧都记):整店清零不再被数量闸挡(单店目录 < 单店上限);改价侧同理,倍率误填/区间事故会一轮全量出闸(此前全局 5000 至少封住错价面,涨跌幅闸仍在下方待办)。防线=扫描摘要**首行**的「清零 N」与「⚠ 截断」(链通知只发成功步骤首行,2026-08-26 对抗校验实证后压进首行)+ dry-run 纪律;被截断顺延的落榜行留在 withdraw keep 里不撤(撤了会被记成「商品自己恢复正常了」)。待:清零链路生产验证、涨跌幅闸(价格 provider 做实时;上量前重议)。~~maintenance.db 历史并入~~(2026-08-12 所有者拍板历史迁移整批关闭,不迁)。⚠切换前停旧 12:00 walmart-maintenance-all-stores 并先收干净旧在途 feed |
| 7 | product_clear | 沃尔玛批量下架(旧 daily_retire) | **是** | **[~] 生产验收通过**(2026-08-06,所有者确认:A107 首测 5+放量 1221 个 DELETE_ITEM,识别/限额/防重/轮询/台账/事件账本全链路);待:切旧 15:00 cron、挂调度、停用(RETIRE_ITEM)动作实测。命名原则(所有者 2026-08-06):新工作流按功能命名,不继承旧系统名 |
| 8 | problem_product_cleanup | 沃尔玛问题商品清理(旧 daily_cleanup) | **是** | **[~] 生产验收通过,PR #9 已合并**(2026-08-07,所有者确认):759 行首次全量真跑(21 店,27 反补 + 231 删除;dry-run 账目自洽对拍通过)。验收期修复:20 代理对抗审查 6 项(dedup 幽灵事件/防重只拦在途/反查排除已占用 feedId/顽固绑代际/轮询卡死/摘要分列)+ 单店隔离 + 网络波动二轮重试 + 在途/待观测拦截(均生产实证)。待:次日 catalog_sync 删除核验观测、停旧 0/6/12/18 点 cron、挂调度(catalog_sync 先行)。**归因收集尾段**(所有者定稿 2026-08-08):品牌限制/侵权类问题产品 → 品牌写 catalog.brand_blacklist + 飞书「禁止品牌收集」(旧链路 C/E 类语义;B/C/E/F/G/K 六类 ASIN 黑名单旧表消费方待确认);**品牌名取自亚马逊产品库**——随产品中心库接入后实施(新系统内部重上架已由 product_risk 防呆闸免疫)。**反补退役,一律删除**(所有者定稿 2026-08-28:「publishedStatus 不是 PUBLISHED 的,都进行删除,不再修改 End Date 救商品」——当日沃尔玛把全账号退市档案翻回 items 响应集(可见性变化,官方零公告),盘点发现 7,342 行 UNPUBLISHED 退市行 100% 带「end date has passed」,而那正是退市标记本身(官方批量退市 = Site End Date 设为过去):A/L 类反补对这批行 = 走官方复活通道批量救活死档案。扫描面同步扩到**一切非 PUBLISHED**(NULL 不进:判不准就判活;新品发布过渡态靠既有在途 48h 预筛护住);Stage 按行豁免废除(所有者:Stage 一般只在店铺非 ACTIVE 时出现,店铺闸已挡那种店,ACTIVE 店里的 Stage = 翻出来的老档,照删);顽固双击保留;存量 relist 建议由 withdraw_stale/settle 自然收尾)。**单店「下架限制」暂停**(所有者定稿 2026-08-28「暂时关闭这个限制」,同日第二稿):清理波积压按日限额要削几十天,`RETIRE_CAP_PAUSED=True` 期间不读限额表/不按日记账/不截断,摘要首行点名;缺席避让 fail-closed、在途防重、DELETE_ITEM 速率桶(6/hour,单 feed ≤2500 条)不受影响——出闸节奏仍被速率桶天然限住;恢复改回 False(title_mismatch 停闸同款先例,用例钉住现状)。**RETIRED 全豁免**(所有者定稿 2026-09-06):problem_scan 扫描面加 `lifecycle_status <> 'RETIRED'`(NULL 不豁免:判不准就判活=照扫)。依据:08-28 可见性变更翻回来的死档里 lifecycle=RETIRED 的 10,191 行**实证删不掉**(DELETE_ITEM 反复回 deleted/retired 类失败,当日维护失败画像 873 条即此来源,只烧配额)、后台一般也不显示;列表接口对已删品仍返回 PUBLISHED/ACTIVE(单条 GET 404)的「僵尸列表」问题所有者定为**暂不处理**(你能请求到、后台也查得到)。**2026-09-10 按原子归类处置**(所有者定稿,取代一律删除与 RETIRED 全豁免):扫描面 = 目录全量未缺席行,只含 EXPIRED/STAGE 原子的不删、无原因不是候选、其余删;逐原子明细落库。见当日条目 |
| 9 | catalog_sync | tools/sync_online_products | 否 | 改为写 PG catalog + 回写飞书;与采集服务改造联动。**[~] 沃尔玛侧已上线**(PR #4,47 店全量验证);待每日并跑对拍+挂调度;item_id 报表回填封存(-p item_ids=1)。**采集侧增量已接线**(2026-08-08,见 product_ingest 行) |
| — | product_ingest | (新增) | 否 | 采集服务(amazon-scraper-v4)增量 → 产品中心 catalog.products/snapshots。**全项目唯一从采集器取数的工作流**(漏斗铁律;2026-08-09 措辞校正:推送侧另有 product_refresh 全量重推与 order_audit 按邮编推,**取回只有这一条路**——数据入库口径唯一才是漏斗的本意);契约 v1 + §5.1 补遗(409 硬停/三值 stock_state/slow_hash 不透明/空值不覆盖/404 非空数据);游标 ops.cursors,空页不推进。**[~] 本机接线验收通过**(2026-08-09):88 条→44 ASIN 两层落库(标题/品牌/类目/哈希 44/44 全覆盖)、二次拉取 0 条游标不动(幂等实证)、补采 4 条后 list_new「待数据源」归零;IN_STOCK_QTY 已拍板终值 10(所有者 2026-08-12)。**生产已实跑**(所有者确认 2026-08-13:首跑为游标 0 起的一次性存量回填,此后按游标增量)。待:采集服务上 VPS 后两侧配 EXPORT_TOKEN、挂调度 |
| 10 | listing | auto_listing + match_listing | **是** | **[~] L1 跟卖验收通过 + L2 上架主链代码全就绪**(2026-08-07,PR #11/#12):L2a UPC 池 PG 化+定价、L2b 风控入库(禁售 825/黑名单 42064)、L2c spec/LLM/feed 外部件(PT 6951 全覆盖)均生产验证;L2d 主链七道闸门链 dry-run 实战通过(去重/防呆实拦),**端到端验收待采集服务**;变体分组后置。L3 自愈链**暂缓**。**L2d 攻坚暂停**(所有者定稿 2026-08-09):四轮真跑把载荷问题从 30 个错收敛到只剩 UPC 撞库(运气问题,重试自愈);代码全保留不回退,四轮错误账与续做指引见子计划「L2d 攻坚暂停」节。**2026-08-12 攻坚续做,代码迁移收官**(PR #24/#25):旧仓三路全量对照 → 六点批复当日落地(K=Unknown 自愈/跟卖库存 provider/配额切片后置/缺数据推采集闭环/manufacturer 双字段)+ 载荷漏迁补齐(LLM 提示词富元数据、Orderable 交还 LLM、零认证第四档、per-PT keyFeatures minItems、图片保序)+ 第 5 轮日期字段闸 + 接线批次三(PROHIBITED 回执分类/淘汰行回显/LLM 落盘/跟卖两处回归)+ **违禁回执自动入 ASIN 黑名单**(失败反哺上架前拦截闭环)。**当前状态:端到端验收通过(2026-08-13,3/3 SUCCESS,所有者确认)——上架功能迁移完成**;余项=三件生产验证(L1 试点/L2a/L2b 核对)+ 调度挂载 + 切换清单(旧两条调度链必须同停)+ 后置(变体分组/L4 收尾)。攻坚期沉淀的通用设施已惠及全部 feed 类型(ops.feed_item_errors 报错明细 + 排行视图 + 提交前 spec 预检 + FAILED 行重试上限)。**前端不迁移**;价格/库存同步归 maintenance provider。子计划 docs/listing_plan.md。**取消全局去重 + 定制品闸**(所有者定稿 2026-08-28):去重闸改**本店**语义((店铺,SKU) 对,含规划外店——自己拦自己防重复上架),跨店分布完全交给分配链 + 占用闸;起因 = 同日沃尔玛档案可见性事件,任何一家店的退市死档案行都会把该 ASIN 对全船队封死。同批新增**定制品不上架**闸(is_custom 进 amz_source 产品契约;判据键唯一出处 registry.AMZ_CUSTOM_FLAG_KEY = `is_customized`,所有者生产探针核实 2026-08-28:122 万快照行带该键、值 Yes/No;明确真值才拦、未采到放行,错键=恒放行) |
| — | order_center_cleanup | (新增) | **是** | 建库一次性烂账清理:删除订单不在库的售后/绩效/对账行(dry-run 默认);配套**入库侧永久过滤**(returns_sync/daily_report 已内置,防每日回流)+ recon_done 账期台账(防整期清空后被当缺失重拉)。**[x] 全店建库已执行**(2026-08-06,用户确认) |
| — | settlement_sync | (新增,原 daily_report settlement 阶段) | 否 | **[x] 摘出**(所有者定稿 2026-08-10):账期是**双周**节奏(实证 06/02→06/16→06/30→07/14→07/28),KPI 是**每日**,绑一起等于每天为一件十四天才变一次的事扫全店 48 家;与 perf_problems 同一处理方式。关账快照不可变(DISTINCT period + recon_done 台账双判据)、v3 身份 PO+SKU、烂账治理三条语义原样搬。`daily_report -p phase=settlement` 保留指路提示,不静默变成空跑 |
| — | order_center_push | (新增) | 否 | 订单中心投影到用户既有「订单中心V1」bitable 六表:销售/售后/绩效/对账程序写(按表内真实字段类型自适应),主订单表/采购信息只补首列键(人工域);全表不删行(枢纽有关联字段);PG 权威。**[~] 全店建库完成**(2026-08-06,用户确认;含本地状态零拉表+烂账治理);待:挂调度进入日常增量;Lookup 列(下单时间等)依赖主订单表关联字段接线,程序暂不写关联 |
| — | (产品事件账本) | (新增,非工作流) | 否 | catalog.product_events:产品全生命周期"病历"(上架/下架及官方原因/删除提交/回执/观测核验)+ product_risk 防呆视图;写入点 catalog_sync/feed_track/product_clear,listing 期补 入库/审核/上架前防呆。**[~] 地基就绪**(2026-08-06);cleanup 归类事件**已接**(problem_categorized,problem_product_cleanup._record_categories,类别未变不重复记);旧库 41.7 万行历史导入**已完成**(2026-08-11,cleanup_history_import);上架回执 list_feed_* 已接且违禁自动入黑名单(2026-08-12);入库/审核三事件码已登记(2026-08-13 批次 A:product_ingested/audit_passed/audit_rejected),写入方批次 B 接线 |
| — | feed_poll | (新增) | 否 | 全局 feed 轮询(所有 feed 操作共用):feed_log submitted 行 → 终态 → SKU 级结果落 ops.feed_items 权威台账;逐 feed 展示店铺/动作/进度计数;pending 行告警待人工。**[~] 生产验收通过**(2026-08-06,双 feed 实时进度实证);待挂高频调度 |
| — | perf_problems | (拆自 daily_report) | 否 | 绩效问题订单明细(insights report xlsx)→ ops.perf_problem_orders + 订单中心 orders.perf_events。**[~] 代码就绪**(2026-08-08 拆出,逻辑与拆分前一致):所有者定稿由独立调度驱动,日报不再管;待挂独立调度。**问题描述改归因**(所有者报 2026-09-03:飞书绩效表「问题描述」与「明细」一字不差,看不出是无扫描还是追踪异常):新增 `services/perf_reason`,问题描述 = 「原因 · 佐证」(`承运商无扫描 · 承运商 FedEx / 单号 …`);原因来源逐级降级 = 行内原因列 > 报表 sheet 缺陷桶名(新增 `perf_events.sub_category` 存它,此前解析完就丢)> 订单/售后接口的 `cancellationReason`/`returnReason` 补全 > 指标通用语,**绝不回退成拍平**;桶名词表出处是沃尔玛官方 Seller performance standards(marketplacelearn 2026-09-03 核对,report 的 sheet/列名官方从不公开),对不上的原样透传 + 按 sheet 汇总告警。**2026-09-03 生产校准已完成**(M001 全 8 张真跑 + 库内存量对拍):补齐 37 个官方标准页没列但报表在用的桶(Lost / Incorrect item / Defective / Damaged / Item Missing / Seller Issued Refund / Change_Mind * / Customer Cancellations / Miscellaneous…),并修掉三个实测 bug —— 宽 needle `refund` 撞上 `Refund Date` 写出「退款 $2026-09-01」、`delivery date` 是 `Expected delivery date` 的子串导致「实际送达」抓成「承诺送达」、泛化 `reason` 抢走 INR 的 `Return reason description`(原因列改按指标写死)。桶名与行内原因不同就并列显示(`错发商品(与描述/图片不符)`)。回归语料 tests/test_perf_reason.py 的 PRODUCTION。**全店验证 2026-09-03**(35/35 店、929 行):仅剩 3 个新取值(Difficult to setup/not compatible、Lower Price、Change_Mind Difficult to setup/not compatible),已补;并把 `Change_Mind ` 认成**前缀族**(前缀是结构、后半才是原因),拆开翻译后沃尔玛再加新后半自动跟着出中文,后半不认识仍原样透传+告警。**原「problems 列映射对拍校准」到此了结** |
| — | product_refresh | (新增) | **是** | 在线产品全量重推采集(**旧维护三步的第 2 步**,所有者澄清 2026-08-09:旧流程 = 获取在线产品 → 推送采集拿最新 amz 数据并自动计算 → 读决策并提交)。没有它 latest_snapshot 会越来越陈旧,而 maintenance 三 provider 照样拿陈旧数据提交。口径:每次改价前全量重推 PUBLISHED + 店铺 ACTIVE(跨店去重),不做优先级;采集器吞吐 2000~3000/分钟(不切邮编不截图);**确认推上去(拿到 batch_id)才开始计时**,超时 1 小时;命名批次便于按批次取回。v4 撞名返 409 不静默合并 ⇒ 推送可安全重试。**非 ASIN 形态的历史 SKU 直接过滤**(所有者定稿 2026-08-09:采集侧建任务时本来就丢弃——推 27722 只建了 27170——且它们永远不会有 amz 数据,不在维护范围内)。批次落定时拉 `/api/batches/{batch_id}/failures` 落 `ops.scrape_failures`(所有者问 2026-08-09「取回时会拿到某个产品没采成功的原因吗」:增量流里只有 `outcome≠ok` 的降级采集,**根本没采到的 ASIN 压根不产出记录**,必须主动拉)。**[~] 生产已实跑**(所有者确认 2026-08-13);待挂调度 |
| — | cleanup_history_import | (新增,一次性) | 否 | 旧问题商品三笔历史(error_items 41.7 万行时间线折叠 → product_events;seen 20.1 万对 → ops.cleanup_seen_categories;brand_cache → ops.dedupe)。**[x] 生产实跑完成**(2026-08-11):error_items 485,345 行 → 变迁事件 239,253 条(时间线折叠;重灌数与首跑一致,确定性实证)、seen 207,355 对、brand 2,609 ASIN(pending 实为 0)。实操修了三处:文件检查前置到重活前、seen/brand 传反按形状指纹拒绝、seen 真实形状 {"seen": [...]} 补分支(形状一直记在 legacy_survey:1350,教训:写解析器前先 grep 摸底文档) |
| — | blacklist_push | (新增) | 否 | PG 黑名单自产行 → 飞书两张收集表(投影只追加;镜像行按 src_sku 指纹排除,绝不回推;水位 pushed_at 每块落,崩了重推不丢行;追加定位先读列 A 找真空行,防 +append 富文本误判)。**[~] 生产首推已完成**(所有者确认 2026-08-13);待挂调度 |
| — | backup | (新增) | 否 | 每日 pg_dump + 备份校验,失败飞书告警(cli 统一发)。**[~] 代码完成**(2026-08-13 批次 A:-Fc 先写 .part → pg_restore --list 校验 → 原子换名;保留期清理只碰自家命名且永不删当轮产物;days≥1 硬闸)。待生产首跑 + 挂每日调度。异机恢复注意:readonly 角色不在单库 dump 里 |
| — | audit_import | (新增,一次性) | **是** | 旧审核库 walmart_audit(同实例隔壁 database)13 表 → audit schema。dry-run 逐表体检(pg_attribute/format_type 含精度列对照;源独有列/类型不符/清单表缺失=致命拒迁;replace 的 TRUNCATE 必预告);--execute 单事务 COPY + 行数校验 + 标识列 setval;源连接 REPEATABLE READ 只读。**[x] 生产实跑完成**(2026-08-13:dry-run 13 表全绿后 --execute 单事务约 614 万行全 ✓,含 audit_runs 204 万 / audit_hits 388 万;blacklist_brands 实测 42,726 行) |
| — | allocation(占用与分配) | (新增) | **是** | 品牌/产品/类目/渠道四重排他占用台账(catalog.claims,与在线快照解耦,释放只走显式动作)+ 分配引擎(硬约束闸→产品分→店铺-产品贪心匹配,第一版规则打分不用 ML/LLM)。**[~] A0 收口 + A0.5 代码就绪**(2026-08-15 校准:main 迁入审核系统后 audit_sync 撤销——审核结论由 product_audit 直写产品表;候选宇宙=catalog.products 走 product_ingest;`alloc_audit` 存量审计工作流就绪待生产首跑(P 探针 4 项 + A 审计 7 项);services/brand_key(占用键唯一出处)与 services/store_targets(限额表目标四列 loader)已建。后续 A1 占用台账 → A1.5 订单 ASIN 归一(A2 硬前置)→ A2 引擎)。子计划 docs/allocation_plan.md

| — | services_review | (新增) | 否 | 每月一次:AI 巡检 services/ 合并重复积木 |

**订单域地基(2026-08-06 v3 定稿,先于 #2/#4 落地)**:order_audit/returns_sync/绩效订单/
对账明细四链路统一行级建模——`order_line_id = ol_+sha256(PO+SKU)[:24]`,**店铺与行号
都不参与身份**(PO 沃尔玛全局唯一,店铺名是我方标签;同 PO 同 SKU 必合并为一行——
所有者实证规则,v3 由行号改 SKU,使绩效事件可直接建键)。已就绪:orders.order_lines/
return_lines/perf_events/settlement_lines 四表 + settlement_by_line/order_center/
perf_event_spans 视图;api/returns.py(时间窗成对+cursor 拼 URL 实证);recon 明细改走
CSV 端点(JSON 每期截断 1000 行实证弃用),SKU 两级解析(自带列→订单行反查);
services/order_lines.py 三源归一化积木。绩效:按 (po,metric,period) 逐周期累积,
影响范围看 perf_event_spans.still_active;带 SKU 直接建键,无 SKU 老报表行退单行订单
回填,不硬造。⚠ v2→v3 迁移:db_init 守卫自动重建三表(订单/售后/对账窗口重拉即回),
perf_events 保历史仅重算关联;生产机需重跑 db_init + order_sync/returns_sync +
daily_report settlement(-p periods=99)。

旧仓库中**不迁移**:tools/ 的 10 个救场脚本(**不含 sync_online_products.py**,
它是 #9 catalog_sync 的源文件,是活代码)、auto_listing 5 个 fix 脚本、
recover_lark_writeback.py、审核服务.py、类目映射 legacy/ 与 intermediate/、
walmart_client.py.bak、各种零引用大文件。类目映射的**产物**(映射表)作为数据导入
catalog,pipeline 代码留在旧仓库归档。

### Phase 3 — 旧系统退役

- [x] **--execute 默认值切换**(所有者 2026-08-06 立项,**2026-08-16 落地**):
      迁移期曾是"危险工作流默认 dry-run,真跑需 --execute";走进生产起改成
      **缺省即真跑,空跑用 `--dry-run`**。理由是调度:漏写 `--execute` 的后果
      是那条链**每天空转而且报成功**,比误跑更难发现。`--execute` 保留为空
      操作别名。CLAUDE.md 安全铁律条文与各调度命令已同步

- [x] **历史数据迁移**(所有者定稿 2026-08-07;**2026-08-12 所有者逐项拍板整批关闭**,明细见 backlog 第七节):系统(工作流)迁移完成后,
      还需迁移旧系统的历史数据——如以前的上架数据、错误商品记录等;
      旧格式与新格式可能不一致,届时具体规划和操作。与产品事件账本的
      旧库 41.7 万行历史导入同批统筹(格式映射、去重、时间线拼接)

- [ ] 全部工作流切换完成后,旧仓库 launchd/scheduled-tasks 清空,旧仓库转只读归档
- [ ] erp_listing_server / erp_web / erp_worker(旧 ERP 链路)不属于本次迁移,
      维持现状直至被替代

## 2. 切换规程(每条工作流必须走完)

1. **对拍**:新系统 dry-run vs 旧系统**真跑**的输出,比对结果集差异,
   连续 3 个周期无未解释差异才准切。
   ⚠️ **严禁跑旧系统的 dry-run 来对拍**:已证实旧批量下架的 `--dry-run` 只挡
   飞书写回,DELETE_ITEM 照提交不误且不留记录(legacy_survey C5)。旧系统其他
   模块的 dry-run 同样不可信,一律当真跑对待。
2. **切换窗口**:停旧调度 → 迁移该工作流的状态数据(防重记录、游标)→ 起新调度。
   危险工作流切换期间宁可空跑一轮,不许新旧并跑。
3. **回滚预案**:新版连续失败 2 次即停新起旧;因此旧调度配置删除前先归档到
   `docs/legacy_schedules/`。
4. **验收**:观察一周,ops.runs 无异常、飞书表数据正确,plan.md 打勾。

## 3. 给执行 AI 的固定工作循环

每个会话:读 CLAUDE.md → 读本文件找当前 `[~]` 项 → 干活 → dry-run 给用户看 →
用户确认后 --execute → 更新本文件状态与相关文档 → 提交。
提交信息格式:`feat(workflow名): 一句话` / `fix:` / `docs:`。
