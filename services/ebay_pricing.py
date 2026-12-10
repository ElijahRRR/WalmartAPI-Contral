"""eBay 定价(设计 docs/ebay_design.md §6.3;所有者决定 D10、D11)。

    eBay 价 = 落地价 × 倍率,四舍五入到分。运费恒为 0(价格含运费)。
    落地价 = 亚马逊单价 + 亚马逊运费(调 `pricing.landed_price`,运费没采到不当 0)。

倍率来自飞书「eBay 定价表」:一个账号若干行,每行一个落地价区间和它的倍率。
区间由所有者在表里定,程序只核对它们**从 0 起、首尾相接、最后不封顶** —— 这样
任何落地价都落在某一行里,不存在出界。核对不过的账号整个不定价并点名:
配置有缺口时报出来,**不拿默认倍率顶上**。
"""

import logging
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from api import feishu
from registry import ebay
from services import pricing

logger = logging.getLogger("services.ebay_pricing")

_CENT = Decimal("0.01")


def _cell(fields: dict, key: str) -> str:
    v = fields.get(key, "")
    if isinstance(v, list):
        v = "".join(seg.get("text", "") for seg in v if isinstance(seg, dict))
    if isinstance(v, float) and v == int(v):
        v = int(v)
    return str(v if v is not None else "").strip()


def _money(raw: str) -> Decimal | None:
    try:
        value = Decimal(raw.replace("$", "").replace(",", ""))
    except (InvalidOperation, AttributeError):
        return None
    return value if value >= 0 and value.is_finite() else None


def parse_bands(records: list[dict]) -> tuple[dict, dict]:
    """输入:定价表的原始记录 → 输出:({账号: [(起, 止或None, 倍率)]}, {账号: 配置问题})。

    一个账号只要有一行读不懂、或区间不是「从 0 起、首尾相接、最后不封顶」,
    这个账号就整个进问题清单,不出现在可用结果里。
    """
    f = ebay.PRICING.fields
    raw: dict[str, list] = {}
    problems: dict[str, str] = {}
    for rec in records:
        fields = rec.get("fields", {})
        account = _cell(fields, f.account)
        if not account:
            continue
        low_text, high_text, mult_text = (_cell(fields, k) for k in (f.low, f.high, f.multiplier))
        low = _money(low_text) if low_text else Decimal("0")
        high = _money(high_text) if high_text else None
        mult = pricing.parse_multiplier(mult_text or None)
        if low is None or (high_text and high is None):
            problems.setdefault(account, f"区间读不懂:起 {low_text!r} 止 {high_text!r}")
            continue
        if mult is None or mult <= 0:
            problems.setdefault(account, f"倍率读不懂:{mult_text!r}(区间 {low_text or 0}~{high_text or '不封顶'})")
            continue
        raw.setdefault(account, []).append((low, high, Decimal(str(mult))))

    bands: dict[str, list] = {}
    for account, rows in raw.items():
        if account in problems:
            continue
        rows.sort(key=lambda r: r[0])
        why = ""
        if rows[0][0] != 0:
            why = f"第一个区间要从 0 起,现在从 {rows[0][0]} 起"
        for (_, high, _), (next_low, _, _) in zip(rows, rows[1:]):
            if why:
                break
            if high is None:
                why = "不封顶的区间只能是最后一个"
            elif high != next_low:
                why = f"区间不相接:一个止于 {high},下一个起于 {next_low}"
        if not why and rows[-1][1] is not None:
            why = f"最后一个区间要不封顶(「落地价止」留空),现在止于 {rows[-1][1]}"
        if not why and any(high is not None and high <= low for low, high, _ in rows):
            why = "有区间的「止」不大于「起」"
        if why:
            problems[account] = why
        else:
            bands[account] = rows
    return bands, problems


def load_bands() -> tuple[dict, dict]:
    """输入:无(读飞书「eBay 定价表」)→ 输出:同 `parse_bands`。读表失败直接抛,不兜底。"""
    return parse_bands(feishu.list_records(ebay.PRICING.require()))


def price_for(bands: list | None, amz_price, shipping) -> tuple[str | None, str]:
    """输入:该账号的区间 + 亚马逊单价 + 亚马逊运费 → 输出:(eBay 价的字符串 或 None, 算不出的原因)。

    返回字符串是因为 eBay 的金额字段就是字符串(官方规范 Amount.value)。
    算不出的三种:账号没有可用的定价配置、落地价算不出来(单价或运费没采到)、
    落地价不在任何区间里(配置核对过后不该发生,发生了就是配置缺口)。
    """
    if not bands:
        return None, "这个账号没有可用的定价配置"
    landed = pricing.landed_price(amz_price, shipping)
    if landed is None:
        return None, "落地价算不出来(亚马逊单价或运费没采到)"
    landed = Decimal(str(landed))
    if landed <= 0:
        return None, f"落地价不是正数:{landed}"
    for low, high, mult in bands:
        if low <= landed and (high is None or landed < high):
            return str((landed * mult).quantize(_CENT, rounding=ROUND_HALF_UP)), ""
    return None, f"定价表有缺口:落地价 {landed} 不在任何区间里"
