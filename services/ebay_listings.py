"""eBay 刊登登记簿、品牌归属、写操作流水(设计 docs/ebay_design.md §五、§6.4)。

三张表的全部写入都在这里,别处不许自己写这三张表的 SQL:

  · `catalog.ebay_listings`   登记簿:SKU 身份 + 产品占用 + 进度 + 已确认送达的值
  · `catalog.ebay_brand_claims` 品牌归属
  · `ops.ebay_calls`          每次写调用的流水

几条不变量:
  · 发码只有 `reserve` 一个出口,**抽码与登记同一事务**;行永不 DELETE。
  · 登记簿的状态只往前走,每次推进都带旧状态条件(被别的路径改过就不覆盖)。
  · 「还在途吗」只有一个判据:`IN_FLIGHT`。
  · UPC 只经池自己的三个函数;去向只有三种:发布成功标已用、还没发出过就失败
    则回收、其余一律不回收。
  · `sent_price` / `sent_qty` 只在 eBay **确认收下**之后写(`confirm_sent`)。改价改库存
    没得到确认的那一项,登记簿的值不动,账记在流水里:`syncable` 据此告诉同步
    「这一项下一轮不比差异、照目标值再发」。
"""

import json
import logging
import secrets

from registry import db, ebay
from services import upc_pool

logger = logging.getLogger("services.ebay_listings")

_MINT_DRAWS = 5          # 撞码重抽上限:11 位随机还连撞,说明随机源坏了,不是运气

#: 「这条刊登还有没落定的写调用」——在途判据的唯一出处。`l` 是登记簿的别名。
IN_FLIGHT = (f"EXISTS (SELECT 1 FROM {ebay.CALLS_TABLE} c WHERE c.sku = l.sku "
             f"AND c.status IN ({', '.join(repr(s) for s in ebay.CALL_OPEN_STATUSES)}))")

_CAPACITY_IN = ", ".join(repr(s) for s in ebay.LISTING_CAPACITY_STATUSES)


def mint_sku() -> str:
    """输入:无 → 输出:一个新 SKU(`E` + 11 位随机,见 registry.ebay 的 SKU 小节)。

    只生成、不登记;登记在 `reserve` 里与它同一事务。别处不许调。
    """
    return ebay.SKU_LEAD + "".join(secrets.choice(ebay.SKU_ALPHABET)
                                   for _ in range(ebay.SKU_RANDOM_LEN))


# ── 占位 ─────────────────────────────────────────────────────────────

_SQL_RESERVE = f"""
INSERT INTO {ebay.LISTINGS_TABLE}
    (sku, env, account, marketplace_id, asin, brand_key, category_id, status, workflow)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT DO NOTHING
RETURNING sku
"""
_SQL_HOLDER = f"""
SELECT account, status FROM {ebay.LISTINGS_TABLE}
WHERE env = %s AND asin = %s AND status <> '{ebay.LISTING_RELEASED}'
"""
_SQL_CLAIM_BRAND = f"""
INSERT INTO {ebay.BRAND_CLAIMS_TABLE} (env, brand_key, account, status, workflow)
VALUES (%s, %s, %s, 'active', %s)
ON CONFLICT DO NOTHING
"""
_SQL_BRAND_OWNER = f"""
SELECT account FROM {ebay.BRAND_CLAIMS_TABLE}
WHERE env = %s AND brand_key = %s AND status = 'active'
"""
_SQL_SET_UPC = f"UPDATE {ebay.LISTINGS_TABLE} SET upc = %s, updated_at = now() WHERE sku = %s"


class _Refused(Exception):
    """占位中途发现不能占:用来回滚这一条的保存点。"""


