"""eBay 的唯一 HTTP 出口(设计 §4.5)。

两层:
  · `send` —— 最底层:计配额、按出口取连接、把网络故障归成「确定没发出 /
    可能已发出」两种。令牌端点和业务接口都走它。
  · `call` —— 业务接口:注入令牌、解析 JSON、把 eBay 的报错体变成异常、
    401 自愈一次。

调用方给的 `ctx` 是 services/ebay_accounts 产出的账号 dict(应用级调用给
应用 dict),本层只读它的 `name / app / env / client_id / client_secret /
runame / proxy / marketplace`。

⚠ 写请求**不自动重试**:重试一次没幂等保证的写 = 可能重复提交。写调用要不要
重发,由上层按流水(ops.ebay_calls)判断,本层只如实报告「这次可能发出去了没有」。
"""

import atexit
import json
import logging
import threading
import time
from dataclasses import dataclass

import httpx

from api._client import backoff
from registry import db, ebay

logger = logging.getLogger("api.ebay._client")

#: 报给人看的平台名。报错文案一律「eBay返回 NNN」这个形状,账号失败归类靠它认。
VENDOR = "eBay"


# ── 异常 ─────────────────────────────────────────────────────────────

class EbayError(Exception):
    """eBay 适配层全部异常的根。"""


class EbayAccountDeadError(EbayError):
    """账号的授权失效(长期令牌被撤销或过期,或换了新令牌仍 401)。

    确定性故障:重试只会再死一次。调用方应跳过该账号的全部剩余调用。
    """

    def __init__(self, account: str, reason: str):
        self.account = account
        self.reason = reason
        super().__init__(f"eBay 账号 {account} 授权失效({reason}),跳过该账号")


class EbayApiError(EbayError):
    """eBay 明确回了一个非成功状态。`errors` 是报错体里的 errors 数组原样。"""

    def __init__(self, status: int, errors: list[dict], raw: str, where: str = ""):
        self.status = status
        self.errors = errors
        self.raw = raw
        self.error_ids = [str(e.get("errorId")) for e in errors if e.get("errorId") is not None]
        first = (errors[0].get("longMessage") or errors[0].get("message") or "") if errors else ""
        ids = f" 错误码 {','.join(self.error_ids)}" if self.error_ids else ""
        tail = f":{first}" if first else (f":{raw[:200]}" if raw else "")
        super().__init__(f"{VENDOR}返回 {status}{ids}{f'({where})' if where else ''}{tail}")


class EbayRateLimited(EbayApiError):
    """eBay 回了 429。本轮不该再打这个接口族。"""


class EbayQuotaError(EbayError):
    """本地计数显示这个接口族今天的调用已到上限,或接口族根本没登记配额。"""


class EbayUnreadableError(EbayError):
    """状态码是成功,但内容读不懂(空体、不是 JSON、形状不对)。

    ⚠ 不许当成「返回了空结果」:那会被上层读成「这东西不存在」,瞬时故障就
    伪装成了配置错。也不许进任何缓存。
    """


class EbayTransportError(EbayError):
    """网络层故障。`maybe_sent` 说明请求**可能已经到了 eBay**。

    maybe_sent=False:连接都没建起来(连不上、代理握手失败),确定没发出;
    maybe_sent=True :已经开始发或在等响应时断的,eBay 可能已经处理。
    写调用拿到 True 时不许重发,要先对账。`direct` 表示这次走的是直连。
    """

    def __init__(self, where: str, cause: Exception, *, maybe_sent: bool, direct: bool):
        self.cause = cause
        self.maybe_sent = maybe_sent
        self.direct = direct
        kind = "直连出口故障" if direct else "代理故障"
        sent = "请求可能已发出" if maybe_sent else "请求确定没发出"
        super().__init__(f"{kind}({where};{sent}):{cause.__class__.__name__}: {cause}")


# ── 配额 ─────────────────────────────────────────────────────────────

_BUMP_SQL = f"""
INSERT INTO {ebay.API_USAGE_TABLE} AS u (app, env, bucket, day, calls)
VALUES (%s, %s, %s, %s, 1)
ON CONFLICT (app, env, bucket, day) DO UPDATE SET calls = u.calls + 1
RETURNING calls
"""


