"""eBay 上架的三步提交与对账(设计 docs/ebay_design.md §6.4、§6.5)。

三步:建商品 → 建报价 → 发布(官方规范的 createOrReplaceInventoryItem /
createOffer / publishOffer)。每一步:

    落流水(pending,立即提交)→ 记「请求发出」→ 调接口 → 落定 + 推进登记簿(同一事务)

调接口出错时按**这次请求到底怎么了**分五种,处置各不相同:

  | 情形 | 流水 | 登记簿 | 之后 |
  |---|---|---|---|
  | 请求确定没发出(连不上) | failed / not_sent | 不动 | 停掉这个账号本轮(出口有问题) |
  | 账号级(授权失效、限流、额度超限、账号信息不全) | failed | 不动 | 停掉这个账号本轮 |
  | eBay 自己的系统类错误(可重试) | failed | 记一次失败;满 3 次置 rejected | 下轮再试 |
  | eBay 明确拒绝这条(其余 4xx) | failed | rejected(终态) | 不再自动试 |
  | 结果不明(发出去了没拿到可读的响应) | **保持 pending** | 不动 | **不许重发**,等对账 |

写操作永不自动兜底:不换端点、不换方法、不在这里重试。
"""

import logging
import time

from api.ebay import _client, inventory
from registry import db, ebay
from services import ebay_conform, ebay_listings

logger = logging.getLogger("services.ebay_submit")

PUBLISHED = "published"          # 三步走完
UNKNOWN = "unknown"              # 某一步结果不明,等对账
REJECTED = "rejected"            # 这条被拒(eBay 拒绝、重试用尽、或被目录改写)
RETRY_LATER = "retry_later"      # 可重试的失败,下轮再来


class AccountStop(Exception):
    """账号级问题:再试这个账号的别的商品也没用,本轮停掉它。"""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def classify(err: Exception) -> str:
    """输入:调接口时的异常 → 输出:not_sent / account / retry / terminal / unknown 之一。

    错误码的归类依据是官方规范的错误表(registry.ebay 里登记的四个码及其出处)。
    判不出来的一律归 unknown —— 宁可多对一次账,也不把可能已到达的写当失败重发。
    """
    if isinstance(err, _client.EbayTransportError):
        return "unknown" if err.maybe_sent else "not_sent"
    if isinstance(err, _client.EbayUnreadableError):
        return "unknown"
    if isinstance(err, (_client.EbayAccountDeadError, _client.EbayQuotaError,
                        _client.EbayRateLimited)):
        return "account"
    if isinstance(err, _client.EbayApiError):
        ids = set(err.error_ids)
        if ids & ebay.ACCOUNT_STOP_ERRORS:
            return "account"
        if err.status >= 500 or ids & ebay.RETRYABLE_ERRORS:
            return "retry"
        return "terminal"
    return "unknown"


def _error_record(err: Exception) -> dict:
    rec = {"type": type(err).__name__, "message": str(err)[:500]}
    if isinstance(err, _client.EbayApiError):
        rec.update(status=err.status, error_ids=err.error_ids, errors=err.errors[:5])
    return rec


def _step(account: dict, listing: dict, step: str, send, *, target: dict | None,
          workflow: str):
    """跑一步写调用。成功返回 (流水 id, 接口返回值);失败按 `classify` 处置并返回 (None, 结果)。"""
    sku, status = listing["sku"], listing["status"]
    call_id = ebay_listings.call_begin(account, sku, step, target=target, workflow=workflow)
    if ebay_listings.call_started([call_id]) != 1:
        # 流水行在发出前被别的进程落定了(对账与上架同时在跑):账上已是「没发出」,就真的不发。
        raise RuntimeError(f"流水 {call_id}({sku} {step})在请求发出前已被别处落定,这一步没有发")
    try:
        return call_id, send()
    except Exception as err:                            # noqa: BLE001 逐类处置,见模块头注
        kind = classify(err)
        record = _error_record(err)
        if kind == "unknown":
            logger.warning("eBay %s %s 结果不明,流水 %s 保持未落定:%s", step, sku, call_id, err)
            return None, UNKNOWN
        http = getattr(err, "status", None)
        ids = getattr(err, "error_ids", None)
        with db.pg_conn() as conn:
            ebay_listings.call_settle(
                conn, call_id, ebay.CALL_FAILED,
                settled_by="not_sent" if kind == "not_sent" else "response",
                close_basis=str(err)[:500], http_status=http, error_ids=ids, raw=record)
            if kind == "retry":
                attempts = ebay_listings.note_failure(conn, sku, record)
                if attempts >= ebay.MAX_ATTEMPTS:
                    ebay_listings.reject(conn, sku, status,
                                         {**record, "local": f"可重试的失败已满 {attempts} 次"})
                    return None, REJECTED
                return None, RETRY_LATER
            if kind == "terminal":
                ebay_listings.reject(conn, sku, status, record)
                return None, REJECTED
        raise AccountStop(str(err)[:300]) from err


