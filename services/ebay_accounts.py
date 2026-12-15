"""eBay 应用与账号(设计 docs/ebay_design.md §四)。

输入是飞书两张配置表(应用表、账号表),输出是「这个账号现在能不能用、从哪个
出口走」。这两个问题全仓只在这里回答,别处不许自己读表、自己拼判断。

一个账号能不能用,顺序判断(前一层不过就到此为止):
  在册 → 勾了启用 → 应用与出口配置齐 → 平台没判死 → 库里有没过期的长期令牌

出口只由应用表决定,与沃尔玛侧 2026-10-21 定稿的三岔同形:代理字段填齐必走
代理、全空直连、只填一半整组拒跑。先判启用、再判出口。
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from urllib.parse import quote

from api import feishu
from api.ebay import _client, oauth
from registry import db, ebay
from services import stores

logger = logging.getLogger("services.ebay_accounts")

EGRESS_PROXY = "proxy"        # 代理三件套齐 → 必须走这个代理
EGRESS_DIRECT = "direct"      # 代理字段全空 → 直连
EGRESS_PARTIAL = "partial"    # 填了一半 → 拒跑并点名

HEALTH_ALIVE = "alive"
HEALTH_REVOKED = "revoked"


# ── 读单元格 ─────────────────────────────────────────────────────────

def _cell(fields: dict, key: str) -> str:
    """多维表格单元格 → 纯文本(文本字段可能是段列表,数字字段是 int/float)。"""
    v = fields.get(key, "")
    if isinstance(v, list):
        v = "".join(seg.get("text", "") for seg in v if isinstance(seg, dict))
    if isinstance(v, float) and v == int(v):
        v = int(v)
    return str(v if v is not None else "").strip()


def _blank(v: str) -> bool:
    """「没填」:空,或者凭证表里沿用的那个当空用的 "0"。"""
    return not v or v == "0"


def is_enabled(fields: dict) -> bool:
    """输入:账号表一行 → 输出:所有者有没有明确勾「启用」。**缺省是不启用。**

    飞书对从没勾过的复选框整个字段不返回。eBay 账号表是新建的,所有复选框都
    处在这个状态 —— 把「查不到」当启用,第一轮就会去连一堆还没配好的账号。
    只有明确的 True(或文本「是」)才算;其余一切(缺失、False、空、看不懂)
    都不启用:判不准就不连。
    """
    v = fields.get(ebay.ACCOUNTS.fields.enabled)
    if v is True:
        return True
    return isinstance(v, str) and v.strip() in ("是", "true", "True", "1")


def egress_of(fields: dict) -> tuple[str, str | None]:
    """输入:应用表一行 → 输出:(判定, 代理 URL 或 None)。出口的唯一判据。

    | 代理五个字段 | 判定 | 产出 |
    |---|---|---|
    | 类型 / 地址 / 端口齐(账号密码可选) | EGRESS_PROXY | 代理 URL |
    | 五个全空 | EGRESS_DIRECT | None = 直连 |
    | 其余 | EGRESS_PARTIAL | None,**这个应用下的账号全部拒跑** |

    填了一半说明本来就打算走代理,只是填错了;当成没填就会拿真实账号从本机
    出口直连。所以半配既不代理也不直连。「连不连得上」不归本函数管:填了就
    产出 URL,连不上由 api 层报代理故障,**不许退成直连**。
    """
    f = ebay.APPS.fields
    kind, host, port = (_cell(fields, k) for k in (f.proxy_type, f.proxy_host, f.proxy_port))
    user, password = _cell(fields, f.proxy_user), _cell(fields, f.proxy_pass)
    if all(_blank(v) for v in (kind, host, port, user, password)):
        return EGRESS_DIRECT, None
    if any(_blank(v) for v in (kind, host, port)):
        return EGRESS_PARTIAL, None
    proto = kind if kind in ("socks5", "http", "https") else "http"
    if user and password:
        return EGRESS_PROXY, f"{proto}://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}"
    return EGRESS_PROXY, f"{proto}://{host}:{port}"


def proxy_label(url: str | None) -> str:
    """输入:代理 URL → 输出:给人看的出口名(**去掉账号密码**;直连回「直连」)。"""
    if not url:
        return "直连"
    return re.sub(r"//[^@/]*@", "//", url)


# ── 读表(读不到 ≠ 不认识)──────────────────────────────────────────

def _env_of(fields: dict, key: str) -> str:
    """「环境」列:留空按生产;写了不认识的值原样返回,由调用方点名。"""
    return _cell(fields, key).lower() or ebay.PRODUCTION


def _normalize(app_recs: list[dict], account_recs: list[dict]) -> dict:
    """输入:两张表的原始记录 → 输出:{"apps": [...], "accounts": [...]}(只做搬运与归一)。"""
    fa, fc = ebay.APPS.fields, ebay.ACCOUNTS.fields
    apps, accounts = [], []
    for rec in app_recs:
        f = rec.get("fields", {})
        name = _cell(f, fa.app)
        if not name:
            continue
        verdict, proxy = egress_of(f)
        apps.append({"app": name, "env": _env_of(f, fa.env),
                     "client_id": _cell(f, fa.client_id),
                     "client_secret": _cell(f, fa.client_secret),
                     "runame": _cell(f, fa.runame),
                     "egress": verdict, "proxy": proxy})
    for rec in account_recs:
        f = rec.get("fields", {})
        name = _cell(f, fc.account)
        if not name:
            continue
        capacity = _cell(f, fc.capacity)
        accounts.append({"name": name, "app": _cell(f, fc.app), "env": _env_of(f, fc.env),
                         "enabled": is_enabled(f),
                         "marketplace": _cell(f, fc.marketplace) or ebay.DEFAULT_MARKETPLACE,
                         "capacity": capacity})
    return {"apps": apps, "accounts": accounts}


def _write_snapshot(tables: dict) -> None:
    """快照含密钥:写完立即 chmod 600;写失败只告警。"""
    try:
        path = ebay.accounts_snapshot_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        body = {"saved_at": datetime.now(timezone.utc).isoformat(), **tables}
        path.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
        os.chmod(path, 0o600)
    except Exception as e:                              # noqa: BLE001
        logger.warning("eBay 账号快照写入失败:%s", e)


def _read_snapshot() -> dict | None:
    path = ebay.accounts_snapshot_file()
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:                              # noqa: BLE001
        logger.warning("eBay 账号快照损坏,按无快照处理:%s", e)
        return None


def read_tables() -> tuple[dict, str]:
    """输入:无 → 输出:({"apps", "accounts"}, 说明)。说明非空 = 这次用的不是当下真值。

    飞书读不到时**不**把全部账号当成不存在或未启用(那是一次抖动就全链停摆),
    而是沿用上一次读到的快照,并把这件事交给调用方在摘要首行喊出来。
    连快照都没有就如实抛错。
    """
    try:
        tables = _normalize(feishu.list_records(ebay.APPS.require()),
                            feishu.list_records(ebay.ACCOUNTS.require()))
    except LookupError as e:
        # 表还没登记是配置问题,不拿快照兜底;把话说到能照着做的程度。
        raise LookupError(
            f"{e}\n→ eBay 的两张配置表登记在 <DATA_ROOT>/.env:FEISHU_EBAY_APP_TOKEN、"
            "FEISHU_EBAY_APPS_TABLE_ID、FEISHU_EBAY_ACCOUNTS_TABLE_ID"
            "(建表步骤见 docs/ebay_runbook.md)") from None
    except Exception as e:                              # noqa: BLE001
        snap = _read_snapshot()
        if snap is None:
            raise RuntimeError(f"eBay 应用表/账号表读取失败,且没有本地快照可沿用:{e}") from e
        note = f"飞书读取失败,沿用 {snap.get('saved_at', '未知时间')} 的账号快照({e})"
        logger.warning(note)
        return {"apps": snap.get("apps", []), "accounts": snap.get("accounts", [])}, note
    _write_snapshot(tables)
    return tables, ""


# ── 判据链 ───────────────────────────────────────────────────────────

def _capacity(raw: str) -> int | None:
    """「刊登容量」列:留空 = 缺省值;写了不是正整数的东西回 None(调用方点名)。"""
    if not raw:
        return ebay.ACCOUNT_CAPACITY_DEFAULT
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def _configured(tables: dict, env: str, walmart_names: set[str]) -> tuple[list[dict], dict]:
    """前三层:在册 → 勾了启用 → 应用与出口配置齐。输出 (账号 dict 列表, {账号: 不过的原因})。

    只读配置,不碰库、不碰 eBay。`ebay_authorize` 用到这一层为止(还没授权的
    账号过不了后两层,但授权正需要它的应用密钥与出口)。
    """
    apps = {}
    dup_apps = set()
    for a in tables["apps"]:
        key = (a["app"], a["env"])
        if key in apps:
            dup_apps.add(key)
        apps[key] = a
    rows = [a for a in tables["accounts"] if a["env"] == env]
    seen: dict[str, int] = {}
    for a in rows:
        seen[a["name"]] = seen.get(a["name"], 0) + 1

    ready, skipped = [], {}
    for a in rows:
        name = a["name"]
        if seen[name] > 1:
            skipped[name] = "账号表里这个名字有多行"
            continue
        if name in walmart_names:
            skipped[name] = "与沃尔玛店名重名(UPC 池按店名记归属,重名会动到对方的号)"
            continue
        if not a["enabled"]:
            skipped[name] = "没勾启用"
            continue
        key = (a["app"], env)
        app = apps.get(key)
        if app is None:
            skipped[name] = f"应用表里没有「{a['app'] or '(空)'}」在 {env} 环境的那一行"
            continue
        if key in dup_apps:
            skipped[name] = f"应用表里「{a['app']}」在 {env} 环境有多行"
            continue
        missing = [label for label, k in (("AppID", "client_id"), ("CertID", "client_secret"),
                                          ("RuName", "runame")) if not app[k]]
        if missing:
            skipped[name] = f"应用「{a['app']}」缺 {'、'.join(missing)}"
            continue
        if app["egress"] == EGRESS_PARTIAL:
            skipped[name] = f"应用「{a['app']}」的代理只填了一半"
            continue
        capacity = _capacity(a["capacity"])
        if capacity is None:
            skipped[name] = f"刊登容量写的不是正整数:{a['capacity']!r}"
            continue
        ready.append({"name": name, "app": a["app"], "env": env,
                      "client_id": app["client_id"], "client_secret": app["client_secret"],
                      "runame": app["runame"], "proxy": app["proxy"],
                      "marketplace": a["marketplace"], "capacity": capacity})
    return ready, skipped


_SQL_HEALTH = f"SELECT account, health FROM {ebay.ACCOUNTS_TABLE} WHERE env = %s"


def _revoked(env: str) -> set[str]:
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_HEALTH, (env,))
        return {account for account, health in cur.fetchall() if health == HEALTH_REVOKED}


def _unknown_envs(tables: dict) -> list[str]:
    bad = {r["env"] for r in tables["apps"] + tables["accounts"] if r["env"] not in ebay.ENVS}
    return sorted(bad)


def configured_accounts(names: list[str] | None = None) -> tuple[list[dict], dict, str]:
    """输入:可选的账号名单 → 输出:(配置齐的账号, {账号: 原因}, 说明)。只到前三层。

    当前环境取 `registry.ebay.env()`。点了名而名单里有不在册的账号 → 原因写
    「账号表里没有」。说明非空要放进摘要首行。
    """
    env = ebay.env()
    tables, note = read_tables()
    ready, skipped = _configured(tables, env, stores.registered_names())
    bad_envs = _unknown_envs(tables)
    if bad_envs:
        note = "; ".join(x for x in (note, f"「环境」列有不认识的值 {bad_envs}(只认 "
                                           f"{ebay.SANDBOX} / {ebay.PRODUCTION}),这些行被忽略") if x)
    if names is not None:
        known = {a["name"] for a in ready} | set(skipped)
        want = list(dict.fromkeys(names))
        ready = [a for a in ready if a["name"] in want]
        skipped = {n: skipped[n] for n in want if n in skipped}
        for n in want:
            if n not in known:
                skipped[n] = f"账号表里没有这个账号({env} 环境)"
    return ready, skipped, note


def load_accounts(names: list[str] | None = None) -> tuple[list[dict], dict, str]:
    """输入:可选的账号名单 → 输出:(现在能调接口的账号, {账号: 原因}, 说明)。五层全过。

    后两层读库:上次探活判了「授权已撤销」的不用;库里没有长期令牌或已过期的
    不用。额度为 0、权限受限**不算**判死。
    """
    ready, skipped, note = configured_accounts(names)
    if not ready:
        return [], skipped, note
    revoked = _revoked(ready[0]["env"])
    now = datetime.now(timezone.utc)
    usable = []
    for a in ready:
        if a["name"] in revoked:
            skipped[a["name"]] = "上次探活判定授权已撤销,要重新跑 ebay_authorize"
            continue
        expires = oauth.refresh_expires_at(a)
        if expires is None:
            skipped[a["name"]] = "还没授权(先跑 ebay_authorize)"
        elif expires <= now:
            skipped[a["name"]] = "长期令牌已过期,要重新跑 ebay_authorize"
        else:
            usable.append(a)
    log_egress(usable)
    return usable, skipped, note


def configured_apps() -> tuple[list[dict], dict, str]:
    """输入:无 → 输出:(当前环境里能发应用级调用的应用 dict, {应用: 原因}, 说明)。

    应用级调用(类目树这类不属于任何卖家的接口)只需要应用密钥与出口,不需要
    哪个账号启用,所以单独一个入口:密钥齐、出口不是半配即可(不要求 RuName)。
    应用 dict 的形状与账号 dict 相同,只是 `name` 为空串。
    """
    env = ebay.env()
    tables, note = read_tables()
    rows = [a for a in tables["apps"] if a["env"] == env]
    count: dict[str, int] = {}
    for a in rows:
        count[a["app"]] = count.get(a["app"], 0) + 1
    ready, skipped = [], {}
    for a in rows:
        name = a["app"]
        if count[name] > 1:
            skipped[name] = f"应用表里这个应用在 {env} 环境有多行"
        elif not a["client_id"] or not a["client_secret"]:
            skipped[name] = "缺 AppID 或 CertID"
        elif a["egress"] == EGRESS_PARTIAL:
            skipped[name] = "代理只填了一半"
        else:
            ready.append({"name": "", "app": name, "env": env, "client_id": a["client_id"],
                          "client_secret": a["client_secret"], "runame": a["runame"],
                          "proxy": a["proxy"], "marketplace": ebay.DEFAULT_MARKETPLACE})
    ready.sort(key=lambda a: a["app"])
    return ready, skipped, note


def app_context(account: dict) -> dict:
    """输入:账号 dict → 输出:它所属应用的 dict(应用级调用用;没有卖家,name 为空串)。"""
    return {**account, "name": ""}


def log_egress(accounts: list[dict]) -> None:
    """每轮点名谁直连、哪些应用共用同一个出口。只告警不拦(风险由所有者承担)。"""
    by_app = {a["app"]: a["proxy"] for a in accounts}
    direct = sorted(app for app, proxy in by_app.items() if not proxy)
    if direct:
        logger.warning("eBay 直连(没配代理)的应用 %d 个:%s", len(direct), "、".join(direct))
    shared: dict[str, list[str]] = {}
    for app, proxy in by_app.items():
        if proxy:
            shared.setdefault(proxy, []).append(app)
    for proxy, apps in shared.items():
        if len(apps) > 1:
            logger.warning("eBay 应用共用出口 %s:%s", proxy_label(proxy), "、".join(sorted(apps)))


# ── 账号在库里的状态 ─────────────────────────────────────────────────

_SQL_SET_HEALTH = f"""
INSERT INTO {ebay.ACCOUNTS_TABLE} AS a (account, env, app, marketplace_id, health, health_checked_at)
VALUES (%s, %s, %s, %s, %s, now())
ON CONFLICT (account, env) DO UPDATE SET
    app = EXCLUDED.app, health = EXCLUDED.health,
    health_checked_at = now(), updated_at = now()
