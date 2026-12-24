"""上架表(registry.LISTING_SHEET)读写积木(list_new 与 feed_poll 共用)。

**列定位:按表头名,不按列字母**(所有者要求 2026-09-02:「以后再调整列顺序
也能准确写入」)。`layout()` 每进程读一次表头行,拿 registry 登记的
`LISTING_SHEET.headers`(字段名 → 中文表头)去认列,得到 字段名 → 列字母 的映射;
本文件所有读写的 range 都由它算出来,**源码里一个写死的列字母都没有**
(守门:tests/test_sku_guard.py::test_listing_sheet_has_no_hardcoded_column_letters)。
表头缺失/重复 = fail-closed 直接抛错拒绝读写(宁可不跑,也不写错列);
表头行里多出登记之外的列只告警(所有者随时会加自己的列);比对忽略大小写与
空白(表头里多敲个空格不该停掉一整轮)。核验入口
`verify_header()`(读写前自动跑一次,想强制重读先 `reset_layout_cache()`)。

⚠ 这套定位是 **2026-09-02 事故**换来的:所有者改了表头(C 插 SKU、审核理由
拆两列),硬编码字母那版按旧字母写了半天 —— 读出来的字段整体错位、结论落在
别人的列上,而且全程不报错。

列契约(21 列,所有者建表 2026-08-07、2026-09-02 重排表头;
字母是**今天的**位置,不是契约):
  A=店铺 B=ASIN C=SKU D=walmart上架标题 E=walmart_product_type F=审核结果
  G=类别 H=具体内容 I=审核日期 J=amz价格 K=库存 L=walmart价格 M=是否上架
  N=上架feedid O=上架日期 P=未上架理由 Q=上架结果 R=报错 S=feed查询日期
  T=登记日期 U=查询编码

⚠ 表头动过两次,都只改 registry:**A/B 于 2026-08-16 被所有者对调**
(原 A=ASIN B=店铺,现 A=店铺 B=ASIN);**2026-09-02 第二次重排**(审核链
第三步的输出规范化):C 插入 SKU、「审核理由」拆成 类别 + 具体内容、尾部
真实标题/真实PT/真实UPC/UPC是否一致 四列换成 登记日期/查询编码。

⚠ **登记日期 / 查询编码是运营手填列,本模块永不写**(读全宽时顺带读到,
没有任何判定消费它们)。

列权责(旧系统纪律,跨界写就是 bug):**店铺/ASIN 人工域**(运营填);
**标题/PT/审核结果/类别/具体内容/审核日期 审核域**(`product_audit -p from_sheet=1`
写,2026-08-16 所有者定稿「审核直接读取上架表的 ASIN 与审核结果两列(结果为空
就审核),然后回填标题、PT、审核结果、理由、审核日期」;2026-09-02 第三步把
那条「理由」拆成 **类别 + 具体内容**,两列由 `write_audit_cols` 同一次写出;
**具体内容还有一条单列通道** `write_audit_notes` —— 审不了的行(库里没数据)
在审核结果留空的前提下只写具体内容说明原因,见那个函数的头注);
list_new 写 标题/amz价/库存/walmart价(数据回显)与 是否上架/feedid/上架日期/
未上架理由(提交结果),提交时**同一次**把 SKU 写进 SKU 列;回执反哺器只写
上架结果/报错/feed查询日期;登记日期/查询编码 运营域,脚本不写。
**唯一例外**:heal_unknown 自愈反哺器对
是否上架=Unknown 的行可写 是否上架~feed查询日期(所有者批复 2026-08-12——
Unknown 是 list_new 自己写的中间态,自愈是同一职责的收尾,不算跨界)。
是否上架 三态语义:Yes(已提交)/Unknown(结局不确定,也算已上架不重复提交)/
空或 No(待上架);上架结果=SKU_LOCKED 由 sku_locked_heal
自愈链处理(RETIRE→24h→清列重上新 UPC;所有者纠正 2026-08-12:不是
永久跳过——但旧实证不先退役直接换 UPC 重发也失败,legacy_survey.md:1667)。

⚠ **SKU 列是机器域,不是人工域**:审核链第三步的头注把 C 记作「运营填 SKU」,
那是 SKU 改造(批次 1)未通电时的描述 —— 码由 `sku_codec` 铸、list_new 提交时
与 是否上架/feedid 同一次写进表(见 `row_sku` / `write_sku_col`),运营不填。

回执分类(旧 reconcile 实证,"四集合+优先级"):
  优先级 政策拒 > SKU_LOCKED > ASYNC(审核中假错误,绝不当失败重发) > 内容拒 >
  真SUCCESS > 失败(唯一实现 `classify_receipt`);错误码尾部可能带 \\t 必须 strip(旧全 miss 事故)。
"""

import logging
from datetime import datetime

from api import feishu
from registry import db, resources
from services import feed_track, kpi, sheet_layout, sku_asin, sku_codec, upc_pool

logger = logging.getLogger("services.listing_sheet")

_APPEND_BLOCK = 500 # 单次写飞书的行数上限(一次裹上千行会被 90202 拒;
                    # 与 maint_sheet 同值,那边是实遇被拒后定的)
PENDING_O = ("", "处理中", "ASYNC_PENDING")   # 上架结果列这些值反哺器继续跟
#: 中文表头文字(字段名 → 表头原文)**只在 registry 出生**:
#: `resources.LISTING_SHEET.headers`。审核链第三步曾把这张对照表抄一份放在
#: 本文件(`_HEADER_NAMES` 字面量),那样它就有了第二个出生地 —— 表头一改要
#: 改两处,漏一处就是「registry 说 21 列、代码认 20 列」的静默错位。
#: 铁律三:一切表 ID/字段名先登记 registry;要那份表头文字就 `_header()` 派生。


def _header() -> tuple:
    """输入:无 → 输出:与 registry 列序一一对应的中文表头(**派生,不是第二份**)。

    只给"人要看一眼表头长什么样"的场合(单测拿它铺一行表头、排查时打印对照)。
    ⚠ 它按 `columns` 的登记顺序排,而**列定位不看这个顺序** —— 认列一律靠
    `layout()` 在真表头行里按名字找(所有者随时会调列序)。拿它当列序契约用,
    就退回了 2026-09-02 那次全体错位。
    """
    sheet = resources.LISTING_SHEET
    return tuple(sheet.headers[c] for c in sheet.columns)


#: 表头认列的算法在 services/sheet_layout(2026-09-17 起与产品分配表共用);
#: 消费方按它捕错,名字留在这里不动。
HeaderMismatch = sheet_layout.HeaderMismatch

#: 进程内列布局缓存:字段名 → **1-based 列号**。None = 还没读过表头行。
#: 每进程读一次(表头不会在一轮跑里被改);测试与"表头刚改完"用
#: `reset_layout_cache()` 清掉重读。
_LAYOUT: dict[str, int] | None = None


def reset_layout_cache() -> None:
    """输入:无 → 输出:无。清空进程内列布局缓存,下次用时重读表头行。

    给两种场景:① 单测(每个用例互不影响);② 所有者刚改完表头、想让
    长驻进程重认一次列。正常一轮跑不需要调 —— 表头在一轮里不会变。
    """
    global _LAYOUT
    _LAYOUT = None


