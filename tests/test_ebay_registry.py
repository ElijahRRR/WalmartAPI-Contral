"""registry/ebay 的登记口径(docs/ebay_design.md §四、§五)。"""

from datetime import datetime, timezone

import pytest

from registry import ebay


def test_env_defaults_to_production(monkeypatch):
    """全仓「缺省即真跑」;eBay 不另立一套缺省。"""
    monkeypatch.delenv("EBAY_ENV", raising=False)
    assert ebay.env() == ebay.PRODUCTION
    monkeypatch.setenv("EBAY_ENV", "  ")
    assert ebay.env() == ebay.PRODUCTION


def test_env_accepts_sandbox_in_any_case(monkeypatch):
    monkeypatch.setenv("EBAY_ENV", " Sandbox ")
    assert ebay.env() == ebay.SANDBOX


def test_a_misspelled_env_never_falls_back_to_production(monkeypatch):
    """拼错的环境名静默落回 production = 拿生产账号做了一次沙箱实验。"""
    monkeypatch.setenv("EBAY_ENV", "sandbx")
    with pytest.raises(RuntimeError, match="EBAY_ENV"):
        ebay.env()


def test_every_family_has_an_address_in_both_envs():
    for family in ("api", "auth"):
        prod, sand = (ebay.base_url(family, e) for e in (ebay.PRODUCTION, ebay.SANDBOX))
        assert prod.startswith("https://") and sand.startswith("https://")
        assert "sandbox" in sand and "sandbox" not in prod


def test_an_unregistered_address_is_an_error_not_a_guess():
    with pytest.raises(RuntimeError, match="未登记"):
        ebay.base_url("apiz", ebay.PRODUCTION)
    with pytest.raises(RuntimeError, match="未登记"):
        ebay.base_url("api", "staging")


def test_every_api_family_has_a_quota():
    """没登记配额的接口族客户端会拒绝调用,所以有路径前缀的族必须都有配额。"""
    assert set(ebay.API_PREFIX) <= set(ebay.QUOTAS)
    assert all(isinstance(v, int) and v > 0 for v in ebay.QUOTAS.values())


def test_quotas_stay_below_the_official_limits():
    """本仓执行值不许高过官方值(refdata/ebay_rate_limits.tsv)。"""
    official = {ebay.INVENTORY: 2_000_000, ebay.ACCOUNT: 25_000, ebay.TAXONOMY: 5_000,
                ebay.ANALYTICS: 5_000, ebay.OAUTH_APP: 1_000, ebay.OAUTH_CODE: 10_000,
                ebay.OAUTH_REFRESH: 50_000}
    assert set(official) == set(ebay.QUOTAS)
    for bucket, limit in ebay.QUOTAS.items():
        assert limit <= official[bucket] * 0.8, bucket


def test_quota_day_follows_pacific_time_not_utc():
    # UTC 12-11 03:00 在太平洋时间还是 12-10 的晚上。
    assert ebay.quota_day(datetime(2026, 12, 11, 3, 0, tzinfo=timezone.utc)).isoformat() \
        == "2026-12-10"
    assert ebay.quota_day(datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)).isoformat() \
        == "2026-12-11"


def test_user_scopes_cover_what_the_design_calls():
    joined = ebay.scope_string(ebay.SCOPES_USER)
    for need in ("sell.inventory", "sell.account"):
        assert f"api_scope/{need}" in joined
    # 范围串的主机名恒为 api.ebay.com,沙箱也一样。
    assert all(s.startswith("https://api.ebay.com/oauth/api_scope") for s in ebay.SCOPES_USER)


def test_scope_string_is_order_independent():
    a, b = ebay.SCOPES_USER, tuple(reversed(ebay.SCOPES_USER)) + ebay.SCOPES_USER[:1]
    assert ebay.scope_string(a) == ebay.scope_string(b)


def test_sku_shape_is_opaque_alphanumeric():
    """E + 11 位、只含字母表内字符;ASIN 形态(10 位、含 0)不匹配。"""
    assert ebay.SKU_LEN == 12
    assert ebay.SKU_RE.match("EK7QM2X9RT4W")
    for bad in ("B0H59WHW42", "EK7QM2X9RT4", "EK7QM2X9RT4W2", "ek7qm2x9rt4w",
                "EK7QM2X9RT4O", "EK7QM2X9RT40", "AK7QM2X9RT4W"):
        assert not ebay.SKU_RE.match(bad), bad
    # 官方只接受字母数字。
    assert ebay.SKU_ALPHABET.isalnum() and len(set(ebay.SKU_ALPHABET)) == len(ebay.SKU_ALPHABET)


def test_an_ebay_sku_can_never_be_mistaken_for_a_walmart_one():
    """沃尔玛码的首位是货源字母;eBay 的首位不在其中,两套码看形态就分得开。

    只读沃尔玛侧登记的货源字母做比对,不引用它的字母表(那份只准长在 sku_codec)。
    """
    from registry import resources
    assert ebay.SKU_LEAD not in set(resources.SKU_SOURCE_LETTERS.values())


def test_capacity_statuses_are_the_live_stages_only():
    """被拒和已释放的行不占账号容量。"""
    assert set(ebay.LISTING_CAPACITY_STATUSES) == \
        set(ebay.LISTING_STATUSES) - {ebay.LISTING_REJECTED, ebay.LISTING_RELEASED}


def test_open_calls_are_exactly_the_unsettled_ones():
    """「未确认」是落定了的:改价改库存设的是绝对值,不占着在途等人查(设计 §7.4)。"""
    assert set(ebay.CALL_OPEN_STATUSES) == \
        set(ebay.CALL_STATUSES) - {ebay.CALL_SUCCESS, ebay.CALL_FAILED, ebay.CALL_UNCONFIRMED}


def test_the_revision_cap_stays_below_the_official_daily_limit():
    """官方:每条 listing 每自然日最多修订 250 次(数字与原文由 tests/test_ebay_sync.py 对规范原件)。"""
    assert 0 < ebay.REVISE_PER_DAY_CAP < ebay.REVISE_PER_DAY == 250
    assert ebay.REVISE_WINDOW_HOURS == 24       # 滚动 24 小时盖得住任何时区的一个自然日


def test_owner_decisions_are_the_registered_values():
    """设计 §一:每条 5 件、每账号 1000 条。改这两个数要先改设计。"""
    assert ebay.LISTING_QTY == 5
    assert ebay.ACCOUNT_CAPACITY_DEFAULT == 1000
