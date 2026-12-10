"""账号开通:接口层(account / inventory 的开通相关函数)、请求体构造、工作流。

第一组直接读官方原件(接口规范 JSON 与存档的官方指南页),钉住 registry 里登记的
取值、路径、成功码、错误码 —— 它们不是凭记忆写的。
"""

import html
import json
import pathlib
import re

import httpx
import pytest

from _ebay_fakes import Wire, ctx
from api.ebay import _client, account as account_api, inventory, oauth
from registry import ebay
from services import ebay_setup
from workflows import ebay_bootstrap_account as wf

_SPECS = pathlib.Path(__file__).resolve().parent.parent / "refdata" / "specs" / "ebay"
_ACC = json.loads((_SPECS / "sell_account_v1_oas3.json").read_text(encoding="utf-8"))
_INV = json.loads((_SPECS / "sell_inventory_v1_oas3.json").read_text(encoding="utf-8"))


def _guide(name):
    raw = (_SPECS / name).read_text(encoding="utf-8", errors="replace")
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw)))


def _op(spec, operation_id):
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if isinstance(op, dict) and op.get("operationId") == operation_id:
                return path, method.upper(), op
    raise AssertionError(operation_id)


def _desc(spec, schema, prop):
    text = spec["components"]["schemas"][schema]["properties"][prop].get("description", "")
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text))


def _errors(spec, operation_id, code):
    return _op(spec, operation_id)[2]["responses"][code].get("x-response-codes", {}).get("errors", {})


TERMS = {"handling_days": "2", "shipping_service": "USPSPriority", "returns_accepted": "1",
         "return_days": "30", "return_payer": "buyer", "ship_from_zip": "97201",
         "ship_from_country": "us"}


# ── 与官方原件对表 ───────────────────────────────────────────────────

def test_the_program_literal_is_the_one_the_official_guide_names():
    guide = _guide("guide_business_policies.html")
    assert f"opt-in to the {ebay.PROGRAM_SELLING_POLICY} seller program using the optInToProgram" \
        in guide


def test_policy_literals_are_spelled_as_the_official_sources_spell_them():
    assert f"must be set to {ebay.CATEGORY_TYPE_ALL} for return business policies" in \
        _desc(_ACC, "ReturnPolicyRequest", "categoryTypes")
    assert f"set unit to {ebay.TIME_UNIT_DAY} " in _desc(_ACC, "ReturnPolicyRequest", "returnPeriod")
    assert f"is {ebay.SHIP_COST_FLAT} " in _desc(_ACC, "ShippingOption", "costType")
    payer = _desc(_ACC, "ReturnPolicyRequest", "returnShippingCostPayer")
    assert f"either {ebay.RETURN_PAYERS[0]} or {ebay.RETURN_PAYERS[1]} " in payer
    for schema in ("FulfillmentPolicyRequest", "ReturnPolicyRequest", "PaymentPolicyRequest"):
        assert re.search(rf"Max length\s*:\s*{ebay.POLICY_NAME_MAX}\b", _desc(_ACC, schema, "name"))
    # 规范 JSON 没列 optionType 的取值;以官方指南页里的请求示例为准。
    raw = (_SPECS / "guide_worldwide_shipping.html").read_text(encoding="utf-8", errors="replace")
    assert re.search(rf'"optionType"\s*:\s*"{ebay.SHIP_OPTION_DOMESTIC}"', html.unescape(raw))


