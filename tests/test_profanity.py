"""粗口字面硬拒(services/profanity)+ L0 接线 + 在架只报数 + 看图定向档。"""

from types import SimpleNamespace

import pytest

from registry import resources
from services import audit_l3, audit_l4, audit_phase0, audit_reason, audit_rules, profanity
from services.audit_models import L1Info, ProductInfo
from tests.test_pfas_claims import _ctx, _Listed
from workflows import audit_replay, product_audit


@pytest.mark.parametrize("text", [
    "Not Everything Is A Big Fucking Deal", "HOLY SHIT Funny Flag",
    "Holy Sh*t You're 40", "You F*cking Did It", "Let That Sh!t Go",
    "F**k Cancer Mug", "WTF? What the F@ck", "ZERO FCKS GIVEN", "asshole repellent",
    "Go F&#42;ck Yourself",                              # HTML 实体写的星号
])
def test_明写与打码都命中(text):
    assert profanity.find(text), text


@pytest.mark.parametrize("text", [
    # 真实在架标题里长得像、其实不是的
    "F&K tools 40V charger", "Boiler probe FCK-2000", "Shiitake Mushroom Kit",
    "Scunthorpe United Scarf", "Cocktail Shaker", "Assorted Classic Glassware",
    "Range 32°F-212°F", "F-150 Floor Mats", "Bitch pad leash for dogs",
    "Damn Good Coffee", "What the Hell Hot Sauce", "Full Sheet Cake Pan",
    "see https://m.media-amazon.com/images/I/71fUck9xL._AC_.jpg",
])
def test_碰巧同形与弱脏字不命中(text):
    assert profanity.find(text) is None, text


def test_审核硬拒_类别自报且进装配期对表():
    p = ProductInfo(asin="B0T", title="Wood Sign",
                    bullet_points=["a", "b", "c", "d", "e", "It says Holy Sh*t"])
    (h,) = audit_phase0.check(p, _ctx()).hits
    assert (h.rule_code, h.penalty) == ("phase0_profanity", -100)
    assert h.detail["category"] == resources.AUDIT_OFFENSIVE_POLICY == "Offensive Content"
    assert "Sh*t" in h.detail["matched"] and h.detail["field"] == "bullet"
    assert "粗口" in audit_reason.explain_hit(h.rule_code, h.detail)
    assert ((resources.AUDIT_OFFENSIVE_POLICY, "AUDIT_OFFENSIVE_POLICY")
            in audit_rules.RULE_POLICIES)


@pytest.mark.parametrize("path,blocked", [
    ("Books > Humor", False), ("CDs & Vinyl > Rap", False),   # 政策另有明文,交 L3
    ("Home & Kitchen > Wall Art", True), ("", True)])
def test_书与影音不走这条(path, blocked):
    p = ProductInfo(asin="B0T", title="Unf*ck Yourself", amazon_category_path=path)
    assert audit_phase0.check(p, _ctx()).blocked is blocked


def test_在架的品命中粗口只报数():
    r = audit_phase0.check(ProductInfo(asin="B0T", title="Holy Shit Mug"), _ctx())
    oc = SimpleNamespace(all_hits=r.hits)
    assert product_audit._report_only(_Listed(True), "B0T", oc) == "phase0_profanity"
    assert product_audit._report_only(_Listed(False), "B0T", oc) is None


# ── 看图定向档(l4=risk) ───────────────────────────────────────────────────

@pytest.mark.parametrize("pt,title,want", [
    ("Party Banners", "Happy Birthday Banner", True),          # 类目:可印图案的东西
    ("Decorative Signs", "Metal Sign 8x12", True),
    ("Desk Chairs", "Ergonomic Office Chair", False),
    ("Shower Hoses", "Stainless Steel Hose 59 inch", False)])
def test_定向档按类目与标题挑(pt, title, want):
    assert audit_l4.needs_vision(L1Info(walmart_product_type=pt),
                                 ProductInfo(asin="B0T", title=title)) is want


@pytest.mark.parametrize("kw,pt,called", [
    ({"run_l4": False}, "Party Banners", 0),
    ({"run_l4": True}, "Desk Chairs", 1),                       # on:全看
    ({"run_l4": True, "l4_risk": True}, "Desk Chairs", 0),      # risk:不挑中就不看
    ({"run_l4": True, "l4_risk": True}, "Party Banners", 1)])
def test_audit_one_三档(monkeypatch, kw, pt, called):
    n = []
    monkeypatch.setattr(audit_l4, "judge_l4", lambda *a, **k: n.append(1) or
                        audit_l4.L4Result(verdict="reject"))
    monkeypatch.setattr(audit_rules, "resolve_pt", lambda *a, **k: L1Info(
        walmart_product_type=pt, pt_source="mapping", pt_confidence="高"))
    monkeypatch.setattr(audit_rules.audit_l2, "evaluate", lambda *a, **k:
                        SimpleNamespace(verdict="pass", score_final=100, hits=[]))
    monkeypatch.setattr(audit_l3, "judge_l3", lambda *a, **k:
                        SimpleNamespace(verdict="pass", hits=[], score=100, detail=""))
    out = audit_rules.audit_one(ProductInfo(asin="B0T", title="Thing"), _ctx(),
                                conn=object(), **kw)
    assert len(n) == called
    assert out.verdict == ("reject" if called else "pass")
    assert (out.l4 is None) is (not called)


@pytest.mark.parametrize("mod,parse", [(product_audit, product_audit._parse_opts),
                                       (audit_replay, audit_replay._parse_params)])
def test_l4_参数_非法值要炸(mod, parse):
    with pytest.raises(ValueError, match="l4 只支持"):
        parse({"l4": "yes"})
    parse({"l4": "risk"})
    assert product_audit._parse_opts({"l4": "risk"}).l4_risk is True
    assert product_audit._parse_opts({"l4": "on"}).l4_risk is False
    assert product_audit._parse_opts({}).run_l4 is False


# ── 固定考卷(audit_replay -p set=labeled) ────────────────────────────────

def _policy_names():
    import re
    from registry import paths
    return [re.search(r"^# (.+)$", f.read_text(encoding="utf-8"), re.M).group(1).strip()
            for f in paths.policy_pages_dir("en").glob("*.md")]


def test_固定考卷_读得进且每个类别都在政策表里():
    from registry import paths
    path = paths.audit_seed_file(resources.AUDIT_LABELED_SET)
    rows = audit_replay.labeled_samples(path, _policy_names())
    neg = [r for r in rows if r.source == "neg"]
    assert len(neg) > 700 and len(rows) - len(neg) > 300
    assert len({r.asin for r in rows}) == len(rows)
    assert {r.stratum.split("·")[0] for r in neg} == {"文案", "只有图"}
    assert all(r.expected_verdict == "reject" and r.reason for r in neg)
    assert all(r.expected_category is None for r in rows if r.source == "pos")


def test_固定考卷_类别对不上政策表就炸():
    from registry import paths
    path = paths.audit_seed_file(resources.AUDIT_LABELED_SET)
    with pytest.raises(RuntimeError, match="不在政策表里"):
        audit_replay.labeled_samples(path, ["Offensive Content"])


def test_固定考卷_未识别的集合名要炸():
    with pytest.raises(ValueError, match="set 只支持"):
        audit_replay._parse_params({"set": "labelled"})
    assert audit_replay._parse_params({"set": "labeled"}).labeled is True
