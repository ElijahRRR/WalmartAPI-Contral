"""上架载荷的构造与收口(设计 docs/ebay_design.md §6.6)。

把产品数据变成 eBay 要的两份请求体(商品、报价),并在发出之前把住几道关。
请求体的字段名、必填项、长度上限都照官方规范原件(refdata/specs/ebay/)写,
出处标在 registry/ebay.py 的常量上。

几条收口规则:
  · **属性只留类目认识的**,必填缺了就不上;限定取值的属性,值必须在允许集里;
    值一律是字符串,比较和去重**不转数字**(尺码 00 与 0 是两个尺码)。
  · **必填在最终要发出的那份属性上判**:前面的归一化会删值、改值。
  · **永不拿占位值充数**:填不出就不上。
  · **另一平台的标识符在出参处丢掉**(ASIN、亚马逊字样):靠这里丢弃并计数,
    不靠「提示词里写了别填」。
  · 标题与描述用亚马逊原文,只去品牌词、截长度;品牌项填 Unbranded(所有者 E4)。
"""

import hashlib
import json
import logging
import re

from api import llm
from registry import ebay
from services import llm_cache
from services.mp_mapper import FORCE_BRAND, clamp, scrub_brand, sort_images

logger = logging.getLogger("services.ebay_conform")

#: ASIN 的形态(B0 + 8 位字母数字)与亚马逊字样。出现在任何发往 eBay 的文本里都要去掉。
_ASIN_RE = re.compile(r"\bB0[0-9A-Z]{8}\b")
_AMAZON_RE = re.compile(r"(?i)\bamazon(?:\.com)?(?:'s)?\b")
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")

BRAND_ASPECT = "Brand"
MPN_ASPECT = "MPN"


class Refused(Exception):
    """这条产品现在做不成合格的载荷。`reason` 是给摘要点名用的一句话。"""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


# ── 文本 ─────────────────────────────────────────────────────────────

def scrub_foreign(text: str) -> tuple[str, int]:
    """输入:文本 → 输出:(去掉 ASIN 与亚马逊字样后的文本, 去掉了几处)。"""
    text, n1 = _ASIN_RE.subn("", str(text or ""))
    text, n2 = _AMAZON_RE.subn("", text)
    return _SPACE_RE.sub(" ", text).strip(), n1 + n2


def _plain(text) -> str:
    return _SPACE_RE.sub(" ", _TAG_RE.sub(" ", str(text or ""))).strip()


def build_text(product: dict) -> dict:
    """输入:产品数据(amz_source 契约)→ 输出:{title, description, image_urls, scrubbed}。

    标题、描述取亚马逊原文,去品牌词、去另一平台标识、截到官方上限。图片保持原序,
    **只要 https**(官方规范:URLs must use the "HTTPS" protocol),最多 24 张。
    做不成(没标题、没有 https 图片)抛 Refused。
    """
    attrs = product.get("attrs") or {}
    brands = [b for b in (product.get("brand"), attrs.get("brand"), attrs.get("manufacturer")) if b]

    title, scrubbed = scrub_foreign(scrub_brand(_plain(product.get("title")), brands))
    title = clamp(title, ebay.TITLE_MAX).strip()
    if not title:
        raise Refused("没有可用的标题")

    bullets = attrs.get("bullet_points") or []
    if isinstance(bullets, str):
        bullets = [b for b in bullets.split("\n")]
    parts = [_plain(b) for b in bullets if isinstance(b, str)]
    parts.append(_plain(attrs.get("description") or attrs.get("long_description")
                        or attrs.get("product_description")))
    lines = []
    for part in parts:                      # 逐条清理,条与条之间保留换行
        if not part:
            continue
        line, n = scrub_foreign(scrub_brand(part, brands))
        scrubbed += n
        if line:
            lines.append(line)
    description = "\n".join(lines)
    # 官方规范:商品描述与报价描述都没有时发布会失败。亚马逊没给卖点与描述的,用标题。
    description = clamp(description or title, ebay.DESCRIPTION_MAX).strip()

    images = [u for u in sort_images(product.get("images") or [])
              if u.lower().startswith("https://")][:ebay.IMAGES_MAX]
    if not images:
        raise Refused("没有 https 的图片")
    return {"title": title, "description": description, "image_urls": images,
            "scrubbed": scrubbed}