def test_the_request_body_matches_the_shape_of_the_official_example():
    """官方指南「How to set up worldwide shipping」里的国内免运费选项,字段名逐个对上。"""
    raw = html.unescape((_SPECS / "guide_worldwide_shipping.html").read_text(
        encoding="utf-8", errors="replace"))
    block = next(re.sub(r"<[^>]+>", "", m) for m in re.findall(r"(?is)<pre[^>]*>(.*?)</pre>", raw)
                 if '"optionType"' in m)
    example = json.loads(block)
    ours = ebay_setup.policy_body("fulfillment", "EBAY_US", ebay_setup.parse_terms(TERMS))
    domestic = example["shippingOptions"][0]
    assert (domestic["costType"], domestic["optionType"]) == \
        (ours["shippingOptions"][0]["costType"], ours["shippingOptions"][0]["optionType"])
    assert set(ours) <= set(example)                            # 顶层没有例子里不存在的字段
    assert set(ours["handlingTime"]) == set(example["handlingTime"])
    service = ours["shippingOptions"][0]["shippingServices"][0]
    assert set(service) - {"sortOrder"} <= set(domestic["shippingServices"][0])
    assert "sortOrder" in _ACC["components"]["schemas"]["ShippingService"]["properties"]
    assert ours["categoryTypes"] == example["categoryTypes"]
    assert service["shippingCost"] == domestic["shippingServices"][0]["shippingCost"]


@pytest.mark.parametrize("kind,schema", [("fulfillment", "FulfillmentPolicyRequest"),
                                         ("return", "ReturnPolicyRequest"),
                                         ("payment", "PaymentPolicyRequest")])
def test_every_field_we_send_exists_in_the_request_schema_with_the_right_type(kind, schema):
    terms = ebay_setup.parse_terms({**TERMS, "immediate_pay": "1", "shipping_carrier": "USPS"})
    body = ebay_setup.policy_body(kind, "EBAY_US", terms)
    props = _ACC["components"]["schemas"][schema]["properties"]
    types = {"string": str, "boolean": bool, "integer": int, "array": list}
    for key, value in body.items():
        assert key in props, key
        if "type" in props[key]:
            assert isinstance(value, types[props[key]["type"]]), (key, value)
    schemas = _ACC["components"]["schemas"]
    assert schemas["TimeDuration"]["properties"]["value"]["type"] == "integer"
    assert schemas["Amount"]["properties"]["value"]["type"] == "string"


def test_paths_methods_and_success_codes_are_the_ones_in_the_spec():
    for kind, operation, code in (("fulfillment", "createFulfillmentPolicy", "201"),
                                  ("payment", "createPaymentPolicy", "201"),
                                  ("return", "createReturnPolicy", "201")):
        path, method, op = _op(_ACC, operation)
        assert (path, method) == (account_api._POLICY[kind][0], "POST") and code in op["responses"]
        id_field = account_api._POLICY[kind][2]
        ref = op["responses"]["201"]["content"]["application/json"]["schema"]["$ref"]
        assert id_field in _ACC["components"]["schemas"][ref.split("/")[-1]]["properties"]
    for kind, operation in (("fulfillment", "getFulfillmentPolicyByName"),
                            ("payment", "getPaymentPolicyByName"),
                            ("return", "getReturnPolicyByName")):
        path, method, op = _op(_ACC, operation)
        assert (path, method) == (account_api._POLICY[kind][1], "GET")
        assert {p["name"] for p in op["parameters"] if p.get("required")} == {"marketplace_id", "name"}
    assert _op(_ACC, "optInToProgram")[:2] == ("/program/opt_in", "POST")
    assert _op(_ACC, "getOptedInPrograms")[:2] == ("/program/get_opted_in_programs", "GET")
    path, method, op = _op(_INV, "createInventoryLocation")
    assert (path, method) == ("/location/{merchantLocationKey}", "POST") and "204" in op["responses"]
    assert _op(_INV, "getInventoryLocation")[:2] == ("/location/{merchantLocationKey}", "GET")


