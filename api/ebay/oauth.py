"""eBay 授权与令牌(设计 §4.4;官方细节与出处见 docs/ebay_phase1_reference.md §二)。

三种换令牌方式都打同一个令牌端点:
  · 授权码 → 卖家的长期令牌 + 短期令牌(人工在浏览器同意一次,`ebay_authorize`);
  · 长期令牌 → 新的短期令牌(约 2 小时一枚,自动);
  · 应用密钥 → 应用令牌(类目这类不属于任何卖家的接口用)。

令牌的权威在库里(`ebay_auth.ebay_tokens`),多个进程共用;进程内只留一份
到期前有效的短期令牌副本,省掉每次调用都读库。
"""

import base64
import hashlib
import json
import logging
import threading
import urllib.parse
from datetime import datetime, timedelta, timezone

from api.ebay import _client
from registry import db, ebay

logger = logging.getLogger("api.ebay.oauth")

_FORM = "application/x-www-form-urlencoded"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _who(ctx: dict) -> str:
    return ctx.get("name") or ctx["app"]


def _basic(ctx: dict) -> str:
    pair = f"{ctx['client_id']}:{ctx['client_secret']}".encode()
    return "Basic " + base64.b64encode(pair).decode()


# ── 授权链接与授权码 ─────────────────────────────────────────────────

def state_for(ctx: dict) -> str:
    """输入:账号 dict → 输出:授权链接里带的 state(由应用、环境、账号名算出的定值)。

    它不是防伪造用的(授权码是人手工粘回来的),是防**粘错账号**:连着给几个
    账号授权时,把 A 的授权码粘进 B 的命令行会静默把令牌记到 B 头上。回调地址
    里的 state 与这个值不一致就拒收。
    """
    raw = f"{ctx['app']}|{ctx['env']}|{ctx['name']}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def authorize_url(ctx: dict) -> str:
    """输入:账号 dict → 输出:让卖家在浏览器里同意授权的链接。

    `redirect_uri` 填的是 RuName,不是真网址。`prompt=login` 强制重新登录:
    浏览器里若还留着上一个卖家的登录态,不强制就会把授权给错账号。
    范围一次要齐(registry.ebay.SCOPES_USER),以后换出来的令牌只能小于等于它。
    """
    query = {
        "client_id": ctx["client_id"],
        "redirect_uri": ctx["runame"],
        "response_type": "code",
        "scope": " ".join(ebay.SCOPES_USER),
        "state": state_for(ctx),
        "prompt": "login",
    }
    return (ebay.base_url("auth", ctx["env"]) + ebay.AUTHORIZE_PATH + "?"
            + urllib.parse.urlencode(query, quote_via=urllib.parse.quote))


def normalize_code(code: str) -> str:
    """输入:从地址栏拷来的授权码 → 输出:解码恰好一次后的授权码。

    地址栏里的码是 URL 编码过的(`v%5E1.1%23…`);发请求时表单会再编码一次,
    所以这里要先解一次。已经是解码形态的(含 `^`、`#`,不含 `%`)原样返回 ——
    多解一次或少解一次,eBay 都只回一句 invalid_grant。
    """
    code = code.strip()
    return urllib.parse.unquote(code) if "%" in code else code


# ── 令牌端点 ─────────────────────────────────────────────────────────

def _token_request(ctx: dict, bucket: str, form: dict) -> dict:
    """输入:账号/应用 dict + 配额桶 + 表单 → 输出:令牌端点的响应 dict;失败抛异常。"""
    url = ebay.base_url("api", ctx["env"]) + ebay.TOKEN_PATH
    raw = _client.send(ctx, "POST", url, bucket=bucket, form=form,
                       headers={"Authorization": _basic(ctx), "Content-Type": _FORM,
                                "Accept": "application/json"})
    try:
        body = json.loads(raw.text) if raw.text else {}
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if raw.status != 200:
        error, desc = str(body.get("error") or ""), str(body.get("error_description") or "")
        if error == "invalid_grant":
            # 长期令牌被卖家撤销/过期,或授权码用过、过期、粘错:确定性失败。
            raise _client.EbayAccountDeadError(_who(ctx), f"invalid_grant:{desc or '授权无效'}")
        errors = [{"errorId": error, "message": desc}] if error else []
        raise _client.EbayApiError(raw.status, errors, raw.text, f"{_who(ctx)} 换令牌")
    if not body.get("access_token") or not isinstance(body.get("expires_in"), (int, float)):
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}返回 200 但令牌响应读不懂({_who(ctx)}):键 {sorted(body)}")
    return body