def reserve(conn, account: dict, candidate: dict, workflow: str) -> tuple[dict | None, str]:
    """输入:连接 + 账号 dict + 候选 {asin, brand_key, category_id} → 输出:(登记行 或 None, 没占上的原因)。

    一条候选一个保存点,里面依次:抽码并登记(`reserved`)→ 占品牌 → 领 UPC。
    任何一步不成,这一条整体回滚(码、品牌、UPC 都不留),不影响同一事务里的其它候选。

    没占上的原因:
      · 产品已被占(唯一索引撞了):别的账号先到,或这个产品被 eBay 拒过;
      · 品牌已归别的账号;
      · UPC 池余量不足。
    """
    env, name, asin = account["env"], account["name"], candidate["asin"]
    brand_key = candidate.get("brand_key")
    try:
        with conn.transaction():
            with conn.cursor() as cur:
                sku = None
                for _ in range(_MINT_DRAWS):
                    draw = mint_sku()
                    cur.execute(_SQL_RESERVE, (draw, env, name, account["marketplace"], asin,
                                               brand_key, candidate.get("category_id"),
                                               ebay.LISTING_RESERVED, workflow))
                    if cur.fetchone():
                        sku = draw
                        break
                    cur.execute(_SQL_HOLDER, (env, asin))
                    holder = cur.fetchone()
                    if holder:
                        who = "本账号" if holder[0] == name else f"账号 {holder[0]} "
                        raise _Refused(f"产品已被{who}占着(状态 {holder[1]})")
                    # 产品没人占却没插进去 = 抽到的码撞了,重抽。
                if sku is None:
                    raise RuntimeError(f"连抽 {_MINT_DRAWS} 次 SKU 都撞码,随机源异常")
                if brand_key:
                    cur.execute(_SQL_CLAIM_BRAND, (env, brand_key, name, workflow))
                    cur.execute(_SQL_BRAND_OWNER, (env, brand_key))
                    owner = cur.fetchone()
                    if owner is None or owner[0] != name:
                        raise _Refused(f"品牌已归账号 {owner[0] if owner else '?'}")
                upc = upc_pool.claim(conn, [{"store": name, "asin": asin}])[0]
                if not upc:
                    raise _Refused("UPC 池余量不足")
                cur.execute(_SQL_SET_UPC, (upc, sku))
    except _Refused as e:
        return None, str(e)
    return ({"sku": sku, "env": env, "account": name, "marketplace_id": account["marketplace"],
             "asin": asin, "upc": upc, "brand_key": brand_key,
             "category_id": candidate.get("category_id"), "status": ebay.LISTING_RESERVED,
             "offer_id": None, "listing_id": None, "attempts": 0}, "")


# ── 读 ───────────────────────────────────────────────────────────────

_COLS = ("sku", "env", "account", "marketplace_id", "asin", "upc", "brand_key", "category_id",
         "status", "offer_id", "listing_id", "payload_sig", "attempts", "sent_price", "sent_qty",
         "sent_at", "published_at", "last_error")
_SELECT = "SELECT " + ", ".join(f"l.{c}" for c in _COLS) + f" FROM {ebay.LISTINGS_TABLE} l"


def _rows(cur) -> list[dict]:
    return [dict(zip(_COLS, row)) for row in cur.fetchall()]


def used_capacity(conn, env: str, account: str) -> int:
    """输入:环境 + 账号 → 输出:占着容量的刊登数(reserved / item_ok / offer_ok / published)。"""
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM {ebay.LISTINGS_TABLE} "
                    f"WHERE env = %s AND account = %s AND status IN ({_CAPACITY_IN})",
                    (env, account))
        return cur.fetchone()[0]


def holders(conn, env: str, asins: list[str]) -> dict[str, tuple[str, str]]:
    """输入:环境 + ASIN 列表 → 输出:{asin: (占着它的账号, 状态)}(只含被占的)。"""
    with conn.cursor() as cur:
        cur.execute(f"SELECT asin, account, status FROM {ebay.LISTINGS_TABLE} "
                    f"WHERE env = %s AND asin = ANY(%s) AND status <> '{ebay.LISTING_RELEASED}'",
                    (env, list(asins)))
        return {asin: (account, status) for asin, account, status in cur.fetchall()}


def brand_owners(conn, env: str, brand_keys: list[str]) -> dict[str, str]:
    """输入:环境 + 品牌键列表 → 输出:{品牌键: 归属账号}(只含有主的)。"""
    with conn.cursor() as cur:
        cur.execute(f"SELECT brand_key, account FROM {ebay.BRAND_CLAIMS_TABLE} "
                    "WHERE env = %s AND brand_key = ANY(%s) AND status = 'active'",
                    (env, list(brand_keys)))
        return dict(cur.fetchall())


def unfinished(conn, env: str, account: str) -> list[dict]:
    """输入:环境 + 账号 → 输出:占了位但还没发布、**且不在途**的登记行(上一轮没走完的,这轮接着走)。"""
    stages = ", ".join(repr(s) for s in (ebay.LISTING_RESERVED, ebay.LISTING_ITEM_OK,
                                         ebay.LISTING_OFFER_OK))
    with conn.cursor() as cur:
        cur.execute(f"{_SELECT} WHERE l.env = %s AND l.account = %s AND l.status IN ({stages}) "
                    f"AND NOT {IN_FLIGHT} ORDER BY l.created_at, l.sku", (env, account))
        return _rows(cur)


