"""eBay 价格库存同步(设计 docs/ebay_design.md §七;所有者决定 D9、D10、E6)。

对一条已发布的刊登,同步只做一件事:**把 eBay 上的价格和数量改成按亚马逊最近一次观测
算出来的值**。不下架、不删除 —— 没货就把数量改成 0(官方规范:数量为 0 的 listing 是
「缺货」,不是结束),有货了再改回 5。

    读观测 → 算目标值(`decide`)→ 与登记簿里 eBay 最近一次确认收下的值比,只留不同的
    (`plan`)→ 一批最多 25 条发出去(`push`):先落流水、逐条读结果、成功才更新登记簿

几条规矩:
  · **读不到不是无货。** 观测过旧、没采到、最近一次采集没成功(被拦截、解析失败的快照
    也会落库,字段是空的)、或页面采到了却看不出有没有货 → 这条不动、点名;不许因为
    采集断了就把整个账号清零。清零要有正面证据。
  · 数量与价格各算各的:价格算不出来(运费没采到、定价表有缺口)→ 价格不动,数量照改。
  · 「货源能不能卖」只问 `ebay_source.stock_verdict`,与上架是同一个判据。
  · 提交只走批量改价改库存这一个接口(官方 bulkUpdatePriceQuantity)。失败的点名,
    **不换接口、不拆批、不当场重试**。
  · 这个接口设的是绝对值,所以没得到确认的那一项**不需要对账**:流水落定(被拒 →
    failed,结果不明 → unconfirmed),登记簿的值不动;下一轮对这一项不比差异、照目标值
    再发一次。被 eBay 明确拒绝的也照此办:一条请求里「商品总量」与「报价」是两处,
    可能只成了一处,登记簿里那个旧值未必还是 eBay 上的值。
"""

import logging
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from api.ebay import _client, inventory
from registry import db, ebay
from services import ebay_listings, ebay_pricing, ebay_source, ebay_submit

logger = logging.getLogger("services.ebay_sync")

REPRICE = "改价"
ZERO = "清零"
RESTOCK = "回补"
RESEND = "重发"                   # 值没变,但上次发出去没得到 eBay 确认
#: 展示的先后。提交的先后见 `_urgency`:凡是要把数量发成 0 的排最前。
KINDS = (ZERO, REPRICE, RESTOCK, RESEND)

SKIP_STALE = f"亚马逊数据超过 {ebay.OBSERVATION_MAX_AGE_HOURS} 小时没更新或没采过"
SKIP_NO_OFFER = "登记行没有 offer_id(没法点名要改哪个报价)"
WHY_REVOKED = "审核已否决"

_MIN_DELTA = Decimal(str(ebay.PRICE_MIN_DELTA))


@dataclass(frozen=True)
class Decision:
    """一条刊登这一轮怎么办。`qty` / `price` 是**这次要发**的值,None = 这一项不发。"""
    sku: str
    asin: str
    offer_id: str | None
    old_price: object = None          # 登记簿里 eBay 最近一次确认收下的价格
    old_qty: int | None = None        # 同上,数量
    qty: int | None = None
    price: str | None = None
    kinds: tuple = ()                 # 为什么发:改价 / 清零 / 回补 / 重发(可以不止一个)
    skip: str = ""                    # 整条不动的原因(观测过旧等);空 = 判过了
    why_zero: str = ""                # 目标数量是 0 的原因
    price_gap: str = ""               # 该在售、价格却算不出来的原因(价格没动)

    @property
    def sends(self) -> bool:
        return self.qty is not None or self.price is not None

    def text(self) -> str:
        """给人看的一句:哪条、哪一项从多少改到多少。"""
        parts = []
        if self.price is not None:
            old = "" if self.old_price is None else f"{float(self.old_price):.2f}"
            parts.append(f"价 {old or '?'} → {self.price}")
        if self.qty is not None:
            old = "?" if self.old_qty is None else str(self.old_qty)
            parts.append(f"数量 {old} → {self.qty}" + (f"({self.why_zero})" if self.why_zero else ""))
        return f"{self.asin}({self.sku}):" + ";".join(parts)


def _price_differs(have, want: str) -> bool:
    """登记簿里的价格与目标价是否差到要发(差不足 1 分不发;登记簿里没有值算要发)。"""
    if have is None:
        return True
    try:
        return abs(Decimal(str(have)) - Decimal(want)) >= _MIN_DELTA
    except InvalidOperation:
        return True


