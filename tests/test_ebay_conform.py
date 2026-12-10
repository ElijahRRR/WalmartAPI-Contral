"""services/ebay_conform:上架载荷的构造与收口(设计 §6.6)。

第一组用例直接读官方规范原件,钉住 registry 里登记的上限、取值与错误码 ——
它们不是凭记忆写的,规范换版对不上会在这里变红。
"""

import json
import pathlib
import re

import pytest

from registry import ebay
from services import ebay_conform as cf

_SPECS = pathlib.Path(__file__).resolve().parent.parent / "refdata" / "specs" / "ebay"
_INV = json.loads((_SPECS / "sell_inventory_v1_oas3.json").read_text(encoding="utf-8"))
_TAX = json.loads((_SPECS / "commerce_taxonomy_v1_oas3.json").read_text(encoding="utf-8"))


def _desc(spec, schema, prop):
    text = spec["components"]["schemas"][schema]["properties"][prop].get("description", "")
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text))


def _errors(operation_id, code):
    for item in _INV["paths"].values():
        for op in item.values():
            if isinstance(op, dict) and op.get("operationId") == operation_id:
                return op["responses"][code].get("x-response-codes", {}).get("errors", {})
    raise AssertionError(operation_id)


# ── 与官方规范原件对表 ───────────────────────────────────────────────

def test_length_limits_are_the_ones_the_spec_states():
    assert re.search(rf"Max Length\s*:\s*{ebay.TITLE_MAX}\b", _desc(_INV, "Product", "title"))
    assert re.search(rf"Max Length\s*:\s*{ebay.DESCRIPTION_MAX}\b",
                     _desc(_INV, "Product", "description"))
    assert f"up to {ebay.IMAGES_MAX} pictures" in _desc(_INV, "Product", "imageUrls")
    assert 'URLs must use the "HTTPS" protocol' in _desc(_INV, "Product", "imageUrls")
    assert f"Up to {ebay.ASPECT_VALUES_MAX} values" in \
        _desc(_TAX, "AspectConstraint", "itemToAspectCardinality")


def test_enum_literals_are_spelled_as_the_spec_spells_them():
    assert f" {ebay.FORMAT_FIXED_PRICE} " in _desc(_INV, "EbayOfferDetailsWithKeys", "format")
    assert f"must be set to {ebay.DURATION_GTC} " in \
        _desc(_INV, "EbayOfferDetailsWithKeys", "listingDuration")
    status = _desc(_INV, "EbayOfferDetailsWithAll", "status")
    assert f" {ebay.OFFER_PUBLISHED} " in status and f" {ebay.OFFER_UNPUBLISHED} " in status
    raw = json.dumps(_INV)
    assert f"<code>{ebay.CONDITION_NEW}</code>" in raw
    assert f"<code>{ebay.MARKETPLACE_US}</code>" in raw


def test_error_ids_mean_what_the_registry_says():
    publish_400, publish_500 = _errors("publishOffer", "400"), _errors("publishOffer", "500")
    assert "Selling limit exceeded" in publish_400[ebay.ERR_SELLING_LIMIT]["description"]
    assert "Incomplete account information" in publish_400[ebay.ERR_INCOMPLETE_ACCOUNT]["description"]
    assert "system error" in publish_500[ebay.ERR_SYSTEM]["description"]
    assert "Concurrent access" in publish_500[ebay.ERR_CONCURRENT]["description"]
    # 可重试的那两个,规范标的是 APPLICATION 类(eBay 自己的问题)。
    assert {publish_500[e]["category"] for e in ebay.RETRYABLE_ERRORS} == {"APPLICATION"}


def test_the_spec_says_includeCatalogProductDetails_defaults_to_true():
    """所以报价里必须显式传 false,否则会套用按 UPC 匹配到的目录产品。"""
    assert "defaults to true if omitted" in \
        _desc(_INV, "EbayOfferDetailsWithKeys", "includeCatalogProductDetails")
    assert "automatically populated" in _desc(_INV, "Product", "upc")


def test_request_bodies_only_use_fields_the_spec_defines():
    schemas = _INV["components"]["schemas"]
    item = cf.item_body(CONTENT, "012345678905", 5)
    assert set(item) <= set(schemas["InventoryItem"]["properties"])
    assert set(item["product"]) <= set(schemas["Product"]["properties"])
    assert set(item["availability"]) <= set(schemas["Availability"]["properties"])
    assert set(item["availability"]["shipToLocationAvailability"]) <= \
        set(schemas["ShipToLocationAvailability"]["properties"])
    offer = cf.offer_body(LISTING, ACCOUNT_ROW, "19.99", 5)
    assert set(offer) <= set(schemas["EbayOfferDetailsWithKeys"]["properties"])
    assert set(offer["listingPolicies"]) <= set(schemas["ListingPolicies"]["properties"])
    assert set(offer["pricingSummary"]) <= set(schemas["PricingSummary"]["properties"])
    assert set(offer["pricingSummary"]["price"]) == set(schemas["Amount"]["properties"])