"""

_SQL_SET_PRIVILEGES = f"""
INSERT INTO {ebay.ACCOUNTS_TABLE} AS a (account, env, app, marketplace_id,
                                        privileges_json, privileges_sampled_at)
VALUES (%s, %s, %s, %s, %s, now())
ON CONFLICT (account, env) DO UPDATE SET
    app = EXCLUDED.app, privileges_json = EXCLUDED.privileges_json,
    privileges_sampled_at = now(), updated_at = now()
"""


def set_health(account: dict, health: str) -> None:
    """输入:账号 dict + alive / revoked → 输出:无(落探活结论)。

    只在拿到**明确结论**时调:探活成功、或 eBay 明确说授权无效。网络不通、
    eBay 故障这类「没探到」不许调 —— 没探到不等于判死。
    """
    assert health in (HEALTH_ALIVE, HEALTH_REVOKED), health
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_SET_HEALTH, (account["name"], account["env"], account["app"],
                                      account["marketplace"], health))


def set_privileges(account: dict, privileges: dict) -> None:
    """输入:账号 dict + eBay 权限响应原样 → 输出:无(原样落库并记采样时刻)。"""
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_SET_PRIVILEGES, (account["name"], account["env"], account["app"],
                                          account["marketplace"],
                                          json.dumps(privileges, ensure_ascii=False)))


_SETUP_COLS = ("payment_policy_id", "return_policy_id", "fulfillment_policy_id",
               "merchant_location_key")

_SQL_SET_SETUP = f"""
INSERT INTO {ebay.ACCOUNTS_TABLE} AS a (account, env, app, marketplace_id, opted_in_at,
    payment_policy_id, return_policy_id, fulfillment_policy_id, merchant_location_key)