# ── 令牌库 ───────────────────────────────────────────────────────────

_KEY = "app = %s AND account = %s AND env = %s AND token_kind = %s"

_SQL_LOAD = f"""
SELECT access_token, access_expires_at, refresh_token, refresh_expires_at, scopes
FROM {ebay.TOKENS_TABLE} WHERE {_KEY}
"""

# 首次授权(或重新授权):长期令牌与短期令牌一起落。
_SQL_SAVE_GRANT = f"""
INSERT INTO {ebay.TOKENS_TABLE}
    (app, account, env, token_kind, scopes,
     access_token, access_expires_at, refresh_token, refresh_expires_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (app, account, env, token_kind) DO UPDATE SET
    scopes = EXCLUDED.scopes,
    access_token = EXCLUDED.access_token,
    access_expires_at = EXCLUDED.access_expires_at,
    refresh_token = EXCLUDED.refresh_token,
    refresh_expires_at = EXCLUDED.refresh_expires_at,
    updated_at = now()
"""

# 刷新:⚠ 只动短期令牌两列。刷新响应里**没有** refresh_token,
# 这条语句若带上那一列,就会把长期令牌写空。
_SQL_SAVE_ACCESS = f"""
UPDATE {ebay.TOKENS_TABLE}
SET access_token = %s, access_expires_at = %s, updated_at = now()
WHERE {_KEY}
"""

# 应用令牌:没有长期令牌,整行覆盖。
_SQL_SAVE_APP = f"""
INSERT INTO {ebay.TOKENS_TABLE}
    (app, account, env, token_kind, scopes, access_token, access_expires_at)
VALUES (%s, '', %s, %s, %s, %s, %s)
ON CONFLICT (app, account, env, token_kind) DO UPDATE SET
    scopes = EXCLUDED.scopes,
    access_token = EXCLUDED.access_token,
    access_expires_at = EXCLUDED.access_expires_at,
    updated_at = now()
"""


def _key(ctx: dict, kind: str) -> tuple:
    account = ctx["name"] if kind == ebay.TOKEN_USER else ""
    return (ctx["app"], account, ctx["env"], kind)


def _load(ctx: dict, kind: str) -> dict | None:
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_LOAD, _key(ctx, kind))
        row = cur.fetchone()
    if row is None:
        return None
    return {"access_token": row[0], "access_expires_at": row[1], "refresh_token": row[2],
            "refresh_expires_at": row[3], "scopes": row[4]}


# 进程内副本:{(app, account, env, kind): (短期令牌, 到期时刻)}。只是省读库,权威在库里。
_memo: dict[tuple, tuple[str, datetime]] = {}
_memo_lock = threading.Lock()


def _fresh(expires_at: datetime | None) -> bool:
    return expires_at is not None and \
        expires_at - _now() > timedelta(seconds=ebay.ACCESS_SKEW_SECONDS)


def _remember(key: tuple, token: str, expires_at: datetime) -> str:
    with _memo_lock:
        _memo[key] = (token, expires_at)
    return token


def forget(ctx: dict | None = None) -> None:
    """输入:账号 dict(None = 全部)→ 输出:无。丢掉进程内的令牌副本(重新授权后、测试用)。"""
    with _memo_lock:
        if ctx is None:
            _memo.clear()
        else:
            for kind in (ebay.TOKEN_USER, ebay.TOKEN_APP):
                _memo.pop(_key(ctx, kind), None)


