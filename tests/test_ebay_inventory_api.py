"""api/ebay/inventory:上架三步与反查的接口适配。

断言里的路径、请求头、成功码、「找不到」的码,全部对着官方规范原件
(refdata/specs/ebay/sell_inventory_v1_oas3.json)核过,不是凭记忆写的 ——
最后一组用例直接读规范来钉这件事。
"""

import json
import pathlib

import pytest

from _ebay_fakes import Wire, ctx
from api.ebay import _client, inventory, oauth
from registry import ebay

SKU = "EK7QM2X9RT4W"


@pytest.fixture(autouse=True)
def token(monkeypatch):
    monkeypatch.setattr(oauth, "access_token", lambda c, kind=ebay.TOKEN_USER, force=False: "tok")


def err(error_id, status=400):
    return (status, {"errors": [{"errorId": error_id, "domain": "API_INVENTORY",
                                 "category": "REQUEST", "message": "x"}]})


# ── 建商品 ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("step,warnings", [
    ((204, ""), []),
    ((200, {"warnings": [{"errorId": 25402, "message": "System warning."}]}),
     [{"errorId": 25402, "message": "System warning."}]),
    ((201, {}), []),
])
def test_put_item_accepts_all_three_success_codes(monkeypatch, step, warnings):
    wire = Wire(monkeypatch, [step])
    assert inventory.put_inventory_item(ctx(), SKU, {"condition": "NEW"}) == warnings
    req = wire.requests[0]
    assert (req.method, req.url.path) == ("PUT", f"/sell/inventory/v1/inventory_item/{SKU}")
    assert req.headers["content-language"] == "en-US"          # 规范:必填
    assert json.loads(req.content) == {"condition": "NEW"}
    assert wire.bumps[0][2] == ebay.INVENTORY


def test_put_item_rejection_carries_the_official_error_id(monkeypatch):
    Wire(monkeypatch, [err(25707)])
    with pytest.raises(_client.EbayApiError) as e:
        inventory.put_inventory_item(ctx(), "bad sku", {})
    assert e.value.error_ids == ["25707"]


@pytest.mark.parametrize("step", [(404, ""), err(25702), err(25710)])
def test_get_item_none_only_when_ebay_says_it_does_not_exist(monkeypatch, step):
    Wire(monkeypatch, [step])
    assert inventory.get_inventory_item(ctx(), SKU) is None


def test_get_item_other_failures_are_not_read_as_missing(monkeypatch):
    """读不到 ≠ 不存在:别的 400、5xx 都不许折成 None。"""
    Wire(monkeypatch, [err(25709)])
    with pytest.raises(_client.EbayApiError):
        inventory.get_inventory_item(ctx(), SKU)
    Wire(monkeypatch, [(500, "")] * (1 + ebay.READ_RETRIES))
    with pytest.raises(_client.EbayApiError):
        inventory.get_inventory_item(ctx(), SKU)


def test_get_item_returns_the_item_untouched(monkeypatch):
    item = {"sku": SKU, "product": {"title": "T", "aspects": {"Brand": ["Unbranded"]}}}
    Wire(monkeypatch, [(200, item)])
    assert inventory.get_inventory_item(ctx(), SKU) == item


# ── 建报价、发布 ─────────────────────────────────────────────────────

def test_create_offer_returns_the_offer_id_and_only_201_is_success(monkeypatch):
    wire = Wire(monkeypatch, [(201, {"offerId": "36445435465"})])
    assert inventory.create_offer(ctx(), {"sku": SKU}) == ("36445435465", [])
    req = wire.requests[0]
    assert (req.method, req.url.path) == ("POST", "/sell/inventory/v1/offer")
    assert req.headers["content-language"] == "en-US"

    Wire(monkeypatch, [(200, {"offerId": "1"})])                # 规范里 200 不是成功码
    with pytest.raises(_client.EbayApiError):
        inventory.create_offer(ctx(), {"sku": SKU})


def test_a_201_without_an_offer_id_is_unreadable_not_a_failure_to_retry(monkeypatch):
    """报价可能已经建了;当成普通失败重建就是重复提交。"""
    Wire(monkeypatch, [(201, {})])
    with pytest.raises(_client.EbayUnreadableError, match="没有 offerId"):
        inventory.create_offer(ctx(), {"sku": SKU})