VALUES (%(account)s, %(env)s, %(app)s, %(marketplace)s,
        CASE WHEN %(opted_in)s THEN now() END,
        %(payment_policy_id)s, %(return_policy_id)s, %(fulfillment_policy_id)s,
        %(merchant_location_key)s)
ON CONFLICT (account, env) DO UPDATE SET
    app = EXCLUDED.app,
    opted_in_at = coalesce(a.opted_in_at, EXCLUDED.opted_in_at),
    payment_policy_id = coalesce(EXCLUDED.payment_policy_id, a.payment_policy_id),
    return_policy_id = coalesce(EXCLUDED.return_policy_id, a.return_policy_id),
    fulfillment_policy_id = coalesce(EXCLUDED.fulfillment_policy_id, a.fulfillment_policy_id),
    merchant_location_key = coalesce(EXCLUDED.merchant_location_key, a.merchant_location_key),
    updated_at = now()
"""


def set_setup(account: dict, *, opted_in: bool = False, **ids) -> None:
    """输入:账号 dict + 这次确认到的开通结果 → 输出:无(写进户口)。

    `ids` 只收三份政策 id 与仓位键;**没给的不动**(不会把已有的值抹成空)。
    `opted_in=True` 只在 eBay 确认业务政策已开通时传,首次开通时刻只记一次。
    只在 eBay 明确确认(建成,或查到已有且条款一致)之后调。
    """
    unknown = set(ids) - set(_SETUP_COLS)
    assert not unknown, unknown
    params = {"account": account["name"], "env": account["env"], "app": account["app"],
              "marketplace": account["marketplace"], "opted_in": bool(opted_in),
              **{c: ids.get(c) for c in _SETUP_COLS}}
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_SET_SETUP, params)


_SQL_ROW = f"""
SELECT payment_policy_id, return_policy_id, fulfillment_policy_id, merchant_location_key
FROM {ebay.ACCOUNTS_TABLE} WHERE account = %s AND env = %s
"""


def account_row(account: dict) -> dict | None:
    """输入:账号 dict → 输出:它在库里的户口 {三份政策 id, 仓位键};还没建户口为 None。"""
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_ROW, (account["name"], account["env"]))
        row = cur.fetchone()
    if row is None:
        return None
    return dict(zip(("payment_policy_id", "return_policy_id", "fulfillment_policy_id",
                     "merchant_location_key"), row))


# ── 账号级失败的归类词 ───────────────────────────────────────────────

# 代理明确拒绝认证的痕迹;判不准一律归「代理波动」(「无效」是叫人去改配置,
# 指错路比不指更糟)。
_PROXY_DEAD_MARKS = ("username/password", "auth", "407")


def diagnose(err: Exception) -> str:
    """输入:账号级异常 → 输出:摘要用的归类词。eBay 账号失败归类的唯一出处。

    六档,每档对应一条不同的处置路(别往里加兜底新词):
      凭证失效   授权没了(被撤销、过期、没授权过)→ 重新跑 ebay_authorize
      代理无效   代理拒绝认证 → 改应用表的代理账号密码
      代理波动   代理的其它故障 → 找代理商;重试常能自愈
      eBayNNN    eBay 回了 HTTP NNN(429 = 限流,5xx = eBay 侧故障)
      网络未达   直连出口不通 → 看本机出口网络
      其他       以上都不是(含本地配额用尽、内容读不懂)→ 看日志全文
    """
    if isinstance(err, _client.EbayAccountDeadError):
        return "凭证失效"
    if isinstance(err, _client.EbayTransportError):
        if err.direct:
            return "网络未达"
        if any(mark in str(err).lower() for mark in _PROXY_DEAD_MARKS):
            return "代理无效"
        return "代理波动"
    if isinstance(err, _client.EbayApiError):
        return f"{_client.VENDOR}{err.status}"
    return "其他"