def exchange_code(ctx: dict, code: str) -> dict:
    """输入:账号 dict + 地址栏拷来的授权码 → 输出:{refresh_expires_at, scopes};令牌已落库。"""
    body = _token_request(ctx, ebay.OAUTH_CODE, {
        "grant_type": "authorization_code",
        "code": normalize_code(code),
        "redirect_uri": ctx["runame"],
    })
    if not body.get("refresh_token") or \
            not isinstance(body.get("refresh_token_expires_in"), (int, float)):
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}返回 200 但授权响应里没有长期令牌({_who(ctx)}):键 {sorted(body)}")
    now = _now()
    access_exp = now + timedelta(seconds=body["expires_in"])
    refresh_exp = now + timedelta(seconds=body["refresh_token_expires_in"])
    scopes = ebay.scope_string(ebay.SCOPES_USER)
    key = _key(ctx, ebay.TOKEN_USER)
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_SAVE_GRANT, key + (scopes, body["access_token"], access_exp,
                                            body["refresh_token"], refresh_exp))
    _remember(key, body["access_token"], access_exp)
    return {"refresh_expires_at": refresh_exp, "scopes": scopes}


def _refresh_user(ctx: dict, row: dict) -> str:
    body = _token_request(ctx, ebay.OAUTH_REFRESH, {
        "grant_type": "refresh_token",
        "refresh_token": row["refresh_token"],
        "scope": row["scopes"],
    })
    expires_at = _now() + timedelta(seconds=body["expires_in"])
    key = _key(ctx, ebay.TOKEN_USER)
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_SAVE_ACCESS, (body["access_token"], expires_at) + key)
    return _remember(key, body["access_token"], expires_at)


def _mint_app(ctx: dict) -> str:
    scopes = ebay.scope_string(ebay.SCOPES_APP)
    body = _token_request(ctx, ebay.OAUTH_APP, {
        "grant_type": "client_credentials",
        "scope": " ".join(ebay.SCOPES_APP),
    })
    expires_at = _now() + timedelta(seconds=body["expires_in"])
    key = _key(ctx, ebay.TOKEN_APP)
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_SAVE_APP, (key[0], key[2], key[3], scopes,
                                    body["access_token"], expires_at))
    return _remember(key, body["access_token"], expires_at)


def access_token(ctx: dict, kind: str = ebay.TOKEN_USER, *, force: bool = False) -> str:
    """输入:账号/应用 dict + 令牌种类 → 输出:一枚当前有效的短期令牌。

    `force=True`:不管手上的是否还没到期,都去换一枚新的(收到 401 后用、探活用)。
    卖家令牌:库里没有长期令牌 = 没授权过;长期令牌已过期 = 要重新授权。两种都抛
    EbayAccountDeadError —— 这是库里明确查到的结论。库本身读不到时异常原样上抛,
    **不**折成「没授权」(读不到不等于不认识)。
    """
    key = _key(ctx, kind)
    if not force:
        with _memo_lock:
            hit = _memo.get(key)
        if hit and _fresh(hit[1]):
            return hit[0]
    row = _load(ctx, kind)
    if kind == ebay.TOKEN_APP:
        if not force and row and row["access_token"] and _fresh(row["access_expires_at"]):
            return _remember(key, row["access_token"], row["access_expires_at"])
        return _mint_app(ctx)
    if row is None or not row["refresh_token"]:
        raise _client.EbayAccountDeadError(_who(ctx), "库里没有长期令牌,先跑 ebay_authorize 授权")
    if row["refresh_expires_at"] is not None and row["refresh_expires_at"] <= _now():
        raise _client.EbayAccountDeadError(_who(ctx), "长期令牌已过期,要重新跑 ebay_authorize")
    if not force and row["access_token"] and _fresh(row["access_expires_at"]):
        return _remember(key, row["access_token"], row["access_expires_at"])
    return _refresh_user(ctx, row)


def refresh_expires_at(ctx: dict) -> datetime | None:
    """输入:账号 dict → 输出:库里记的长期令牌到期时刻;没授权过为 None。"""
    row = _load(ctx, ebay.TOKEN_USER)
    return row["refresh_expires_at"] if row else None