# ── 类目属性 ─────────────────────────────────────────────────────────

def aspect_rules(aspects_meta: list[dict]) -> tuple[dict, list[str]]:
    """输入:类目属性数组(eBay 响应原样)→ 输出:({属性名: 规则}, 遇到的不认识的取值)。

    规则:{required, selection_only, multi, max_length, options, constraints}。
    `options` 是允许值的官方写法列表;`constraints` 是 {允许值: [(控制属性, [控制值])]},
    只有带依赖的值才出现。约束的枚举取值不认识时按最保守处理并记进第二个返回值。
    """
    rules, unknown = {}, []
    for aspect in aspects_meta or []:
        name = str(aspect.get("localizedAspectName") or "").strip()
        if not name:
            continue
        c = aspect.get("aspectConstraint") or {}
        mode, cardinality = c.get("aspectMode"), c.get("itemToAspectCardinality")
        if mode not in (ebay.ASPECT_MODE_FREE_TEXT, ebay.ASPECT_MODE_SELECTION_ONLY):
            unknown.append(f"{name}.aspectMode={mode!r}")
        if cardinality not in (ebay.ASPECT_CARDINALITY_MULTI, ebay.ASPECT_CARDINALITY_SINGLE):
            unknown.append(f"{name}.itemToAspectCardinality={cardinality!r}")
        options, constraints = [], {}
        for v in aspect.get("aspectValues") or []:
            value = str(v.get("localizedValue") or "").strip()
            if not value:
                continue
            options.append(value)
            deps = [(str(d.get("applicableForLocalizedAspectName") or ""),
                     [str(x) for x in d.get("applicableForLocalizedAspectValues") or []])
                    for d in v.get("valueConstraints") or []]
            if deps:
                constraints[value] = deps
        max_length = c.get("aspectMaxLength")
        rules[name] = {
            "required": c.get("aspectRequired") is True,
            # 只有明确是「自由填写」才放开;其余(含不认识的)都只许从给定值里选。
            "selection_only": mode != ebay.ASPECT_MODE_FREE_TEXT,
            # 只有明确是「可多值」才放开。
            "multi": cardinality == ebay.ASPECT_CARDINALITY_MULTI,
            "max_length": max_length if isinstance(max_length, int) and max_length > 0 else None,
            "options": options, "constraints": constraints,
        }
    return rules, unknown


def _as_values(raw) -> list[str]:
    """LLM 或上游给的值 → 去空、去重、保序的字符串列表。**不做任何数字化。**"""
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    out = []
    for item in items:
        if isinstance(item, (dict, list, tuple)) or item is None or isinstance(item, bool):
            continue
        text = _SPACE_RE.sub(" ", str(item)).strip()
        if text and text not in out:
            out.append(text)
    return out