def test_error_ids_mean_what_the_registry_says():
    assert "not found" in _errors(_ACC, "getFulfillmentPolicyByName", "400")[
        ebay.ERR_ACCOUNT_NOT_FOUND]["description"]
    assert "already exists" in _errors(_ACC, "optInToProgram", "409")[
        ebay.ERR_ALREADY_EXISTS]["description"]
    assert "already exists" in _errors(_INV, "createInventoryLocation", "400")[
        ebay.ERR_ALREADY_EXISTS]["description"]
    assert "Not Found" in _errors(_INV, "getInventoryLocation", "400")[
        ebay.ERR_LOCATION_NOT_FOUND]["description"]
    assert "24-hours" in re.sub(r"<[^>]+>", " ", _op(_ACC, "optInToProgram")[2]["description"])
    param = next(p for p in _op(_INV, "createInventoryLocation")[2]["parameters"]
                 if p["name"] == "merchantLocationKey")
    assert re.search(rf"Max length\s*</b>\s*:\s*{ebay.LOCATION_KEY_MAX}\b|Max length\s*:\s*"
                     rf"{ebay.LOCATION_KEY_MAX}\b", param["description"])
    assert len(ebay.LOCATION_KEY) <= ebay.LOCATION_KEY_MAX
    assert all(len(n) <= ebay.POLICY_NAME_MAX for n in ebay.POLICY_NAMES.values())


def test_every_archived_original_is_listed_with_its_source():
    listed = (_SPECS / "SOURCES.tsv").read_text(encoding="utf-8")
    for path in list(_SPECS.glob("*.json")) + list(_SPECS.glob("*.html")):
        assert path.name in listed, path.name


# ── 接口层 ───────────────────────────────────────────────────────────

@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr(oauth, "access_token", lambda c, kind=ebay.TOKEN_USER, force=False: "tok")


def err(error_id, status=400):
    return (status, {"errors": [{"errorId": error_id, "domain": "API_ACCOUNT",
                                 "category": "REQUEST", "message": "x"}]})


def test_opted_in_programs_reads_the_list_and_an_empty_account(monkeypatch, token):
    wire = Wire(monkeypatch, [(200, {"programs": [{"programType": "SELLING_POLICY_MANAGEMENT"},
                                                  {"programType": "OTHER"}]}),
                              (200, {"programs": []}), (200, {})])
    assert account_api.get_opted_in_programs(ctx()) == ["SELLING_POLICY_MANAGEMENT", "OTHER"]
    assert account_api.get_opted_in_programs(ctx()) == []
    assert account_api.get_opted_in_programs(ctx()) == []
    assert wire.requests[0].url.path == "/sell/account/v1/program/get_opted_in_programs"


def test_opt_in_sends_the_program_and_reads_already_exists_as_not_new(monkeypatch, token):
    wire = Wire(monkeypatch, [(200, {}), err(25803, 409)])
    assert account_api.opt_in_to_program(ctx(), ebay.PROGRAM_SELLING_POLICY) is True
    assert account_api.opt_in_to_program(ctx(), ebay.PROGRAM_SELLING_POLICY) is False
    req = wire.requests[0]
    assert (req.method, req.url.path) == ("POST", "/sell/account/v1/program/opt_in")
    assert json.loads(req.content) == {"programType": "SELLING_POLICY_MANAGEMENT"}


@pytest.mark.parametrize("create,path,field", [
    (account_api.create_fulfillment_policy, "/sell/account/v1/fulfillment_policy/", "fulfillmentPolicyId"),
    (account_api.create_payment_policy, "/sell/account/v1/payment_policy", "paymentPolicyId"),
    (account_api.create_return_policy, "/sell/account/v1/return_policy", "returnPolicyId"),
])
def test_create_policy_returns_the_new_id_and_a_201_without_one_is_unreadable(
        monkeypatch, token, create, path, field):
    wire = Wire(monkeypatch, [(201, {field: "6196932000", "warnings": []}), (201, {"name": "x"})])
    assert create(ctx(), {"name": "x"}) == "6196932000"
    assert (wire.requests[0].method, wire.requests[0].url.path) == ("POST", path)
    with pytest.raises(_client.EbayUnreadableError):            # 可能已经建了:不许当失败重建
        create(ctx(), {"name": "x"})