# ── 夹具 ─────────────────────────────────────────────────────────────

CONTENT = {"title": "Cotton Kitchen Towels Set of 6", "description": "Soft and absorbent.",
           "image_urls": ["https://img.example/1.jpg"],
           "aspects": {"Brand": ["Unbranded"], "Color": ["Blue"]}}
LISTING = {"sku": "EK7QM2X9RT4W", "marketplace_id": "EBAY_US", "category_id": "63861"}
ACCOUNT_ROW = {"payment_policy_id": "p1", "return_policy_id": "r1",
               "fulfillment_policy_id": "f1", "merchant_location_key": "loc1"}


def aspect(name, *, required=False, mode="FREE_TEXT", cardinality="SINGLE", values=(),
           max_length=None, deps=None):
    c = {"aspectRequired": required, "aspectMode": mode, "itemToAspectCardinality": cardinality}
    if max_length:
        c["aspectMaxLength"] = max_length
    vals = []
    for v in values:
        entry = {"localizedValue": v}
        if deps and v in deps:
            entry["valueConstraints"] = [{"applicableForLocalizedAspectName": d[0],
                                          "applicableForLocalizedAspectValues": d[1]}
                                         for d in deps[v]]
        vals.append(entry)
    return {"localizedAspectName": name, "aspectConstraint": c, "aspectValues": vals}


META = [
    aspect("Brand", required=True, values=["Unbranded", "Acme"]),
    aspect("Type", required=True, mode="SELECTION_ONLY", values=["Towel", "Apron"]),
    aspect("Color", cardinality="MULTI", values=["Blue", "Red"]),
    aspect("Size", mode="SELECTION_ONLY", values=["0", "00", "2"]),
    aspect("Material", max_length=10),
]


def conform(raw, meta=META):
    rules, _ = cf.aspect_rules(meta)
    return cf.conform_aspects(raw, rules, "EBAY_US")


def product(**over):
    p = {"asin": "B0H59WHW42", "title": "Acme Cotton Kitchen Towels Set of 6", "brand": "Acme",
         "images": ["https://img.example/1.jpg", "https://img.example/2.jpg"],
         "attrs": {"bullet_points": ["Soft Acme cotton", "Machine washable"],
                   "description": "<p>Great for <b>any</b> kitchen.</p>"}}
    p.update(over)
    return p


# ── 文本 ─────────────────────────────────────────────────────────────

def test_text_uses_the_source_copy_minus_the_brand():
    text = cf.build_text(product())
    assert text["title"] == "Cotton Kitchen Towels Set of 6"
    assert text["description"] == "Soft cotton\nMachine washable\nGreat for any kitchen."
    assert text["image_urls"] == ["https://img.example/1.jpg", "https://img.example/2.jpg"]


def test_the_title_is_cut_to_the_official_limit():
    text = cf.build_text(product(title="Towel " * 40, brand=None))
    assert len(text["title"]) <= ebay.TITLE_MAX


def test_asins_and_the_marketplace_name_never_reach_ebay():
    text = cf.build_text(product(
        title="Kitchen Towels B0H59WHW42", brand=None,
        attrs={"bullet_points": ["Sold on Amazon.com", "See Amazon's page B0AAAAAAAA for sizes"]}))
    joined = text["title"] + " " + text["description"]
    assert "B0H59WHW42" not in joined and "B0AAAAAAAA" not in joined
    assert "amazon" not in joined.lower()
    assert text["scrubbed"] == 4


def test_only_https_images_are_kept_and_at_most_24():
    urls = ["http://img.example/plain.jpg"] + [f"https://img.example/{i}.jpg" for i in range(30)]
    images = cf.build_text(product(images=urls))["image_urls"]
    assert len(images) == ebay.IMAGES_MAX and all(u.startswith("https://") for u in images)
    assert images[0] == "https://img.example/0.jpg"             # 原序,第一张是主图


def test_a_product_without_https_images_or_title_is_refused():
    with pytest.raises(cf.Refused, match="没有 https 的图片"):
        cf.build_text(product(images=["http://img.example/1.jpg"]))
    with pytest.raises(cf.Refused, match="没有可用的标题"):
        cf.build_text(product(title="Acme", brand="Acme"))


