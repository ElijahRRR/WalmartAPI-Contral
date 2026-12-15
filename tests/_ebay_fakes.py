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


# ── 假的飞书电子表格(eBay 上架表)──────────────────────────────────

def _col_index(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n


class FakeSheet:
    """内存里的一张电子表格:第 1 行表头,其余是数据。接住 eBay 上架表的读写通道。

    `header` 是表头行的文字(可以换顺序、可以多出登记之外的列);`rows` 是数据行,
    每行是 {表头文字: 值}。写入按 A1 范围落到格子里,`writes` 记下每次写的范围。
    """

    HEADER = ("店铺", "ASIN", "SKU", "eBay类目", "eBay价格", "eBay数量", "是否上架", "eBay编号",
              "上架日期", "最近同步时间", "未上架理由")

    def __init__(self, monkeypatch, rows=(), header=None, registered=True):
        import dataclasses
        import re

        from api import feishu
        from services import ebay_sheet
        self.header = list(header or self.HEADER)
        self.grid = [list(self.header)]
        for row in rows:
            self.grid.append([str(row.get(h, "")) for h in self.header])
        self.writes: list[str] = []
        self.fail_writes: Exception | None = None
        self.reads = 0
        self._a1 = re.compile(r"^([A-Z]+)(\d+):([A-Z]+)(\d+)$")
        sheet = dataclasses.replace(ebay.LISTING_SHEET, token="tok" if registered else "",
                                    sheet_id="sid" if registered else "")
        monkeypatch.setattr(ebay, "LISTING_SHEET", sheet)
        monkeypatch.setattr(feishu, "sheet_row_count", lambda s: len(self.grid))
        monkeypatch.setattr(feishu, "sheet_values_small", self._small)
        monkeypatch.setattr(feishu, "sheet_values_rows", self._rows)
        monkeypatch.setattr(feishu, "sheet_write_ranges", self._write)
        ebay_sheet.reset_layout_cache()
        self._reset = ebay_sheet.reset_layout_cache

    def _cell(self, r: int, c: int):
        row = self.grid[r - 1] if r - 1 < len(self.grid) else []
        value = row[c - 1] if c - 1 < len(row) else ""
        return value if value != "" else None       # 飞书对空格子回 None

    def _small(self, sheet, a1):
        c1, r1, c2, r2 = self._a1.match(a1).groups()
        return [[self._cell(r, c) for c in range(_col_index(c1), _col_index(c2) + 1)]
                for r in range(int(r1), int(r2) + 1)]

    def _rows(self, sheet, first_col, last_col, row_from, row_to, **_kw):
        self.reads += 1
        return [(r, [self._cell(r, c) for c in range(_col_index(first_col),
                                                     _col_index(last_col) + 1)])
                for r in range(row_from, min(row_to, len(self.grid)) + 1)]

    def _write(self, sheet, updates):
        if self.fail_writes is not None:
            raise self.fail_writes
        rows = 0
        for a1, matrix in updates:
            self.writes.append(a1)
            c1, r1, c2, r2 = self._a1.match(a1).groups()
            assert len(matrix) == int(r2) - int(r1) + 1, (a1, matrix)
            for dr, values in enumerate(matrix):
                assert len(values) == _col_index(c2) - _col_index(c1) + 1, (a1, values)
                r = int(r1) + dr
                while len(self.grid) < r:
                    self.grid.append([""] * len(self.header))
                row = self.grid[r - 1]
                row += [""] * (_col_index(c2) - len(row))
                for dc, value in enumerate(values):
                    row[_col_index(c1) - 1 + dc] = "" if value is None else str(value)
                rows += 1
        return rows

    def row(self, rownum: int) -> dict:
        """第 rownum 行,按表头文字取值(第 1 行是表头,数据从第 2 行起)。"""
        cells = self.grid[rownum - 1] + [""] * len(self.header)
        return {h: cells[i] for i, h in enumerate(self.header)}

    def col(self, head: str) -> list[str]:
        return [self.row(r)[head] for r in range(2, len(self.grid) + 1)]
