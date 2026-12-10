"""api/ebay/oauth:授权链接、授权码、令牌的换取与保存(设计 §4.4)。

同一组行为用例跑两遍:假令牌库(任何环境都跑)与沙箱 PG 上的真表(起了才跑),
保证假库没有把真 SQL 的毛病藏起来。
"""

import os
import socket
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from _ebay_fakes import FakeTokenDb, Wire, ctx
from api.ebay import _client, oauth
from registry import ebay

_NOW = datetime.now(timezone.utc)
GRANT = {"access_token": "acc-1", "expires_in": 7200, "refresh_token": "ref-1",
         "refresh_token_expires_in": 47304000, "token_type": "User Access Token"}
REFRESHED = {"access_token": "acc-2", "expires_in": 7200, "token_type": "User Access Token"}
APP_TOKEN = {"access_token": "app-1", "expires_in": 7200,
             "token_type": "Application Access Token"}


def _form(request) -> dict:
    return dict(urllib.parse.parse_qsl(request.content.decode(), keep_blank_values=True))


# ── 授权链接与授权码(纯函数)────────────────────────────────────────

def test_the_consent_link_asks_for_everything_at_once_and_forces_a_login():
    url = urllib.parse.urlsplit(oauth.authorize_url(ctx(env=ebay.SANDBOX)))
    q = dict(urllib.parse.parse_qsl(url.query))
    assert (url.netloc, url.path) == ("auth.sandbox.ebay.com", "/oauth2/authorize")
    assert q["client_id"] == "cid" and q["response_type"] == "code"
    assert q["redirect_uri"] == "My-RuName"            # 填 RuName,不是真网址
    assert q["scope"].split(" ") == list(ebay.SCOPES_USER)
    assert q["prompt"] == "login"                      # 不强制登录会授权给上一个卖家
    assert q["state"] == oauth.state_for(ctx(env=ebay.SANDBOX))


def test_production_consent_goes_to_the_production_host():
    assert oauth.authorize_url(ctx(env=ebay.PRODUCTION)).startswith(
        "https://auth.ebay.com/oauth2/authorize?")


def test_state_tells_accounts_apps_and_envs_apart():
    states = {oauth.state_for(c) for c in (
        ctx("a"), ctx("b"), ctx("a", app="app2"), ctx("a", env=ebay.PRODUCTION))}
    assert len(states) == 4
    assert oauth.state_for(ctx("a")) == oauth.state_for(ctx("a"))   # 定值,事后可核对


def test_the_code_is_decoded_exactly_once():
    """地址栏里的码是编码过的;表单会再编码一次。多解或少解一次都是 invalid_grant。"""
    assert oauth.normalize_code(" v%5E1.1%23i%5E1%23f%5E0 ") == "v^1.1#i^1#f^0"
    assert oauth.normalize_code("v^1.1#i^1#f^0") == "v^1.1#i^1#f^0"


# ── 令牌端点的报错怎么归 ─────────────────────────────────────────────

def test_invalid_grant_means_the_authorization_is_gone(monkeypatch):
    FakeTokenDb().install(monkeypatch)
    Wire(monkeypatch, [(400, {"error": "invalid_grant",
                              "error_description": "the provided authorization grant code is invalid"})])
    with pytest.raises(_client.EbayAccountDeadError, match="invalid_grant"):
        oauth.exchange_code(ctx(), "v%5E1.1")


def test_a_bad_app_secret_is_not_reported_as_a_dead_account(monkeypatch):
    """密钥错是应用配置的问题,不是这个卖家的授权没了。"""
    FakeTokenDb().install(monkeypatch)
    Wire(monkeypatch, [(401, {"error": "invalid_client",
                              "error_description": "client authentication failed"})])
    with pytest.raises(_client.EbayApiError, match="eBay返回 401") as e:
        oauth.exchange_code(ctx(), "code")
    assert not isinstance(e.value, _client.EbayAccountDeadError)
    assert e.value.error_ids == ["invalid_client"]


def test_a_token_endpoint_outage_is_not_a_dead_account(monkeypatch):
    FakeTokenDb().install(monkeypatch)
    Wire(monkeypatch, [(503, "<html>down</html>")])
    with pytest.raises(_client.EbayApiError, match="eBay返回 503"):
        oauth.exchange_code(ctx(), "code")


@pytest.mark.parametrize("body", [{}, {"access_token": "x"}, {"expires_in": 7200}, "not json"])
def test_a_200_without_a_usable_token_is_unreadable_not_success(monkeypatch, body):
    FakeTokenDb().install(monkeypatch)
    Wire(monkeypatch, [(200, body)])
    with pytest.raises(_client.EbayUnreadableError):
        oauth.exchange_code(ctx(), "code")