def conform_aspects(raw: dict, rules: dict, marketplace: str) -> dict:
    """输入:候选属性 {名: 值} + 类目规则 + 站点 → 输出:
    {aspects, dropped: [原因], missing: [缺的必填属性], foreign: 丢掉的另一平台标识数}。

    `aspects` 是最终要发出去的 {官方属性名: [值]}。`missing` 非空就不能上架。
    """
    by_lower = {name.lower(): name for name in rules}
    out: dict[str, list[str]] = {}
    dropped, foreign = [], 0

    for raw_name, raw_values in (raw or {}).items():
        name = by_lower.get(str(raw_name).strip().lower())
        if name is None:
            dropped.append(f"{raw_name}:类目没有这个属性")
            continue
        rule, values = rules[name], []
        option_by_lower = {o.lower(): o for o in rule["options"]}
        for value in _as_values(raw_values):
            if _ASIN_RE.search(value) or _AMAZON_RE.search(value):
                foreign += 1
                continue
            if rule["selection_only"]:
                official = option_by_lower.get(value.lower())
                if official is None:
                    dropped.append(f"{name}={value}:不在允许值里")
                    continue
                value = official
            elif value.lower() in option_by_lower:
                value = option_by_lower[value.lower()]          # 用官方写法
            if rule["max_length"] and len(value) > rule["max_length"]:
                dropped.append(f"{name}:值超过 {rule['max_length']} 个字符")
                continue
            if value not in values:
                values.append(value)
        if values:
            out[name] = values if rule["multi"] else values[:1]
            if rule["multi"]:
                out[name] = out[name][:ebay.ASPECT_VALUES_MAX]

    # 固定项:品牌一律 Unbranded(所有者 E4)。类目没有这个属性就不发。
    if BRAND_ASPECT in rules:
        rule = rules[BRAND_ASPECT]
        allowed = {o.lower(): o for o in rule["options"]}
        if not rule["selection_only"] or FORCE_BRAND.lower() in allowed:
            out[BRAND_ASPECT] = [allowed.get(FORCE_BRAND.lower(), FORCE_BRAND)]
        else:
            out.pop(BRAND_ASPECT, None)
            dropped.append(f"{BRAND_ASPECT}:允许值里没有 {FORCE_BRAND}")
    # MPN 必填而没有值:填官方的「不适用」文本(站点表里没有该站点就不填,让它缺)。
    if MPN_ASPECT in rules and rules[MPN_ASPECT]["required"] and MPN_ASPECT not in out:
        text = ebay.IDENTIFIER_UNAVAILABLE_TEXT.get(marketplace)
        if text and not rules[MPN_ASPECT]["selection_only"]:
            out[MPN_ASPECT] = [text]

    # 取值依赖:某个值只在控制属性取特定值时才可选。核不过的丢掉。
    for name in list(out):
        kept = []
        for value in out[name]:
            deps = rules[name]["constraints"].get(value)
            ok = True
            for control, control_values in deps or []:
                chosen = {v.lower() for v in out.get(by_lower.get(control.lower(), control), [])}
                if not chosen & {v.lower() for v in control_values}:
                    ok = False
            if ok:
                kept.append(value)
            else:
                dropped.append(f"{name}={value}:依赖的属性取值不符")
        if kept:
            out[name] = kept
        else:
            del out[name]

    # 必填最后判:在最终要发出的这份上判,不在中间结果上判。
    missing = [name for name, rule in rules.items() if rule["required"] and not out.get(name)]
    return {"aspects": out, "dropped": dropped, "missing": missing, "foreign": foreign}


# ── LLM:从产品数据里找出类目属性 ────────────────────────────────────

_SYSTEM = (
    "You fill in eBay item specifics for a product listing. "
    "Use ONLY facts explicitly stated in the product data; if the data does not state a value, "
    "leave that item specific out. Never guess, never invent, never use placeholder values. "
    "For an item specific with an \"options\" list and \"choose_from_options\": true, answer only "
    "with values copied exactly from its options. Do not output the Brand item specific. "
    "Never mention any marketplace name or any product ID from another marketplace. "
    "Answer with one JSON object: {\"<item specific name>\": [\"<value>\", ...]}."
)
_SKIP_ATTRS = {"images", "image", "variant", "variation_asins", "parent_asin", "asin", "url",
               "reviews", "review_count", "rating", "seller", "sold_by", "ships_from"}


def _prompt_aspects(rules: dict) -> list[dict]:
    names = [n for n, r in rules.items() if r["required"] and n != BRAND_ASPECT]
    names += [n for n, r in rules.items() if not r["required"] and n != BRAND_ASPECT]
    out = []
    for name in names[:ebay.ASPECTS_PROMPT_MAX]:
        rule = rules[name]
        item = {"name": name, "required": rule["required"], "multiple_values": rule["multi"]}
        if rule["options"]:
            item["options"] = rule["options"][:ebay.ASPECT_OPTIONS_PROMPT_MAX]
            item["choose_from_options"] = rule["selection_only"]
        out.append(item)
    return out


