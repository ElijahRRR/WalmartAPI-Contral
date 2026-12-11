"""eBay 账号开通用的请求体构造与比对(设计 §二 ebay_bootstrap_account)。

输入是所有者给的几个业务值(「条款」),输出是三份业务政策与发货仓位的请求体。
字段名、取值、哪些必填都照官方规范原件与存档的官方指南页(出处见
registry.ebay「账号开通」一节);本模块不调接口。

条款没有默认值:处理时效、退货、发货地、物流服务都是经营决定,少一个就报缺什么。
"""

import re

from registry import ebay

_COUNTRY = re.compile(r"^[A-Z]{2}$")        # 规范 Address.country:两位 ISO 3166 国家码
_SERVICE = re.compile(r"^[A-Za-z0-9_]+$")   # 物流服务码是 eBay 预定义的枚举值,不含空白


class BadTerms(Exception):
    """条款缺了或读不懂。`problems` 是逐条说明。"""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__(";".join(problems))


def _int(raw, label: str, problems: list[str], *, minimum: int) -> int | None:
    text = str(raw).strip()
    if not text.isdigit() or int(text) < minimum:
        problems.append(f"{label} 要是不小于 {minimum} 的整数,给的是 {raw!r}")
        return None
    return int(text)


def _bool(raw, label: str, problems: list[str]) -> bool | None:
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes"):
        return True
    if text in ("0", "false", "no"):
        return False
    problems.append(f"{label} 只能是 1 或 0,给的是 {raw!r}")
    return None


def parse_terms(params: dict) -> dict:
    """输入:工作流参数 → 输出:条款 dict;缺了或读不懂抛 BadTerms(一次列全)。

    必填:handling_days、shipping_service、returns_accepted、ship_from_zip、
    ship_from_country;接受退货时还要 return_days、return_payer。
    可选:shipping_carrier、immediate_pay(不给就不传,由 eBay 取它自己的缺省)。
    """
    problems: list[str] = []

    def need(key: str, label: str) -> str | None:
        value = str(params.get(key, "")).strip()
        if not value:
            problems.append(f"缺 -p {key}=({label})")
            return None
        return value

    terms: dict = {}
    raw = need("handling_days", "处理时效:付款后几个工作日内发货")
    if raw is not None:
        terms["handling_days"] = _int(raw, "handling_days", problems, minimum=0)
    raw = need("shipping_service", "物流服务码,eBay 预定义的 shippingServiceCode")
    if raw is not None:
        if not _SERVICE.match(raw):
            problems.append(f"shipping_service 不像 eBay 的物流服务码:{raw!r}")
        terms["shipping_service"] = raw
    carrier = str(params.get("shipping_carrier", "")).strip()
    if "shipping_carrier" in params and not carrier:
        problems.append("shipping_carrier 给了却是空的")
    terms["shipping_carrier"] = carrier or None

    raw = need("returns_accepted", "是否接受退货:1 或 0")
    accepted = _bool(raw, "returns_accepted", problems) if raw is not None else None
    terms["returns_accepted"] = accepted
    terms["return_days"] = terms["return_payer"] = None
    if accepted:
        raw = need("return_days", "退货期限,天")
        if raw is not None:
            terms["return_days"] = _int(raw, "return_days", problems, minimum=1)
        raw = need("return_payer", "退货运费谁付:BUYER 或 SELLER")
        if raw is not None:
            if raw.upper() not in ebay.RETURN_PAYERS:
                problems.append(f"return_payer 只能是 {' / '.join(ebay.RETURN_PAYERS)},给的是 {raw!r}")
            terms["return_payer"] = raw.upper()
    elif accepted is False:
        for key in ("return_days", "return_payer"):
            if key in params:
                problems.append(f"不接受退货(returns_accepted=0)时不要给 {key}")

    raw = need("ship_from_zip", "发货地邮编")
    terms["ship_from_zip"] = raw
    raw = need("ship_from_country", "发货地国家,两位国家码,如 US")
    if raw is not None:
        if not _COUNTRY.match(raw.upper()):
            problems.append(f"ship_from_country 要是两位国家码,给的是 {raw!r}")
        terms["ship_from_country"] = raw.upper()

    terms["immediate_pay"] = None
    if "immediate_pay" in params:
        terms["immediate_pay"] = _bool(params["immediate_pay"], "immediate_pay", problems)
    if problems:
        raise BadTerms(problems)
    return terms


def _common(kind: str, marketplace: str) -> dict:
    name = ebay.POLICY_NAMES[kind]
    assert len(name) <= ebay.POLICY_NAME_MAX, name
    return {"name": name, "marketplaceId": marketplace,
            "categoryTypes": [{"name": ebay.CATEGORY_TYPE_ALL}]}