def _bump(app: str, env: str, bucket: str) -> int:
    """输入:应用、环境、接口族 → 输出:记上这一次之后今天的调用数;到上限抛错。

    每次请求一条 UPSERT。eBay 的限额几乎全是日配额,跨进程共享一个计数就够,
    不需要短窗口令牌桶。
    """
    limit = ebay.QUOTAS.get(bucket)
    if limit is None:
        raise EbayQuotaError(f"接口族 {bucket!r} 没有登记配额(registry/ebay.py QUOTAS),拒绝调用")
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_BUMP_SQL, (app, env, bucket, ebay.quota_day()))
        calls = cur.fetchone()[0]
    if calls > limit:
        raise EbayQuotaError(
            f"应用 {app}({env})的 {bucket} 今天已调用 {calls - 1} 次,到本仓上限 {limit},本轮不再调用")
    return calls


# ── 连接池(按出口复用)─────────────────────────────────────────────

_pool: dict[str, httpx.Client] = {}
_pool_lock = threading.Lock()


def _norm_proxy(proxy: str | None) -> str | None:
    """空串/纯空白 → None(= 直连)。`httpx.HTTPTransport(proxy="")` 会直接抛错。"""
    return (proxy or "").strip() or None


def _build_transport(proxy: str | None) -> httpx.BaseTransport:
    """单独成函数:测试用 httpx.MockTransport 替换这里。

    retries=2 只重试「建立连接」这一步(DNS / TCP / TLS),不会把请求发两遍。
    """
    return httpx.HTTPTransport(proxy=proxy, retries=2)


def _http(proxy: str | None) -> httpx.Client:
    key = _norm_proxy(proxy) or ""
    client = _pool.get(key)
    if client is not None and not client.is_closed:
        return client
    with _pool_lock:
        client = _pool.get(key)
        if client is None or client.is_closed:
            client = httpx.Client(transport=_build_transport(_norm_proxy(proxy)),
                                  timeout=httpx.Timeout(ebay.HTTP_TIMEOUT_SECONDS, connect=15.0))
            _pool[key] = client
        return client


def _drop(proxy: str | None) -> None:
    """把这个出口的连接从池里拿掉:半死的长连接下次重建。"""
    with _pool_lock:
        client = _pool.pop(_norm_proxy(proxy) or "", None)
    if client is not None:
        try:
            client.close()
        except Exception:                               # noqa: BLE001
            pass


@atexit.register
def _close_all() -> None:
    with _pool_lock:
        clients, _ = list(_pool.values()), _pool.clear()
    for client in clients:
        try:
            client.close()
        except Exception:                               # noqa: BLE001
            pass


# 连接没建起来就失败的几种:请求一个字节都没出去。其余网络故障一律按
# 「可能已发出」算 —— 判不准时往保守那边靠(多对一次账,好过重复提交)。
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError,
             httpx.PoolTimeout, httpx.UnsupportedProtocol)
try:                                                    # SOCKS 握手阶段的异常不在 httpx 树上
    from socksio.exceptions import SOCKSError as _SOCKSError
    _NOT_SENT = _NOT_SENT + (_SOCKSError,)
    _NET_ERRORS: tuple = (httpx.TransportError, _SOCKSError)
except ImportError:                                     # pragma: no cover
    _NET_ERRORS = (httpx.TransportError,)


@dataclass(frozen=True)
class Raw:
    """`send` 的返回:状态码、响应头、原文。"""
    status: int
    headers: dict
    text: str