@pytest.mark.parametrize("lookup,path,field", [
    (account_api.get_fulfillment_policy_by_name,
     "/sell/account/v1/fulfillment_policy/get_by_policy_name", "fulfillmentPolicyId"),
    (account_api.get_payment_policy_by_name,
     "/sell/account/v1/payment_policy/get_by_policy_name", "paymentPolicyId"),
    (account_api.get_return_policy_by_name,
     "/sell/account/v1/return_policy/get_by_policy_name", "returnPolicyId"),
])
def test_policy_by_name_is_none_only_when_ebay_says_not_found(monkeypatch, token, lookup, path, field):
    wire = Wire(monkeypatch, [(200, {field: "55", "name": "Standard x"}), err(20404), err(20403)])
    assert lookup(ctx(), "EBAY_US", "Standard x")[field] == "55"
    req = wire.requests[0]
    assert req.url.path == path
    assert dict(req.url.params) == {"marketplace_id": "EBAY_US", "name": "Standard x"}
    assert lookup(ctx(), "EBAY_US", "Standard x") is None
    with pytest.raises(_client.EbayApiError):                   # 读不到 ≠ 没有
        lookup(ctx(), "EBAY_US", "Standard x")


def test_location_lookup_and_create(monkeypatch, token):
    wire = Wire(monkeypatch, [(200, {"merchantLocationKey": "main", "merchantLocationStatus": "ENABLED"}),
                              (404, ""), err(25805), (204, ""), err(25803), (409, "")])
    assert inventory.get_inventory_location(ctx(), "main")["merchantLocationKey"] == "main"
    assert inventory.get_inventory_location(ctx(), "main") is None
    assert inventory.get_inventory_location(ctx(), "main") is None
    body = {"location": {"address": {"postalCode": "97201", "country": "US"}}}
    assert inventory.create_inventory_location(ctx(), "main", body) is True
    assert inventory.create_inventory_location(ctx(), "main", body) is False
    assert inventory.create_inventory_location(ctx(), "main", body) is False
    create = wire.requests[3]
    assert (create.method, create.url.path) == ("POST", "/sell/inventory/v1/location/main")
    assert json.loads(create.content) == body


# ── 条款与请求体 ─────────────────────────────────────────────────────

def test_terms_are_parsed_and_normalized():
    terms = ebay_setup.parse_terms(TERMS)
    assert terms == {"handling_days": 2, "shipping_service": "USPSPriority", "shipping_carrier": None,
                     "returns_accepted": True, "return_days": 30, "return_payer": "BUYER",
                     "ship_from_zip": "97201", "ship_from_country": "US", "immediate_pay": None}


def test_missing_terms_are_all_listed_at_once_and_nothing_is_defaulted():
    with pytest.raises(ebay_setup.BadTerms) as e:
        ebay_setup.parse_terms({})
    text = "\n".join(e.value.problems)
    for key in ("handling_days", "shipping_service", "returns_accepted", "ship_from_zip",
                "ship_from_country"):
        assert f"缺 -p {key}=" in text


@pytest.mark.parametrize("over,needle", [
    ({"handling_days": "两天"}, "handling_days 要是不小于 0 的整数"),
    ({"shipping_service": "USPS Priority"}, "不像 eBay 的物流服务码"),
    ({"returns_accepted": "maybe"}, "returns_accepted 只能是 1 或 0"),
    ({"return_payer": "ebay"}, "return_payer 只能是 BUYER / SELLER"),
    ({"return_days": "0"}, "return_days 要是不小于 1 的整数"),
    ({"ship_from_country": "USA"}, "两位国家码"),
    ({"shipping_carrier": " "}, "shipping_carrier 给了却是空的"),
    ({"immediate_pay": "sure"}, "immediate_pay 只能是 1 或 0"),
])
def test_unreadable_terms_are_refused(over, needle):
    with pytest.raises(ebay_setup.BadTerms) as e:
        ebay_setup.parse_terms({**TERMS, **over})
    assert needle in "\n".join(e.value.problems)