def _read_header_row() -> list[str]:
    """输入:无 → 输出:上架表表头行的单元格文本(已 strip,右侧多扫几列)。"""
    return sheet_layout.read_header_row(resources.LISTING_SHEET)


def _index_map() -> dict[str, int]:
    """输入:无 → 输出:{字段名: 1-based 列号}(每进程读一次表头行认列)。

    **fail-closed**:registry 登记的表头只要缺一个、或在表头行里出现两次,
    直接抛 `HeaderMismatch` 拒绝一切读写 —— 宁可这一轮不跑,也不能把标题写进
    SKU 列(2026-09-02 重排之前那套硬编码字母,插一列就是全体静默错位)。
    判法在 `sheet_layout.resolve`(与产品分配表同一份),这里只管缓存。
    """
    global _LAYOUT
    if _LAYOUT is None:
        _LAYOUT = sheet_layout.resolve(resources.LISTING_SHEET, _read_header_row())
    return _LAYOUT


def layout() -> dict[str, str]:
    """输入:无 → 输出:{字段名: 列字母}(按表头名认列,每进程读一次表头行)。

    **本文件全部 range 的唯一来源**。所有者再挪列顺序,代码一行不改;
    表头缺失/重复则抛错拒绝读写(见 `_index_map` 的 fail-closed 口径)。

    ⚠ 审核链第三步曾另有一对私有助手按 **registry 列序的下标**推字母
    (`_col(字段)` / `_rng(首字段, 末字段, 行号)`)。合并 2026-09-04 时并进
    这里:一个字段的列字母取 `layout()[字段]`,一段 range 取 `_ranges()`
    (它还会按真实列号粘/拆段)。留两套推字母的路子就是双轨 —— 而且那套认的
    是登记顺序,不是表上真实位置,所有者一挪列两套就会给出不同答案。
    """
    return sheet_layout.letters(_index_map())


def verify_header() -> None:
    """输入:无 → 输出:无;表头与 registry 登记对不上就抛 `HeaderMismatch`。

    审核链第三步留下的公开核验入口(「读写之前先对一遍第 1 行,对不上就停,
    而不是错位着跑完还不报错」)。**它不是第二条实现路径**:核验就是
    `_index_map()` 认列那一次,本文件每个读写函数进门都会走到,所以单独调它
    只是想**提前**在跑批前失败(例如工作流开头先探一次,别等写到一半才炸)。

    ⚠ 表头一进程只读一次(`_LAYOUT` 缓存)。所有者刚改完表头、要让长驻进程
    重认一次列,先 `reset_layout_cache()` 再调本函数。
    """
    _index_map()


def _ranges(row_from: int, fields: list[str],
            rows_vals: list[list]) -> list[tuple[str, list[list]]]:
    """输入:起始行号 + 字段序列 + 每行的等长值序列 → 输出:[(A1范围, 值矩阵)]。

    **列字母在 sheet_layout.ranges 里出生,别处一律不许写字母**。列号相邻的
    字段粘成一段(少一个飞书请求位),不相邻就拆多段 —— 所有者在中间插一列,
    同一批写入会自动从一段变两段,值一个都不会落到隔壁列。
    """
    return sheet_layout.ranges(resources.LISTING_SHEET, _index_map(),
                               row_from, fields, rows_vals)


def _row_ranges(updates: list[tuple[int, list]],
                fields: list[str]) -> list[tuple[str, list[list]]]:
    """输入:[(行号, 等长值序列)] + 字段序列 → 输出:按段位次分组的 [(A1范围, 值矩阵)]。

    分组是为了让写通道能把同列的连续行粘成一段(见 `sheet_layout.rows_ranges`);
    多段写入时 `fields` 的顺序就是段的落地顺序。
    """
    return sheet_layout.row_ranges(resources.LISTING_SHEET, _index_map(),
                                   updates, fields)


def _rows_ranges(rows: list[tuple[int, list[str], list]]
                 ) -> list[tuple[str, list[list]]]:
    """输入:[(行号, 该行字段序列, 等长值序列)] → 输出:按段位次分组的 [(A1范围, 值矩阵)]。

    给"每行字段不一定相同"的写入用(`write_submit_cols` 有的行带 SKU、有的不带)。
    """
    return sheet_layout.rows_ranges(resources.LISTING_SHEET, _index_map(), rows)


def read_rows(upto: str | None = None) -> list[dict]:
    """输入:可选「只读到某字段」→ 输出:表内数据行(键=registry columns,含 rownum)。

    `upto` 给字段名(如 'audit_result')时只读 A 到**该字段所在的那一列**
    (列号由 `layout()` 按表头名算,不是按 columns 数位置)——飞书单次
    读取响应体官方上限 10MB(90221 data exceeded),行列数本身不设限;
    21 列全量一把读在表长大后必炸(2026-08-19 生产实证,audit_sheet 当场
    炸在这里)。只要前几列的调用方(audit_targets)别拉全宽;要全宽的
    (list_new / 自愈 / 反哺器)靠行方向分块 + 90221 对半兜底
    (api 层 feishu.sheet_values_rows)。

    ⚠ 取值**按物理列号**回填字段名(不是 `zip(columns, 单元格)`):所有者
    挪了列顺序也照样对得上;登记之外的列读进来就丢掉(没有字段名可挂)。
    """
    sheet = resources.LISTING_SHEET
    total = feishu.sheet_row_count(sheet)
    if total < 2:
        return []
    idx = _index_map()          # 表头一动就停(fail-closed),不错位着跑
    width = idx[upto] if upto else max(idx.values())
    by_pos = {i: f for f, i in idx.items() if i <= width}
    pairs = feishu.sheet_values_rows(sheet, "A", feishu._col_letter(width),
                                     2, total)
    rows = []
    for rownum, raw in pairs:
        cells = [(str(c).strip() if c is not None else "") for c in raw] \
            + [""] * width
        d = {f: cells[i - 1] for i, f in by_pos.items()}
        if d["asin"] or d["store"]:
            d["rownum"] = rownum
            rows.append(d)
    return rows


def row_sku(r: dict) -> str:
    """输入:上架表一行 → 输出:该行的沃尔玛 SKU(SKU 列;为空回落 ASIN 列)。

    **全仓「这一行的 SKU 是什么」的唯一出处**,任何工作流不得自己再写一份
    `r["sku"] or r["asin"]`:回执找行、Unknown 自愈、退役载荷、冷却键、
    mark_used 五处问的是同一个问题,散着写五份表达式,批次 2 通电时漏改
    任何一份都是**静默失效**(找不到行 ⇒ 上架结果永不回填;退役发错码 ⇒ 退不到)。

    存量行 SKU 列为空 ⇒ 回落 ASIN,与「上架 sku=asin」的历史约定逐字相同;
    批次 2 起 SKU 列写真码,这个函数一行不改就自动切过去。
    窄读(`read_rows(upto=...)`)的行里没有 sku 键,所以用 `.get`。
    """
    return (str(r.get("sku") or "").strip()
            or str(r.get("asin") or "").strip())