def test_a_product_without_bullets_or_description_falls_back_to_its_title():
    """官方规范:商品描述与报价描述都没有时发布会失败。"""
    text = cf.build_text(product(attrs={}))
    assert text["description"] == text["title"]


# ── 属性规则 ─────────────────────────────────────────────────────────

def test_rules_read_required_mode_cardinality_and_options():
    rules, unknown = cf.aspect_rules(META)
    assert unknown == []
    assert rules["Type"]["required"] and rules["Type"]["selection_only"]
    assert rules["Type"]["options"] == ["Towel", "Apron"]
    assert rules["Color"]["multi"] and not rules["Color"]["selection_only"]
    assert rules["Material"]["max_length"] == 10


def test_unknown_constraint_values_are_treated_conservatively_and_reported():
    """约束的枚举取值官方规范 JSON 没列;遇到不认识的按最严的来,并报出来。"""
    rules, unknown = cf.aspect_rules([aspect("X", mode="SOMETHING_NEW", cardinality=None,
                                             values=["a", "b"])])
    assert rules["X"]["selection_only"] is True and rules["X"]["multi"] is False
    assert unknown == ["X.aspectMode='SOMETHING_NEW'", "X.itemToAspectCardinality=None"]


# ── 属性收口 ─────────────────────────────────────────────────────────

def test_only_aspects_the_category_knows_are_kept_with_official_spelling():
    out = conform({"type": "towel", "Fabric Weave": "Terry", "COLOR": ["blue"]})
    assert out["aspects"] == {"Type": ["Towel"], "Color": ["Blue"], "Brand": ["Unbranded"]}
    assert "Fabric Weave:类目没有这个属性" in out["dropped"]
    assert out["missing"] == []


def test_selection_only_values_must_be_in_the_allowed_list():
    out = conform({"Type": "Blanket"})
    assert "Type" not in out["aspects"] and "Type=Blanket:不在允许值里" in out["dropped"]
    assert out["missing"] == ["Type"]                           # 必填缺了:不能上


def test_free_text_values_pass_and_too_long_ones_are_dropped_not_truncated():
    out = conform({"Type": "Towel", "Material": "Cotton"})
    assert out["aspects"]["Material"] == ["Cotton"]
    out = conform({"Type": "Towel", "Material": "Organic Egyptian Cotton"})
    assert "Material" not in out["aspects"] and "Material:值超过 10 个字符" in out["dropped"]


def test_single_valued_aspects_keep_one_value_and_multi_keep_all():
    out = conform({"Type": ["Towel", "Apron"], "Color": ["Blue", "Red", "blue"]})
    assert out["aspects"]["Type"] == ["Towel"]
    assert out["aspects"]["Color"] == ["Blue", "Red"]           # 去重,保序


def test_multi_values_are_capped_at_the_official_maximum():
    meta = [aspect("Features", cardinality="MULTI")]
    out = conform({"Features": [f"f{i}" for i in range(50)]}, meta)
    assert len(out["aspects"]["Features"]) == ebay.ASPECT_VALUES_MAX


def test_sizes_are_never_coerced_to_numbers():
    """尺码 00 与 0 是两个尺码;数字化就会自己造出一次「撞」或选错值。"""
    assert conform({"Type": "Towel", "Size": "00"})["aspects"]["Size"] == ["00"]
    assert conform({"Type": "Towel", "Size": "0"})["aspects"]["Size"] == ["0"]
    assert "Size" not in conform({"Type": "Towel", "Size": "000"})["aspects"]
    assert conform({"Type": "Towel", "Size": 2})["aspects"]["Size"] == ["2"]


def test_brand_is_always_unbranded_whatever_the_llm_said():
    assert conform({"Type": "Towel", "Brand": "Acme"})["aspects"]["Brand"] == ["Unbranded"]
    assert conform({"Type": "Towel"})["aspects"]["Brand"] == ["Unbranded"]


def test_a_category_without_a_brand_aspect_gets_no_brand():
    out = conform({"Color": "Blue"}, [aspect("Color")])
    assert out["aspects"] == {"Color": ["Blue"]}


def test_a_selection_only_brand_without_unbranded_is_missing_not_faked():
    meta = [aspect("Brand", required=True, mode="SELECTION_ONLY", values=["Acme", "Zenith"])]
    out = conform({"Brand": "Acme"}, meta)
    assert "Brand" not in out["aspects"] and out["missing"] == ["Brand"]


def test_values_carrying_another_marketplaces_ids_are_dropped_and_counted():
    out = conform({"Type": "Towel", "Material": "B0H59WHW42", "Color": ["Blue", "Amazon Blue"]})
    assert "Material" not in out["aspects"] and out["aspects"]["Color"] == ["Blue"]
    assert out["foreign"] == 2