def test_accepting_returns_needs_the_period_and_who_pays_and_refusing_them_takes_neither():
    with pytest.raises(ebay_setup.BadTerms) as e:
        ebay_setup.parse_terms({**{k: v for k, v in TERMS.items() if not k.startswith("return_")}})
    assert "缺 -p return_days=" in str(e.value) and "缺 -p return_payer=" in str(e.value)
    with pytest.raises(ebay_setup.BadTerms, match="不接受退货"):
        ebay_setup.parse_terms({**TERMS, "returns_accepted": "0"})
    none = ebay_setup.parse_terms({**{k: v for k, v in TERMS.items() if not k.startswith("return_")},
                                   "returns_accepted": "0"})
    assert ebay_setup.policy_body("return", "EBAY_US", none) == {
        "name": "Standard returns", "marketplaceId": "EBAY_US",
        "categoryTypes": [{"name": "ALL_EXCLUDING_MOTORS_VEHICLES"}], "returnsAccepted": False}


def test_the_three_bodies_and_the_location():
    terms = ebay_setup.parse_terms(TERMS)
    common = {"marketplaceId": "EBAY_US", "categoryTypes": [{"name": "ALL_EXCLUDING_MOTORS_VEHICLES"}]}
    assert ebay_setup.policy_body("fulfillment", "EBAY_US", terms) == {
        **common, "name": "Free standard shipping", "handlingTime": {"unit": "DAY", "value": 2},
        "shippingOptions": [{"costType": "FLAT_RATE", "optionType": "DOMESTIC", "shippingServices": [
            {"sortOrder": 1, "shippingServiceCode": "USPSPriority", "freeShipping": True,
             "shippingCost": {"currency": "USD", "value": "0.0"}}]}]}
    assert ebay_setup.policy_body("return", "EBAY_US", terms) == {
        **common, "name": "Standard returns", "returnsAccepted": True,
        "returnPeriod": {"unit": "DAY", "value": 30}, "returnShippingCostPayer": "BUYER"}
    assert ebay_setup.policy_body("payment", "EBAY_US", terms) == {**common, "name": "Standard payment"}
    assert ebay_setup.location_body(terms) == {
        "location": {"address": {"postalCode": "97201", "country": "US"}}}


def test_an_existing_policy_with_the_same_terms_is_not_a_difference():
    terms = ebay_setup.parse_terms(TERMS)
    body = ebay_setup.policy_body("fulfillment", "EBAY_US", terms)
    existing = {**body, "fulfillmentPolicyId": "9", "globalShipping": False,
                "handlingTime": {"unit": "DAY", "value": "2"},      # eBay 回字符串也算一致
                "shippingOptions": [{**body["shippingOptions"][0], "insuranceOffered": False}]}
    assert ebay_setup.policy_differences("fulfillment", existing, body) == []
    ret = ebay_setup.policy_body("return", "EBAY_US", terms)
    assert ebay_setup.policy_differences("return", {**ret, "refundMethod": "MONEY_BACK"}, ret) == []
    pay = ebay_setup.policy_body("payment", "EBAY_US", terms)
    assert ebay_setup.policy_differences("payment", {**pay, "immediatePay": True}, pay) == []


def test_differences_name_what_differs():
    terms = ebay_setup.parse_terms(TERMS)
    body = ebay_setup.policy_body("fulfillment", "EBAY_US", terms)
    slow = {**body, "handlingTime": {"unit": "DAY", "value": 5}}
    assert "处理时效" in ebay_setup.policy_differences("fulfillment", slow, body)[0]
    other = json.loads(json.dumps(body))
    other["shippingOptions"][0]["shippingServices"][0]["shippingServiceCode"] = "FedEx2Day"
    assert "国内物流服务" in ebay_setup.policy_differences("fulfillment", other, body)[0]
    ret = ebay_setup.policy_body("return", "EBAY_US", terms)
    assert "退货期限" in ebay_setup.policy_differences(
        "return", {**ret, "returnPeriod": {"unit": "DAY", "value": 60}}, ret)[0]
    assert "退货运费" in ebay_setup.policy_differences(
        "return", {**ret, "returnShippingCostPayer": "SELLER"}, ret)[0]
    loc = ebay_setup.location_body(terms)
    have = {"location": {"address": {"postalCode": "10001", "country": "us"}},
            "merchantLocationStatus": "DISABLED"}
    diff = ebay_setup.location_differences(have, loc)
    assert len(diff) == 2 and "邮编" in diff[0] and "不是启用" in diff[1]