def append_assignments(pairs: list[tuple], execute: bool = True,
                       *, pair_dedup: bool = False) -> tuple[int, int]:
    """输入:[(店铺, ASIN)] → 输出:(写入行数, 起始行号)。**只写 店铺/ASIN 两列。**

    分配器把定好的货追加进上架表,「审核结果」留空即「待审」—— 审核链下一轮
    (`product_audit -p from_sheet=1`)自动领走。这是 §9.2 定的列权责:
    **A/B 人工域的机器化**,分配器写完这两列就完事。
    ⚠ **绝不许顺手写 审核结果 列 `pass`**:那是伪造审核结论。而且伪造也没用 ——
    上架闸读的是 `catalog.products`,只会骗到人眼。

    ★ **不用 `ops.cursors` 水位,直接从表里算下一空行** —— 这里有意偏离
    `maint_sheet.append_records` 的成例,理由是两张表的所有权不同:
    维护记录表**程序是唯一写入方**,水位不会被别人动;上架表是**运营在手工
    编辑**的,插行删行随时发生。存了水位反而危险:
      · 有人删了几十行 ⇒ 水位停在表尾之外,追加会在中间留一片空行;
      · 水位与表实际状态一旦不一致,谁也说不清该信哪个。
    而这里本来就要**整读一遍 A/B 做去重**(同一个 ASIN 不能重复派工),
    那一次读顺手就给出了"最后一个非空行" —— 一次读同时解决位置与去重,
    还不用维护第二份状态。
    ★ 附带的好处:**中途失败自愈**。写了三块挂在第四块时不用记账 ——
    下次跑重新读表,已写进去的三块自然被去重掉,只补剩下的。
    """
    if not pairs:
        return 0, 0
    sheet = resources.LISTING_SHEET.require()
    have = read_rows(upto="asin")
    # 定向模式已由 alloc_push 校验当前占用；其他店铺的历史表行只是参考，
    # 不阻止派工给当前占用店。不改历史行，同店同 ASIN 仍去重。
    if pair_dedup:
        seen = {(r["store"], r["asin"]) for r in have if r["asin"]}
        todo = [(st, a) for st, a in pairs if (st, a) not in seen]
    else:
        seen = {r["asin"] for r in have if r["asin"]}
        todo = [(st, a) for st, a in pairs if a not in seen]
    if not todo:
        return 0, 0
    start = (max((r["rownum"] for r in have), default=1)) + 1

    if not execute:
        for st, a in todo[:20]:
            logger.info("[DRY-RUN] 将追加 第%d行 店铺=%s ASIN=%s", start, st, a)
        if len(todo) > 20:
            logger.info("[DRY-RUN] …另有 %d 行省略", len(todo) - 20)
        return len(todo), start

    feishu.sheet_ensure_rows(sheet, start + len(todo))
    written = 0
    for i in range(0, len(todo), _APPEND_BLOCK):
        block = todo[i:i + _APPEND_BLOCK]
        row0 = start + i
        try:
            feishu.sheet_write_ranges(sheet, _ranges(
                row0, ["store", "asin"], [[st, a] for st, a in block]))
        except Exception:
            logger.error("上架表追加到第 %d 行时失败,已写 %d 行 —— 重跑即可,"
                         "已写的会被去重跳过", row0, written)
            raise
        written += len(block)
    return written, start


#: write_submit_cols 一行八值的字段序(**值的顺序是调用方契约,不是列序**;
#: 落到哪几列由 layout 按表头名算)。
_SUBMIT_FIELDS = ["list_title", "amz_price", "stock", "walmart_price",
                  "listed", "feed_id", "list_date", "not_listed_reason"]
#: 提交结果四列(list_new 写、自愈可改写)。
_LISTED_FIELDS = ["listed", "feed_id", "list_date", "not_listed_reason"]
#: 回执三列(反哺器的专属域)。
_RECEIPT_FIELDS = ["list_result", "list_fail_reason", "feed_check_date"]
#: 提交结果里「有新 feed 在途」的两种 是否上架 值:写它们时同一次清掉回执三列
#: (见 write_submit_cols)。提交被拒(No)没有新 feed,回执三列不动。
_FRESH_FEED_LISTED = ("Yes", "Unknown")
#: 清列/自愈一次写满的七列 = 提交结果四列 + 回执三列。
#: **不含 SKU**(清列不是弃码点)、不含人工域与审核域。
_RECEIPT_CLEAR_FIELDS = _LISTED_FIELDS + _RECEIPT_FIELDS


def write_submit_cols(updates: list[tuple[int, list]], execute: bool = True) -> int:
    """输入:[(行号, 八值;可选第 9 值 = 该行 SKU)] → 输出:写入行数。

    八值依次是 标题 / amz价 / 库存 / walmart价 / 是否上架 / feedid / 上架日期 /
    未上架理由(`_SUBMIT_FIELDS`)。落到哪几列由 `layout()` 按表头名算,相邻
    的粘成一段、不相邻自动拆段 —— 今天是「标题」一段 +「amz价~未上架理由」
    一段,所有者挪列后段数会变,值不会串位。

    可选第 9 值 = SKU:**必须与 是否上架/feedid/上架日期 同一次调用写出** ——
    分两次写,中间崩掉就留下「已提交但无码」的行,而回执反哺器正是靠 SKU 找行
    (row_sku),那一行的 上架结果/报错/feed查询日期 就永不回填。空值不写
    (不产生空段),批次 1 的调用方仍传八值,写出的 range 与改造前同形。

    ★ 段按位次分组发出(2026-10-20,`_rows_ranges`):逐行交错时写通道一段都
    粘不起来,2000 行要 40 个请求;分组后同列连续行粘成一段,1 个请求写完。
    **SKU 排在字段最前**,所以含 SKU 的那一段整列先落地、「是否上架/feedid」
    那一段后落地:写入跨多个请求时中途失败,最多留下"有码未标上架"的行,
    不会出现"已标上架却没有码"。
    """
    if not updates:
        return 0
    if not execute:
        for rownum, vals in updates[:20]:
            logger.info("[DRY-RUN] 将回写 第%d行 提交列=%s", rownum, vals)
        if len(updates) > 20:
            logger.info("[DRY-RUN] …另有 %d 行省略", len(updates) - 20)
        return 0
    rows = []
    for r, vals in updates:
        sku = str(vals[8]).strip() if len(vals) > 8 and vals[8] else ""
        fields, row = list(_SUBMIT_FIELDS), list(vals[:8])
        if sku:
            fields, row = ["sku"] + fields, [sku] + row
        if str(vals[4]).strip() in _FRESH_FEED_LISTED:
            # 新 feed 已经(可能)在途:同一次写清掉上一轮的回执三列。
            # 2026-10-24 生产实证(A109黄威威 装饰枕套):FAILED 行被 list_new
            # 重排后又提交了两次,表上 feedid/上架日期 换成了新的,上架结果/报错/
            # feed查询日期 却还是第一次的 —— 反哺器只跟 上架结果 ∈ PENDING_O 的行,
            # 旧的 FAILED 挡在那里,后两次回执一条也没写回;行还一直读作 FAILED,
            # 被 _retry_rows 反复重排直到次数上限。清空后 上架结果="" 即回到
            # 反哺器的跟踪面,新回执照常落表。
            fields, row = fields + _RECEIPT_FIELDS, row + [""] * len(_RECEIPT_FIELDS)
        rows.append((r, fields, row))
    feishu.sheet_write_ranges(resources.LISTING_SHEET, _rows_ranges(rows))
    return len(updates)