def test_publish_returns_the_listing_id(monkeypatch):
    wire = Wire(monkeypatch, [(200, {"listingId": "110551913981",
                                     "warnings": [{"errorId": 25402}]})])
    assert inventory.publish_offer(ctx(), "364") == ("110551913981", [{"errorId": 25402}])
    req = wire.requests[0]
    assert (req.method, req.url.path) == ("POST", "/sell/inventory/v1/offer/364/publish")
    assert req.content == b""                                   # 规范:没有请求体


def test_a_200_publish_without_a_listing_id_is_unreadable(monkeypatch):
    Wire(monkeypatch, [(200, {})])
    with pytest.raises(_client.EbayUnreadableError, match="没有 listingId"):
        inventory.publish_offer(ctx(), "364")


def test_publish_is_never_retried_and_selling_limit_is_reported_as_is(monkeypatch):
    wire = Wire(monkeypatch, [err(25026)])
    with pytest.raises(_client.EbayApiError) as e:
        inventory.publish_offer(ctx(), "364")
    assert e.value.error_ids == ["25026"] and len(wire.requests) == 1


# ── 反查 ─────────────────────────────────────────────────────────────

def test_get_offers_reads_every_page_and_reports_ebays_own_total(monkeypatch):
    page0 = {"offers": [{"offerId": str(i)} for i in range(100)], "total": 101,
             "next": "/sell/inventory/v1/offer?sku=x&offset=1"}
    page1 = {"offers": [{"offerId": "100"}], "total": 101}
    wire = Wire(monkeypatch, [(200, page0), (200, page1)])
    out = inventory.get_offers(ctx(), SKU, listing_format="FIXED_PRICE")
    assert (len(out["offers"]), out["total"], out["pages"]) == (101, 101, 2)
    q0, q1 = (dict(r.url.params) for r in wire.requests)
    assert q0 == {"sku": SKU, "limit": "100", "offset": "0", "format": "FIXED_PRICE"}
    assert q1["offset"] == "1"                                  # 规范:offset 是页号


def test_get_offers_reports_a_short_read_instead_of_hiding_it(monkeypatch):
    """eBay 说有 2 条却只给了 1 条且没有下一页:如实上报,由上层判「没读全」。"""
    Wire(monkeypatch, [(200, {"offers": [{"offerId": "1"}], "total": 2})])
    out = inventory.get_offers(ctx(), SKU)
    assert (len(out["offers"]), out["total"]) == (1, 2)


def test_get_offers_404_is_ebay_saying_none(monkeypatch):
    Wire(monkeypatch, [(404, "")])
    assert inventory.get_offers(ctx(), SKU) == {"offers": [], "total": 0, "pages": 0}


def test_get_offers_garbage_is_unreadable_not_zero(monkeypatch):
    Wire(monkeypatch, [(200, {"offers": "oops"})])
    with pytest.raises(_client.EbayUnreadableError):
        inventory.get_offers(ctx(), SKU)


@pytest.mark.parametrize("step", [(404, ""), err(25713)])
def test_get_offer_none_only_when_ebay_says_it_is_not_available(monkeypatch, step):
    Wire(monkeypatch, [step])
    assert inventory.get_offer(ctx(), "364") is None


def test_get_offer_returns_status_and_listing(monkeypatch):
    offer = {"offerId": "364", "status": "PUBLISHED", "listing": {"listingId": "110"}}
    Wire(monkeypatch, [(200, offer)])
    assert inventory.get_offer(ctx(), "364") == offer
    Wire(monkeypatch, [(200, {"offerId": "364"})])              # 没有 status:读不懂
    with pytest.raises(_client.EbayUnreadableError):
        inventory.get_offer(ctx(), "364")


# ── 改价改库存 ───────────────────────────────────────────────────────

def _req(i):
    return {"sku": f"E{i:011d}", "shipToLocationAvailability": {"quantity": 5},
            "offers": [{"offerId": str(i), "availableQuantity": 5,
                        "price": {"value": "19.99", "currency": "USD"}}]}