def test_a_grant_without_a_refresh_token_is_refused_and_nothing_is_saved(monkeypatch):
    store = FakeTokenDb().install(monkeypatch)
    Wire(monkeypatch, [(200, APP_TOKEN)])              # 形状像应用令牌:没有长期令牌
    with pytest.raises(_client.EbayUnreadableError, match="没有长期令牌"):
        oauth.exchange_code(ctx(), "code")
    assert store.rows == {}


# ── 令牌的保存与换取:假库与真库各跑一遍 ────────────────────────────

_PG_HOST, _PG_PORT = "127.0.0.1", 55432
_DSN = os.environ.get(
    "WALMART_TEST_PG_DSN",
    f"host={_PG_HOST} port={_PG_PORT} user=postgres dbname=walmart_data")


def _pg_up() -> bool:
    try:
        with socket.create_connection((_PG_HOST, _PG_PORT), timeout=1):
            return True
    except OSError:
        return False


class PgTokens:
    """沙箱 PG 上的真令牌表;只看、只删本用例那个应用名下的行。"""

    def __init__(self, app):
        self.app = app

    def _all(self):
        import psycopg
        with psycopg.connect(_DSN) as conn:
            return conn.execute(
                "SELECT account, token_kind, access_token, access_expires_at, refresh_token, "
                f"refresh_expires_at, scopes FROM {ebay.TOKENS_TABLE} WHERE app = %s",
                (self.app,)).fetchall()

    def row(self, account, kind):
        for acct, k, access, access_exp, refresh, refresh_exp, scopes in self._all():
            if (acct, k) == (account, kind):
                return {"access_token": access, "access_expires_at": access_exp,
                        "refresh_token": refresh, "refresh_expires_at": refresh_exp,
                        "scopes": scopes}
        return None

    def set(self, account, kind, **cols):
        import psycopg
        sets = ", ".join(f"{c} = %s" for c in cols)
        with psycopg.connect(_DSN) as conn:
            conn.execute(f"UPDATE {ebay.TOKENS_TABLE} SET {sets} "
                         "WHERE app = %s AND account = %s AND token_kind = %s",
                         (*cols.values(), self.app, account, kind))


class FakeTokens:
    def __init__(self, app, db):
        self.app, self.db = app, db

    def row(self, account, kind):
        return self.db.rows.get((self.app, account, ebay.SANDBOX, kind))

    def set(self, account, kind, **cols):
        self.db.rows[(self.app, account, ebay.SANDBOX, kind)].update(cols)


@pytest.fixture(params=["fake", pytest.param("pg", marks=pytest.mark.skipif(
    not _pg_up(), reason=f"沙箱 PG {_PG_HOST}:{_PG_PORT} 未启动"))])
def tokens(request, monkeypatch):
    app = f"t_{uuid.uuid4().hex[:12]}"
    oauth.forget()
    if request.param == "fake":
        yield FakeTokens(app, FakeTokenDb().install(monkeypatch))
    else:
        import psycopg
        monkeypatch.setenv("WALMART_PG_DSN", _DSN)
        yield PgTokens(app)
        with psycopg.connect(_DSN) as conn:
            conn.execute(f"DELETE FROM {ebay.TOKENS_TABLE} WHERE app = %s", (app,))
    oauth.forget()


def _authorize(monkeypatch, tokens, name="acct_a"):
    """走一遍首次授权,返回账号 dict。"""
    c = ctx(name, app=tokens.app)
    Wire(monkeypatch, [(200, GRANT)])
    oauth.exchange_code(c, "v%5E1.1%23code")
    return c


def test_first_authorization_saves_both_tokens(monkeypatch, tokens):
    c = ctx(app=tokens.app)
    wire = Wire(monkeypatch, [(200, GRANT)])
    out = oauth.exchange_code(c, "v%5E1.1%23code")

    req = wire.requests[0]
    assert str(req.url) == "https://api.sandbox.ebay.com/identity/v1/oauth2/token"
    assert req.headers["authorization"].startswith("Basic ")
    assert _form(req) == {"grant_type": "authorization_code", "code": "v^1.1#code",
                          "redirect_uri": "My-RuName"}
    assert wire.bumps == [(tokens.app, ebay.SANDBOX, ebay.OAUTH_CODE)]

    row = tokens.row("acct_a", ebay.TOKEN_USER)
    assert (row["access_token"], row["refresh_token"]) == ("acc-1", "ref-1")
    assert row["scopes"] == ebay.scope_string(ebay.SCOPES_USER)
    # 长期令牌约 18 个月。
    assert timedelta(days=540) < out["refresh_expires_at"] - _NOW < timedelta(days=555)


def test_a_fresh_access_token_is_reused_without_calling_ebay(monkeypatch, tokens):
    c = _authorize(monkeypatch, tokens)
    wire = Wire(monkeypatch, [])                        # 任何请求都会让用例失败
    oauth.forget()                                      # 模拟另一个进程:只能从库里拿
    assert oauth.access_token(c) == "acc-1"
    assert oauth.access_token(c) == "acc-1"
    assert wire.requests == []