def send(ctx: dict, method: str, url: str, *, bucket: str, headers: dict | None = None,
         params: dict | None = None, json_body=None, form: dict | None = None,
         retries: int | None = None) -> Raw:
    """输入:账号/应用 dict + 请求 → 输出:Raw(任何状态码都原样返回,不在这里判成败)。

    全仓发往 eBay 的 HTTP 请求只从这里出去。每次尝试先记配额再发。
    `retries`:网络故障或 5xx 时最多再试几次。缺省只有 GET 重试;写请求传了
    也只在「确定没发出」时才重试,绝不重发一个可能已经到达的写。
    """
    method = method.upper()
    proxy = _norm_proxy(ctx.get("proxy"))
    if retries is None:
        retries = ebay.READ_RETRIES if method == "GET" else 0
    where = f"{ctx.get('name') or ctx.get('app')} {method} {url.split('?')[0]}"
    attempt = 0
    while True:
        _bump(ctx["app"], ctx["env"], bucket)
        try:
            resp = _http(proxy).request(method, url, headers=headers, params=params,
                                        json=json_body, data=form)
        except _NET_ERRORS as e:
            _drop(proxy)
            maybe_sent = not isinstance(e, _NOT_SENT)
            if attempt < retries and (method == "GET" or not maybe_sent):
                attempt += 1
                time.sleep(backoff(attempt))
                continue
            raise EbayTransportError(where, e, maybe_sent=maybe_sent,
                                     direct=proxy is None) from e
        if resp.status_code >= 500 and method == "GET" and attempt < retries:
            attempt += 1
            time.sleep(backoff(attempt))
            continue
        return Raw(resp.status_code, dict(resp.headers), resp.text)


# ── 业务接口调用 ─────────────────────────────────────────────────────

@dataclass(frozen=True)
class Resp:
    """`call` 的返回:状态码、解析后的 JSON(204 或空体为 None)、响应头。"""
    status: int
    data: object
    headers: dict


def _parse_errors(text: str) -> list[dict]:
    """eBay 报错体 `{"errors": [{errorId, domain, category, message, parameters}]}` → errors 列表。"""
    try:
        body = json.loads(text) if text else {}
    except ValueError:
        return []
    errors = body.get("errors") if isinstance(body, dict) else None
    return [e for e in errors if isinstance(e, dict)] if isinstance(errors, list) else []


def call(ctx: dict, method: str, bucket: str, path: str, *, token_kind: str = ebay.TOKEN_USER,
         params: dict | None = None, json_body=None, headers: dict | None = None,
         ok: tuple = (200, 201, 204), empty_ok: bool = False,
         retries: int | None = None) -> Resp:
    """输入:账号 dict + 接口族 + 路径(接口族前缀之后的部分)→ 输出:Resp;非成功抛异常。

    · 401:令牌可能刚好过期或被换掉 —— 强制换一枚再试**一次**(401 说明请求
      没被处理,写请求重发也安全);仍 401 抛 EbayAccountDeadError。
    · 429:抛 EbayRateLimited,不重试。
    · 其它不在 `ok` 里的状态:抛 EbayApiError,带 eBay 的错误码与原文。
    · 状态成功但内容读不懂:抛 EbayUnreadableError。只有 204、或调用方声明了
      `empty_ok`(该端点成功时本来就可能没有内容)时才接受空体。
    """
    from api.ebay import oauth                     # 惰性:oauth 也要用本模块的 send

    url = ebay.base_url("api", ctx["env"]) + ebay.API_PREFIX[bucket] + path
    where = f"{ctx.get('name') or ctx.get('app')} {method.upper()} {path}"
    raw = None
    for fresh in (False, True):
        token = oauth.access_token(ctx, token_kind, force=fresh)
        hdrs = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if json_body is not None:
            hdrs["Content-Type"] = "application/json"
        hdrs.update(headers or {})
        raw = send(ctx, method, url, bucket=bucket, headers=hdrs, params=params,
                   json_body=json_body, retries=retries)
        if raw.status != 401:
            break
    if raw.status == 401:
        raise EbayAccountDeadError(ctx.get("name") or ctx.get("app"), "换了新令牌仍 401")
    if raw.status == 429:
        raise EbayRateLimited(429, _parse_errors(raw.text), raw.text, where)
    if raw.status not in ok:
        raise EbayApiError(raw.status, _parse_errors(raw.text), raw.text, where)
    if raw.status == 204 or (not raw.text.strip() and empty_ok):
        return Resp(raw.status, None, raw.headers)
    try:
        data = json.loads(raw.text)
    except ValueError:
        raise EbayUnreadableError(
            f"{VENDOR}返回 {raw.status} 但内容读不懂({where}):{raw.text[:200]!r}") from None
    return Resp(raw.status, data, raw.headers)
