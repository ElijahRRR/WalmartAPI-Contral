"""产品分配表(registry.ALLOC_SHEET)读写积木 —— 点名分配的驱动表。

`alloc_plan -p from_sheet=1`(口径 #19,所有者定稿 2026-09-17)只对这张表
ASIN 列点名的品做分配:大的限制(四道闸 / 容量 / 配额 / 品牌排他)一样不少,
只是候选池不再是全库,而是表里那几十个 ASIN。

列权责(跨界写就是 bug):**ASIN 人工域**(所有者只填这一列);其余 16 列
全部机器域,分配跑完一次写满 —— 店铺 / 品牌 / 产品分 / 罚分 / 罚分原因 /
流别 / 未分配原因 / 商品品类(五大类) / 商品大类(26类) / 评分 / 评论数 /
配送方式 / 配送天数 / 落地价 / 窗口销售额(毛额) / 是否在线。
**「店铺」已填的行 = 上一轮处理过,重跑跳过**:不读它的 ASIN,也不碰它的
任何一格(所有者定稿:「表里已经填了店铺的行,重跑时跳过」)。

列定位按表头名(services/sheet_layout,与上架表同一份算法):所有者挪列
顺序代码一行不改;表头缺列/重名 fail-closed 拒绝读写。**源码里没有列字母**
(守门:tests/test_sku_guard.py::test_listing_sheet_has_no_hardcoded_column_letters)。
"""

import logging

from api import feishu
from registry import resources
from services import sheet_layout

logger = logging.getLogger("services.alloc_sheet")

#: 进程内列布局缓存:字段名 → 1-based 列号。None = 还没读过表头行。
_LAYOUT: dict[str, int] | None = None


def reset_layout_cache() -> None:
    """输入:无 → 输出:无。清空进程内列布局缓存,下次用时重读表头行。"""
    global _LAYOUT
    _LAYOUT = None


def _read_header_row() -> list[str]:
    """输入:无 → 输出:产品分配表表头行的单元格文本(已 strip)。"""
    return sheet_layout.read_header_row(resources.ALLOC_SHEET)


def _index_map() -> dict[str, int]:
    """输入:无 → 输出:{字段名: 1-based 列号}(每进程读一次表头行认列,fail-closed)。"""
    global _LAYOUT
    if _LAYOUT is None:
        _LAYOUT = sheet_layout.resolve(resources.ALLOC_SHEET, _read_header_row())
    return _LAYOUT


def layout() -> dict[str, str]:
    """输入:无 → 输出:{字段名: 列字母}(按表头名认列)。"""
    return sheet_layout.letters(_index_map())


def script_fields() -> tuple[str, ...]:
    """输入:无 → 输出:机器域字段序(登记的全部列去掉 ASIN 这一人工列)。

    从 registry 派生而不是另抄一份:所有者再加一列,登记处加一行,这里自动跟上。
    """
    return tuple(c for c in resources.ALLOC_SHEET.columns if c != "asin")


def read_targets() -> list[dict]:
    """输入:无 → 输出:[{rownum, asin, asin_raw, store}](ASIN 非空的行)。

    **窄读**:只读到 店铺/ASIN 两列里靠右的那一列(列号由表头名算),不拉全宽
    —— 与上架表 `audit_targets` 同款纪律,读取响应体官方上限 10MB。
    `asin` 已 strip+upper(与登记簿身份键同口径:`sku_asin.pick_asin` 也是先归一
    再过形态闸);`asin_raw` 留表上原文给报错回显。**形态闸不在这里判**
    (`sku_asin.is_standard_asin` 归工作流:它要把不合形的行写进「未分配原因」,
    而不是在读表这一步丢掉)。`store` 非空的行原样返回,跳不跳由工作流决定。
    """
    sheet = resources.ALLOC_SHEET
    total = feishu.sheet_row_count(sheet)
    if total < 2:
        return []
    idx = _index_map()          # 表头一动就停(fail-closed),不错位着跑
    width = max(idx["asin"], idx["store"])
    pairs = feishu.sheet_values_rows(sheet, "A", feishu._col_letter(width),
                                     2, total)
    rows = []
    for rownum, raw in pairs:
        cells = [(str(c).strip() if c is not None else "") for c in raw] \
            + [""] * width
        asin_raw, store = cells[idx["asin"] - 1], cells[idx["store"] - 1]
        if not asin_raw:
            continue
        rows.append({"rownum": rownum, "asin": asin_raw.upper(),
                     "asin_raw": asin_raw, "store": store})
    return rows