def in_flight_skus(conn, env: str, account: str) -> list[str]:
    """输入:环境 + 账号 → 输出:还有没落定写调用的 SKU(这些本轮不许碰,等对账)。"""
    with conn.cursor() as cur:
        cur.execute(f"SELECT l.sku FROM {ebay.LISTINGS_TABLE} l "
                    f"WHERE l.env = %s AND l.account = %s AND {IN_FLIGHT} ORDER BY l.sku",
                    (env, account))
        return [r[0] for r in cur.fetchall()]


def signature_holders(conn, env: str, account: str, signatures: list[str]) -> dict[str, str]:
    """输入:环境 + 账号 + 载荷签名列表 → 输出:{签名: 已用它的 SKU}(同账号同载荷检测)。"""
    if not signatures:
        return {}
    with conn.cursor() as cur:
        cur.execute(f"SELECT payload_sig, sku FROM {ebay.LISTINGS_TABLE} "
                    f"WHERE env = %s AND account = %s AND payload_sig = ANY(%s) "
                    f"AND status IN ({_CAPACITY_IN})", (env, account, list(signatures)))
        return dict(cur.fetchall())


def for_asins(conn, env: str, asins: list[str]) -> dict[str, dict]:
    """输入:环境 + ASIN 列表 → 输出:{asin: 登记行}(只含没被释放的;一个产品最多一行)。

    给上架表用:表上每一行「现在是什么状态」都从这里来 —— 被哪个账号占着、走到
    哪一步、编号与价格是多少、被拒的原因是什么。
    """
    if not asins:
        return {}
    with conn.cursor() as cur:
        cur.execute(f"{_SELECT} WHERE l.env = %s AND l.asin = ANY(%s) "
                    f"AND l.status <> '{ebay.LISTING_RELEASED}'", (env, list(asins)))
        return {row["asin"]: row for row in _rows(cur)}


# 「可能已经到了 eBay 的改价改库存调用」:请求发出过,且不是事后确定没发出的。
_SYNC_CALLS = (f"FROM {ebay.CALLS_TABLE} c WHERE c.sku = l.sku "
               f"AND c.step = '{ebay.STEP_PRICE_QTY}' AND c.post_started_at IS NOT NULL "
               "AND c.settled_by IS DISTINCT FROM 'not_sent'")
_SQL_SYNCABLE = f"""
SELECT l.sku, l.asin, l.offer_id, l.listing_id, l.sent_price, l.sent_qty, l.sent_at,
       {IN_FLIGHT} AS in_flight,
       (SELECT c.status {_SYNC_CALLS} AND c.target ->> 'price' IS NOT NULL
        ORDER BY c.id DESC LIMIT 1) AS last_price_call,
       (SELECT c.status {_SYNC_CALLS} AND c.target ->> 'qty' IS NOT NULL
        ORDER BY c.id DESC LIMIT 1) AS last_qty_call,
       (SELECT count(*) {_SYNC_CALLS}
        AND c.post_started_at >= now() - make_interval(hours => %s::int)) AS revisions
FROM {ebay.LISTINGS_TABLE} l
WHERE l.env = %s AND l.account = %s AND l.status = '{ebay.LISTING_PUBLISHED}'
ORDER BY l.published_at, l.sku
"""
_SYNC_COLS = ("sku", "asin", "offer_id", "listing_id", "sent_price", "sent_qty", "sent_at",
              "in_flight", "last_price_call", "last_qty_call", "revisions")