def write_sku_col(updates: list[tuple[int, str]], execute: bool = True) -> int:
    """输入:[(行号, SKU)] → 输出:写入行数。**只写 SKU 列。**

    补写/改写单独一格 SKU 用(批次 1 没有调用方:提交时的 SKU 走
    `write_submit_cols` 的第 9 值,与 是否上架/feedid 同一次落地)。
    列字母仍由 `layout()` 算,SKU 列挪到哪都写得对。
    """
    if not updates:
        return 0
    if not execute:
        for rownum, sku in updates[:20]:
            logger.info("[DRY-RUN] 将回写 第%d行 SKU=%s", rownum, sku)
        return 0
    feishu.sheet_write_ranges(
        resources.LISTING_SHEET,
        _row_ranges([(r, [sku or ""]) for r, sku in updates], ["sku"]))
    return len(updates)


def write_data_cols(updates: list[tuple[int, list]], execute: bool = True) -> int:
    """输入:[(行号, [标题, amz价, 库存, walmart价])] → 输出:写入行数。

    淘汰行数据回显(2026-08-12 旧仓对照接线):旧系统对拉到过数据的淘汰行
    也写标题与价库,运营在表上直接看到"为什么这行没上"的数字;
    只动这四列,不碰提交结果域(是否上架/feedid/上架日期/未上架理由)。
    """
    if not updates:
        return 0
    if not execute:
        return 0
    feishu.sheet_write_ranges(resources.LISTING_SHEET, _row_ranges(
        updates, ["list_title", "amz_price", "stock", "walmart_price"]))
    return len(updates)


# 审核结论 → 上架表「审核结果」列的取值。
# ⚠ **必须是 "pass"**:`list_new` 的领任务闸判的是
# `r["audit_result"].lower() == "pass"`。写 "approved" 那行就永远不会被上架领走,
# 而且不报错 —— 表面上"审过了",实际上再也上不去。
AUDIT_RESULT_CN = {"approved": "pass", "rejected": "reject",
                   "pending": "pending"}


def audit_targets() -> list[dict]:
    """输入:无 → 输出:待审行 [{rownum, asin, store}](ASIN 有值且**审核结果为空**)。

    所有者定稿 2026-08-16:「审核直接读取上架表的 ASIN 与审核结果两列
    (结果为空就审核)」。

    ⚠ **清空「审核结果」≠ 重审**(2026-08-17 更正:原注释写的"这是唯一的重审入口"
    是错的,与同日定稿的"from_sheet 非强审"直接打架)。清空只是让这行重新被
    **领取**;判不判由库里的 `audit_status` 说了算,已有结论的零 LLM 原样投影
    回来 —— 净效果是那格被填回同一个结论,看起来"重审了一遍",其实一次判定
    都没发生。表是**展示面**,不是判定入口(批复 #4 二次批复)。
    真重审走 CLI:`product_audit -p asins=<逗号分隔>`(点名强审)或
    `-p rerule=<规则码>`(改了某条规则后定点翻案)。

    ⚠ **`pending` 也算待审**(2026-08-17 修一处静默搁浅):`_project_to_sheet`
    会把 pending 结论照实写进「审核结果」,而"它有值"原本就等于"这行不用再领" ——
    净效果是 **L1 解不出类目 / L3 LLM 故障的那批,写进 E 那一刻就永久退出了
    上架表通道**,库里的一天退避重判照跑、结论也在更新,但表上那一格永远停在
    `pending`,谁也不会再看它一眼,而且全程不报错(与 rerule 首版同一种搁浅)。
    pending 是**中间态不是结论**,所以它跟空一样要被反复领回来,直到落定。
    `list_new` 的闸判 `== "pass"`,重新领取不会有误上架风险。

    ⚠ 按**字段名**取,不按列字母 —— A/B 已经被对调过一次(2026-08-16)、
    整排表头又动过一次(2026-09-02),两次都只改 registry 那两条登记
    (`LISTING_SHEET.columns` 与 `.headers`),本函数一个字没动。
    """
    # 只读到「审核结果」那一列(今天是 店铺/ASIN/SKU/标题/PT/审核结果 六列):
    # 领任务用不着后面的 类别/具体内容/回显长文本,少读 3/4 的字节,离 10MB
    # 上限远得多。读到第几列由 layout() 按表头名算,不写字母
    return [{"rownum": r["rownum"], "asin": r["asin"], "store": r.get("store")}
            for r in read_rows(upto="audit_result")
            if r.get("asin")
            and str(r.get("audit_result") or "").strip().lower()
            in ("", "pending")]


#: 审核域一行六值的字段序(**值的顺序是调用方契约,不是列序**;落到哪几列
#: 由 layout 按表头名算)。2026-09-02 审核链第三步把原来的一列「理由」拆成
#: **类别**(政策类目枚举,pass/pending 为空)+ **具体内容**(人话),
#: 两列必须**同一次**写出:分两次写,中间崩掉就留下"有类别没内容"或反过来的
#: 半截结论,而表面上这行"审过了"。
_AUDIT_FIELDS = ["list_title", "product_type", "audit_result",
                 "audit_category", "audit_detail", "audit_date"]


def write_audit_cols(updates: list[tuple[int, list]], execute: bool = True) -> int:
    """输入:[(行号, [标题, PT, 审核结果, 类别, 具体内容, 审核日期])] → 输出:写入行数。

    ⚠ 只动审核这六列(`_AUDIT_FIELDS`)。今天这六个字段的列相邻,`_row_ranges`
    粘成一段(D:I);所有者往中间插一列,同一批写入自动拆成多段,值一个都不会
    落到隔壁列 —— 是否拆段、拆几段全由 `layout()` 说了算,本函数不认字母。
    前面是人工域(店铺/ASIN)与 SKU 列,后面是 list_new 与反哺器的域,
    跨界写就是 bug(见模块头注的列权责)。

    ⚠ 历史:SKU 改造批次 1 落地时「类别」还归审核链第三步那条 PR,本函数
    当时只写五值、特意跳过中间那一格(拆成 D:F + H:I);第三步合进来之后
    类别与具体内容由本函数一次写全 —— **两处都写就是互相覆盖**,所以
    第三步的投影 (`product_audit._project_to_sheet`) 也只走这一个出口。
    值的个数对不上直接抛错:少给一个值,后面的值会整体前移一格填进
    别人的列(2026-09-02 那次错位就是这么发生的,而且不报错)。
    """
    if not updates:
        return 0
    bad = [r for r, vals in updates if len(vals) != len(_AUDIT_FIELDS)]
    if bad:
        raise ValueError(
            f"write_audit_cols 要 {len(_AUDIT_FIELDS)} 个值"
            f"(标题/PT/审核结果/类别/具体内容/审核日期),这些行给的个数不对:"
            f"{bad[:10]} —— 个数不对会让值整体错位写进别人的列")
    if not execute:
        for rownum, vals in updates[:20]:
            logger.info("[DRY-RUN] 将回写 第%d行 审核列=%s", rownum, vals)
        if len(updates) > 20:
            logger.info("[DRY-RUN] …另有 %d 行省略", len(updates) - 20)
        return 0
    feishu.sheet_write_ranges(resources.LISTING_SHEET, _row_ranges(
        [(r, [("" if v is None else str(v)) for v in vals])
         for r, vals in updates],
        _AUDIT_FIELDS))
    return len(updates)