def _product_facts(product: dict) -> dict:
    attrs = product.get("attrs") or {}
    facts = {"title": product.get("title")}
    for key, value in attrs.items():
        if key in _SKIP_ATTRS or value in (None, "", [], {}):
            continue
        if isinstance(value, str):
            facts[key] = value[:1500]
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            facts[key] = value
        elif isinstance(value, list) and all(isinstance(x, (str, int, float)) for x in value):
            facts[key] = [str(x)[:500] for x in value[:12]]
        elif isinstance(value, dict):
            small = {str(k): str(v)[:200] for k, v in list(value.items())[:40]
                     if isinstance(v, (str, int, float))}
            if small:
                facts[key] = small
    return facts


def build_messages(product: dict, rules: dict) -> list[dict]:
    """输入:产品数据 + 类目规则 → 输出:给 LLM 的消息(同样的输入产出逐字相同的消息,缓存才能命中)。"""
    user = {"product": _product_facts(product), "item_specifics": _prompt_aspects(rules)}
    return [{"role": "system", "content": _SYSTEM},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False, sort_keys=True)}]


def ask_aspects(conn, product: dict, rules: dict, *, cache_only: bool = False) -> dict | None:
    """输入:连接(缓存用)+ 产品数据 + 类目规则 → 输出:LLM 给的 {属性名: 值};`cache_only` 且没命中回 None。

    同一份输入命中缓存就不再付费。类目没有除品牌以外的属性时不调 LLM,直接回空。
    LLM 的回答**只是候选**,必须再过 `conform_aspects`。
    """
    if not _prompt_aspects(rules):
        return {}
    messages = build_messages(product, rules)
    key = llm_cache.cache_key(messages, ebay.ASPECTS_LLM_TEMPERATURE, ebay.ASPECTS_LLM_MAX_TOKENS,
                              purpose=ebay.ASPECTS_LLM_PURPOSE)
    hit = llm_cache.get(conn, key)
    if hit is not None:
        return hit if isinstance(hit, dict) else {}
    if cache_only:
        return None
    answer = llm.chat_json(messages, temperature=ebay.ASPECTS_LLM_TEMPERATURE,
                           max_tokens=ebay.ASPECTS_LLM_MAX_TOKENS, purpose=ebay.ASPECTS_LLM_PURPOSE)
    llm_cache.put(conn, key, answer, purpose=ebay.ASPECTS_LLM_PURPOSE)
    return answer if isinstance(answer, dict) else {}


# ── 组装 ─────────────────────────────────────────────────────────────

def payload_signature(title: str, aspects: dict) -> str:
    """输入:标题 + 最终属性 → 输出:「发出去的这一份长什么样」的签名。

    同账号里两条签名相同 = 买家看到的是两条一样的刊登。比的是**发出去的值**,
    不是源数据;大小写与空白不算差别,值的顺序不算差别,**数字写法算差别**。
    """
    norm = {str(k).lower(): sorted(str(v).lower() for v in vs) for k, vs in aspects.items()}
    body = json.dumps([_SPACE_RE.sub(" ", title).strip().lower(), sorted(norm.items())],
                      ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:32]


def build_content(product: dict, aspects_meta: list[dict], llm_aspects: dict,
                  marketplace: str) -> dict:
    """输入:产品数据 + 类目属性数组 + LLM 给的候选属性 + 站点 → 输出:
    {title, description, image_urls, aspects, signature, notes};做不成抛 Refused。
    """
    text = build_text(product)
    rules, unknown = aspect_rules(aspects_meta)
    result = conform_aspects(llm_aspects, rules, marketplace)
    if result["missing"]:
        raise Refused("缺必填属性:" + "、".join(result["missing"]))
    notes = {"dropped": result["dropped"], "unknown_constraints": unknown,
             "foreign": result["foreign"] + text["scrubbed"]}
    return {"title": text["title"], "description": text["description"],
            "image_urls": text["image_urls"], "aspects": result["aspects"],
            "signature": payload_signature(text["title"], result["aspects"]), "notes": notes}