# ── 工作流 ───────────────────────────────────────────────────────────

ACCT = {"name": "acct_a", "app": "app1", "env": "sandbox", "marketplace": "EBAY_US", "proxy": None}
PARAMS = {"account": "acct_a", **TERMS}


class World:
    """假的 eBay 账号状态:哪些程序开通了、有哪些政策、有没有仓位;记下每一次写。"""

    def __init__(self, monkeypatch):
        self.programs = [ebay.PROGRAM_SELLING_POLICY]
        self.opt_in_takes_effect = True
        self.policies: dict[str, dict] = {}
        self.location = None
        self.writes: list[tuple] = []
        self.saved: list[dict] = []
        self.create_errors: dict[str, Exception] = {}
        self.lands_anyway: set[str] = set()         # 建的时候报错,其实 eBay 已经建了
        m = monkeypatch.setattr
        m(wf.ebay_accounts, "load_accounts", lambda names=None: ([ACCT], {}, ""))
        m(wf.ebay_accounts, "set_setup", lambda account, **kw: self.saved.append(kw))
        m(wf.account_api, "get_opted_in_programs", lambda a: list(self.programs))
        m(wf.account_api, "opt_in_to_program", self._opt_in)
        m(wf.inventory, "get_inventory_location", lambda a, key: self.location)
        m(wf.inventory, "create_inventory_location", self._create_location)
        for kind in ebay.POLICY_KINDS:
            wf._LOOKUP[kind], wf._CREATE[kind] = self._lookup(kind), self._create(kind)
        self._restore = monkeypatch

    def _opt_in(self, account, program):
        self.writes.append(("opt_in", program))
        if self.opt_in_takes_effect:
            self.programs.append(program)
        return True

    def _lookup(self, kind):
        return lambda account, marketplace, name: self.policies.get(kind)

    def _create(self, kind):
        def create(account, body):
            self.writes.append(("create", kind))
            if kind in self.lands_anyway:
                self.policies[kind] = {**body, wf._ID_FIELD[kind]: f"late-{kind}"}
            if kind in self.create_errors:
                raise self.create_errors[kind]
            self.policies[kind] = {**body, wf._ID_FIELD[kind]: f"new-{kind}"}
            return f"new-{kind}"
        return create

    def _create_location(self, account, key, body):
        self.writes.append(("create", "location"))
        self.location = {**body, "merchantLocationKey": key, "merchantLocationStatus": "ENABLED"}
        return True

    def ids(self):
        out = {}
        for kw in self.saved:
            out.update({k: v for k, v in kw.items() if v})
        return out


@pytest.fixture
def world(monkeypatch):
    lookups, creates = dict(wf._LOOKUP), dict(wf._CREATE)
    yield World(monkeypatch)
    wf._LOOKUP.update(lookups)
    wf._CREATE.update(creates)


def test_a_fresh_account_gets_everything_created_and_recorded(world):
    world.programs = []
    text = wf.run(dict(PARAMS))
    assert world.writes == [("opt_in", "SELLING_POLICY_MANAGEMENT"), ("create", "payment"),
                            ("create", "return"), ("create", "fulfillment"), ("create", "location")]
    assert world.ids() == {"opted_in": True, "payment_policy_id": "new-payment",
                           "return_policy_id": "new-return",
                           "fulfillment_policy_id": "new-fulfillment",
                           "merchant_location_key": "main"}
    assert "开通完成" in text.splitlines()[0] and "ebay_list_new --dry-run" in text