@pytest.mark.parametrize("status", [200, 207])
def test_bulk_update_returns_per_item_results_for_200_and_207(monkeypatch, status):
    rows = [{"sku": "E1", "offerId": "1", "statusCode": 200},
            {"sku": "E2", "offerId": "2", "statusCode": 400, "errors": [{"errorId": 25002}]}]
    wire = Wire(monkeypatch, [(status, {"responses": rows})])
    assert inventory.bulk_update_price_quantity(ctx(), [_req(1), _req(2)]) == rows
    body = json.loads(wire.requests[0].content)
    assert list(body) == ["requests"] and body["requests"][0]["offers"][0]["offerId"] == "1"


def test_bulk_update_refuses_more_than_the_registered_batch_size(monkeypatch):
    wire = Wire(monkeypatch, [])
    with pytest.raises(ValueError):
        inventory.bulk_update_price_quantity(ctx(), [_req(i) for i in range(ebay.BULK_MAX + 1)])
    with pytest.raises(ValueError):
        inventory.bulk_update_price_quantity(ctx(), [])
    assert wire.requests == []


def test_bulk_update_without_per_item_results_is_unreadable(monkeypatch):
    Wire(monkeypatch, [(200, {})])
    with pytest.raises(_client.EbayUnreadableError):
        inventory.bulk_update_price_quantity(ctx(), [_req(1)])


# ── 与官方规范原件对表 ───────────────────────────────────────────────

_SPEC = json.loads((pathlib.Path(__file__).resolve().parent.parent / "refdata" / "specs" /
                    "ebay" / "sell_inventory_v1_oas3.json").read_text(encoding="utf-8"))


def _operation(operation_id):
    for path, item in _SPEC["paths"].items():
        for method, op in item.items():
            if isinstance(op, dict) and op.get("operationId") == operation_id:
                return path, method.upper(), op
    raise AssertionError(operation_id)


def _error_ids(operation_id, code):
    return set(_operation(operation_id)[2]["responses"][code]
               .get("x-response-codes", {}).get("errors", {}))


@pytest.mark.parametrize("operation_id,method,path,ok", [
    ("createOrReplaceInventoryItem", "PUT", "/inventory_item/{sku}", {"200", "201", "204"}),
    ("getInventoryItem", "GET", "/inventory_item/{sku}", {"200"}),
    ("createOffer", "POST", "/offer", {"201"}),
    ("getOffers", "GET", "/offer", {"200"}),
    ("getOffer", "GET", "/offer/{offerId}", {"200"}),
    ("publishOffer", "POST", "/offer/{offerId}/publish", {"200"}),
    ("bulkUpdatePriceQuantity", "POST", "/bulk_update_price_quantity", {"200", "207"}),
])
def test_paths_methods_and_success_codes_match_the_official_spec(operation_id, method, path, ok):
    spec_path, spec_method, op = _operation(operation_id)
    assert (spec_path, spec_method) == (path, method)
    assert {c for c in op["responses"] if c.startswith("2")} == ok


def test_required_headers_match_the_official_spec():
    for operation_id in ("createOrReplaceInventoryItem", "createOffer"):
        required = {p["name"] for p in _operation(operation_id)[2]["parameters"]
                    if p["in"] == "header" and p.get("required")}
        assert "Content-Language" in required, operation_id


def test_not_found_error_ids_are_the_ones_the_spec_lists():
    assert inventory._ITEM_NOT_FOUND <= _error_ids("getInventoryItem", "400")
    assert inventory._OFFER_NOT_FOUND <= _error_ids("getOffer", "400")
    for operation_id in ("getInventoryItem", "getOffer", "getOffers"):
        assert "404" in _operation(operation_id)[2]["responses"], operation_id


def test_offers_page_size_and_paging_fields_match_the_official_spec():
    params = {p["name"]: p for p in _operation("getOffers")[2]["parameters"]}
    assert {"sku", "limit", "offset", "format"} <= set(params)
    assert "up to 100 records" in params["limit"]["description"]
    assert inventory.OFFERS_PAGE_SIZE == 100
    assert {"offers", "total", "next"} <= set(_SPEC["components"]["schemas"]["Offers"]["properties"])