def decide(row: dict, o, bands: list | None) -> Decision:
    """输入:`ebay_listings.syncable` 的一行 + 它的观测(`ebay_source.Observation`)+ 账号的
    定价区间 → 输出:Decision。纯判断,不读不写。

    顺序:
      1. 审核已否决 → 数量 0(读的是产品主档,与采集新不新无关);
      2. 否则观测过旧或没采到 → 整条不动(`skip`);
      3. 数量:货源能卖 → 5,不能卖 → 0;**这次没读出来**(采集没成功、库存未知)→
         整条不动(`skip`),不清零;
      4. 价格:观测新鲜才重算;算不出来就不动价格。
    然后逐项与登记簿比:不同才发;相同、但上次发出去没得到确认的,也发。
    """
    base = dict(sku=row["sku"], asin=row["asin"], offer_id=row.get("offer_id"),
                old_price=row.get("sent_price"), old_qty=row.get("sent_qty"))
    revoked = o is not None and o.audit_status == ebay.AUDIT_REJECTED
    fresh = o is not None and o.scraped_at is not None and bool(o.fresh)
    if not fresh and not revoked:
        return Decision(**base, skip=SKIP_STALE)
    if not row.get("offer_id"):
        return Decision(**base, skip=SKIP_NO_OFFER)

    if revoked:
        want_qty, why_zero = 0, WHY_REVOKED
    else:
        verdict, why = ebay_source.stock_verdict(o)
        if verdict is None:
            return Decision(**base, skip=why)       # 没读出来:不是无货,不动
        want_qty, why_zero = (ebay.LISTING_QTY, "") if verdict else (0, why)

    want_price, price_gap = None, ""
    if fresh:
        want_price, why = ebay_pricing.price_for(bands, o.price, o.shipping)
        if want_price is None and want_qty > 0:
            price_gap = why                 # 缺货的品价格采不到是常态,只点名该在售的

    qty = price = None
    kinds: list[str] = []
    resend = False
    if row.get("sent_qty") != want_qty:
        qty = want_qty
        kinds.append(ZERO if want_qty == 0 else RESTOCK)
    elif row.get("qty_unconfirmed"):
        qty, resend = want_qty, True
    if want_price is not None:
        if _price_differs(row.get("sent_price"), want_price):
            price = want_price
            kinds.append(REPRICE)
        elif row.get("price_unconfirmed"):
            price, resend = want_price, True
    if resend:
        kinds.append(RESEND)
    return Decision(**base, qty=qty, price=price, kinds=tuple(k for k in KINDS if k in kinds),
                    why_zero=why_zero if qty == 0 else "", price_gap=price_gap)


def _urgency(d: Decision) -> int:
    """提交的先后(小的先发)。**凡是要把数量发成 0 的排最前**,不管它算「清零」还是
    「重发」:上次回补没得到确认、其实到了,这一轮货源又没货了 —— 目标 0 与登记簿相同,
    归在「重发」里,但 eBay 上正挂着卖不了的货,不能排到 limit 之外去。"""
    return 0 if d.qty == 0 else 1 + KINDS.index(d.kinds[0])


def plan(rows: list[dict], observations: dict, bands: list | None,
         limit: int | None = None) -> dict:
    """输入:`syncable` 的行 + {asin: 观测} + 定价区间(+ 本轮最多发几条)→ 输出:
    {send: [要发的 Decision,数量发 0 的最先,然后 改价 → 回补 → 重发],
     idle: 不用动的条数, skipped: [整条不动的 Decision], price_gaps: [该在售却算不出价的],
     capped: [到了每日修订上限没发的], beyond: 超出 limit 没轮到的条数,
     in_flight: 有未落定调用、没碰的条数}。
    """
    out = {"send": [], "idle": 0, "skipped": [], "price_gaps": [], "capped": [], "beyond": 0,
           "in_flight": 0}
    for row in rows:
        if row.get("in_flight"):
            out["in_flight"] += 1
            continue
        d = decide(row, observations.get(row["asin"]), bands)
        if d.skip:
            out["skipped"].append(d)
            continue
        if d.price_gap:
            out["price_gaps"].append(d)
        if not d.sends:
            out["idle"] += 1
        elif int(row.get("revisions") or 0) >= ebay.REVISE_PER_DAY_CAP:
            out["capped"].append(d)
        else:
            out["send"].append(d)
    out["send"].sort(key=_urgency)                 # 稳定排序:同一档保持发布先后
    if limit is not None and len(out["send"]) > limit:
        out["beyond"] = len(out["send"]) - limit
        out["send"] = out["send"][:limit]
    return out


