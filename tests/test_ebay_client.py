"""api/ebay/_client:eBay 的唯一 HTTP 出口(设计 §4.5)。

最要紧的一组是「这次请求到底发没发出去」:写调用能不能重发全靠它。
"""

import json
import os
import socket

import httpx
import pytest

from _ebay_fakes import Wire, ctx
from api.ebay import _client, oauth
from registry import ebay

URL = "https://api.sandbox.ebay.com/x"


# ── send:配额、重试、「发没发出去」──────────────────────────────────

def test_every_attempt_is_counted_against_the_quota(monkeypatch):
    wire = Wire(monkeypatch, [(200, {"a": 1})])
    raw = _client.send(ctx(), "GET", URL, bucket=ebay.INVENTORY)
    assert (raw.status, json.loads(raw.text)) == (200, {"a": 1})
    assert wire.bumps == [("app1", ebay.SANDBOX, ebay.INVENTORY)]


def test_an_unregistered_bucket_is_refused_before_any_request(monkeypatch):
    wire = Wire(monkeypatch, [])
    monkeypatch.setattr(_client, "_bump", _real_bump)    # 真计数器:没登记的桶在碰库之前就拒
    with pytest.raises(_client.EbayQuotaError, match="没有登记配额"):
        _client.send(ctx(), "GET", URL, bucket="sell.feed")
    assert wire.requests == []


def test_a_read_is_retried_after_a_network_hiccup(monkeypatch):
    wire = Wire(monkeypatch, [httpx.ReadTimeout("slow"), (200, "{}")])
    assert _client.send(ctx(), "GET", URL, bucket=ebay.INVENTORY).status == 200
    assert len(wire.requests) == 2 and len(wire.bumps) == 2


def test_a_read_is_retried_on_5xx_but_gives_the_last_answer(monkeypatch):
    wire = Wire(monkeypatch, [(503, ""), (503, ""), (503, "down")])
    raw = _client.send(ctx(), "GET", URL, bucket=ebay.INVENTORY)
    assert raw.status == 503 and len(wire.requests) == 1 + ebay.READ_RETRIES


@pytest.mark.parametrize("error", [
    httpx.ReadTimeout("no answer"), httpx.ReadError("reset"),
    httpx.RemoteProtocolError("closed"), httpx.WriteError("broken pipe"),
    httpx.WriteTimeout("stalled"),
])
def test_a_write_that_may_have_reached_ebay_is_never_resent(monkeypatch, error):
    """请求已经开始发或在等响应时断了:eBay 可能已经处理。重发 = 可能重复提交。"""
    wire = Wire(monkeypatch, [error, (200, "{}")])
    with pytest.raises(_client.EbayTransportError) as e:
        _client.send(ctx(), "POST", URL, bucket=ebay.INVENTORY, json_body={}, retries=3)
    assert e.value.maybe_sent is True
    assert len(wire.requests) == 1          # 给了 retries=3 也不重发


@pytest.mark.parametrize("error", [
    httpx.ConnectError("refused"), httpx.ConnectTimeout("no route"),
    httpx.ProxyError("tunnel failed"), httpx.PoolTimeout("busy"),
])
def test_a_write_that_never_left_is_reported_as_not_sent(monkeypatch, error):
    wire = Wire(monkeypatch, [error])
    with pytest.raises(_client.EbayTransportError) as e:
        _client.send(ctx(), "POST", URL, bucket=ebay.INVENTORY, json_body={})
    assert e.value.maybe_sent is False
    assert "确定没发出" in str(e.value) and len(wire.requests) == 1


def test_a_write_that_never_left_may_be_retried_when_asked(monkeypatch):
    wire = Wire(monkeypatch, [httpx.ConnectError("refused"), (204, "")])
    assert _client.send(ctx(), "PUT", URL, bucket=ebay.INVENTORY, json_body={}, retries=1).status == 204
    assert len(wire.requests) == 2


def test_a_write_is_not_retried_by_default_and_5xx_is_returned_as_is(monkeypatch):
    wire = Wire(monkeypatch, [(500, "boom")])
    assert _client.send(ctx(), "POST", URL, bucket=ebay.INVENTORY, json_body={}).status == 500
    assert len(wire.requests) == 1