def write_rows(updates: list[tuple[int, dict]], execute: bool = True) -> int:
    """输入:[(行号, {机器域字段: 值})] → 输出:写入行数。**永不写 ASIN 列。**

    值按字段名给,不按位置 —— 16 个值靠位置对,少给一个后面的整体前移一格
    写进别人的列,而且不报错(上架表 2026-09-02 那次错位就是这么发生的)。
    字段缺一个、多一个都直接抛错;None 写空串。今天「店铺」与「品牌…是否在线」
    中间隔着 ASIN 列,`sheet_layout.ranges` 会自动拆成两段;所有者挪列后
    段数会变,值不会串位。
    """
    if not updates:
        return 0
    fields = list(script_fields())
    want = set(fields)
    bad = [(r, sorted(want ^ set(vals))) for r, vals in updates
           if set(vals) != want]
    if bad:
        raise ValueError(
            f"write_rows 要的是机器域全部 {len(fields)} 个字段,这些行给的对不上"
            f"(行号, 差异字段):{bad[:10]} —— 少一个值就会整体错位写进别人的列")
    if not execute:
        for rownum, vals in updates[:20]:
            logger.info("[DRY-RUN] 将回写 第%d行 %s", rownum, vals)
        if len(updates) > 20:
            logger.info("[DRY-RUN] …另有 %d 行省略", len(updates) - 20)
        return 0
    # ★ 「店铺」**最后写**(2026-10-20)。它是"这行处理过了"的标记:重跑时
    #   店铺已填的行整行跳过。写入跨多个请求时中途失败,只会留下前面的段;
    #   店铺若先落地、别的列没写上,这行就永远是半截,而且再也不会被补写。
    #   顺序由字段次序决定(见 sheet_layout.rows_ranges),所以这里把它挪到末尾。
    order = [f for f in fields if f != "store"] + ["store"]
    feishu.sheet_write_ranges(resources.ALLOC_SHEET, sheet_layout.row_ranges(
        resources.ALLOC_SHEET, _index_map(),
        [(r, [("" if vals[f] is None else str(vals[f])) for f in order])
         for r, vals in updates],
        order))
    return len(updates)


def read_fixed_plan(path):
    """输入:店铺/ASIN CSV → 输出:唯一 ASIN 到明确目标店的映射。

    坏行一律整份拒绝并报行号(不跳过、不猜);只有**两格都空**的行跳过 —— 那是
    Excel 清过内容但留着格式的行导出成的 `,`,不是数据。
    """
    if path is None or not str(path).strip():
        raise ValueError("from_csv 清单路径为空，拒绝回退全量处理")
    path = str(path).strip()
    import csv
    from pathlib import Path
    from services import sku_asin
    try:
        with Path(path).expanduser().open(encoding="utf-8-sig", newline="") as fh:
            rd = csv.DictReader(fh)
            if not {"店铺", "ASIN"} <= {(f or "").strip() for f in (rd.fieldnames or [])}:
                raise ValueError(f"定向清单必须有 店铺/ASIN 两列(读到的表头:{rd.fieldnames})")
            out = {}
            for row in rd:
                # 表头带空格也认;短行缺的格是 None(DictReader 的 restval)
                row = {(k or "").strip(): v for k, v in row.items()}
                store = (row.get("店铺") or "").strip()
                asin = (row.get("ASIN") or "").strip().upper()
                if not store and not asin:
                    continue
                if not store or not sku_asin.is_standard_asin(asin):
                    raise ValueError(f"清单第 {rd.line_num} 行店铺或 ASIN 无效:{store}/{asin}")
                if asin in out:
                    raise ValueError(f"清单第 {rd.line_num} 行重复 ASIN:{asin}")
                out[asin] = store
    except UnicodeDecodeError as e:
        raise ValueError("定向清单不是 UTF-8:Excel 请「另存为 → CSV UTF-8(逗号分隔)」") from e
    if not out:
        raise ValueError("定向清单为空")
    return out


def _read_csv_rows(path, need: set[str], what: str, allow_empty: bool = False):
    """输入:CSV 路径 + 必需表头 + 用途名 → 输出:(DictReader 行迭代结果列表[(行号, {表头: 值})])。

    与 `read_fixed_plan` 同一套宽容口径:表头去空格、Excel 留下的全空行跳过、
    非 UTF-8 明说怎么另存。坏行由调用方按自己的列语义判。
    """
    if path is None or not str(path).strip():
        raise ValueError(f"{what}路径为空")
    import csv
    from pathlib import Path
    out = []
    try:
        with Path(str(path).strip()).expanduser().open(encoding="utf-8-sig", newline="") as fh:
            rd = csv.DictReader(fh)
            heads = {(f or "").strip() for f in (rd.fieldnames or [])}
            if not need <= heads:
                raise ValueError(f"{what}必须有 {'/'.join(sorted(need))} 列(读到的表头:{rd.fieldnames})")
            for row in rd:
                row = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
                if not any(row.get(k) for k in need):
                    continue
                out.append((rd.line_num, row))
    except UnicodeDecodeError as e:
        raise ValueError(f"{what}不是 UTF-8:Excel 请「另存为 → CSV UTF-8(逗号分隔)」") from e
    if not out and not allow_empty:
        raise ValueError(f"{what}为空")
    return out