def request_of(d: Decision, marketplace: str) -> dict:
    """输入:Decision + 站点 → 输出:bulkUpdatePriceQuantity 的 `requests` 里的一项(PriceQuantity)。

    字段照官方规范:改数量时「商品总量」(shipToLocationAvailability.quantity)与「报价
    数量」(offers[].availableQuantity)**两处都设** —— 规范写明 listing 上的数量取两者
    较小值,只改一处,回补时会被另一处卡在 0。只改价时不带数量。金额是字符串。
    """
    offer: dict = {"offerId": d.offer_id}
    request: dict = {"sku": d.sku, "offers": [offer]}
    if d.qty is not None:
        request["shipToLocationAvailability"] = {"quantity": int(d.qty)}
        offer["availableQuantity"] = int(d.qty)
    if d.price is not None:
        offer["price"] = {"value": str(d.price), "currency": ebay.CURRENCY[marketplace]}
    return request


def _target(d: Decision) -> dict:
    """流水里记的「这次要送达的值」。**只写这次发了的项**:`syncable` 靠键在不在判断
    这次调用带没带价格 / 数量。"""
    target: dict = {"offer_id": d.offer_id}
    if d.price is not None:
        target["price"] = str(d.price)
    if d.qty is not None:
        target["qty"] = int(d.qty)
    return target


def _settle_all(ids: list[int], status: str, *, settled_by: str, basis: str,
                http_status: int | None = None, error_ids: list[str] | None = None,
                raw=None) -> None:
    with db.pg_conn() as conn:
        for call_id in ids:
            ebay_listings.call_settle(conn, call_id, status, settled_by=settled_by,
                                      close_basis=basis[:500], http_status=http_status,
                                      error_ids=error_ids, raw=raw)


def _verdict(d: Decision, rows: list[dict]) -> tuple[str, str, dict]:
    """输入:一条 Decision + 响应里的逐条结果 → 输出:(流水状态, 给人看的说明, call_settle 的补充列)。

    响应的一项里有 statusCode、offerId、sku(官方规范 PriceQuantityResponse;只改商品
    总量时没有 offerId)。属于这一条的结果按 offerId 或 sku 认;规范写明「完全成功时
    statusCode 是 200」,所以**每一项都是 200**,而且其中**至少有一项点名了这个报价**
    (带 offerId),才算 eBay 确认收下 —— 我们每条请求改的都是报价上的价格或数量,只有
    一项「商品总量已更新」的结果说明不了报价改没改。找不到这一条、或只有商品一级的
    结果 → 未确认(不是成功,也不是被拒)。
    """
    mine = [r for r in rows
            if (r.get("offerId") is not None and str(r.get("offerId")) == str(d.offer_id))
            or (r.get("sku") is not None and str(r.get("sku")) == d.sku)]
    if not mine:
        return ebay.CALL_UNCONFIRMED, "eBay 的响应里没有这一条的结果", {}
    bad = [r for r in mine if str(r.get("statusCode")) != "200"]
    if not bad:
        if not any(r.get("offerId") is not None and str(r.get("offerId")) == str(d.offer_id)
                   for r in mine):
            return ebay.CALL_UNCONFIRMED, "eBay 的响应里只有商品一级的结果,没有这个报价的", \
                {"raw": mine}
        return ebay.CALL_SUCCESS, "", {"http_status": 200, "raw": mine}
    errors = [e for r in bad for e in (r.get("errors") or []) if isinstance(e, dict)]
    ids = [str(e.get("errorId")) for e in errors if e.get("errorId") is not None]
    first = errors[0] if errors else {}
    words = str(first.get("longMessage") or first.get("message") or "").strip()
    code = str(bad[0].get("statusCode"))
    text = (f"被 eBay 拒绝(状态 {code}" + (f",错误码 {'、'.join(ids)}" if ids else "") + ")"
            + (f":{words}" if words else ""))[:300]
    return ebay.CALL_FAILED, text, {"http_status": int(code) if code.isdigit() else None,
                                    "error_ids": ids, "raw": mine}