def test_the_error_says_whether_the_route_was_direct_or_a_proxy(monkeypatch):
    Wire(monkeypatch, [httpx.ConnectError("x")])
    with pytest.raises(_client.EbayTransportError) as e:
        _client.send(ctx(proxy=None), "POST", URL, bucket=ebay.INVENTORY)
    assert e.value.direct is True and "直连出口故障" in str(e.value)

    wire = Wire(monkeypatch, [httpx.ConnectError("x")])
    with pytest.raises(_client.EbayTransportError) as e:
        _client.send(ctx(proxy="http://10.0.0.1:8080"), "POST", URL, bucket=ebay.INVENTORY)
    assert e.value.direct is False and "代理故障" in str(e.value)
    assert wire.proxies == ["http://10.0.0.1:8080"]


def test_a_blank_proxy_means_direct_not_a_crash(monkeypatch):
    """`httpx.HTTPTransport(proxy="")` 会直接抛错;空串必须先归成 None。"""
    wire = Wire(monkeypatch, [(200, "{}")])
    _client.send(ctx(proxy="  "), "GET", URL, bucket=ebay.INVENTORY)
    assert wire.proxies == [None]


def test_accounts_sharing_an_egress_share_a_connection(monkeypatch):
    wire = Wire(monkeypatch, [(200, "{}"), (200, "{}"), (200, "{}")])
    _client.send(ctx("a", proxy="http://p:1"), "GET", URL, bucket=ebay.INVENTORY)
    _client.send(ctx("b", proxy="http://p:1"), "GET", URL, bucket=ebay.INVENTORY)
    _client.send(ctx("c", proxy="http://q:1"), "GET", URL, bucket=ebay.INVENTORY)
    assert wire.proxies == ["http://p:1", "http://q:1"]


# ── call:令牌、报错形状、读不懂 ─────────────────────────────────────

@pytest.fixture
def token(monkeypatch):
    calls = []
    monkeypatch.setattr(oauth, "access_token",
                        lambda c, kind=ebay.TOKEN_USER, force=False:
                        calls.append((kind, force)) or f"tok{len(calls)}")
    return calls


def test_call_builds_the_url_from_env_family_and_path(monkeypatch, token):
    wire = Wire(monkeypatch, [(200, {"ok": True})])
    resp = _client.call(ctx(env=ebay.SANDBOX), "GET", ebay.ACCOUNT, "/privilege")
    req = wire.requests[0]
    assert str(req.url) == "https://api.sandbox.ebay.com/sell/account/v1/privilege"
    assert req.headers["authorization"] == "Bearer tok1"
    assert resp.data == {"ok": True} and token == [(ebay.TOKEN_USER, False)]


def test_production_and_sandbox_never_share_a_host(monkeypatch, token):
    wire = Wire(monkeypatch, [(200, "{}")])
    _client.call(ctx(env=ebay.PRODUCTION), "GET", ebay.INVENTORY, "/offer")
    assert wire.requests[0].url.host == "api.ebay.com"


def test_a_json_body_gets_its_content_type_and_caller_headers_win(monkeypatch, token):
    wire = Wire(monkeypatch, [(204, "")])
    _client.call(ctx(), "PUT", ebay.INVENTORY, "/inventory_item/E2",
                 json_body={"a": 1}, headers={"Content-Language": "en-US"})
    req = wire.requests[0]
    assert req.headers["content-type"] == "application/json"
    assert req.headers["content-language"] == "en-US"
    assert json.loads(req.content) == {"a": 1}


def test_204_with_no_body_is_a_clean_success(monkeypatch, token):
    """建商品成功就是 204 空体;`if not data: 失败` 会把干净成功判成失败。"""
    Wire(monkeypatch, [(204, "")])
    resp = _client.call(ctx(), "PUT", ebay.INVENTORY, "/inventory_item/E2", json_body={})
    assert resp.status == 204 and resp.data is None


@pytest.mark.parametrize("body", ["", "   ", "<html>gateway</html>", "{not json"])
def test_a_success_status_with_unreadable_content_is_an_error_not_an_empty_result(
        monkeypatch, token, body):
    Wire(monkeypatch, [(200, body)])
    with pytest.raises(_client.EbayUnreadableError, match="读不懂"):
        _client.call(ctx(), "GET", ebay.ACCOUNT, "/privilege")


def test_an_empty_success_is_accepted_only_when_the_endpoint_says_so(monkeypatch, token):
    Wire(monkeypatch, [(200, "")])
    assert _client.call(ctx(), "POST", ebay.ACCOUNT, "/program/opt_in",
                        json_body={}, empty_ok=True).data is None