def test_an_expiring_access_token_is_refreshed_and_the_refresh_token_survives(
        monkeypatch, tokens):
    """刷新响应里没有 refresh_token;保存时若带上那一列,长期令牌就被写空了。"""
    c = _authorize(monkeypatch, tokens)
    tokens.set("acct_a", ebay.TOKEN_USER,
               access_expires_at=_NOW + timedelta(seconds=ebay.ACCESS_SKEW_SECONDS - 5))
    oauth.forget()
    wire = Wire(monkeypatch, [(200, REFRESHED)])
    assert oauth.access_token(c) == "acc-2"

    assert _form(wire.requests[0]) == {
        "grant_type": "refresh_token", "refresh_token": "ref-1",
        "scope": ebay.scope_string(ebay.SCOPES_USER)}
    assert wire.bumps == [(tokens.app, ebay.SANDBOX, ebay.OAUTH_REFRESH)]
    row = tokens.row("acct_a", ebay.TOKEN_USER)
    assert row["access_token"] == "acc-2"
    assert row["refresh_token"] == "ref-1"              # 还在
    assert row["refresh_expires_at"] is not None


def test_force_gets_a_new_token_even_if_the_old_one_looks_fine(monkeypatch, tokens):
    c = _authorize(monkeypatch, tokens)
    wire = Wire(monkeypatch, [(200, REFRESHED)])
    assert oauth.access_token(c, force=True) == "acc-2"
    assert len(wire.requests) == 1
    assert oauth.access_token(c) == "acc-2"             # 之后用新的,不再请求


def test_an_account_that_was_never_authorized_is_dead_with_a_clear_hint(monkeypatch, tokens):
    Wire(monkeypatch, [])
    with pytest.raises(_client.EbayAccountDeadError, match="ebay_authorize"):
        oauth.access_token(ctx("nobody", app=tokens.app))


def test_an_expired_refresh_token_needs_a_new_authorization(monkeypatch, tokens):
    c = _authorize(monkeypatch, tokens)
    tokens.set("acct_a", ebay.TOKEN_USER, refresh_expires_at=_NOW - timedelta(days=1),
               access_expires_at=_NOW - timedelta(hours=1))
    oauth.forget()
    wire = Wire(monkeypatch, [])
    with pytest.raises(_client.EbayAccountDeadError, match="已过期"):
        oauth.access_token(c)
    assert wire.requests == []


def test_a_revoked_refresh_token_is_reported_as_dead(monkeypatch, tokens):
    c = _authorize(monkeypatch, tokens)
    Wire(monkeypatch, [(400, {"error": "invalid_grant", "error_description": "revoked"})])
    with pytest.raises(_client.EbayAccountDeadError, match="invalid_grant"):
        oauth.access_token(c, force=True)
    assert tokens.row("acct_a", ebay.TOKEN_USER)["refresh_token"] == "ref-1"   # 证据不抹


def test_two_accounts_never_see_each_others_tokens(monkeypatch, tokens):
    a = _authorize(monkeypatch, tokens, "acct_a")
    b = ctx("acct_b", app=tokens.app)
    Wire(monkeypatch, [(200, dict(GRANT, access_token="acc-b", refresh_token="ref-b"))])
    oauth.exchange_code(b, "code-b")
    oauth.forget()
    Wire(monkeypatch, [])
    assert (oauth.access_token(a), oauth.access_token(b)) == ("acc-1", "acc-b")


def test_the_app_token_is_minted_once_and_kept_apart_from_sellers(monkeypatch, tokens):
    app_ctx = ctx("", app=tokens.app)
    wire = Wire(monkeypatch, [(200, APP_TOKEN)])
    assert oauth.access_token(app_ctx, ebay.TOKEN_APP) == "app-1"
    assert oauth.access_token(app_ctx, ebay.TOKEN_APP) == "app-1"
    oauth.forget()
    assert oauth.access_token(app_ctx, ebay.TOKEN_APP) == "app-1"        # 从库里拿,不再换
    assert len(wire.requests) == 1
    assert _form(wire.requests[0]) == {"grant_type": "client_credentials",
                                       "scope": " ".join(ebay.SCOPES_APP)}
    assert wire.bumps == [(tokens.app, ebay.SANDBOX, ebay.OAUTH_APP)]
    row = tokens.row("", ebay.TOKEN_APP)
    assert row["access_token"] == "app-1" and row["refresh_token"] is None


def test_refresh_expiry_is_readable_for_health_checks(monkeypatch, tokens):
    assert oauth.refresh_expires_at(ctx("nobody", app=tokens.app)) is None
    c = _authorize(monkeypatch, tokens)
    assert oauth.refresh_expires_at(c) > _NOW + timedelta(days=500)
