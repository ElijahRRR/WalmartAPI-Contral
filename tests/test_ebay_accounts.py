"""services/ebay_accounts:账号能不能用、从哪个出口走(设计 §四)。"""

import dataclasses
import json
import os
import socket
import stat
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from api.ebay import _client
from registry import ebay
from services import ebay_accounts as ea

FA, FC = ebay.APPS.fields, ebay.ACCOUNTS.fields
PROXY = {FA.proxy_type: "socks5", FA.proxy_host: "10.0.0.8", FA.proxy_port: 1080}


def app_row(app="app1", env="sandbox", **over):
    fields = {FA.app: app, FA.env: env, FA.client_id: "cid", FA.client_secret: "sec",
              FA.runame: "RuName-1"}
    fields.update(over)
    return {"fields": fields}


def acct_row(name="acct_a", app="app1", env="sandbox", enabled=True, **over):
    fields = {FC.account: name, FC.app: app, FC.env: env}
    if enabled is not None:
        fields[FC.enabled] = enabled
    fields.update(over)
    return {"fields": fields}


@pytest.fixture
def tables(monkeypatch, tmp_path):
    """装一套假的飞书两表;返回一个 dict,用例往里放 apps / accounts / walmart 店名。"""
    state = {"apps": [app_row()], "accounts": [acct_row()], "walmart": set(), "fail": None}
    apps_table = dataclasses.replace(ebay.APPS, app_token="t", table_id="apps")
    accts_table = dataclasses.replace(ebay.ACCOUNTS, app_token="t", table_id="accts")
    monkeypatch.setattr(ebay, "APPS", apps_table)
    monkeypatch.setattr(ebay, "ACCOUNTS", accts_table)

    def list_records(table, **kw):
        if state["fail"]:
            raise state["fail"]
        return state["apps"] if table is apps_table else state["accounts"]

    monkeypatch.setattr(ea.feishu, "list_records", list_records)
    monkeypatch.setattr(ea.stores, "registered_names", lambda: set(state["walmart"]))
    monkeypatch.setattr(ebay, "accounts_snapshot_file", lambda: tmp_path / "snap.json")
    monkeypatch.setenv("EBAY_ENV", "sandbox")
    return state


# ── 启用:缺省不启用 ─────────────────────────────────────────────────

@pytest.mark.parametrize("value,expected", [
    (True, True), ("是", True), (" 是 ", True), ("true", True), ("1", True),
    (False, False), ("", False), ("否", False), (None, False), (1, False), ("yes", False),
])
def test_only_an_explicit_tick_counts_as_enabled(value, expected):
    assert ea.is_enabled({FC.enabled: value}) is expected


def test_a_checkbox_that_was_never_touched_is_not_enabled():
    """飞书对从没勾过的复选框整个字段不返回;新建的表全是这个状态。"""
    assert ea.is_enabled({FC.account: "acct_a"}) is False


# ── 出口三岔 ─────────────────────────────────────────────────────────

def test_a_complete_proxy_must_be_used():
    assert ea.egress_of(app_row(**PROXY)["fields"]) == (ea.EGRESS_PROXY, "socks5://10.0.0.8:1080")


def test_proxy_credentials_are_url_encoded():
    fields = app_row(**PROXY, **{FA.proxy_user: "u@x", FA.proxy_pass: "p:/#"})["fields"]
    assert ea.egress_of(fields) == (ea.EGRESS_PROXY, "socks5://u%40x:p%3A%2F%23@10.0.0.8:1080")


def test_an_unknown_proxy_type_falls_back_to_http():
    fields = app_row(**{**PROXY, FA.proxy_type: "squid"})["fields"]
    assert ea.egress_of(fields)[1] == "http://10.0.0.8:1080"


@pytest.mark.parametrize("fields", [
    {}, {FA.proxy_type: "", FA.proxy_host: "", FA.proxy_port: ""},
    {FA.proxy_type: "0", FA.proxy_host: "0", FA.proxy_port: 0},
])
def test_no_proxy_fields_at_all_means_direct(fields):
    assert ea.egress_of(app_row(**fields)["fields"]) == (ea.EGRESS_DIRECT, None)


