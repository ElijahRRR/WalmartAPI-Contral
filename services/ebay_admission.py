"""eBay 上架的选品与准入(设计 docs/ebay_design.md §6.1)。

从沃尔玛侧的候选池出发(调用,不改),逐道闸筛出「这个账号现在能上的」产品,并
为每条准备好内容与价格。每道闸挡下的都计数、留样例,供摘要点名。

闸的顺序是先便宜后贵:先查库里的东西(类目映射、占用、品牌归属),再读货源
数据(观测新不新、是不是二手货源、是不是定制品、价格算不算得出),最后才是
要花钱的那一步(让 LLM 找类目属性)。
"""

import logging
from collections import Counter

from registry import ebay
from services import (alloc_survey, amz_source, brand_key, ebay_catmap, ebay_conform,
                      ebay_listings, ebay_pricing, ebay_source, ebay_taxonomy,
                      maintenance_intents, product_pool)

logger = logging.getLogger("services.ebay_admission")

_EXAMPLES = 5        # 每种原因留几个样例 ASIN
PENDING_LLM = "类目属性待生成(空跑不调 LLM)"


class _Tally:
    """按原因计数并留样例。"""

    def __init__(self):
        self.counts: Counter = Counter()
        self.examples: dict[str, list[str]] = {}

    def add(self, reason: str, asin: str) -> None:
        self.counts[reason] += 1
        bucket = self.examples.setdefault(reason, [])
        if len(bucket) < _EXAMPLES:
            bucket.append(asin)


def _held_reason(holder: tuple[str, str], account: str) -> str:
    """输入:(占着的账号, 状态) + 本账号 → 输出:未上原因。被拒过的单独点名(它不会自己再上)。"""
    who, status = holder
    if status == ebay.LISTING_REJECTED:
        return "被 eBay 拒过(不再自动上)"
    return "本账号已占位或已上架" if who == account else "已被别的 eBay 账号占着"


def _chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _prepare(conn, account: dict, bands: list | None, o, product: dict | None,
             category_id: str, rules_cache: dict, cache_only: bool):
    """输入:一个候选的观测 + 产品数据 + 类目 → 输出:(内容, 价格, "") 或 (None, None, 做不成的原因)。

    选新品与续跑上一轮没走完的行共用这一份:两处各写一遍,闸就会一处严一处松。
    顺序是先便宜后贵,要花钱的 LLM 放在最后。
    """
    env, marketplace = account["env"], account["marketplace"]
    if product is None:
        return None, None, "产品中心没有可用的产品数据"
    if o is None or o.scraped_at is None or not o.fresh:
        return None, None, f"亚马逊观测超过 {ebay.OBSERVATION_MAX_AGE_HOURS} 小时或没有"
    if maintenance_intents.used_offer(o.offer_condition):
        return None, None, "货源是二手/翻新(上架一律按全新发)"
    if product.get("is_custom"):
        return None, None, "定制品"
    price, why = ebay_pricing.price_for(bands, product.get("price"), product.get("shipping"))
    if price is None:
        return None, None, why
    if category_id not in rules_cache:
        rules_cache[category_id] = ebay_taxonomy.aspects_of(env, marketplace, category_id)
    meta = rules_cache[category_id]
    if meta is None:
        return None, None, "类目属性没同步(先跑 ebay_taxonomy_sync -p categories=)"
    rules, _unknown = ebay_conform.aspect_rules(meta)
    try:
        llm_aspects = ebay_conform.ask_aspects(conn, product, rules, cache_only=cache_only)
    except Exception as e:                              # noqa: BLE001 单条隔离
        logger.warning("eBay 类目属性 LLM 调用失败 %s:%s", product.get("asin"), e)
        return None, None, f"LLM 调用失败:{type(e).__name__}"
    if llm_aspects is None:
        return None, None, PENDING_LLM
    try:
        return ebay_conform.build_content(product, meta, llm_aspects, marketplace), price, ""
    except ebay_conform.Refused as e:
        return None, None, e.reason