def syncable(conn, env: str, account: str) -> list[dict]:
    """输入:环境 + 账号 → 输出:该账号全部已发布的登记行(按发布先后),每行另带四项同步用的账:

      · `in_flight`:还有没落定的写调用(同步不碰它);
      · `price_unconfirmed` / `qty_unconfirmed`:最近一次**发出过**这一项的改价改库存
        没得到 eBay 确认(被拒、结果不明)。此时登记簿里这一项的值未必还是 eBay 上的值
        —— 同步对它不比差异,照目标值再发(设的是绝对值,重发无害);
      · `revisions`:最近 `REVISE_WINDOW_HOURS` 小时里发出过几次改价改库存(官方有每日上限)。

    确定没发出的调用(`settled_by = 'not_sent'`)不算数:它没到 eBay,既没改动什么,
    也不占修订次数。
    """
    with conn.cursor() as cur:
        cur.execute(_SQL_SYNCABLE, (ebay.REVISE_WINDOW_HOURS, env, account))
        rows = [dict(zip(_SYNC_COLS, row)) for row in cur.fetchall()]
    for row in rows:
        for field in ("price", "qty"):
            last = row.pop(f"last_{field}_call")
            row[f"{field}_unconfirmed"] = last is not None and last != ebay.CALL_SUCCESS
    return rows


def error_text(last_error) -> str:
    """输入:登记行的 last_error → 输出:给人看的一句原因(没有回空串)。"""
    if not isinstance(last_error, dict) or not last_error:
        return ""
    local = str(last_error.get("local") or "")
    if local == "catalog_overwrite":
        return "商品内容被 eBay 目录改写(" + "、".join(last_error.get("fields") or []) + ")"
    errors = [e for e in last_error.get("errors") or [] if isinstance(e, dict)]
    first = errors[0] if errors else {}
    detail = str(first.get("longMessage") or first.get("message") or last_error.get("message") or "")
    ids = "、".join(str(i) for i in last_error.get("error_ids") or [])
    text = (local + ":" if local else "") + detail.strip()
    return (text + (f"(错误码 {ids})" if ids else ""))[:300]


def get(conn, sku: str) -> dict | None:
    """输入:SKU → 输出:登记行;没有为 None。"""
    with conn.cursor() as cur:
        cur.execute(f"{_SELECT} WHERE l.sku = %s", (sku,))
        rows = _rows(cur)
    return rows[0] if rows else None


# ── 推进(都带旧状态条件)─────────────────────────────────────────────

_ADVANCE_COLS = {"offer_id", "listing_id", "payload_sig", "sent_price", "sent_qty", "category_id"}


def advance(conn, sku: str, from_status: str, to_status: str, **cols) -> bool:
    """输入:SKU + 旧状态 + 新状态(+ 要一起写的列)→ 输出:是否推进成功。

    带旧状态条件:登记行已被别的路径改过就一行不动、返回 False,由调用方报出来。
    推进到 published 时同时把 UPC 标已用、记发布时刻与送达时刻。
    """
    assert to_status in ebay.LISTING_CAPACITY_STATUSES, to_status
    unknown = set(cols) - _ADVANCE_COLS
    assert not unknown, unknown
    sets, params = ["status = %s", "updated_at = now()", "last_error = NULL"], [to_status]
    for col, value in cols.items():
        sets.append(f"{col} = %s")
        params.append(value)
    if to_status == ebay.LISTING_PUBLISHED:
        sets += ["published_at = now()", "sent_at = now()"]
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {ebay.LISTINGS_TABLE} SET {', '.join(sets)} "
                    "WHERE sku = %s AND status = %s RETURNING upc", (*params, sku, from_status))
        row = cur.fetchone()
    if row is None:
        return False
    if to_status == ebay.LISTING_PUBLISHED and row[0]:
        upc_pool.mark_used(conn, [(row[0], sku)])
    return True


def reject(conn, sku: str, from_status: str, error: dict) -> bool:
    """输入:SKU + 旧状态 + 错误(错误码与原文)→ 输出:是否置成了 rejected(终态)。

    UPC:只有**还没向 eBay 发出过任何东西**(旧状态是 reserved)时才回收;商品或
    报价已经建到 eBay 上的,号留着不回收(那个号已经出现在 eBay 的商品里了)。
    """
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {ebay.LISTINGS_TABLE} SET status = %s, last_error = %s, "
                    "updated_at = now() WHERE sku = %s AND status = %s RETURNING upc",
                    (ebay.LISTING_REJECTED, json.dumps(error, ensure_ascii=False), sku, from_status))
        row = cur.fetchone()
    if row is None:
        return False
    if from_status == ebay.LISTING_RESERVED and row[0]:
        upc_pool.release(conn, [row[0]], "rejected")
    return True