def _settle_and_advance(call_id: int, sku: str, frm: str, to: str, basis: str, **cols) -> None:
    with db.pg_conn() as conn:
        ebay_listings.call_settle(conn, call_id, ebay.CALL_SUCCESS, settled_by="response",
                                  close_basis=basis)
        if not ebay_listings.advance(conn, sku, frm, to, **cols):
            # 登记行被别的路径改过:不覆盖,报出来(流水里已有这次成功的记录)。
            raise RuntimeError(f"登记行 {sku} 不在预期的状态 {frm},没有推进到 {to}")


def submit(account: dict, account_row: dict | None, listing: dict, content: dict | None,
           price: str | None, *, workflow: str) -> tuple[str, str]:
    """输入:账号 dict + 账号户口 + 登记行 + 内容 + 价格 → 输出:(结果, 说明)。

    从登记行当前的阶段接着走,走到发布或走不下去为止。结果是本模块的四个常量之一;
    账号级问题抛 AccountStop。登记行(dict)的 status / offer_id 等会随推进就地更新。

    续跑的两条规则:
      · 停在 `item_ok` 的行**重新发一次商品再读回**。读回比对只在「刚发完」时才有
        意义:隔了一轮,产品数据可能已经变了,拿新内容去比旧商品会把正常的差异
        误判成「被 eBay 目录改写」。建商品这个接口官方定义就是「建或整体替换」,
        重发是同一个方法,不是换方法重试。
      · 停在 `offer_ok` 的行只剩发布,**不需要内容也不需要价格**(传 None 即可):
        报价里的价格与数量在建报价成功时已记进登记行,发布不会改它们。重算一个
        价格记上去,登记簿就会与 eBay 上实际的报价对不上。
    """
    sku, qty = listing["sku"], ebay.LISTING_QTY

    if listing["status"] in (ebay.LISTING_RESERVED, ebay.LISTING_ITEM_OK):
        if content is None or price is None:
            raise ValueError(f"登记行 {sku} 停在 {listing['status']},接着走需要内容与价格")
        was = listing["status"]
        body = ebay_conform.item_body(content, listing["upc"], qty)
        call_id, value = _step(account, listing, ebay.STEP_ITEM_PUT,
                               lambda: inventory.put_inventory_item(account, sku, body),
                               target={"signature": content["signature"]}, workflow=workflow)
        if call_id is None:
            return value, "建商品"
        _settle_and_advance(call_id, sku, was, ebay.LISTING_ITEM_OK,
                            "商品已建", payload_sig=content["signature"])
        listing["status"] = ebay.LISTING_ITEM_OK

        # 带了 UPC:建完读回来,看 eBay 有没有按目录里匹配到的产品改写内容(官方规范写明会)。
        try:
            got = inventory.get_inventory_item(account, sku)
        except Exception as err:                        # noqa: BLE001 只读,读不到就下轮再来
            if classify(err) in ("account", "not_sent"):
                raise AccountStop(str(err)[:300]) from err
            return RETRY_LATER, f"建完商品后没读回来:{err}"
        if got is None:
            return RETRY_LATER, "建完商品后读回来是空的(eBay 说没有这个商品),下轮重发"
        changed = ebay_conform.catalog_overwrites(body, got)
        if changed:
            with db.pg_conn() as conn:
                ebay_listings.reject(conn, sku, ebay.LISTING_ITEM_OK,
                                     {"local": "catalog_overwrite", "fields": changed})
            return REJECTED, "商品内容被 eBay 目录改写:" + "、".join(changed)
        try:
            offer = ebay_conform.offer_body(listing, account_row, price, qty)
        except ebay_conform.Refused as e:
            raise AccountStop(e.reason) from e
        call_id, value = _step(account, listing, ebay.STEP_OFFER_CREATE,
                               lambda: inventory.create_offer(account, offer),
                               target={"price": price, "qty": qty}, workflow=workflow)
        if call_id is None:
            return value, "建报价"
        offer_id = value[0]
        # 报价建成 = eBay 收下了这组价格与数量:此刻就记,发布不会再改它们。
        _settle_and_advance(call_id, sku, ebay.LISTING_ITEM_OK, ebay.LISTING_OFFER_OK,
                            f"报价 {offer_id} 已建", offer_id=offer_id,
                            sent_price=price, sent_qty=qty)
        listing.update(status=ebay.LISTING_OFFER_OK, offer_id=offer_id,
                       sent_price=price, sent_qty=qty)

    if listing["status"] == ebay.LISTING_OFFER_OK:
        offer_id = listing["offer_id"]
        call_id, value = _step(account, listing, ebay.STEP_OFFER_PUBLISH,
                               lambda: inventory.publish_offer(account, offer_id),
                               target={"offer_id": offer_id}, workflow=workflow)
        if call_id is None:
            return value, "发布"
        listing_id = value[0]
        _settle_and_advance(call_id, sku, ebay.LISTING_OFFER_OK, ebay.LISTING_PUBLISHED,
                            f"已发布 {listing_id}", listing_id=listing_id)
        listing.update(status=ebay.LISTING_PUBLISHED, listing_id=listing_id)
        return PUBLISHED, listing_id

    return REJECTED, f"登记行状态 {listing['status']} 不在上架流程里"