def policy_body(kind: str, marketplace: str, terms: dict) -> dict:
    """输入:政策种类 + 站点 + 条款 → 输出:对应的 *PolicyRequest 请求体。

    物流政策:一个国内固定运费选项,免运费(eBay 运费恒为 0,价格里已含运费)。
    金额是字符串(规范 Amount.value 的类型),时长的数值是整数(TimeDuration.value)。
    """
    body = _common(kind, marketplace)
    if kind == "fulfillment":
        service = {"sortOrder": 1, "shippingServiceCode": terms["shipping_service"],
                   "freeShipping": True,
                   "shippingCost": {"currency": ebay.CURRENCY[marketplace], "value": "0.0"}}
        if terms.get("shipping_carrier"):
            service["shippingCarrierCode"] = terms["shipping_carrier"]
        body["handlingTime"] = {"unit": ebay.TIME_UNIT_DAY, "value": terms["handling_days"]}
        body["shippingOptions"] = [{"costType": ebay.SHIP_COST_FLAT,
                                    "optionType": ebay.SHIP_OPTION_DOMESTIC,
                                    "shippingServices": [service]}]
    elif kind == "return":
        body["returnsAccepted"] = bool(terms["returns_accepted"])
        if terms["returns_accepted"]:
            body["returnPeriod"] = {"unit": ebay.TIME_UNIT_DAY, "value": terms["return_days"]}
            body["returnShippingCostPayer"] = terms["return_payer"]
    elif kind == "payment":
        if terms.get("immediate_pay") is not None:
            body["immediatePay"] = terms["immediate_pay"]
    else:
        raise ValueError(kind)
    return body


def location_body(terms: dict) -> dict:
    """输入:条款 → 输出:createInventoryLocation 的请求体(InventoryLocationFull)。

    规范:仓库型仓位只要「邮编 + 国家」;不传 locationTypes 缺省就是仓库,不传
    merchantLocationStatus 建成后自动启用。
    """
    return {"location": {"address": {"postalCode": terms["ship_from_zip"],
                                     "country": terms["ship_from_country"]}}}


def _duration(value) -> tuple:
    value = value if isinstance(value, dict) else {}
    number = value.get("value")
    return (str(value.get("unit")), int(number) if str(number).isdigit() else number)


def policy_differences(kind: str, existing: dict, body: dict) -> list[str]:
    """输入:eBay 上已有的同名政策 + 我们要建的请求体 → 输出:条款对不上的地方(空 = 一致)。

    只比条款决定的那几项;eBay 自己补上的字段不算差异。
    """
    out = []
    if kind == "fulfillment":
        if _duration(existing.get("handlingTime")) != _duration(body["handlingTime"]):
            out.append(f"处理时效:现有 {existing.get('handlingTime')},要求 {body['handlingTime']}")
        want = body["shippingOptions"][0]["shippingServices"][0]
        services = [s for o in existing.get("shippingOptions") or []
                    if isinstance(o, dict) and o.get("optionType") == ebay.SHIP_OPTION_DOMESTIC
                    for s in o.get("shippingServices") or [] if isinstance(s, dict)]
        codes = [s.get("shippingServiceCode") for s in services]
        if codes != [want["shippingServiceCode"]]:
            out.append(f"国内物流服务:现有 {codes},要求 [{want['shippingServiceCode']}]")
        elif services[0].get("freeShipping") is not True:
            out.append("国内物流服务:现有的不是免运费")
    elif kind == "return":
        if bool(existing.get("returnsAccepted")) != body["returnsAccepted"]:
            out.append(f"是否接受退货:现有 {existing.get('returnsAccepted')},要求 {body['returnsAccepted']}")
        elif body["returnsAccepted"]:
            if _duration(existing.get("returnPeriod")) != _duration(body["returnPeriod"]):
                out.append(f"退货期限:现有 {existing.get('returnPeriod')},要求 {body['returnPeriod']}")
            if existing.get("returnShippingCostPayer") != body["returnShippingCostPayer"]:
                out.append(f"退货运费:现有 {existing.get('returnShippingCostPayer')},"
                           f"要求 {body['returnShippingCostPayer']}")
    elif kind == "payment":
        if "immediatePay" in body and bool(existing.get("immediatePay")) != body["immediatePay"]:
            out.append(f"是否要求立即付款:现有 {existing.get('immediatePay')},要求 {body['immediatePay']}")
    return out


def location_differences(existing: dict, body: dict) -> list[str]:
    """输入:eBay 上已有的仓位 + 我们要建的请求体 → 输出:对不上的地方(空 = 一致)。"""
    have = ((existing.get("location") or {}).get("address") or {})
    want = body["location"]["address"]
    out = [f"{label}:现有 {have.get(key)!r},要求 {want[key]!r}"
           for label, key in (("邮编", "postalCode"), ("国家", "country"))
           if str(have.get(key) or "").strip().upper() != str(want[key]).strip().upper()]
    status = existing.get("merchantLocationStatus")
    if status and status != "ENABLED":      # 规范 merchantLocationStatus:"Default: ENABLED"
        out.append(f"仓位状态是 {status},不是启用")
    return out