def note_failure(conn, sku: str, error: dict) -> int:
    """输入:SKU + 错误 → 输出:累计失败次数。记一次**可重试**的失败,状态不动。"""
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {ebay.LISTINGS_TABLE} SET attempts = attempts + 1, last_error = %s, "
                    "updated_at = now() WHERE sku = %s RETURNING attempts",
                    (json.dumps(error, ensure_ascii=False), sku))
        row = cur.fetchone()
    return row[0] if row else 0


def confirm_sent(conn, sku: str, price=None, qty: int | None = None) -> bool:
    """输入:SKU + 这次 eBay 确认收下的价格和/或数量 → 输出:是否记上。

    只在 eBay **确认收下**之后调。只写这次发了的那一项:没发的项(None)保持原值 ——
    只改了数量的那次,不许顺手把价格那一格也盖一遍。只动已发布的行。
    """
    if price is None and qty is None:
        raise ValueError(f"confirm_sent({sku}):价格和数量至少要有一项")
    sets, params = ["sent_at = now()", "updated_at = now()"], []
    if price is not None:
        sets.append("sent_price = %s")
        params.append(price)
    if qty is not None:
        sets.append("sent_qty = %s")
        params.append(qty)
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {ebay.LISTINGS_TABLE} SET {', '.join(sets)} "
                    "WHERE sku = %s AND status = %s", (*params, sku, ebay.LISTING_PUBLISHED))
        return cur.rowcount == 1


# ── 写操作流水 ───────────────────────────────────────────────────────

def call_begin(account: dict, sku: str, step: str, *, target: dict | None = None,
               workflow: str | None = None, batch_id: str | None = None) -> int:
    """输入:账号 dict + SKU + 步骤 → 输出:流水 id。**调接口之前**落一行 pending 并立即提交。

    自己开连接、自己提交:这行必须在请求发出之前就已经在库里,进程此刻崩了也有账。
    """
    assert step in ebay.STEPS, step
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(f"INSERT INTO {ebay.CALLS_TABLE} "
                    "(env, account, sku, step, status, batch_id, target, workflow) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                    (account["env"], account["name"], sku, step, ebay.CALL_PENDING, batch_id,
                     json.dumps(target, ensure_ascii=False) if target is not None else None,
                     workflow))
        return cur.fetchone()[0]


def calls_begin(account: dict, items: list[tuple[str, dict]], step: str, *, workflow: str,
                batch_id: str) -> list[int]:
    """输入:账号 dict + [(SKU, 这次要送达的值)] + 步骤 + 批次号 → 输出:流水 id(与输入同序)。

    `call_begin` 的批量版,给一次请求带多条的接口(改价改库存)用:同一批的流水在
    **一个事务里**落 pending 并立即提交,同批同一个 `batch_id`。要么整批有账,要么整批
    没有 —— 不会出现「请求里带了 25 条,账上只有 20 条」。
    """
    assert step in ebay.STEPS, step
    ids = []
    with db.pg_conn() as conn, conn.cursor() as cur:
        for sku, target in items:
            cur.execute(f"INSERT INTO {ebay.CALLS_TABLE} "
                        "(env, account, sku, step, status, batch_id, target, workflow) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                        (account["env"], account["name"], sku, step, ebay.CALL_PENDING, batch_id,
                         json.dumps(target, ensure_ascii=False), workflow))
            ids.append(cur.fetchone()[0])
    return ids


def call_started(call_ids: list[int]) -> int:
    """输入:流水 id 列表 → 输出:记上了几行。**请求真正发出前**写 post_started_at 并立即提交。

    这一格为空 = 确定没发出(可以直接重发);有值而没落定 = 结果不明(不许重发)。
    **返回的行数不等于给的行数就不许发**:那一行已经被别的进程落定成「没发出」了
    (`close_unsent`),这时再发,账上写着没发出、eBay 上却真收到了。
    """
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {ebay.CALLS_TABLE} SET post_started_at = now() "
                    "WHERE id = ANY(%s) AND status = %s AND post_started_at IS NULL",
                    (list(call_ids), ebay.CALL_PENDING))
        return cur.rowcount


def close_unsent(conn, env: str, account: str) -> list[tuple[str, str]]:
    """输入:环境 + 账号 → 输出:[(SKU, 步骤)],这些流水被落定成了「没发出」。

    流水里没有「请求发出」的时刻 = 进程在发出之前就中断了,**确定没发出**,不用问
    eBay,库内就能收口。上架开头与对账共用这一份。落定后这条刊登不再算在途,
    下一步按原方法重走。
    """
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {ebay.CALLS_TABLE} SET status = %s, finished_at = now(), "
                    "settled_by = 'not_sent', close_basis = '进程在请求发出前中断' "
                    "WHERE env = %s AND account = %s AND status = %s "
                    "AND post_started_at IS NULL RETURNING sku, step",
                    (ebay.CALL_FAILED, env, account, ebay.CALL_PENDING))
        return [(sku, step) for sku, step in cur.fetchall()]