def test_running_again_creates_nothing_and_adopts_what_is_there(world):
    wf.run(dict(PARAMS))
    world.writes.clear()
    world.saved.clear()
    text = wf.run(dict(PARAMS))
    assert world.writes == []                                   # 可重入:不会建出第二套
    assert world.ids()["fulfillment_policy_id"] == "new-fulfillment"
    assert text.count("已有且一致") == 4


def test_dry_run_only_looks_and_prints_what_it_would_send(world):
    world.programs = []
    text = wf.run({**PARAMS, "dry_run": True})
    assert world.writes == [] and world.saved == []
    assert "[空跑]" in text.splitlines()[0]
    assert "还没开通,真跑时会申请开通" in text and text.count("将新建") == 4
    assert '"shippingServiceCode": "USPSPriority"' in text
    assert '"postalCode": "97201"' in text


def test_an_opt_in_that_has_not_taken_effect_stops_before_creating_policies(world):
    """eBay 处理开通申请最长 24 小时:没生效就别往下建,之后重跑。"""
    world.programs, world.opt_in_takes_effect = [], False
    text = wf.run(dict(PARAMS))
    assert world.writes == [("opt_in", "SELLING_POLICY_MANAGEMENT")] and world.saved == []
    assert "等 eBay 开通业务政策" in text.splitlines()[0] and "最长 24 小时" in text


def test_an_existing_policy_with_different_terms_is_neither_changed_nor_adopted(world):
    world.policies["return"] = {"returnPolicyId": "old", "returnsAccepted": True,
                                "returnPeriod": {"unit": "DAY", "value": 60},
                                "returnShippingCostPayer": "BUYER"}
    with pytest.raises(RuntimeError) as e:
        wf.run(dict(PARAMS))
    text = str(e.value)
    assert ("create", "return") not in world.writes
    assert "return_policy_id" not in world.ids()                # 没采用那个条款不同的
    assert world.ids()["payment_policy_id"] == "new-payment"    # 其它几项照常到位
    assert "退货政策没到位" in text.splitlines()[0] and "已有但条款不同" in text and "退货期限" in text


def test_a_create_with_no_clear_answer_is_looked_up_instead_of_resent(world):
    world.create_errors["fulfillment"] = _client.EbayTransportError(
        "acct_a POST /fulfillment_policy/", httpx.ReadTimeout("t"), maybe_sent=True, direct=True)
    world.lands_anyway.add("fulfillment")
    text = wf.run(dict(PARAMS))
    assert world.writes.count(("create", "fulfillment")) == 1   # 没重发
    assert world.ids()["fulfillment_policy_id"] == "late-fulfillment"
    assert "开通完成" in text.splitlines()[0]


def test_an_unknown_create_that_cannot_be_found_is_reported_as_unknown(world):
    world.create_errors["payment"] = _client.EbayUnreadableError("201 但没有 paymentPolicyId")
    with pytest.raises(RuntimeError) as e:
        wf.run(dict(PARAMS))
    assert world.writes.count(("create", "payment")) == 1
    assert "付款政策「Standard payment」:结果不明" in str(e.value)
    assert "payment_policy_id" not in world.ids()


def test_a_rejected_policy_is_reported_with_ebays_words_and_the_rest_continue(world):
    world.create_errors["fulfillment"] = _client.EbayApiError(
        400, [{"errorId": 20403, "message": "Invalid shippingServiceCode."}], "", "acct_a POST")
    with pytest.raises(RuntimeError) as e:
        wf.run(dict(PARAMS))
    assert "物流政策「Free standard shipping」:没建成" in str(e.value)
    assert ("create", "location") in world.writes and world.ids()["merchant_location_key"] == "main"


def test_an_account_level_problem_stops_everything(world):
    world.create_errors["payment"] = _client.EbayAccountDeadError("acct_a", "invalid_grant")
    with pytest.raises(RuntimeError) as e:
        wf.run(dict(PARAMS))
    assert "中止(凭证失效)" in str(e.value).splitlines()[0]
    assert world.writes == [("create", "payment")]