def test_a_required_mpn_gets_the_official_unavailable_text_only_when_it_is_free_text():
    meta = [aspect("MPN", required=True)]
    assert conform({}, meta)["aspects"]["MPN"] == [ebay.IDENTIFIER_UNAVAILABLE_TEXT["EBAY_US"]]
    assert conform({"MPN": "TW-600"}, meta)["aspects"]["MPN"] == ["TW-600"]
    rules, _ = cf.aspect_rules(meta)
    assert cf.conform_aspects({}, rules, "EBAY_XX")["missing"] == ["MPN"]   # 站点表里没有:让它缺


def test_dependent_values_are_dropped_when_the_controlling_aspect_does_not_match():
    meta = [aspect("Department", mode="SELECTION_ONLY", values=["Men", "Women"]),
            aspect("Size Type", mode="SELECTION_ONLY", values=["Regular", "Maternity"],
                   deps={"Maternity": [("Department", ["Women"])]})]
    ok = conform({"Department": "Women", "Size Type": "Maternity"}, meta)
    assert ok["aspects"]["Size Type"] == ["Maternity"]
    bad = conform({"Department": "Men", "Size Type": "Maternity"}, meta)
    assert "Size Type" not in bad["aspects"]
    assert "Size Type=Maternity:依赖的属性取值不符" in bad["dropped"]


def test_required_is_judged_on_what_will_actually_be_sent():
    """前面的步骤会删值;必填要在最后那份上判,不在 LLM 给的那份上判。"""
    meta = [aspect("Department", required=True, mode="SELECTION_ONLY", values=["Women"],
                   deps={"Women": [("Gender", ["F"])]}), aspect("Gender")]
    out = conform({"Department": "Women", "Gender": "M"}, meta)
    assert out["missing"] == ["Department"]


@pytest.mark.parametrize("junk", [None, [], "", "  ", [None, ""], {"a": 1}, [["x"]], True])
def test_junk_values_never_become_an_aspect(junk):
    assert "Material" not in conform({"Type": "Towel", "Material": junk})["aspects"]


# ── 签名、组装 ───────────────────────────────────────────────────────

def test_signature_ignores_case_spacing_and_value_order_but_not_number_spelling():
    a = cf.payload_signature("Cotton  Towels", {"Color": ["Blue", "Red"], "Size": ["0"]})
    assert a == cf.payload_signature("cotton towels", {"color": ["red", "blue"], "Size": ["0"]})
    assert a != cf.payload_signature("Cotton Towels", {"Color": ["Blue", "Red"], "Size": ["00"]})
    assert a != cf.payload_signature("Cotton Towels XL", {"Color": ["Blue", "Red"], "Size": ["0"]})


def test_content_is_refused_when_a_required_aspect_cannot_be_filled():
    with pytest.raises(cf.Refused, match="缺必填属性:Type"):
        cf.build_content(product(), META, {"Color": "Blue"}, "EBAY_US")


def test_content_carries_text_aspects_signature_and_notes():
    content = cf.build_content(product(), META, {"Type": "Towel", "Weave": "Terry"}, "EBAY_US")
    assert content["aspects"] == {"Type": ["Towel"], "Brand": ["Unbranded"]}
    assert content["signature"] == cf.payload_signature(content["title"], content["aspects"])
    assert content["notes"]["dropped"] == ["Weave:类目没有这个属性"]


def test_item_body_is_new_carries_the_upc_as_an_array_and_the_quantity():
    body = cf.item_body(CONTENT, "012345678905", 5)
    assert body["condition"] == "NEW"
    assert body["product"]["upc"] == ["012345678905"]           # 规范:数组,不是标量
    assert body["availability"]["shipToLocationAvailability"]["quantity"] == 5
    assert body["product"]["aspects"] == {"Brand": ["Unbranded"], "Color": ["Blue"]}


def test_offer_body_has_everything_the_spec_requires_before_publishing():
    body = cf.offer_body(LISTING, ACCOUNT_ROW, "19.99", 5)
    assert body == {
        "sku": "EK7QM2X9RT4W", "marketplaceId": "EBAY_US", "format": "FIXED_PRICE",
        "availableQuantity": 5, "categoryId": "63861", "listingDuration": "GTC",
        "includeCatalogProductDetails": False,
        "listingPolicies": {"fulfillmentPolicyId": "f1", "paymentPolicyId": "p1",
                            "returnPolicyId": "r1"},
        "merchantLocationKey": "loc1",
        "pricingSummary": {"price": {"value": "19.99", "currency": "USD"}},
    }