def write_audit_notes(updates: list[tuple[int, str]],
                      execute: bool = True) -> int:
    """输入:[(行号, 一句人话)] → 输出:写入行数。**只写「具体内容」列**。

    给"审核轮到它了、但判不了"的行用(所有者定稿 2026-08-17:「不能因为没有
    产品就静默失败……需要把理由记录到表格中」)。典型是这行的 ASIN 压根没采集
    过 —— 库里没有它,审核引擎无从下手。

    ⚠ **绝不碰「审核结果」列**,这是本函数存在的全部理由。它一有值这行就不再被
    `audit_targets` 领走(`pending` 除外),往里写个"未采集"就等于**这行从此
    退出审核通道**:采集回来了也不会有人再审它,而表面上"表里写着原因呢"。
    审核结果留空 + 具体内容写原因 = 运营看得见为什么卡着,下一轮照样重新领取。

    也不碰 标题/PT/**类别**/审核日期:那四列是有结论时 `write_audit_cols` 的域
    (类别自 2026-09-02 审核链第三步起也由它写),没结论时本来就空,顺手写进去
    (哪怕写空串)就是跨界写 —— 尤其类别:这里写空串会把第三步刚落的政策类目
    擦掉,而"具体内容有话、类别空着"看起来只像是判定没给类目。
    """
    if not updates:
        return 0
    if not execute:
        for rownum, note in updates[:20]:
            logger.info("[DRY-RUN] 将回写 第%d行 具体内容=%s", rownum, note)
        if len(updates) > 20:
            logger.info("[DRY-RUN] …另有 %d 行省略", len(updates) - 20)
        return 0
    feishu.sheet_write_ranges(resources.LISTING_SHEET, _row_ranges(
        [(r, [note]) for r, note in updates], ["audit_detail"]))
    return len(updates)


def write_reasons(items: list[tuple[int, str]], execute: bool = True) -> int:
    """输入:[(行号, 理由)] → 输出:写入行数(「未上架理由」列一次批量提交)。

    切块交给 feishu.sheet_write_ranges(段数/行数/字节三条预算任一先到即封批,
    当轮写完不留下一轮)——几百行理由从几百个请求收敛到几个。具体数字**不在
    这里复述**:唯一出处是 api/feishu 顶部的限额登记表(官方值 ×95%),
    此处抄一份就是第二个出处,旧版那句"≤4000 行/请求"正是这么漂掉的。

    ⚠ 别退回逐行写:一行一个飞书请求 ~0.7s,几百行淘汰理由 = 提交前先白耗
    几分钟(2026-08-19 所有者实遇)。只有一行要写就传 `[(行号, 理由)]`。
    """
    if not items:
        return 0
    if not execute:
        for rownum, reason in items[:20]:
            logger.info("[DRY-RUN] 将回写 第%d行 未上架理由=%s", rownum, reason)
        return 0
    feishu.sheet_write_ranges(
        resources.LISTING_SHEET,
        _row_ranges([(rn, [reason]) for rn, reason in items],
                    ["not_listed_reason"]))
    return len(items)


def clear_for_relist(rownums: list[int], execute: bool = True) -> int:
    """输入:行号列表 → 输出:清列行数(提交结果与回执列清空,未上架理由写自愈标记)。

    sku_locked_heal 专用:RETIRE 回执成功 + 24h 冷却后把行恢复成"新行",
    下一轮 list_new 按正常闸门链领**新 UPC** 重上。未上架理由留一句人话,
    运营看得出这行为什么 是否上架/feedid 突然空了。

    ⚠ **SKU 列不清**(也不在下面的字段表里):码的寿命由登记簿
    catalog.listing_sources 的 abandoned_at 说了算(sku_plan §5.3 四个弃码点),
    不由清列决定 —— 清列不是弃码点。清掉 SKU 会让回执与退役都找不回这一行。
    同理不碰 人工域(店铺/ASIN/登记日期/查询编码)与 审核域。
    """
    if not rownums:
        return 0
    if not execute:
        logger.info("[DRY-RUN] 将清列重上 %d 行:%s", len(rownums), rownums[:20])
        return 0
    mark = "SKU_LOCKED已退役,冷却完毕待重上(自愈链)"
    feishu.sheet_write_ranges(resources.LISTING_SHEET, _row_ranges(
        [(r, ["", "", "", mark, "", "", ""]) for r in rownums],
        _RECEIPT_CLEAR_FIELDS))
    return len(rownums)


#: 三个"沃尔玛没给结论"终态在「报错」列里的一句话(台账的原话 error_desc 由
#: 反哺器接在后面:合规审核的 pendingStatusDescription、读不到的原因)。
_NO_VERDICT_WHY = {
    "overdue": "到了落定期限沃尔玛仍未处理完(或明细里没有这一条)",
    "unrecognized": "到了落定期限,沃尔玛给的逐条状态本系统不认识",
    "unreadable": "到了落定期限后读不到 feed 明细",
}