# ── 对账 ─────────────────────────────────────────────────────────────

REACHED = "已达"
NOT_REACHED = "未达"
UNREADABLE = "读不到"


def _twice(read):
    """「eBay 那边没有」要隔几秒确认两次才算数;任何一次读到就以读到的为准。"""
    first = read()
    if first is not None:
        return first
    time.sleep(ebay.RECONCILE_CONFIRM_SECONDS)
    return read()


def _lookup_item(account: dict, listing: dict, _call: dict):
    got = _twice(lambda: inventory.get_inventory_item(account, listing["sku"]))
    if got is None:
        return NOT_REACHED, "两次确认 eBay 没有这个商品", {}
    return REACHED, "eBay 上已有这个商品", {}


def _offers_once(account: dict, sku: str):
    """读一次该 SKU 的一口价报价。读不全返回 None 以外的哨兵由调用方判;这里只做完整性核对。"""
    page = inventory.get_offers(account, sku, listing_format=ebay.FORMAT_FIXED_PRICE)
    offers, total = page["offers"], page["total"]
    ids = {str(o.get("offerId")) for o in offers if o.get("offerId")}
    # 计数型判据先验完整性:eBay 自报总数、去重后的条数、实收条数三者一致才判。
    if total is None or total != len(offers) or len(ids) != len(offers):
        raise _client.EbayUnreadableError(
            f"报价列表没读全:eBay 自报 {total} 条,实收 {len(offers)} 条,去重 {len(ids)} 条")
    return sorted(ids)


def _lookup_offer(account: dict, listing: dict, call: dict):
    ids = _offers_once(account, listing["sku"])
    if not ids:
        time.sleep(ebay.RECONCILE_CONFIRM_SECONDS)
        ids = _offers_once(account, listing["sku"])
    if not ids:
        return NOT_REACHED, "两次确认 eBay 没有这个 SKU 的报价", {}
    if len(ids) > 1:
        # 同一个 SKU 查到两个以上一口价报价:不自动选。
        return UNREADABLE, f"同一个 SKU 查到 {len(ids)} 个报价({'、'.join(ids)}),不自动选", {}
    # 报价已在 eBay 上 = 当时发的那组价格与数量已被收下,一并记进登记行。
    target = call.get("target") or {}
    return REACHED, f"eBay 上已有报价 {ids[0]}", {
        "offer_id": ids[0], "sent_price": target.get("price"), "sent_qty": target.get("qty")}


def _lookup_publish(account: dict, listing: dict, _call: dict):
    offer_id = listing.get("offer_id")
    if not offer_id:
        return UNREADABLE, "登记行没有 offer_id,无从反查", {}

    def read():
        offer = inventory.get_offer(account, offer_id)
        if offer is None:
            return None
        listing_id = (offer.get("listing") or {}).get("listingId")
        if offer.get("status") == ebay.OFFER_PUBLISHED and listing_id:
            return ("yes", str(listing_id))
        if offer.get("status") == ebay.OFFER_UNPUBLISHED:
            return None
        return ("odd", str(offer.get("status")))

    got = _twice(read)
    if got is None:
        return NOT_REACHED, "两次确认报价仍未发布(或报价不存在)", {}
    if got[0] == "odd":
        return UNREADABLE, f"报价状态读不懂:{got[1]}", {}
    return REACHED, f"报价已发布,listing {got[1]}", {"listing_id": got[1]}