@pytest.mark.parametrize("fields", [
    {FA.proxy_type: "socks5", FA.proxy_host: "10.0.0.8"},                 # 缺端口
    {FA.proxy_host: "10.0.0.8", FA.proxy_port: 1080},                     # 缺类型
    {FA.proxy_type: "socks5", FA.proxy_host: "0", FA.proxy_port: 1080},   # 地址填成 0
    {FA.proxy_user: "u", FA.proxy_pass: "p"},                             # 只填了账号密码
])
def test_a_half_filled_proxy_is_neither_proxy_nor_direct(fields):
    """填了一半说明本来要走代理;当成没填就会拿真实账号从本机直连。"""
    assert ea.egress_of(app_row(**fields)["fields"]) == (ea.EGRESS_PARTIAL, None)


def test_the_proxy_label_never_shows_credentials():
    assert ea.proxy_label("socks5://user:secret@10.0.0.8:1080") == "socks5://10.0.0.8:1080"
    assert ea.proxy_label(None) == "直连"


# ── 前三层:在册 → 启用 → 配置齐 ─────────────────────────────────────

def test_a_ready_account_carries_everything_the_client_needs(tables):
    tables["apps"] = [app_row(**PROXY)]
    ready, skipped, note = ea.configured_accounts()
    assert (skipped, note) == ({}, "")
    assert ready == [{"name": "acct_a", "app": "app1", "env": "sandbox", "client_id": "cid",
                      "client_secret": "sec", "runame": "RuName-1",
                      "proxy": "socks5://10.0.0.8:1080", "marketplace": "EBAY_US",
                      "capacity": 1000}]


def test_enabled_is_judged_before_anything_else(tables):
    """没勾启用的账号到此为止:哪怕它的应用根本没配,原因也只说「没勾启用」。"""
    tables["accounts"] = [acct_row(enabled=None, app="ghost")]
    ready, skipped, _ = ea.configured_accounts()
    assert ready == [] and skipped == {"acct_a": "没勾启用"}


def test_an_account_named_like_a_walmart_store_is_refused(tables):
    tables["walmart"] = {"acct_a"}
    ready, skipped, _ = ea.configured_accounts()
    assert ready == [] and "沃尔玛店名重名" in skipped["acct_a"]


def test_duplicate_account_rows_are_refused_not_guessed(tables):
    tables["accounts"] = [acct_row(), acct_row(app="app2")]
    ready, skipped, _ = ea.configured_accounts()
    assert ready == [] and "多行" in skipped["acct_a"]


def test_the_app_must_exist_in_the_same_env(tables):
    tables["apps"] = [app_row(env="production")]
    ready, skipped, _ = ea.configured_accounts()
    assert ready == [] and "sandbox 环境的那一行" in skipped["acct_a"]


@pytest.mark.parametrize("blank,label", [(FA.client_id, "AppID"), (FA.client_secret, "CertID"),
                                         (FA.runame, "RuName")])
def test_an_app_with_missing_keys_is_named(tables, blank, label):
    tables["apps"] = [app_row(**{blank: ""})]
    ready, skipped, _ = ea.configured_accounts()
    assert ready == [] and label in skipped["acct_a"]


def test_a_half_filled_proxy_blocks_every_account_of_that_app(tables):
    tables["apps"] = [app_row(**{FA.proxy_type: "socks5"}), app_row("app2")]
    tables["accounts"] = [acct_row("a1"), acct_row("a2"), acct_row("b1", app="app2")]
    ready, skipped, _ = ea.configured_accounts()
    assert [a["name"] for a in ready] == ["b1"]
    assert set(skipped) == {"a1", "a2"} and all("只填了一半" in v for v in skipped.values())


@pytest.mark.parametrize("raw,expected", [("", 1000), ("500", 500), (2000, 2000)])
def test_capacity_defaults_to_the_owner_decision(tables, raw, expected):
    tables["accounts"] = [acct_row(**{FC.capacity: raw})]
    assert ea.configured_accounts()[0][0]["capacity"] == expected