def classify_receipt(status: str, error_code: str,
                     verdict: tuple[str, str, bool] | None = None
                     ) -> tuple[str, str]:
    """输入:feed_items 的 (status, error_code)(+ `feed_track.item_verdicts` 给的
    归类)→ 输出:(上架结果, 报错)。

    两个返回值分别落「上架结果」与「报错」两列(后者 2026-09-02 表头重排前
    叫「上架失败理由」,只是改了表头名,语义没变)。

    优先级:**政策拒 > SKU_LOCKED > ASYNC > 内容拒 > 真 SUCCESS > 失败**;
    SUCCESS 可以同时带 ingestionErrors——必须先看码再看状态。
    ⚠ 政策拒排最前(2026-12-22):同一条回执里政策拒常与别的报错并存,让
    SKU_LOCKED / ASYNC 先认走就等于"这个产品沃尔玛说不许卖,我们还在排队重上"。
    判据是归类引擎读全部报错得出的 `verdict`,**不是错误码**(沃尔玛对同一条
    政策每次给不同的码);`WALMART_ERR_PROHIBITED` 三个码只兜归类没给出政策 /
    内容结论的行(没有明细的老行、带警告的成功)。
    「审查中」只看首条的码:同一回执另有字段缺失时要靠重提才修得好,停在
    ASYNC_PENDING 就再没人领它。
    """
    code = (error_code or "").strip()       # 尾部 \t 实证
    channel, cat, permanent = verdict or ("", "", False)
    if permanent:
        # 沃尔玛明说这个产品不许卖:不进 FAILED 重试通道 —— 重发也永远是拒,
        # 偶尔放进去一次也会第二天被下架(2026-11 木质门牌第三次提交实证)
        return "PROHIBITED", code
    if code == resources.WALMART_ERR_SKU_LOCKED:
        return "SKU_LOCKED", code           # sku_locked_heal:RETIRE→24h→重上
    if code in resources.WALMART_ERR_ASYNC_REVIEW:
        return "ASYNC_PENDING", ""          # 审核中假错误,绝不当失败重发
    if code in resources.WALMART_ERR_PROHIBITED and channel not in (
            "policy", "content_ai"):
        # 旧系统抢救接线的三个政策违禁码(2026-08-12)。归类读过正文、给了结论的
        # 以结论为准:同一个码底下也有「类目选错」,上架表写永不重试而黑名单
        # 不收,本店停了、别的店照上
        return "PROHIBITED", code
    if code in resources.WALMART_ERR_CONTENT or (
            cat == "CONTENT" and status == "failed"):
        # 内容标准拒(2026-08-19):文案图片取自亚马逊原文,原样重发必然
        # 同拒,还触发/延长 QARTH 审查。不自动重试;人工改文案后清「上架结果」列
        # 可重回通道(语义与 PROHIBITED 的"永不"有别)
        return "CONTENT_REJECTED", code
    if status == "success":
        return ("SUCCESS", "") if not code else ("SUCCESS_WITH_WARNING", code)
    if status == "failed":
        return "FAILED", code
    if status == "missing":
        return "MISSING", "终态明细查无此 SKU"
    if status in feed_track.NO_VERDICT_STATUSES:
        # 到了落定期限沃尔玛仍没给结论(所有者 2026-09-25 定稿的期限收口):
        # 落中文原词(超期未完成 / 未知状态 / 无法查询),**不是失败** —— 不进
        # FAILED 重试通道、不回收 UPC;在没在架归实际结果与上架表自愈(目录在架 ⇒ Yes)
        return feed_track.RESULT_TEXT[status], _NO_VERDICT_WHY[status]
    return "处理中", ""


def _mark_upc_conflicts(pairs: list[tuple[str, str]],
                        execute: bool = True) -> int:
    """输入:撞库的 [(店铺, **该行当前 SKU**)] + 是否真跑 → 输出:弃码数。

    ERR_EXT_DATA_0101119:该 UPC 号在沃尔玛目录里已被占用。**所有者定稿
    2026-09-02(决策 B):码与 UPC 一起换** —— 一次 `sku_codec.abandon(
    reason=upc_conflict)` 把码弃掉,号由 abandon 内部按分派表烧成 conflict
    (烧号只有 upc_pool.burn 一条实现路径,本函数不再自己写池状态)。
    下一轮 list_new 的 mint 给新码、claim 给新号,拆掉旧链路那个
    「撞库 → 同 SKU 换 UPC → 0101211 SKU_LOCKED → 自愈链」的死循环。

    ⚠ 入参第二元是**行上的 SKU(row_sku)不是 ASIN**:弃码要按 (店, SKU) 定位
    登记簿行;ASIN 由 abandon 从登记簿的 source_key 拿(那一跳是它的活)。
    本函数自己也翻一次 SKU→ASIN,但只为**告警统计**:按 (店, ASIN) 查池
    (领号键,services/upc_pool.claim 同源)看有没有对应的号,查不到就报数
    —— 状态条件与 `upc_pool.burn` 逐字对齐(claimed/used),不对齐会把已经
    烧过的号数成"找不到"。

    ⚠ **登记簿没有活行的对弃不掉**(abandon 返 False:未登记的存量行、或已
    弃过的码),这批只记警告与计数,**不另开一条烧号路径**兜底:那正是本批
    要消灭的双轨,而且"烧了号没弃码"就是死循环的上半截。要救它们走
    sources_backfill 把出身补上。

    ⚠ 所有者澄清 2026-08-09:撞库**只说明这个 UPC 号被占了**,与"我们的产品
    是否已在沃尔玛上架"无关(UPC 被他人用掉是常态)。连撞多次只是运气差,
    照常领新码新号重试,不得据此推断该走跟卖。

    `execute=False`(feed_poll --dry-run 透传下来)只打印将弃码的对,**PG 一行
    都不写** —— 弃码与烧号都不可逆,没有撤销路径。
    """
    if not pairs:
        return 0
    want = sorted(set(pairs))
    if not execute:
        for store, sku in want[:20]:
            logger.info("[DRY-RUN] 将弃码并烧号 %s/%s(撞库 0101119,码与 UPC 同换)",
                        store, sku)
        if len(want) > 20:
            logger.info("[DRY-RUN] …另有 %d 对省略", len(want) - 20)
        return 0
    n_ab, dead = 0, []
    with db.pg_conn() as conn:
        # ① 先按 (店, ASIN) 查池:abandon 之后号已被烧成 conflict,再查必然空
        asin_of = sku_asin.resolve_many(conn, want)
        probe = sorted({(s, asin_of[(s, k)]) for s, k in want
                        if (s, k) in asin_of})
        found: set[tuple[str, str]] = set()
        if probe:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT p.store, p.asin FROM catalog.upc_pool p "
                    "JOIN unnest(%s::text[], %s::text[]) AS t(s, a) "
                    "  ON p.store = t.s AND p.asin = t.a "
                    "WHERE p.status IN ('claimed', 'used')",
                    ([s for s, _ in probe], [a for _, a in probe]))
                found = {(s, a) for s, a in cur.fetchall()}
        # ② 逐对弃码(烧号在 abandon 内部,与弃码同一事务)
        for store, sku in want:
            if sku_codec.abandon(conn, store, sku,
                                 sku_codec.ABANDON_UPC_CONFLICT):
                n_ab += 1
            else:
                dead.append((store, sku))
    missing = len(probe) - len(found)
    if missing > 0:
        logger.warning("UPC 撞库 %d 个 (店铺,ASIN) 在池中找不到 claimed/used 的号"
                       "(无号可烧,只弃码)", missing)
    if dead:
        logger.warning("UPC 撞库 %d 对在登记簿里没有活码,未弃码也未烧号"
                       "(未登记的存量行或已弃过的码),样本=%s;要救走 "
                       "sources_backfill 补出身", len(dead), dead[:5])
    return n_ab