@pytest.mark.parametrize("gone,label", [("payment_policy_id", "付款政策"),
                                        ("merchant_location_key", "发货仓位")])
def test_a_missing_policy_or_location_refuses_the_listing_and_builds_nothing(gone, label):
    row = {**ACCOUNT_ROW, gone: None}
    with pytest.raises(cf.Refused, match=label):
        cf.offer_body(LISTING, row, "19.99", 5)
    with pytest.raises(cf.Refused, match="ebay_bootstrap_account"):
        cf.offer_body(LISTING, None, "19.99", 5)


def test_an_item_ebay_did_not_touch_reads_back_identical():
    sent = cf.item_body(CONTENT, "012345678905", 5)
    got = {"sku": "E1", "product": {**sent["product"], "aspects": {"Color": ["Blue"],
                                                                    "Brand": ["Unbranded"]}}}
    assert cf.catalog_overwrites(sent, got) == []


def test_catalog_auto_population_is_detected_field_by_field():
    """UPC 匹配到 eBay 目录里的别的产品时,标题、描述、属性、图片会被自动改写。"""
    sent = cf.item_body(CONTENT, "012345678905", 5)
    got = {"product": {"title": "GoPro HERO Camera", "description": "Soft and absorbent.",
                       "imageUrls": ["https://i.ebayimg.com/stock.jpg"],
                       "aspects": {"Brand": ["GoPro"], "Color": ["Blue"]}}}
    assert cf.catalog_overwrites(sent, got) == ["title", "imageUrls", "aspects"]
    assert cf.catalog_overwrites(sent, None) == ["title", "description", "imageUrls", "aspects"]


# ── LLM ──────────────────────────────────────────────────────────────

class FakeCache:
    def __init__(self):
        self.store = {}

    def install(self, monkeypatch):
        monkeypatch.setattr(cf.llm_cache, "get", lambda conn, key: self.store.get(key))
        monkeypatch.setattr(cf.llm_cache, "put",
                            lambda conn, key, resp, purpose="default", **kw:
                            self.store.__setitem__(key, resp))
        return self


def test_the_prompt_lists_required_aspects_first_and_never_asks_for_brand():
    rules, _ = cf.aspect_rules(META)
    user = json.loads(cf.build_messages(product(), rules)[1]["content"])
    names = [a["name"] for a in user["item_specifics"]]
    assert names[0] == "Type" and "Brand" not in names
    type_spec = user["item_specifics"][0]
    assert type_spec["options"] == ["Towel", "Apron"] and type_spec["choose_from_options"] is True
    assert user["product"]["title"] == product()["title"]
    assert "images" not in user["product"]


def test_the_same_input_builds_the_same_prompt_so_the_cache_can_hit():
    rules, _ = cf.aspect_rules(META)
    assert cf.build_messages(product(), rules) == cf.build_messages(product(), rules)


def test_the_llm_is_asked_once_and_the_answer_is_cached(monkeypatch):
    FakeCache().install(monkeypatch)
    calls = []
    monkeypatch.setattr(cf.llm, "chat_json", lambda messages, **kw:
                        calls.append(kw) or {"Type": ["Towel"]})
    rules, _ = cf.aspect_rules(META)
    assert cf.ask_aspects(None, product(), rules) == {"Type": ["Towel"]}
    assert cf.ask_aspects(None, product(), rules) == {"Type": ["Towel"]}
    assert len(calls) == 1 and calls[0]["purpose"] == ebay.ASPECTS_LLM_PURPOSE


def test_cache_only_never_calls_the_llm(monkeypatch):
    FakeCache().install(monkeypatch)
    monkeypatch.setattr(cf.llm, "chat_json", lambda *a, **k: pytest.fail("空跑不该调 LLM"))
    rules, _ = cf.aspect_rules(META)
    assert cf.ask_aspects(None, product(), rules, cache_only=True) is None


def test_a_category_with_only_a_brand_aspect_needs_no_llm(monkeypatch):
    monkeypatch.setattr(cf.llm, "chat_json", lambda *a, **k: pytest.fail("不该调 LLM"))
    rules, _ = cf.aspect_rules([aspect("Brand", required=True)])
    assert cf.ask_aspects(None, product(), rules) == {}


def test_a_non_object_answer_is_treated_as_no_aspects(monkeypatch):
    FakeCache().install(monkeypatch)
    monkeypatch.setattr(cf.llm, "chat_json", lambda messages, **kw: ["oops"])
    rules, _ = cf.aspect_rules(META)
    assert cf.ask_aspects(None, product(), rules) == {}
