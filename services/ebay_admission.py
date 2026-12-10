"""eBay 上架的准入(设计 docs/ebay_design.md §6.1)。

上什么由「eBay 上架表」点名(所有者 2026-12-10:不由程序自动选品)。本模块只回答
「表上点名的这个产品,这个账号现在能不能上」,能上的备好内容与价格,不能上的给出
原因。**清单只定范围,不免任何闸。**

闸的顺序是先便宜后贵:先查库里的东西(产品在不在库、审核过没过、类目映射、
品牌归属),再读货源数据(观测新不新、货源能不能卖、是不是定制品、价格算不算
得出),最后才是要花钱的那一步(让 LLM 找类目属性)。
"""

import logging

from registry import ebay
from services import (amz_source, brand_key, ebay_catmap, ebay_conform, ebay_listings,
                      ebay_pricing, ebay_source, ebay_taxonomy)

logger = logging.getLogger("services.ebay_admission")

PENDING_LLM = "类目属性待生成(空跑不调 LLM)"
_CHUNK = 50


def _chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _prepare(conn, account: dict, bands: list | None, o, product: dict | None,
             category_id: str, rules_cache: dict, cache_only: bool):
    """输入:一个产品的观测 + 产品数据 + 类目 → 输出:(内容, 价格, "") 或 (None, None, 做不成的原因)。

    新上架与续跑上一轮没走完的行共用这一份:两处各写一遍,闸就会一处严一处松。
    顺序是先便宜后贵,要花钱的 LLM 放在最后。
    """
    env, marketplace = account["env"], account["marketplace"]
    if product is None:
        return None, None, "产品库里没有这个产品的可用数据(没采集过或没有标题)"
    if o is None or o.scraped_at is None or not o.fresh:
        return None, None, f"亚马逊数据超过 {ebay.OBSERVATION_MAX_AGE_HOURS} 小时没更新或没采过"
    ok, why = ebay_source.sellable(o)
    if not ok:
        return None, None, why
    if product.get("is_custom"):
        return None, None, "定制品"
    price, why = ebay_pricing.price_for(bands, product.get("price"), product.get("shipping"))
    if price is None:
        return None, None, why
    if category_id not in rules_cache:
        rules_cache[category_id] = ebay_taxonomy.aspects_of(env, marketplace, category_id)
    meta = rules_cache[category_id]
    if meta is None:
        return None, None, f"类目 {category_id} 的属性没同步(先跑 ebay_taxonomy_sync -p categories=)"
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
    用占位时定下的那个(登记行里的),不重新查映射;其余的闸与新上架时一条不少。
    """
    asin = listing["asin"]
    o = ebay_source.observations([asin]).get(asin)
    product = amz_source.fetch_products([asin]).get(asin)
    if not listing.get("category_id"):
        return None, None, "登记行没有类目"
    return _prepare(conn, account, bands, o, product, str(listing["category_id"]), {}, cache_only)


def _admit_one(conn, account: dict, bands, asin: str, o, product, verdicts: dict,
               bkey, owners: dict, rules_cache: dict, signatures: set, cache_only: bool):
    """一个点名的产品过全部闸。输出:(备好的候选, "") 或 (None, 不能上的原因)。"""
    env, name = account["env"], account["name"]
    if product is None:
        return None, "产品库里没有这个产品的可用数据(没采集过或没有标题)"
    if o is None or o.audit_status != ebay.AUDIT_APPROVED:
        state = (o.audit_status if o else None) or "还没审核"
        return None, f"审核没通过(审核状态:{state})"
    if not o.browse_node_id:
        return None, "产品没有亚马逊类目节点"
    verdict, category_id = verdicts[o.browse_node_id]
    if verdict != ebay.CATMAP_OK:
        return None, f"类目{verdict}(亚马逊节点 {o.browse_node_id})"
    if bkey and owners.get(bkey, name) != name:
        return None, f"品牌「{bkey}」已归 eBay 账号 {owners[bkey]}"
    content, price, why = _prepare(conn, account, bands, o, product, category_id,
                                   rules_cache, cache_only)
    if content is None:
        return None, why
    sig = content["signature"]
    if sig in signatures or ebay_listings.signature_holders(conn, env, name, [sig]):
        return None, "发出去的内容与本账号已有的刊登相同"
    signatures.add(sig)
    return {"asin": asin, "brand_key": bkey, "category_id": category_id,
            "content": content, "price": price}, ""


def admit(conn, account: dict, bands: list | None, asins: list[str], *, want: int,
          cache_only: bool = False) -> dict:
    """输入:连接 + 账号 dict + 定价区间 + 点名的 ASIN(按表上的先后)+ 最多要几条 → 输出:
    {ready: [{asin, brand_key, category_id, content, price}],
     reasons: {asin: 不能上的原因}, untouched: [没轮到的 ASIN],
     unsynced_categories: [属性没同步的类目]}。

    按给的先后逐条过闸,备够 `want` 条就停,后面的原样放进 `untouched`(没轮到不是
    不能上,不给原因)。产品是否已被占由调用方先查登记簿,这里不重复查。
    `cache_only=True`(空跑)时不新调 LLM:缓存里有就照常校验,没有就记
    「类目属性待生成」。
    """
    env, marketplace = account["env"], account["marketplace"]
    out = {"ready": [], "reasons": {}, "untouched": [], "unsynced_categories": []}
    todo = list(dict.fromkeys(a for a in asins if a))
    rules_cache: dict[str, list | None] = {}
    signatures: set[str] = set()
    done = 0                                    # todo 里已经判过的条数
    while done < len(todo) and len(out["ready"]) < want:
        chunk = todo[done:done + _CHUNK]
        obs = ebay_source.observations(chunk)
        products = amz_source.fetch_products(chunk)
        nodes = [o.browse_node_id for o in obs.values() if o.browse_node_id]
        verdicts = ebay_catmap.category_verdicts(env, marketplace, nodes) if nodes else {}
        keys = {a: brand_key.brand_key(products[a].get("brand"), products[a].get("manufacturer"))
                for a in chunk if a in products}
        owners = ebay_listings.brand_owners(conn, env, [k for k in keys.values() if k])
        for asin in chunk:
            if len(out["ready"]) >= want:
                break
            done += 1
            ready, why = _admit_one(conn, account, bands, asin, obs.get(asin), products.get(asin),
                                    verdicts, keys.get(asin), owners, rules_cache, signatures,
                                    cache_only)
            if ready is None:
                out["reasons"][asin] = why
            else:
                out["ready"].append(ready)
    out["untouched"] = todo[done:]
    out["unsynced_categories"] = sorted(c for c, meta in rules_cache.items() if meta is None)
    return out