# Unknown 自愈的两个判定源(所有者批复 2026-08-12,替代旧 sync_status_track
# 的 K 自愈半边;"反查真实状态"半边已由 catalog_sync 承接):
#   源① feed 回执台账:unknown 行多半没拿到 feedId(网络断在提交半途),但
#     ops.feed_log 的 pending 防重与后续轮询可能已把同 (店铺,SKU) 的提交落成
#     终态——按 (store, sku) 反查 MP_ITEM 最新台账行
#   源② 沃尔玛目录:catalog.walmart_items 在架(catalog_sync 每日全量;
#     product_events 的 list_submitted→item_appeared 时间线与之同源)
# 三层防误写(2026-06-09 全表误写事故语义,按新形态映射):
#   · 目录读空 → 源② 整体停用本轮(等价旧"空索引硬中止")
#   · **"查无"永不产生负向写**——是否上架=No 只允许来自源① 的 feed 终态 FAILED,
#     目录里查不到只保持 Unknown(旧"单店 80% 熔断"与"48h 审核窗豁免"
#     防的就是负向误写,新形态下负向写根本不走目录源,天然满足)
#   ⚠ **两道过滤缺一不可**(workflow 那道 2026-09-06 补):`feed_type='MP_ITEM'`
#     说的是"这是一条上架 feed",`workflow='list_new'` 说的是"是上架链发的"。
#     只有前者时,任何将来往 MP_ITEM 里发东西的链(改码曾经的候选形态 B 就是)
#     都会被读成本行的上架回执 —— 一条别人的 failed 会把「是否上架」写成 No、
#     把行推进 list_new 的限次重试通道,而**负向写正是这段代码最防的那件事**
#     (2026-06-09 全表误写事故语义)。写成**正向**(只认自己发的)而不是
#     `<> 'sku_migrate'`:黑名单要人记得去加,白名单不用。
_SQL_HEAL_RECEIPT = """
SELECT DISTINCT ON (f.store, f.sku) f.store, f.sku, f.feed_id, f.status,
       f.error_code, f.error_desc
FROM ops.feed_items f
JOIN unnest(%s::text[], %s::text[]) AS t(store, sku)
  ON f.store = t.store AND f.sku = t.sku
WHERE f.feed_type = 'MP_ITEM' AND f.workflow = 'list_new'
ORDER BY f.store, f.sku, f.submitted_at DESC
"""
_SQL_HEAL_ONLINE = """
SELECT w.store, w.sku
FROM catalog.walmart_items w
JOIN unnest(%s::text[], %s::text[]) AS t(store, sku)
  ON w.store = t.store AND w.sku = t.sku
WHERE w.missing_since IS NULL
"""


def heal_unknown(execute: bool = True) -> str | None:
    """输入:是否真跑(feed_poll 透传) → 输出:摘要行,无 Unknown 行时 None。

    feed_poll 反哺器:是否上架=Unknown 的行按 feed 台账 + 沃尔玛目录自愈。

    ⚠ `execute=False`(`cli.py feed_poll --dry-run`)只报数:飞书不写,UPC 池的
    mark_used / release 也不写(号一旦标 used 就永久消耗,回收更是只许走那三条
    合法路径)。

    Unknown 是"提交结局不确定"的防重态(不重复提交防双上架),但没人收尾
    就永久卡死 + UPC 永久占用(claimed 不释放)。收尾三条路:
      台账终态 success/审核中 → 是否上架=Yes + feedid + 回执三列回填,UPC 标已用
      台账终态 failed        → 是否上架=No,上架结果=FAILED(进 list_new 限次
                               重试通道),UPC 回收(rejected 路径)
      目录在架(无台账终态)→ 是否上架=Yes(feedid 保持原样),UPC 标已用
    其余保持 Unknown 等下一轮(摘要里报数,长期不愈人工看)。

    ⚠ **两个键各查各的表**:台账(ops.feed_items.sku)与目录
    (catalog.walmart_items.sku)存的是**沃尔玛侧真 SKU**,按 `row_sku(r)` 查;
    UPC 池的领号键是 (店, ASIN),按 `r["asin"]` 查。批次 2 一通电两者就分叉,
    不拆键的话要么自愈永远查不到台账(行永久卡 Unknown、UPC 永久占用),
    要么拿真码去查 UPC 池查不到号。SKU 列为空的存量行两者同值。
    """
    try:
        resources.LISTING_SHEET.require()
    except LookupError as e:
        return f"上架表自愈:表未登记,跳过({e})"
    rows = read_rows()
    unknown = [r for r in rows if r["listed"].strip().lower() == "unknown"]
    if not unknown:
        return None
    today = datetime.now(kpi.CN_TZ).strftime("%Y-%m-%d")
    stores = [r["store"] for r in unknown]
    skus = [row_sku(r) for r in unknown]        # 台账/目录按真 SKU 找
    asins = [r["asin"] for r in unknown]        # UPC 池按领号键 (店, ASIN) 找
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_HEAL_RECEIPT, (stores, skus))
        receipts = {(s, k): (fid, st, code, desc)
                    for s, k, fid, st, code, desc in cur.fetchall()}
        cur.execute("SELECT 1 FROM catalog.walmart_items LIMIT 1")
        catalog_ok = cur.fetchone() is not None
        online: set[tuple[str, str]] = set()
        if catalog_ok:
            cur.execute(_SQL_HEAL_ONLINE, (stores, skus))
            online = set(cur.fetchall())
        cur.execute("SELECT store, asin, upc FROM catalog.upc_pool "
                    "WHERE status = 'claimed' AND asin = ANY(%s)",
                    (list(set(asins)),))
        claimed = {(s, a): u for s, a, u in cur.fetchall()}
    verdicts = feed_track.item_verdicts(
        [(rec[0], k[1]) for k, rec in receipts.items()])

    ranges = []
    n_yes = n_no = n_locked = n_stay = 0
    upc_used: list[tuple[str, str]] = []
    upc_release: list[str] = []
    for r in unknown:
        sku, rn = row_sku(r), r["rownum"]
        key = (r["store"], sku)             # 台账/目录键
        pkey = (r["store"], r["asin"])      # UPC 池领号键
        rec = receipts.get(key)
        if rec and rec[1] in ("success", "failed", "missing"):
            fid, st, code, desc = rec
            o, p = classify_receipt(st, code, verdicts.get((fid, sku)))
            if p and desc:
                p = f"{p} | {desc}"[:900]
            if o == "SKU_LOCKED":
                # 只落回执三列,是否上架保持 Unknown:行交给 sku_locked_heal 自愈链
                ranges += _ranges(rn, _RECEIPT_FIELDS, [[o, p, today]])
                n_locked += 1
                continue
            if o == "FAILED":
                ranges += _ranges(rn, _RECEIPT_CLEAR_FIELDS, [[
                    "No", "", r["list_date"],
                    "自愈:feed回执FAILED,重新排队", o, p, today]])
                if pkey in claimed:
                    upc_release.append(claimed[pkey])
                n_no += 1
                continue
            if o in ("PROHIBITED", "CONTENT_REJECTED"):
                # 是否上架=No,但「上架结果」留着终态词,list_new 不再领。
                # CONTENT_REJECTED 此前没有分支,会一路落到最下面写成「已上架」
                # 并把 UPC 标成已用
                ranges += _ranges(rn, _RECEIPT_CLEAR_FIELDS, [[
                    "No", "", r["list_date"],
                    ("自愈:政策违禁,永不重试" if o == "PROHIBITED"
                     else "自愈:内容标准拒,人工改文案后清「上架结果」再上"),
                    o, p, today]])
                if pkey in claimed:
                    upc_release.append(claimed[pkey])
                n_no += 1
                continue
            # SUCCESS / SUCCESS_WITH_WARNING / ASYNC_PENDING / MISSING?
            # MISSING(feed 终态但明细查无此 SKU)= 高置信未达:按旧
            # RolledBack 语义当"没提交过"——是否上架=No 且 上架结果留 MISSING 供追查
            if o == "MISSING":
                ranges += _ranges(rn, _RECEIPT_CLEAR_FIELDS, [[
                    "No", "", r["list_date"],
                    "自愈:feed终态但明细无此SKU,按未达重排", o, p, today]])
                if pkey in claimed:
                    upc_release.append(claimed[pkey])
                n_no += 1
                continue
            ranges += _ranges(rn, _RECEIPT_CLEAR_FIELDS, [[
                "Yes", fid, r["list_date"] or today,
                f"自愈:feed回执{o}", o, p, today]])
            if pkey in claimed:
                upc_used.append((claimed[pkey], sku))
            n_yes += 1
            continue
        if key in online:
            ranges += _ranges(rn, _LISTED_FIELDS, [[
                "Yes", r["feed_id"], r["list_date"] or today,
                "自愈:沃尔玛目录在线(catalog_sync)"]])
            if pkey in claimed:
                upc_used.append((claimed[pkey], sku))
            n_yes += 1
            continue
        n_stay += 1

    if not execute:
        # 空跑:一行飞书、一行 PG 都不写(UPC 标已用是永久消耗,回收也不可乱走)
        line = (f"[DRY-RUN] 上架表自愈:Unknown {len(unknown)} 行 → 将确认在线 "
                f"{n_yes},将确认失败重排 {n_no};将标已用 {len(upc_used)} 个 UPC、"
                f"回收 {len(upc_release)} 个")
        if n_locked:
            line += f",SKU_LOCKED 移交自愈链 {n_locked}"
        if n_stay:
            line += f",继续观察 {n_stay}"
        return line
    if upc_used or upc_release:
        with db.pg_conn() as conn:
            if upc_used:
                upc_pool.mark_used(conn, upc_used)
            if upc_release:
                upc_pool.release(conn, upc_release, "rejected")
    if not ranges:
        note = "" if catalog_ok else "(⚠ 目录为空,在线判定本轮停用)"
        return f"上架表自愈:Unknown {len(unknown)} 行暂无可判定依据{note}"
    feishu.sheet_write_ranges(resources.LISTING_SHEET, ranges)
    line = (f"上架表自愈:Unknown {len(unknown)} 行 → 确认在线 {n_yes},"
            f"确认失败重排 {n_no}")
    if n_locked:
        line += f",SKU_LOCKED 移交自愈链 {n_locked}"
    if n_stay:
        line += f",继续观察 {n_stay}"
    if not catalog_ok:
        line += "(⚠ 目录为空,在线判定本轮停用)"
    return line