def close_unconfirmed(conn, env: str, account: str) -> list[str]:
    """输入:环境 + 账号 → 输出:[SKU],这些刊登发出后没落定的改价改库存被落定成了「未确认」。

    改价改库存发出去之后进程断了(或响应没等到)留下的流水:eBay 可能收下了、也可能
    没有。这个接口设的是绝对值,**不需要反查**(设计 §7.4):落成 `unconfirmed`,这条
    刊登不再算在途,下一轮同步对它不比差异、照目标值再发。同步开头与对账共用这一份。
    只动改价改库存这一步;上架三步的结果不明不归这里管(它们要保持未落定、等对账)。
    """
    opens = ", ".join(repr(s) for s in ebay.CALL_OPEN_STATUSES)
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {ebay.CALLS_TABLE} SET status = %s, finished_at = now(), "
                    "settled_by = 'no_response', "
                    "close_basis = '改价改库存发出后没拿到结果;设的是绝对值,不反查,下一轮照目标值再发' "
                    f"WHERE env = %s AND account = %s AND step = %s AND status IN ({opens}) "
                    "AND post_started_at IS NOT NULL RETURNING sku",
                    (ebay.CALL_UNCONFIRMED, env, account, ebay.STEP_PRICE_QTY))
        return sorted({row[0] for row in cur.fetchall()})


def call_settle(conn, call_id: int, status: str, *, settled_by: str, close_basis: str,
                http_status: int | None = None, error_ids: list[str] | None = None,
                raw=None, from_status: str = ebay.CALL_PENDING) -> bool:
    """输入:连接 + 流水 id + 结论 → 输出:是否落定成功。

    带旧状态条件,首次落定即定稿:已经落定过的行不会被改判。`from_status` 缺省
    pending;对账把 no_verdict 翻成有结论时显式传 no_verdict(读不到可以被后来
    读到翻过来,读到了不许被后来读不到抹掉)。
    `settled_by`:response(当场拿到响应)/ not_sent(请求确定没发出)/
    reconcile(对账反查)/ manual(人工)/ no_response(发出后没拿到这一条的结果,
    只配 `unconfirmed` 用)。

    `unconfirmed` **只落得到改价改库存那一步上**(条件写在 SQL 里):上架三步的结果不明
    必须保持未落定、等对账;哪段代码误把它们落成「未确认」,这里一行都不会动、返回 False。
    """
    assert status in ebay.CALL_STATUSES and status != ebay.CALL_PENDING, status
    assert from_status in ebay.CALL_OPEN_STATUSES, from_status
    only_sync = f" AND step = '{ebay.STEP_PRICE_QTY}'" if status == ebay.CALL_UNCONFIRMED else ""
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {ebay.CALLS_TABLE} SET status = %s, finished_at = now(), "
                    "http_status = %s, error_ids = %s, raw = %s, settled_by = %s, close_basis = %s "
                    f"WHERE id = %s AND status = %s{only_sync}",
                    (status, http_status, error_ids,
                     json.dumps(raw, ensure_ascii=False, default=str) if raw is not None else None,
                     settled_by, close_basis, call_id, from_status))
        return cur.rowcount == 1


_CALL_COLS = ("id", "env", "account", "sku", "step", "status", "target", "post_started_at",
              "created_at")


def open_calls(conn, env: str, account: str | None = None) -> list[dict]:
    """输入:环境(+ 可选账号)→ 输出:没落定的流水行(pending / no_verdict),按先后排。"""
    sql = (f"SELECT {', '.join(_CALL_COLS)} FROM {ebay.CALLS_TABLE} "
           f"WHERE env = %s AND status IN ({', '.join(repr(s) for s in ebay.CALL_OPEN_STATUSES)})")
    params: list = [env]
    if account is not None:
        sql += " AND account = %s"
        params.append(account)
    with conn.cursor() as cur:
        cur.execute(sql + " ORDER BY id", params)
        return [dict(zip(_CALL_COLS, row)) for row in cur.fetchall()]