@pytest.mark.parametrize("raw", ["abc", "-5", "1.5", "一千"])
def test_a_garbled_capacity_is_refused_not_defaulted(tables, raw):
    tables["accounts"] = [acct_row(**{FC.capacity: raw})]
    ready, skipped, _ = ea.configured_accounts()
    assert ready == [] and "刊登容量" in skipped["acct_a"]


def test_accounts_of_the_other_env_are_simply_not_this_runs_business(tables):
    tables["accounts"] = [acct_row("sand"), acct_row("prod", env="production")]
    ready, skipped, _ = ea.configured_accounts()
    assert [a["name"] for a in ready] == ["sand"] and skipped == {}


def test_a_blank_env_column_means_production(tables, monkeypatch):
    monkeypatch.setenv("EBAY_ENV", "production")
    tables["apps"] = [app_row(env="")]
    tables["accounts"] = [acct_row(env="")]
    assert [a["env"] for a in ea.configured_accounts()[0]] == ["production"]


def test_an_unknown_env_value_is_called_out(tables):
    tables["accounts"] = [acct_row(), acct_row("typo", env="sandbx")]
    ready, skipped, note = ea.configured_accounts()
    assert [a["name"] for a in ready] == ["acct_a"] and "sandbx" in note


def test_naming_an_account_that_is_not_registered_says_so(tables):
    ready, skipped, _ = ea.configured_accounts(["acct_a", "ghost"])
    assert [a["name"] for a in ready] == ["acct_a"]
    assert "账号表里没有" in skipped["ghost"]


# ── 读不到 ≠ 不认识 ─────────────────────────────────────────────────

def test_a_good_read_leaves_a_private_snapshot(tables, tmp_path):
    ea.configured_accounts()
    snap = tmp_path / "snap.json"
    assert stat.S_IMODE(snap.stat().st_mode) == 0o600           # 含密钥
    assert json.loads(snap.read_text(encoding="utf-8"))["accounts"][0]["name"] == "acct_a"


def test_when_feishu_is_down_the_last_snapshot_is_used_and_said_out_loud(tables):
    """一次飞书抖动不许把全部账号变成「不存在」;但必须让人知道用的是旧数据。"""
    ea.configured_accounts()                                    # 先成功一次,留下快照
    tables["fail"] = RuntimeError("feishu 502")
    ready, skipped, note = ea.configured_accounts()
    assert [a["name"] for a in ready] == ["acct_a"]
    assert "沿用" in note and "feishu 502" in note


def test_when_feishu_is_down_and_there_is_no_snapshot_it_fails_loudly(tables):
    tables["fail"] = RuntimeError("feishu 502")
    with pytest.raises(RuntimeError, match="没有本地快照"):
        ea.configured_accounts()


def test_unregistered_tables_are_a_config_error_not_a_fallback(monkeypatch, tables):
    monkeypatch.setattr(ebay, "APPS", dataclasses.replace(ebay.APPS, table_id=""))
    with pytest.raises(LookupError, match="FEISHU_EBAY_APPS_TABLE_ID") as e:
        ea.configured_accounts()
    assert "ebay_runbook.md" in str(e.value)


# ── 后两层:平台没判死 → 有没过期的长期令牌 ─────────────────────────

@pytest.fixture
def token_state(monkeypatch):
    state = {"revoked": set(), "expires": {}}
    monkeypatch.setattr(ea, "_revoked", lambda env: set(state["revoked"]))
    monkeypatch.setattr(ea.oauth, "refresh_expires_at",
                        lambda acct: state["expires"].get(acct["name"]))
    return state


def test_only_authorized_live_accounts_can_call_the_api(tables, token_state):
    now = datetime.now(timezone.utc)
    tables["accounts"] = [acct_row(n) for n in ("ok", "never", "expired", "revoked")]
    token_state["expires"] = {"ok": now + timedelta(days=100), "expired": now - timedelta(days=1),
                              "revoked": now + timedelta(days=100)}
    token_state["revoked"] = {"revoked"}
    usable, skipped, _ = ea.load_accounts()
    assert [a["name"] for a in usable] == ["ok"]
    assert "还没授权" in skipped["never"]
    assert "已过期" in skipped["expired"]
    assert "已撤销" in skipped["revoked"]