def sync_from_ledger(execute: bool = True) -> str | None:
    """输入:是否真跑(feed_poll 透传) → 输出:摘要行,无在途行时 None。

    feed_poll 反哺器:有 feedid 且 上架结果 在途的行,按台账落回执三列。

    ⚠ `execute=False`(`cli.py feed_poll --dry-run`)**一行飞书、一行 PG 都不写**:
    本函数的撞库处置会弃码 + 烧号,两者都不可逆、没有撤销路径。这条 --dry-run
    通路是批次 2 补的(此前 feed_poll 根本不读 params["dry_run"],空跑照样真烧号)。

    ⚠ 台账三个 dict(item_results / item_errors / item_codes)的键是
    **ops.feed_items.sku = 沃尔玛侧真 SKU**,所以按 `row_sku(r)` 取;拿 ASIN 去
    get,批次 2 起必返 None ⇒ 每行都 continue ⇒ 回执永不回填,而摘要显示正常
    (sku_plan §3.4 列的第一危险形态)。SKU 列为空的存量行回落 ASIN,与改造前同。
    """
    try:
        resources.LISTING_SHEET.require()
    except LookupError as e:
        # 未登记时**说出来**:静默返 None 会让 feed_poll 什么都不打印,
        # 看起来像"回写过了但飞书没变"(所有者 2026-08-09 实遇)
        return f"上架表:表未登记,跳过回写({e})"
    rows = read_rows()
    pollable = [r for r in rows if r["feed_id"] and r["list_result"] in PENDING_O]
    if not pollable:
        return None
    today = datetime.now(kpi.CN_TZ).strftime("%Y-%m-%d")
    updates, cache = [], {}
    verdicts = feed_track.item_verdicts(
        [(r["feed_id"], row_sku(r)) for r in pollable])
    descs: dict[str, dict[str, str]] = {}
    codes: dict[str, dict[str, set]] = {}
    # [(店铺, 该行 SKU)] → 正交弃码(码与 UPC 一起换,决策 B)。第二元必须
    # 走 row_sku:弃码按 (店, SKU) 定位登记簿行,拿 ASIN 去弃切码后必然落空。
    conflicts: list[tuple[str, str]] = []
    for r in pollable:
        fid = r["feed_id"]
        if fid not in cache:
            cache[fid] = feed_track.item_results(fid)
            descs[fid] = feed_track.item_errors(fid)
            codes[fid] = feed_track.item_codes(fid)
        sku = row_sku(r)                   # 台账键 = 沃尔玛侧真 SKU
        st = cache[fid].get(sku)
        if st is None or st[0] == "submitted":
            continue
        o, p = classify_receipt(st[0], st[1], verdicts.get((fid, sku)))
        # 报错列写「码 + 人话」:光有 EXT_DATA_ERROR_507165… 这种数字码没法修
        desc = descs.get(fid, {}).get(sku)
        if p and desc:
            p = f"{p} | {desc}"[:900]
        if o in ("处理中",) or (o == r["list_result"] and o != "ASYNC_PENDING"):
            continue
        # UPC 撞库**正交处置**(旧 reconcile 实证:与主分类独立,多错并存也要标)
        if resources.WALMART_ERR_UPC_CONFLICT in codes.get(fid, {}).get(
                sku, set()):
            conflicts.append((r["store"], sku))      # sku = row_sku(r),同源
        updates += _ranges(r["rownum"], _RECEIPT_FIELDS, [[o, p, today]])
    n_conflict = _mark_upc_conflicts(conflicts, execute)
    tag = "" if execute else "[DRY-RUN] "
    if not updates:
        line = f"{tag}上架表:在途 {len(pollable)} 行,台账尚无新终态"
        if not execute and conflicts:
            return line + f";将弃码 {len(conflicts)} 个(撞库)"
        return line + (f";UPC 撞库标记 {n_conflict}" if n_conflict else "")
    if not execute:
        line = (f"[DRY-RUN] 上架表:将回填 {len(updates)} 段(在途 "
                f"{len(pollable)} 行)")
        if conflicts:
            line += f";将弃码 {len(conflicts)} 个(撞库,码与 UPC 一起换)"
        return line
    n = feishu.sheet_write_ranges(resources.LISTING_SHEET, updates)
    line = f"上架表回填 {n} 行(在途 {len(pollable)})"
    if n_conflict:
        line += f";⚠ UPC 撞库 {n_conflict} 个已弃码(码与 UPC 一起换,重上新码新号)"
    return line
