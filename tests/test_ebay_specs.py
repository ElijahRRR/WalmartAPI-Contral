"""eBay 官方接口规范原件(refdata/specs/ebay/)与设计用到的端点对得上。

规范是从 developer.ebay.com 下载的原件,不手改。这里钉两件事:原件能解析;
设计 §二 各工作流要调的操作在原件里都存在(换版后被官方删了会在这里变红,
而不是等线上 404)。字段级的载荷校验随上架链那一步加。
"""

import json
import pathlib

import pytest

_DIR = pathlib.Path(__file__).resolve().parent.parent / "refdata" / "specs" / "ebay"

_NEEDED = {
    "sell_inventory_v1_oas3.json": {
        "createOrReplaceInventoryItem", "getInventoryItem",
        "createOffer", "getOffers", "getOffer", "publishOffer",
        "bulkUpdatePriceQuantity",
        "createInventoryLocation", "getInventoryLocation",
    },
    "sell_account_v1_oas3.json": {
        "getPrivileges", "getOptedInPrograms", "optInToProgram",
        "getFulfillmentPolicies", "createFulfillmentPolicy",
        "getPaymentPolicies", "createPaymentPolicy",
        "getReturnPolicies", "createReturnPolicy",
        "getFulfillmentPolicyByName", "getPaymentPolicyByName", "getReturnPolicyByName",
    },
    "commerce_taxonomy_v1_oas3.json": {
        "getDefaultCategoryTreeId", "getCategoryTree",
        "getItemAspectsForCategory", "getCategorySuggestions",
    },
}


def _operations(spec: dict) -> set[str]:
    return {op["operationId"] for item in spec["paths"].values()
            for method, op in item.items()
            if method in ("get", "post", "put", "delete") and isinstance(op, dict)}


@pytest.mark.parametrize("name", sorted(_NEEDED))
def test_spec_parses_and_has_every_operation_the_design_uses(name):
    spec = json.loads((_DIR / name).read_text(encoding="utf-8"))
    assert spec["openapi"].startswith("3.")
    missing = _NEEDED[name] - _operations(spec)
    assert not missing, f"{name} 里找不到:{sorted(missing)}"


def test_sources_file_lists_every_spec():
    """每份原件都要记下出处与取回日期,换版时才知道比的是哪一版。"""
    listed = (_DIR / "SOURCES.tsv").read_text(encoding="utf-8")
    for path in _DIR.glob("*.json"):
        assert path.name in listed, path.name