def test_the_app_context_is_the_account_without_a_seller():
    acct = {"name": "acct_a", "app": "app1", "env": "sandbox", "proxy": None}
    assert ea.app_context(acct) == {**acct, "name": ""}


def test_direct_and_shared_egress_are_named_every_round(tables, token_state, caplog):
    now = datetime.now(timezone.utc) + timedelta(days=9)
    tables["apps"] = [app_row("direct_app"), app_row("p1", **PROXY), app_row("p2", **PROXY)]
    tables["accounts"] = [acct_row("a", app="direct_app"), acct_row("b", app="p1"),
                          acct_row("c", app="p2")]
    token_state["expires"] = {n: now for n in "abc"}
    with caplog.at_level("WARNING", logger="services.ebay_accounts"):
        ea.load_accounts()
    text = caplog.text
    assert "直连" in text and "direct_app" in text
    assert "共用出口 socks5://10.0.0.8:1080" in text and "p1、p2" in text


# ── 归类词 ───────────────────────────────────────────────────────────

def _transport(direct, cause):
    return _client.EbayTransportError("acct_a GET /x", cause, maybe_sent=False, direct=direct)


@pytest.mark.parametrize("err,word", [
    (_client.EbayAccountDeadError("acct_a", "invalid_grant"), "凭证失效"),
    (_transport(False, httpx.ProxyError("407 Proxy Authentication Required")), "代理无效"),
    (_transport(False, httpx.ConnectError("Malformed reply")), "代理波动"),
    (_transport(True, httpx.ConnectError("refused")), "网络未达"),
    (_client.EbayApiError(404, [], "", "acct_a GET /x"), "eBay404"),
    (_client.EbayRateLimited(429, [], "", "acct_a GET /x"), "eBay429"),
    (_client.EbayQuotaError("今天到上限"), "其他"),
    (_client.EbayUnreadableError("读不懂"), "其他"),
    (ValueError("boom"), "其他"),
])
def test_every_failure_lands_in_exactly_one_of_six_words(err, word):
    assert ea.diagnose(err) == word


# ── 账号在库里的状态(沙箱 PG)───────────────────────────────────────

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
def pg_account(monkeypatch):
    import psycopg
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    acct = {"name": f"t_{uuid.uuid4().hex[:12]}", "app": "app1", "env": "sandbox",
            "marketplace": "EBAY_US"}
    yield acct
    with psycopg.connect(_DSN) as conn:
        conn.execute(f"DELETE FROM {ebay.ACCOUNTS_TABLE} WHERE account = %s", (acct["name"],))


def _row(name):
    import psycopg
    with psycopg.connect(_DSN) as conn:
        return conn.execute(
            f"SELECT health, privileges_json, privileges_sampled_at FROM {ebay.ACCOUNTS_TABLE} "
            "WHERE account = %s", (name,)).fetchone()


@needs_pg
def test_pg_health_and_privileges_do_not_overwrite_each_other(pg_account):
    ea.set_health(pg_account, ea.HEALTH_ALIVE)
    ea.set_privileges(pg_account, {"sellerRegistrationCompleted": True,
                                   "sellingLimit": {"quantity": 1000}})
    ea.set_health(pg_account, ea.HEALTH_REVOKED)
    health, privileges, sampled_at = _row(pg_account["name"])
    assert health == ea.HEALTH_REVOKED
    assert privileges["sellingLimit"]["quantity"] == 1000 and sampled_at is not None


@needs_pg
def test_pg_revoked_accounts_are_read_back_per_env(pg_account):
    ea.set_health(pg_account, ea.HEALTH_REVOKED)
    assert pg_account["name"] in ea._revoked("sandbox")
    assert pg_account["name"] not in ea._revoked("production")
    ea.set_health(pg_account, ea.HEALTH_ALIVE)
    assert pg_account["name"] not in ea._revoked("sandbox")