def read_asin_list(path) -> list[str]:
    """输入:只含 ASIN 列的 CSV → 输出:去重后的标准 ASIN 列表(保持首次出现顺序)。

    给 `alloc_plan -p pool_csv=` 限定候选池用。重复 ASIN 合并(候选来自多次导出,
    重叠是常态,不是错误);非标准 ASIN 整份拒绝并报行号(不猜、不跳过)。
    """
    from services import sku_asin
    seen: dict[str, None] = {}
    for line, row in _read_csv_rows(path, {"ASIN"}, "候选池清单"):
        asin = row["ASIN"].upper()
        if not sku_asin.is_standard_asin(asin):
            raise ValueError(f"候选池清单第 {line} 行 ASIN 无效:{asin}")
        seen.setdefault(asin, None)
    return list(seen)


def read_store_quota(path) -> dict[str, int]:
    """输入:店铺/配额 CSV → 输出:{店铺: 非负整数配额}。

    给 `alloc_plan -p quota_csv=` 覆盖每店配额用(配额口径由调用方在仓外算好,
    例如标准选品流程的"有效目标 − 在线 − 有效待上架 + 建议下架")。
    同店重复、配额非整数或为负 → 整份拒绝并报行号。
    """
    out: dict[str, int] = {}
    for line, row in _read_csv_rows(path, {"店铺", "配额"}, "配额清单"):
        store, raw = row["店铺"], row["配额"]
        if not store:
            raise ValueError(f"配额清单第 {line} 行店铺为空")
        try:
            n = int(float(raw)) if raw else None
        except ValueError:
            n = None
        if n is None or n < 0 or (raw and float(raw) != int(float(raw))):
            raise ValueError(f"配额清单第 {line} 行配额无效:{store}/{raw!r}(要非负整数)")
        if store in out:
            raise ValueError(f"配额清单第 {line} 行重复店铺:{store}")
        out[store] = n
    return out


def read_yield_table(path) -> list[dict]:
    """输入:`store_review` 写的 货位产出表.csv → 输出:[{表头: 文本}],原样喂给 `store_review.refill`。

    给 `alloc_plan -p yield_csv=` 用。「每货位月销售额」不是数字、「补货方向」不认识 → 整份拒绝并报行号:
    拿错了文件时每一款都会变成"不是高产货",排出来和没给这个参数一样,谁也看不出来。
    """
    from services import listing_value as lv
    value, known = "每货位月销售额(美元)", {name for _top, name in lv.WAYS} | {lv.THIN, lv.OFF}
    out = []
    for line, row in _read_csv_rows(path, {"亚马逊类目", "采购价(美元)", value, "补货方向"}, "货位产出表"):
        try:
            float(row[value])
        except ValueError:
            raise ValueError(f"货位产出表第 {line} 行「{value}」不是数字:{row[value]!r}") from None
        if row["补货方向"] not in known:
            raise ValueError(f"货位产出表第 {line} 行补货方向不认识:{row['补货方向']!r}(只认 {' / '.join(sorted(known))})")
        out.append(row)
    return out


#: 待上架清单「状态」列认的两个值(空 = 待上架)
HELD_STATES = ("待上架", "在途")


def read_held_pairs(path) -> dict[str, list[tuple[str, str]]]:
    """输入:店铺/ASIN(/状态)CSV → 输出:{ASIN: [(店铺, 状态), …]}(同 ASIN 多店全留,有序)。

    给 `alloc_plan -p held_csv=` 用:清单里的「店 + ASIN」已经在上架表里待上架、
    或上架在途(口径由调用方按自己的缺口公式算好 —— 配额里扣掉的就是这一份)。
    只有表头的空清单合法(此刻没有待上架的);店铺空、ASIN 非标准、状态不认识
    → 整份拒绝并报行号。同一对重复出现合并,不算错(待上架与在途会重叠)。
    """
    from services import sku_asin
    out: dict[str, dict[str, str]] = {}
    for line, row in _read_csv_rows(path, {"店铺", "ASIN"}, "待上架清单", allow_empty=True):
        store, asin = row["店铺"], row["ASIN"].upper()
        state = row.get("状态") or HELD_STATES[0]
        if not store or not sku_asin.is_standard_asin(asin):
            raise ValueError(f"待上架清单第 {line} 行店铺或 ASIN 无效:{store}/{asin}")
        if state not in HELD_STATES:
            raise ValueError(f"待上架清单第 {line} 行状态无效:{state!r}"
                             f"(只认 {' / '.join(HELD_STATES)},空 = 待上架)")
        out.setdefault(asin, {}).setdefault(store, state)
    return {a: sorted(m.items()) for a, m in out.items()}