_LOOKUPS = {
    ebay.STEP_ITEM_PUT: (_lookup_item, ebay.LISTING_RESERVED, ebay.LISTING_ITEM_OK),
    ebay.STEP_OFFER_CREATE: (_lookup_offer, ebay.LISTING_ITEM_OK, ebay.LISTING_OFFER_OK),
    ebay.STEP_OFFER_PUBLISH: (_lookup_publish, ebay.LISTING_OFFER_OK, ebay.LISTING_PUBLISHED),
}


def reconcile(account: dict, *, write: bool = True) -> dict:
    """输入:账号 dict → 输出:{reached, not_reached, unreadable, not_sent, resend, rows: [逐条说明]}。

    把这个账号所有没落定的流水查清楚:
      · 请求发出前进程就断了(没有 post_started_at):确定没发出,落 failed / not_sent;
      · 改价改库存发出后没落定的:**不反查**,落 unconfirmed(`resend` 计数)。那个接口
        设的是绝对值,下一轮 `ebay_sync` 照目标值再发一次即可(设计 §7.4);
      · 已达:收编,落 success 并把登记簿推进一步(补上 offerId / listingId);
      · 未达(隔几秒确认两次):落 failed,登记簿不动 —— 下一轮上架按原方法再走这一步;
      · 读不到 / 读不全 / 查到多个报价:落(或保持)no_verdict,不补交,等人看。
    只读 eBay。`write=False` 时连库也不写,只报将怎么落。
    """
    out = {"reached": 0, "not_reached": 0, "unreadable": 0, "not_sent": 0, "resend": 0,
           "rows": []}
    env, name = account["env"], account["name"]
    with db.pg_conn() as conn:
        calls = ebay_listings.open_calls(conn, env, name)
        listings = {c["sku"]: ebay_listings.get(conn, c["sku"]) for c in calls}
        unsent = [c for c in calls
                  if c["post_started_at"] is None and c["status"] == ebay.CALL_PENDING]
        resend = [c for c in calls if c["step"] == ebay.STEP_PRICE_QTY and c not in unsent]
        if unsent and write:
            ebay_listings.close_unsent(conn, env, name)
        if resend and write:
            ebay_listings.close_unconfirmed(conn, env, name)
    for call in unsent:
        out["not_sent"] += 1
        out["rows"].append(f"{call['sku']} {call['step']}:请求发出前就中断了,确定没发出")
    for call in resend:
        out["resend"] += 1
        out["rows"].append(f"{call['sku']} {call['step']}:改价改库存发出后没拿到结果;设的是"
                           "绝对值,不反查,下一轮 ebay_sync 照目标值再发")
    for call in calls:
        if call in unsent or call in resend:
            continue
        sku, step, was = call["sku"], call["step"], call["status"]
        listing = listings.get(sku)
        lookup = _LOOKUPS.get(step)
        if lookup is None or listing is None:
            verdict, basis, cols = UNREADABLE, "这一步没有反查办法或登记行不存在", {}
        else:
            try:
                verdict, basis, cols = lookup[0](account, listing, call)
            except Exception as err:                    # noqa: BLE001 读不到就是读不到
                verdict, basis, cols = UNREADABLE, f"反查失败:{err}"[:300], {}
        out["rows"].append(f"{sku} {step}:{verdict},{basis}")
        if verdict == REACHED:
            out["reached"] += 1
        elif verdict == NOT_REACHED:
            out["not_reached"] += 1
        else:
            out["unreadable"] += 1
        if not write:
            continue
        with db.pg_conn() as conn:
            if verdict == REACHED:
                ebay_listings.call_settle(conn, call["id"], ebay.CALL_SUCCESS,
                                          settled_by="reconcile", close_basis=basis,
                                          from_status=was)
                if step == ebay.STEP_ITEM_PUT and listing["status"] == ebay.LISTING_ITEM_OK:
                    pass    # 续跑时重发商品的那次:登记行本来就在 item_ok,下轮照例重发再读回
                elif not ebay_listings.advance(conn, sku, lookup[1], lookup[2], **cols):
                    out["rows"].append(f"  ⚠ {sku} 登记行不在 {lookup[1]},没有推进")
            elif verdict == NOT_REACHED:
                ebay_listings.call_settle(conn, call["id"], ebay.CALL_FAILED,
                                          settled_by="reconcile", close_basis=basis,
                                          from_status=was)
            elif was == ebay.CALL_PENDING:
                ebay_listings.call_settle(conn, call["id"], ebay.CALL_NO_VERDICT,
                                          settled_by="reconcile", close_basis=basis)
    return out