def _push_batch(account: dict, batch: list[Decision], out: dict, workflow: str) -> bool:
    """发一批。输出:这一批有没有拿到逐条结果(没拿到 = 整批没成)。账号级问题抛 AccountStop。"""
    ids = ebay_listings.calls_begin(account, [(d.sku, _target(d)) for d in batch],
                                    ebay.STEP_PRICE_QTY, workflow=workflow,
                                    batch_id=uuid.uuid4().hex)
    if ebay_listings.call_started(ids) != len(ids):
        # 有流水在发出前被别的进程落定成了「没发出」(另一个工作流正在收口):账上写着没发出,
        # 就真的不发。整批作罢,同批其余的也记成没发出。
        _settle_all(ids, ebay.CALL_FAILED, settled_by="not_sent",
                    basis="同批有流水在请求发出前已被别处落定,这一批没有发")
        out["failed"] += [(d, "这一批没有发(流水在发出前被别处落定),下一轮再发") for d in batch]
        return False
    requests = [request_of(d, account["marketplace"]) for d in batch]
    try:
        rows = inventory.bulk_update_price_quantity(account, requests)
    except Exception as err:                            # noqa: BLE001 逐类处置,归类同上架
        kind = ebay_submit.classify(err)
        # 先把这一批写进结果、再落账:落账那一下若失败(数据库出错),这一批也不许从摘要里
        # 消失 —— 它已经到过 eBay 了,不是「没发出去」。
        if kind == "unknown":
            logger.warning("eBay 改价改库存一批 %d 条结果不明:%s", len(batch), err)
            out["unconfirmed"] += [(d, "整批结果不明") for d in batch]
            _settle_all(ids, ebay.CALL_UNCONFIRMED, settled_by="no_response",
                        basis=f"发出后没拿到可读的响应:{err}")
            return False
        http, error_ids = getattr(err, "status", None), getattr(err, "error_ids", None)
        # 连不上、或被本仓自己的配额计数拦下:请求没出去,不算发出过(不占修订次数)。
        unsent = kind == "not_sent" or isinstance(err, _client.EbayQuotaError)
        if not unsent:
            # 到了 eBay、被它整批挡回来的(限流、授权失效、账号级错误码):这一批算试过了,
            # 要出现在结果里 —— 它们已经记进修订次数,下一轮也会照目标值再发。
            out["failed"] += [(d, f"整批被 eBay 拒绝:{err}"[:300]) for d in batch]
        _settle_all(ids, ebay.CALL_FAILED, settled_by="not_sent" if unsent else "response",
                    basis=str(err), http_status=http, error_ids=error_ids)
        if kind in ("not_sent", "account"):
            raise ebay_submit.AccountStop(str(err)[:300]) from err
        return False

    # 落定与记登记簿在一个事务里;**提交成功之后**才把结果交出去 —— 中途数据库出错会
    # 整批回滚,此前几条若已经报成「确认」,摘要就在说假话。
    ok, failed, unconfirmed = [], [], []
    try:
        with db.pg_conn() as conn:
            for d, call_id in zip(batch, ids):
                status, why, cols = _verdict(d, rows)
                settled = ebay_listings.call_settle(
                    conn, call_id, status, close_basis=why or "eBay 确认收下",
                    settled_by="no_response" if status == ebay.CALL_UNCONFIRMED else "response",
                    **cols)
                if status == ebay.CALL_UNCONFIRMED:
                    unconfirmed.append((d, why))
                elif status == ebay.CALL_FAILED:
                    failed.append((d, why))
                elif not settled:
                    # 流水被别处抢先落定了(对账把它记成了未确认):不改判、不记登记簿,下一轮再发。
                    unconfirmed.append((d, "eBay 已确认,但流水已被别处落定,没有记账"))
                elif ebay_listings.confirm_sent(conn, d.sku, price=d.price, qty=d.qty):
                    ok.append(d)
                else:
                    failed.append((d, "eBay 已确认,但登记行已不是已发布状态,没有记账"))
    except Exception:
        # 账没落上:流水还停在「发出去了、没落定」,下一轮开头会收口成未确认、照目标值再发。
        out["unconfirmed"] += [(d, "eBay 的结果没能记账(数据库出错),下一轮照目标值再发")
                               for d in batch]
        raise
    out["ok"] += ok
    out["failed"] += failed
    out["unconfirmed"] += unconfirmed
    return True


def push(account: dict, decisions: list[Decision], out: dict, *, workflow: str,
         batch_size: int = ebay.BULK_MAX) -> None:
    """输入:账号 dict + 要发的 Decision + 结果容器 → 输出:无(结果累加进 `out`)。

    `out` = {ok: [Decision], failed: [(Decision, 原因)], unconfirmed: [(Decision, 原因)]}。
    用容器而不是返回值:账号级中止(AccountStop)时,前面几批的结果不能丢。

    每批:落流水(整批一个事务)→ 记「请求发出」→ 调接口 → 逐条落定;eBay 确认的才更新
    登记簿。连续 `UNKNOWN_STREAK_STOP` 批整批没成(结果不明或整批被拒)就停掉这个账号:
    出口或 eBay 有问题时接着发,只是白白往修订次数里记账。
    """
    if not 1 <= batch_size <= ebay.BULK_MAX:
        raise ValueError(f"一批 1~{ebay.BULK_MAX} 条,给的是 {batch_size}")
    streak = 0
    for start in range(0, len(decisions), batch_size):
        got = _push_batch(account, decisions[start:start + batch_size], out, workflow)
        streak = 0 if got else streak + 1
        if streak >= ebay.UNKNOWN_STREAK_STOP and start + batch_size < len(decisions):
            raise ebay_submit.AccountStop(
                f"连续 {streak} 批改价改库存整批没成,先停下(看上面的原因;若是整批被拒,"
                "可以用 -p batch=1 一条一条发,看是哪条的问题)")