def test_a_failed_lookup_is_not_read_as_missing(world, monkeypatch):
    """读不到 ≠ 没有:查的时候出错就中断,绝不当成「没有」去新建。"""
    def boom(account, marketplace, name):
        raise _client.EbayApiError(500, [], "", "acct_a GET")
    wf._LOOKUP["payment"] = boom
    with pytest.raises(RuntimeError) as e:
        wf.run(dict(PARAMS))
    assert world.writes == [] and "中断(eBay500)" in str(e.value).splitlines()[0]


@pytest.mark.parametrize("params,needle", [
    ({}, "必须用 -p account="),
    ({"account": " "}, "必须用 -p account="),
    ({"account": "acct_a"}, "条款参数不全"),
])
def test_missing_account_or_terms_refuse_before_touching_ebay(world, params, needle):
    with pytest.raises(RuntimeError, match=needle):
        wf.run(params)
    assert world.writes == [] and world.saved == []


def test_an_unusable_account_fails_loudly(world, monkeypatch):
    monkeypatch.setattr(wf.ebay_accounts, "load_accounts",
                        lambda names=None: ([], {"acct_a": "还没授权(先跑 ebay_authorize)"}, ""))
    with pytest.raises(RuntimeError, match="还没授权"):
        wf.run(dict(PARAMS))


# ── 户口落库(沙箱 PG)───────────────────────────────────────────────

import os        # noqa: E402
import socket    # noqa: E402
import uuid      # noqa: E402

_PG_HOST, _PG_PORT = "127.0.0.1", 55432
_DSN = os.environ.get(
    "WALMART_TEST_PG_DSN",
    f"host={_PG_HOST} port={_PG_PORT} user=postgres dbname=walmart_data")


def _pg_up() -> bool:
    try:
        with socket.create_connection((_PG_HOST, _PG_PORT), timeout=1):
            return True
    except OSError:
        return False


needs_pg = pytest.mark.skipif(not _pg_up(), reason=f"沙箱 PG {_PG_HOST}:{_PG_PORT} 未启动")


@needs_pg
def test_pg_setup_fills_the_account_row_without_wiping_what_is_already_there(monkeypatch):
    import psycopg
    from services import ebay_accounts, ebay_conform
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    account = {**ACCT, "env": f"t_{uuid.uuid4().hex[:10]}"}
    try:
        assert ebay_accounts.account_row(account) is None
        ebay_accounts.set_setup(account, opted_in=True)
        ebay_accounts.set_setup(account, payment_policy_id="p1")
        ebay_accounts.set_setup(account, return_policy_id="r1", fulfillment_policy_id="f1")
        assert "发货仓位" in ebay_conform.account_gap(ebay_accounts.account_row(account))
        ebay_accounts.set_setup(account, merchant_location_key="main")
        ebay_accounts.set_setup(account)                        # 什么都没给:什么都不动
        row = ebay_accounts.account_row(account)
        assert row == {"payment_policy_id": "p1", "return_policy_id": "r1",
                       "fulfillment_policy_id": "f1", "merchant_location_key": "main"}
        assert ebay_conform.account_gap(row) == ""              # 上架的户口闸放行
        with psycopg.connect(_DSN) as c:
            first = c.execute(f"SELECT opted_in_at FROM {ebay.ACCOUNTS_TABLE} WHERE env = %s",
                              (account["env"],)).fetchone()[0]
        ebay_accounts.set_setup(account, opted_in=True)
        with psycopg.connect(_DSN) as c:
            again = c.execute(f"SELECT opted_in_at FROM {ebay.ACCOUNTS_TABLE} WHERE env = %s",
                              (account["env"],)).fetchone()[0]
        assert first is not None and again == first             # 开通时刻只记第一次
    finally:
        with psycopg.connect(_DSN) as c:
            c.execute(f"DELETE FROM {ebay.ACCOUNTS_TABLE} WHERE env = %s", (account["env"],))