def prepare_listed(conn, account: dict, bands: list | None, listing: dict, *,
                   cache_only: bool = False):
    """输入:连接 + 账号 dict + 定价区间 + 已占位的登记行 → 输出:同 `_prepare`。

    给续跑用:上一轮占了位、还没建完报价的行,这一轮要重新备一份内容与价格。类目
    用占位时定下的那个(登记行里的),不重新查映射;其余的闸与选新品时一条不少。
    """
    asin = listing["asin"]
    o = ebay_source.observations([asin]).get(asin)
    product = amz_source.fetch_products([asin]).get(asin)
    if not listing.get("category_id"):
        return None, None, "登记行没有类目"
    return _prepare(conn, account, bands, o, product, str(listing["category_id"]), {}, cache_only)


def select(conn, account: dict, bands: list | None, *, want: int,
           cache_only: bool = False) -> dict:
    """输入:连接 + 账号 dict + 该账号的定价区间 + 要选几条 → 输出:
    {ready: [{asin, brand_key, category_id, content, price}], skipped: 计数,
     examples: {原因: [样例 ASIN]}, pool: 候选池大小, gated: 候选池硬闸计数,
     unsynced_categories: [属性没同步的类目]}。

    **分数只管排序,不设淘汰线**:eBay 上的品都没有 eBay 销量,照搬沃尔玛的分数线
    会把整池否决。`cache_only=True`(空跑)时不新调 LLM:缓存里有就照常校验,
    没有就记「类目属性待生成」。
    """
    env, name, marketplace = account["env"], account["name"], account["marketplace"]
    tally = _Tally()
    out = {"ready": [], "pool": 0, "gated": {}, "unsynced_categories": []}
    if want <= 0:
        out.update(skipped=tally.counts, examples=tally.examples)
        return out

    data = product_pool.load(conn, alloc_survey.sales_window())
    scored, gated = product_pool.score_all(data)
    scored.sort(key=lambda r: (-(r.get("score") or 0), r["asin"]))
    out["pool"], out["gated"] = len(scored), dict(gated)
    asins = [r["asin"] for r in scored]
    by_asin = {r["asin"]: r for r in scored}

    # ── 第一段:只查库的闸 ──
    held = ebay_listings.holders(conn, env, asins)
    cheap = []
    for chunk in _chunks(asins, 2000):
        obs = ebay_source.observations(chunk)
        nodes = [o.browse_node_id for o in obs.values() if o.browse_node_id]
        verdicts = ebay_catmap.category_verdicts(env, marketplace, nodes) if nodes else {}
        keys = {a: brand_key.brand_key(by_asin[a].get("brand"), by_asin[a].get("manufacturer"))
                for a in chunk}
        owners = ebay_listings.brand_owners(conn, env, [k for k in keys.values() if k])
        for asin in chunk:
            o = obs.get(asin)
            if asin in held:
                tally.add(_held_reason(held[asin], name), asin)
            elif o is None or not o.browse_node_id:
                tally.add("产品没有亚马逊类目节点", asin)
            elif verdicts[o.browse_node_id][0] != ebay.CATMAP_OK:
                tally.add("类目" + verdicts[o.browse_node_id][0], asin)
            elif keys[asin] and owners.get(keys[asin], name) != name:
                tally.add("品牌已归别的 eBay 账号", asin)
            else:
                cheap.append((asin, o, verdicts[o.browse_node_id][1], keys[asin]))
        if len(cheap) >= want * ebay.ADMISSION_OVERSAMPLE:
            break

    # ── 第二段:读货源数据、算价、生成内容 ──
    rules_cache: dict[str, list | None] = {}
    signatures: set[str] = set()
    for chunk in _chunks(cheap, 50):
        if len(out["ready"]) >= want:
            break
        products = amz_source.fetch_products([c[0] for c in chunk])
        for asin, o, category_id, bkey in chunk:
            if len(out["ready"]) >= want:
                break
            content, price, why = _prepare(conn, account, bands, o, products.get(asin),
                                           category_id, rules_cache, cache_only)
            if content is None:
                tally.add(why, asin)
                continue
            sig = content["signature"]
            if sig in signatures or \
                    ebay_listings.signature_holders(conn, env, name, [sig]):
                tally.add("发出去的内容与本账号已有的刊登相同", asin)
                continue
            signatures.add(sig)
            out["ready"].append({"asin": asin, "brand_key": bkey, "category_id": category_id,
                                 "content": content, "price": price})
    out["unsynced_categories"] = sorted(c for c, meta in rules_cache.items() if meta is None)
    out.update(skipped=tally.counts, examples=tally.examples)
    return out
