"""ebay_authorize 与 ebay_account_health 两条工作流(设计 §4.4)。"""

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from _ebay_fakes import ctx
from api.ebay import _client, oauth
from registry import ebay
from services import ebay_accounts
from workflows import ebay_account_health as health
from workflows import ebay_authorize as authorize


@pytest.fixture
def world(monkeypatch):
    """一套假的账号世界:配置齐的账号、被挡的账号、以及各处写入的记录。"""
    w = {"ready": [ctx("acct_a")], "skipped": {}, "note": "",
         "health": [], "privileges": [], "exchanged": [], "forced": []}
    monkeypatch.setenv("EBAY_ENV", "sandbox")

    def configured(names=None):
        ready = [a for a in w["ready"] if names is None or a["name"] in names]
        skipped = {n: v for n, v in w["skipped"].items() if names is None or n in names}
        for n in names or []:
            if n not in {a["name"] for a in ready} and n not in skipped:
                skipped[n] = "账号表里没有这个账号(sandbox 环境)"
        return ready, skipped, w["note"]

    monkeypatch.setattr(ebay_accounts, "configured_accounts", configured)
    monkeypatch.setattr(ebay_accounts, "set_health",
                        lambda acct, h: w["health"].append((acct["name"], h)))
    monkeypatch.setattr(ebay_accounts, "set_privileges",
                        lambda acct, p: w["privileges"].append((acct["name"], p)))
    return w


# ── ebay_authorize ───────────────────────────────────────────────────

def test_authorize_needs_a_named_account(world):
    with pytest.raises(RuntimeError, match="必须点名一个账号"):
        authorize.run({"execute": True})


@pytest.mark.parametrize("key", ["account", "code", "state"])
def test_an_empty_parameter_is_an_error_not_a_default(world, key):
    """`-p account=$NAME` 里变量没展开时参数是空串;不许当成没给。"""
    params = {"account": "acct_a", "execute": True, key: " "}
    with pytest.raises(RuntimeError, match=f"参数 {key} 是空的"):
        authorize.run(params)


def test_step_one_prints_the_link_and_touches_nothing(world, monkeypatch):
    monkeypatch.setattr(oauth, "exchange_code", lambda *a: pytest.fail("不该换令牌"))
    out = authorize.run({"account": "acct_a", "execute": True})
    assert "https://auth.sandbox.ebay.com/oauth2/authorize?" in out
    assert oauth.state_for(world["ready"][0]) in out
    assert "-p account=acct_a -p code=<code> -p state=<state>" in out
    assert world["health"] == []


def test_an_account_that_is_not_configured_cannot_be_authorized(world):
    world["ready"], world["skipped"] = [], {"acct_a": "没勾启用"}
    with pytest.raises(RuntimeError, match="不能授权:没勾启用"):
        authorize.run({"account": "acct_a", "execute": True})


def test_a_code_without_its_state_is_refused(world):
    with pytest.raises(RuntimeError, match="必须同时给 state"):
        authorize.run({"account": "acct_a", "code": "v%5E1", "execute": True})


def test_a_state_without_a_code_is_refused(world):
    with pytest.raises(RuntimeError, match="只给了 state"):
        authorize.run({"account": "acct_a", "state": "abc", "execute": True})


def test_a_code_meant_for_another_account_is_refused_before_any_exchange(world, monkeypatch):
    """连着授权几个账号时,把 A 的授权码粘进 B 的命令会静默把令牌记到 B 头上。"""
    monkeypatch.setattr(oauth, "exchange_code", lambda *a: pytest.fail("不该换令牌"))
    other = oauth.state_for(ctx("acct_b"))
    with pytest.raises(RuntimeError, match="state 对不上"):
        authorize.run({"account": "acct_a", "code": "v%5E1", "state": other, "execute": True})
    assert world["health"] == []


def test_dry_run_checks_the_state_but_exchanges_nothing(world, monkeypatch):
    monkeypatch.setattr(oauth, "exchange_code", lambda *a: pytest.fail("空跑不该换令牌"))
    state = oauth.state_for(world["ready"][0])
    out = authorize.run({"account": "acct_a", "code": "v%5E1", "state": state,
                         "execute": False, "dry_run": True})
    assert "[空跑]" in out and world["health"] == []