def test_a_401_gets_one_fresh_token_and_one_more_try(monkeypatch, token):
    wire = Wire(monkeypatch, [(401, ""), (200, {"ok": 1})])
    assert _client.call(ctx(), "GET", ebay.ACCOUNT, "/privilege").data == {"ok": 1}
    assert token == [(ebay.TOKEN_USER, False), (ebay.TOKEN_USER, True)]
    assert wire.requests[1].headers["authorization"] == "Bearer tok2"


def test_a_401_that_survives_a_fresh_token_means_the_account_is_dead(monkeypatch, token):
    wire = Wire(monkeypatch, [(401, ""), (401, "")])
    with pytest.raises(_client.EbayAccountDeadError, match="acct_a"):
        _client.call(ctx(), "GET", ebay.ACCOUNT, "/privilege")
    assert len(wire.requests) == 2          # 只多试一次,不无限换令牌


def test_429_is_its_own_error_and_is_not_retried(monkeypatch, token):
    wire = Wire(monkeypatch, [(429, "")])
    with pytest.raises(_client.EbayRateLimited, match="eBay返回 429"):
        _client.call(ctx(), "GET", ebay.ACCOUNT, "/privilege")
    assert len(wire.requests) == 1


def test_a_rejection_carries_ebays_error_ids_and_text(monkeypatch, token):
    body = {"errors": [{"errorId": 25002, "domain": "API_INVENTORY", "category": "REQUEST",
                        "message": "A user error has occurred.",
                        "longMessage": "Offer entity already exists.",
                        "parameters": [{"name": "offerId", "value": "123"}]}]}
    Wire(monkeypatch, [(400, body)])
    with pytest.raises(_client.EbayApiError) as e:
        _client.call(ctx(), "POST", ebay.INVENTORY, "/offer", json_body={})
    assert e.value.status == 400 and e.value.error_ids == ["25002"]
    assert e.value.errors[0]["parameters"][0]["value"] == "123"
    # 文案形状固定:账号失败归类靠「返回 NNN」认状态码。
    assert "eBay返回 400" in str(e.value) and "Offer entity already exists." in str(e.value)


def test_a_rejection_without_a_json_body_still_reports_the_status(monkeypatch, token):
    Wire(monkeypatch, [(502, "<html>bad gateway</html>")])
    with pytest.raises(_client.EbayApiError, match="eBay返回 502") as e:
        _client.call(ctx(), "POST", ebay.INVENTORY, "/offer", json_body={})
    assert e.value.errors == [] and e.value.error_ids == []


def test_app_level_calls_ask_for_an_application_token(monkeypatch, token):
    Wire(monkeypatch, [(200, {"categoryTreeId": "0"})])
    _client.call(ctx(name=""), "GET", ebay.TAXONOMY, "/get_default_category_tree_id",
                 token_kind=ebay.TOKEN_APP, params={"marketplace_id": "EBAY_US"})
    assert token == [(ebay.TOKEN_APP, False)]


# ── 配额计数落库(沙箱 PG)───────────────────────────────────────────

_real_bump = _client._bump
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


needs_pg = pytest.mark.skipif(not _pg_up(), reason=f"沙箱 PG {_PG_HOST}:{_PG_PORT} 未启动")


@pytest.fixture
def usage_app(monkeypatch):
    """一个只属于本用例的应用名;用完删掉它的计数行。"""
    import uuid

    import psycopg
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    app = f"t_{uuid.uuid4().hex[:12]}"
    yield app
    with psycopg.connect(_DSN) as conn:
        conn.execute(f"DELETE FROM {ebay.API_USAGE_TABLE} WHERE app = %s", (app,))


@needs_pg
def test_pg_the_counter_adds_one_per_call_and_keeps_buckets_apart(usage_app):
    assert [_real_bump(usage_app, ebay.SANDBOX, ebay.INVENTORY) for _ in range(3)] == [1, 2, 3]
    assert _real_bump(usage_app, ebay.SANDBOX, ebay.ACCOUNT) == 1
    assert _real_bump(usage_app, ebay.PRODUCTION, ebay.INVENTORY) == 1   # 沙箱与生产各记各的


@needs_pg
def test_pg_reaching_the_limit_stops_further_calls(usage_app, monkeypatch):
    monkeypatch.setitem(ebay.QUOTAS, ebay.TAXONOMY, 2)
    _real_bump(usage_app, ebay.SANDBOX, ebay.TAXONOMY)
    _real_bump(usage_app, ebay.SANDBOX, ebay.TAXONOMY)
    with pytest.raises(_client.EbayQuotaError, match="到本仓上限 2"):
        _real_bump(usage_app, ebay.SANDBOX, ebay.TAXONOMY)
