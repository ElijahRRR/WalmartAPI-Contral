"""eBay 测试共用的假件:假网络层、假令牌库、账号 dict。不联网、不连库。"""

import contextlib

import httpx

from api.ebay import _client, oauth
from registry import ebay


def ctx(name="acct_a", app="app1", env=ebay.SANDBOX, proxy=None, **extra) -> dict:
    """一个账号 dict(services/ebay_accounts.load_accounts 产出的形状)。"""
    base = {"name": name, "app": app, "env": env, "client_id": "cid", "client_secret": "sec",
            "runame": "My-RuName", "proxy": proxy, "marketplace": ebay.MARKETPLACE_US}
    base.update(extra)
    return base


class Wire:
    """假网络层:按顺序回放预设的响应或异常,并记下每个请求。

    用法:`wire = Wire(monkeypatch, [(200, {...}), httpx.ReadTimeout("x"), ...])`。
    元素是 (状态码, JSON 或 str) 或一个异常实例;放完了再来请求就报错。
    """

    def __init__(self, monkeypatch, script):
        self.script = list(script)
        self.requests: list[httpx.Request] = []
        self.proxies: list = []
        self.bumps: list[tuple] = []
        monkeypatch.setattr(_client, "_build_transport", self._transport)
        monkeypatch.setattr(_client, "_bump", lambda app, env, bucket: self.bumps.append(
            (app, env, bucket)) or len(self.bumps))
        monkeypatch.setattr(_client.time, "sleep", lambda s: None)
        _client._close_all()                    # 别复用上一个用例留在池里的连接

    def _transport(self, proxy):
        self.proxies.append(proxy)
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert self.script, f"多发了一个请求:{request.method} {request.url}"
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        status, body = step
        if isinstance(body, (dict, list)):
            return httpx.Response(status, json=body)
        return httpx.Response(status, text=body or "")


class FakeTokenDb:
    """只认 api/ebay/oauth 那四条语句的假库:按 SQL 常量本身分派,不解析文本。"""

    def __init__(self):
        self.rows: dict[tuple, dict] = {}
        self.statements: list = []
        self._result = None

    def install(self, monkeypatch):
        monkeypatch.setattr(oauth, "db", self)
        oauth.forget()
        return self

    @contextlib.contextmanager
    def pg_conn(self, *args, **kwargs):
        yield self

    @contextlib.contextmanager
    def cursor(self):
        yield self

    def execute(self, sql, params=()):
        self.statements.append(sql)
        if sql is oauth._SQL_LOAD:
            row = self.rows.get(tuple(params))
            self._result = None if row is None else (
                row["access_token"], row["access_expires_at"], row["refresh_token"],
                row["refresh_expires_at"], row["scopes"])
        elif sql is oauth._SQL_SAVE_GRANT:
            app, account, env, kind, scopes, access, access_exp, refresh, refresh_exp = params
            self.rows[(app, account, env, kind)] = {
                "scopes": scopes, "access_token": access, "access_expires_at": access_exp,
                "refresh_token": refresh, "refresh_expires_at": refresh_exp}
        elif sql is oauth._SQL_SAVE_ACCESS:
            access, access_exp, *key = params
            self.rows[tuple(key)].update(access_token=access, access_expires_at=access_exp)
        elif sql is oauth._SQL_SAVE_APP:
            app, env, kind, scopes, access, access_exp = params
            self.rows[(app, "", env, kind)] = {
                "scopes": scopes, "access_token": access, "access_expires_at": access_exp,
                "refresh_token": None, "refresh_expires_at": None}
        else:
            raise AssertionError(f"假令牌库不认识这条语句:{sql[:60]}")

    def fetchone(self):
        return self._result
