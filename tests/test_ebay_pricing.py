"""services/ebay_pricing:eBay 价 = 落地价 × 倍率(设计 §6.3)。"""

import dataclasses

import pytest

from registry import ebay
from services import ebay_pricing as ep

F = ebay.PRICING.fields


def row(account, low, high, mult):
    return {"fields": {F.account: account, F.low: low, F.high: high, F.multiplier: mult}}


GOOD = [row("a", 0, 20, "3"), row("a", 20, 50, "250%"), row("a", 50, "", 2)]


def test_bands_are_read_sorted_and_the_last_one_is_open_ended():
    bands, problems = ep.parse_bands(list(reversed(GOOD)))
    assert problems == {}
    assert [(str(low), high and str(high), float(m)) for low, high, m in bands["a"]] == \
        [("0", "20", 3.0), ("20", "50", 2.5), ("50", None, 2.0)]


def test_a_blank_low_means_zero():
    bands, problems = ep.parse_bands([row("a", "", "", 2)])
    assert problems == {} and bands["a"][0][0] == 0


@pytest.mark.parametrize("rows,why", [
    ([row("a", 5, "", 2)], "要从 0 起"),
    ([row("a", 0, 20, 3), row("a", 25, "", 2)], "区间不相接"),
    ([row("a", 0, 20, 3), row("a", 10, "", 2)], "区间不相接"),               # 重叠
    ([row("a", 0, 20, 3), row("a", 20, 50, 2)], "最后一个区间要不封顶"),
    ([row("a", 0, "", 3), row("a", 20, "", 2)], "不封顶的区间只能是最后一个"),
    ([row("a", 0, 20, "abc"), row("a", 20, "", 2)], "倍率读不懂"),
    ([row("a", 0, 20, 0), row("a", 20, "", 2)], "倍率读不懂"),
    ([row("a", 0, "二十", 3), row("a", 20, "", 2)], "区间读不懂"),
])
def test_a_table_with_gaps_or_garbage_disables_the_whole_account(rows, why):
    """配置有缺口就报出来,不拿默认倍率顶上;一个账号坏不连累别的账号。"""
    bands, problems = ep.parse_bands(rows + [row("b", 0, "", 2)])
    assert "a" not in bands and why in problems["a"]
    assert "b" in bands and "b" not in problems


def test_each_account_has_its_own_bands():
    bands, _ = ep.parse_bands([row("a", 0, "", 2), row("b", 0, 30, 4), row("b", 30, "", 3)])
    assert len(bands["a"]) == 1 and len(bands["b"]) == 2


@pytest.fixture
def bands():
    return ep.parse_bands(GOOD)[0]["a"]


@pytest.mark.parametrize("price,shipping,expected", [
    (10, 0, "30.00"),            # 0~20 段 ×3
    (15, 4.99, "59.97"),         # 落地价 19.99,仍在第一段
    (15, 5, "50.00"),            # 落地价正好 20:归第二段(起 ≤ 落地价 < 止)
    (40, 9.99, "124.98"),        # 49.99 ×2.5 = 124.975 → 四舍五入到分
    (50, 0, "100.00"),           # 第三段
    (5000, 0, "10000.00"),       # 不封顶
])
def test_price_is_landed_price_times_the_band_multiplier(bands, price, shipping, expected):
    assert ep.price_for(bands, price, shipping) == (expected, "")


def test_the_price_is_a_string_as_the_official_amount_type_requires(bands):
    value, _ = ep.price_for(bands, 10, 0)
    assert isinstance(value, str) and value.count(".") == 1 and len(value.split(".")[1]) == 2


def test_unknown_shipping_is_never_treated_as_free(bands):
    """运费没采到 ≠ 免运费:当 0 算出来的价看着正常,只是偏低。"""
    value, why = ep.price_for(bands, 10, None)
    assert value is None and "运费没采到" in why
    assert ep.price_for(bands, None, 0)[0] is None


def test_an_account_without_usable_bands_gets_no_price():
    assert ep.price_for(None, 10, 0) == (None, "这个账号没有可用的定价配置")
    assert ep.price_for([], 10, 0)[0] is None


def test_a_non_positive_landed_price_is_refused(bands):
    assert ep.price_for(bands, 0, 0)[0] is None


def test_load_bands_reads_the_registered_table(monkeypatch):
    table = dataclasses.replace(ebay.PRICING, app_token="t", table_id="pricing")
    monkeypatch.setattr(ebay, "PRICING", table)
    seen = []
    monkeypatch.setattr(ep.feishu, "list_records", lambda t, **kw: seen.append(t) or GOOD)
    bands, problems = ep.load_bands()
    assert seen == [table] and list(bands) == ["a"] and problems == {}


def test_an_unregistered_pricing_table_is_an_error(monkeypatch):
    monkeypatch.setattr(ebay, "PRICING", dataclasses.replace(ebay.PRICING, table_id=""))
    with pytest.raises(LookupError):
        ep.load_bands()