def item_body(content: dict, upc: str, quantity: int) -> dict:
    """输入:内容 + UPC + 数量 → 输出:createOrReplaceInventoryItem 的请求体(InventoryItem)。

    字段照官方规范:condition、availability.shipToLocationAvailability.quantity、
    product.{title, description, imageUrls, aspects, upc};`upc` 是字符串数组。
    """
    return {
        "availability": {"shipToLocationAvailability": {"quantity": int(quantity)}},
        "condition": ebay.CONDITION_NEW,
        "product": {
            "title": content["title"],
            "description": content["description"],
            "imageUrls": list(content["image_urls"]),
            "aspects": {k: list(v) for k, v in content["aspects"].items()},
            "upc": [str(upc)],
        },
    }


def account_gap(account_row: dict | None) -> str:
    """输入:账号户口(或 None)→ 输出:建报价还缺什么的一句话;不缺回空串。

    建报价必须带三份政策与发货仓位(官方规范「发布前必填」)。上架工作流在占位之前
    先用它拦一道:户口不齐就别占位,占了也发不出去。
    """
    missing = [label for label, key in (("付款政策", "payment_policy_id"),
                                        ("退货政策", "return_policy_id"),
                                        ("物流政策", "fulfillment_policy_id"),
                                        ("发货仓位", "merchant_location_key"))
               if not (account_row or {}).get(key)]
    return ("账号户口缺 " + "、".join(missing) + "(先跑 ebay_bootstrap_account)") if missing else ""


def offer_body(listing: dict, account_row: dict, price: str, quantity: int) -> dict:
    """输入:登记行 + 账号户口 + 价格 + 数量 → 输出:createOffer 的请求体(EbayOfferDetailsWithKeys)。

    官方规范里「发布前必填」的都在这里:类目、三份政策、仓位、价格(金额是字符串)、
    一口价的刊登时长 GTC。`includeCatalogProductDetails` 显式传 false:规范写明
    不传时缺省为 true,即套用 eBay 目录里按 UPC 匹配到的产品信息 —— 我们的 UPC
    不是商品真实的码,不能让它套用。
    缺政策或仓位抛 Refused:**只拒绝上架,绝不顺手去建**。
    """
    gap = account_gap(account_row)
    if gap:
        raise Refused(gap)
    if not listing.get("category_id"):
        raise Refused("登记行没有类目")
    marketplace = listing["marketplace_id"]
    return {
        "sku": listing["sku"],
        "marketplaceId": marketplace,
        "format": ebay.FORMAT_FIXED_PRICE,
        "availableQuantity": int(quantity),
        "categoryId": str(listing["category_id"]),
        "listingDuration": ebay.DURATION_GTC,
        "includeCatalogProductDetails": False,
        "listingPolicies": {
            "fulfillmentPolicyId": account_row["fulfillment_policy_id"],
            "paymentPolicyId": account_row["payment_policy_id"],
            "returnPolicyId": account_row["return_policy_id"],
        },
        "merchantLocationKey": account_row["merchant_location_key"],
        "pricingSummary": {"price": {"value": str(price), "currency": ebay.CURRENCY[marketplace]}},
    }


def catalog_overwrites(sent: dict, got: dict) -> list[str]:
    """输入:发出去的商品请求体 + 建完后读回来的商品 → 输出:被 eBay 改写了的字段名(空 = 没被改)。

    官方规范:带了 UPC 且 eBay 目录里匹配到产品时,商品的标题、描述、属性、图片
    会被目录里的信息自动填充。我们的 UPC 不是商品真实的码,匹配到的是别的产品 ——
    所以建完要读回来比一遍,被改写的不许继续发布。
    """
    a, b = sent.get("product") or {}, (got or {}).get("product") or {}
    changed = []
    if _SPACE_RE.sub(" ", str(b.get("title") or "")).strip() != a.get("title"):
        changed.append("title")
    if _SPACE_RE.sub(" ", str(b.get("description") or "")).strip() != \
            _SPACE_RE.sub(" ", a.get("description") or "").strip():
        changed.append("description")
    if list(b.get("imageUrls") or []) != list(a.get("imageUrls") or []):
        changed.append("imageUrls")
    sent_aspects = {k: sorted(v) for k, v in (a.get("aspects") or {}).items()}
    got_aspects = {k: sorted(v) for k, v in (b.get("aspects") or {}).items()
                   if isinstance(v, list)}
    if sent_aspects != got_aspects:
        changed.append("aspects")
    return changed