def test_step_two_exchanges_saves_and_reports_the_expiry(world, monkeypatch):
    expires = datetime(2028, 6, 1, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(oauth, "exchange_code", lambda acct, code: world["exchanged"].append(
        (acct["name"], code)) or {"refresh_expires_at": expires, "scopes": "s"})
    state = oauth.state_for(world["ready"][0])
    out = authorize.run({"account": "acct_a", "code": "v%5E1.1", "state": state, "execute": True})
    assert world["exchanged"] == [("acct_a", "v%5E1.1")]
    assert world["health"] == [("acct_a", ebay_accounts.HEALTH_ALIVE)]     # 重新授权 = 复活
    assert "授权完成" in out and "2028-06-0" in out


def test_a_stale_table_read_is_shown_on_the_authorize_summary(world):
    world["note"] = "飞书读取失败,沿用 2026-12-01 的账号快照"
    assert "⚠ 飞书读取失败" in authorize.run({"account": "acct_a", "execute": True})


# ── ebay_account_health ──────────────────────────────────────────────

@pytest.fixture
def probes(monkeypatch, world):
    """每个账号的探活结果、长期令牌到期时刻、权限响应,由用例填。"""
    p = {"token": {}, "expires": {}, "privileges": {}}
    now = datetime.now(timezone.utc)

    def access_token(acct, kind=ebay.TOKEN_USER, force=False):
        world["forced"].append((acct["name"], force))
        result = p["token"].get(acct["name"], "tok")
        if isinstance(result, Exception):
            raise result
        return result

    def privileges(acct):
        result = p["privileges"].get(acct["name"], {"sellerRegistrationCompleted": True,
                                                    "sellingLimit": {"quantity": 1000}})
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(oauth, "access_token", access_token)
    monkeypatch.setattr(oauth, "refresh_expires_at",
                        lambda acct: p["expires"].get(acct["name"], now + timedelta(days=400)))
    monkeypatch.setattr(health.account_api, "get_privileges", privileges)
    p["now"] = now
    return p


def test_dry_run_lists_accounts_and_calls_nothing(world, monkeypatch):
    monkeypatch.setattr(oauth, "access_token", lambda *a, **k: pytest.fail("空跑不该调 eBay"))
    world["skipped"] = {"acct_b": "没勾启用"}
    out = health.run({"dry_run": True})
    assert "[空跑]" in out and "acct_a" in out and "acct_b:没勾启用" in out
    assert world["health"] == [] and world["privileges"] == []


def test_a_healthy_account_is_probed_for_real_and_sampled(world, probes):
    out = health.run({})
    assert world["forced"] == [("acct_a", True)]                # 真去换一枚,不是看缓存
    assert world["health"] == [("acct_a", ebay_accounts.HEALTH_ALIVE)]
    assert world["privileges"][0][1]["sellingLimit"]["quantity"] == 1000   # 原样落
    assert "全部正常" in out.splitlines()[0]
    assert "acct_a:存活" in out and "月度上限 1000 件" in out


def test_a_revoked_account_is_recorded_and_fails_the_run_loudly(world, probes):
    probes["token"]["acct_a"] = _client.EbayAccountDeadError("acct_a", "invalid_grant:revoked")
    with pytest.raises(RuntimeError) as e:
        health.run({})
    assert world["health"] == [("acct_a", ebay_accounts.HEALTH_REVOKED)]
    assert world["privileges"] == []                            # 死了就不再往下调
    first = str(e.value).splitlines()[0]
    assert "授权失效 1 个(acct_a)" in first


def test_an_unreachable_probe_never_marks_the_account_dead(world, probes):
    """没探到 ≠ 判死:网络断一次不许把账号从各工作流里摘掉。"""
    probes["token"]["acct_a"] = _client.EbayTransportError(
        "acct_a POST /token", httpx.ConnectError("refused"), maybe_sent=False, direct=True)
    out = health.run({})                                        # 不抛
    assert world["health"] == []
    assert "没探到 1 个(acct_a)" in out.splitlines()[0]
    assert "网络未达" in out


def test_a_failed_privilege_read_keeps_the_old_sample(world, probes):
    probes["privileges"]["acct_a"] = _client.EbayApiError(500, [], "", "acct_a GET /privilege")
    out = health.run({})
    assert world["health"] == [("acct_a", ebay_accounts.HEALTH_ALIVE)]
    assert world["privileges"] == []                            # 不拿空值盖掉上次采样
    assert "权限没读到(eBay500),沿用上次采样" in out


@pytest.mark.parametrize("days,raises,mark", [
    (ebay.REFRESH_FAIL_DAYS - 2, True, f"令牌不足 {ebay.REFRESH_FAIL_DAYS} 天"),
    (ebay.REFRESH_WARN_DAYS - 5, False, f"令牌不足 {ebay.REFRESH_WARN_DAYS} 天"),
])
def test_an_expiring_refresh_token_warns_then_fails(world, probes, days, raises, mark):
    probes["expires"]["acct_a"] = probes["now"] + timedelta(days=days, hours=1)
    if raises:
        with pytest.raises(RuntimeError) as e:
            health.run({})
        text = str(e.value)
    else:
        text = health.run({})
    assert mark in text.splitlines()[0] and "ebay_authorize" in text


@pytest.mark.parametrize("privileges,expected", [
    ({"sellerRegistrationCompleted": True}, "eBay 没返回月度上限"),
    ({"sellerRegistrationCompleted": True, "sellingLimit": {}}, "eBay 没返回月度上限"),
    ({"sellerRegistrationCompleted": False}, "卖家注册未完成"),
    ({"sellerRegistrationCompleted": True,
      "sellingLimit": {"quantity": 0, "amount": {"value": "0.0", "currency": "USD"}}},
     "月度上限 0 件 / 0.0 USD"),
])
def test_a_missing_limit_is_reported_as_missing_not_as_a_number(world, probes, privileges, expected):
    """额度缺了既不是 0 也不是无限;额度为 0 也不算账号失效。"""
    probes["privileges"]["acct_a"] = privileges
    out = health.run({})
    assert expected in out
    assert world["health"] == [("acct_a", ebay_accounts.HEALTH_ALIVE)]


def test_one_bad_account_does_not_stop_the_others(world, probes):
    world["ready"] = [ctx("a"), ctx("b"), ctx("c")]
    probes["token"]["b"] = _client.EbayTransportError(
        "b POST /token", httpx.ConnectError("x"), maybe_sent=False, direct=False)
    out = health.run({})
    assert [n for n, _ in world["health"]] == ["a", "c"]
    assert "a:存活" in out and "b:没探到" in out and "c:存活" in out


def test_an_empty_account_parameter_never_becomes_all_accounts(world, probes):
    with pytest.raises(RuntimeError, match="拒绝退化成全部账号"):
        health.run({"account": ""})
    assert world["forced"] == []


def test_naming_one_account_checks_only_that_one(world, probes):
    world["ready"] = [ctx("a"), ctx("b")]
    health.run({"account": "b"})
    assert world["forced"] == [("b", True)]
