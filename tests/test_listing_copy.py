"""上架文案清洗:样本都取自 2026-11 ~ 12 的真实标题与五点(该改的 + 看着像但不许动的)。"""

import pytest

from services import listing_copy as c
from services import mp_mapper as m


@pytest.mark.parametrize("raw, want", [
    # 促销词:删掉,逗号和竖线收好
    ("Purple Flower Keepsake, Premium Quality", "Purple Flower Keepsake"),
    ("Goose Down Alternative, Premium Quality, All-Season Warmth",
     "Goose Down Alternative, All-Season Warmth"),
    ("Wine Bag | Premium Quality Single Bottle Carry", "Wine Bag | Single Bottle Carry"),
    ("Bulk Pack of Premium Quality, Eco-Friendly Paper for Art, and Packing",
     "Bulk Pack, Eco-Friendly Paper for Art, and Packing"),
    ("Foton Pearled Candle Bestsellers Gift", "Foton Pearled Candle Gift"),
    ("Kitchen Must-Have", "Kitchen"),
    ("Makeup Bag | Must - have for Teacher, Pencil Pouch", "Makeup Bag | for Teacher, Pencil Pouch"),
    ("Heavy Duty & Sturdy: A Must-Have Tool for Pool Owners",
     "Heavy Duty & Sturdy: A Tool for Pool Owners"),
    ("Cards & Must-Have Cruise Essentials. (A)", "Cards & Cruise Essentials. (A)"),
    # 体型称呼
    ("Reclining Chair for Heavy People,Big and Tall", "Reclining Chair,Big and Tall"),
    ("Desk Chairs for Heavy People 400lbs Reclining", "Desk Chairs 400lbs Reclining"),
    ("Office Chair for Heavy and Tall People, Black", "Office Chair, Black"),
    ("Recliner for Big Heavy Adults with Footrest", "Recliner with Footrest"),
    # clearance:讲空隙换成 space,讲清仓删掉
    ("Metal Bed Frame, 12.5-inch clearance, metal slats", "Metal Bed Frame, 12.5-inch space, metal slats"),
    ("Shelf for Tall Faucet (8.5\" CLEARANCE) White", "Shelf for Tall Faucet (8.5\" SPACE) White"),
    ("Storage, 34'' Toilet Clearance, Hidden Storage", "Storage, 34'' Toilet Space, Hidden Storage"),
    ("Rack, Ample Clearance, and Curved Hooks", "Rack, Ample Space, and Curved Hooks"),
    ("Bird Houses for Outside Clearance, Large Bird House", "Bird Houses for Outside, Large Bird House"),
    ("Towels 36 x 72 in Clearance Travel Towels Soft", "Towels 36 x 72 in Travel Towels Soft"),
    ("2x6 ft Clearance Banner Store Sale Sign", "2x6 ft Banner Store Sale Sign"),
    ("Chisel Tool, Offset for Clearance, Seam Cutter", "Chisel Tool, Offset, Seam Cutter"),
    # `$`:面值写成 Dollar,尾巴上的内部分类名整段去掉
    ("Rolled $100 Dollar Bill Patches", "Rolled 100 Dollar Bill Patches"),
    ("Cash Envelopes $500-$5000 | Budget Planner", "Cash Envelopes 500-5000 Dollar | Budget Planner"),
    ("Garland Gold $ Symbol Banner", "Garland Gold Dollar Symbol Banner"),
    ("Scuba Diving Mask, Black$$Sport & Recreation Other", "Scuba Diving Mask, Black"),
    ("Beige | deal as a table centerpiece", "Beige | ideal as a table centerpiece"),
    ("Fluffy Faux Cashmere Modern Vanity Chair", "Fluffy Plush Modern Vanity Chair"),
])
def test_title_is_reworded(raw, want):
    assert c.clean_title(raw) == want
    assert c.clean_title(want) == want                 # 再洗一遍不会接着变


@pytest.mark.parametrize("raw", [
    "Garage Sale Pricing Stickers, Yard Sale Signs",
    "Cruise Must Haves 2026, Beach Vacation Must Haves",
    "Heavy Duty Shelf Brackets for Heavy Books and Heavy Curtains",
    "Vibrating Alarm Clock for Heavy Sleepers",
    "Vehicle Deal Envelopes, 500 Pack", "Square Deal Quilt Pattern",
    "Amazon Parrots 2026 Wall Calendar",
    "Vanilla Cashmere Scented Candle, 14 oz", "100% Cashmere Throw Blanket",
    "Premium Sateen Weave, High Quality Cotton",
    "Heavy Women's Winter Coat Hanger", "  Two  spaces , kept  as-is ",
])
def test_lookalike_title_is_returned_byte_for_byte(raw):
    assert c.clean_title(raw) == raw


@pytest.mark.parametrize("raw, want", [
    # 只删叫买家去亚马逊的那一句,前后照留(句子之间没空格的也认)
    ("Comes with all the hardware.We also have install video on amazon to help installing."
     "During the installation, please let the rod extend.",
     "Comes with all the hardware. During the installation, please let the rod extend."),
    ("【Drill-Free】 No drilling required; assembly takes 3 minutes; support via Amazon message",
     "【Drill-Free】 No drilling required; assembly takes 3 minutes"),
    # 写在括号里的只删括号
    ("Tray with room for essentials (sold separately on Amazon).", "Tray with room for essentials."),
    # 「需要帮忙吗?」跟着它的下一句走
    ("Printed instructions included. Need help or missing parts? Contact us via Amazon",
     "Printed instructions included."),
    ("【Guarantee】: Welcome to choose our waterer cups. If any problem(quality, etc.) when you "
     "receive it, contact us via Amazon Message Center.",
     "【Guarantee】: Welcome to choose our waterer cups."),
    ("Refund or exchange within 30 days. For defects contact service ---abc@gmail.com",
     "Refund or exchange within 30 days."),
    # 靠上一句才成立的承诺一起删,不然就成了对所有订单的退换承诺
    ("We care about every customer. If you receive any damaged bottles, contact us via Amazon messages. "
     "We will promptly send a replacement or issue a full refund.", "We care about every customer."),
    ("Dries fast and never leaves lint. Send them back for a refund on Amazon. No questions asked!",
     "Dries fast and never leaves lint."),
    # 换词:大小写跟着原词,花体字也认
    ("PREMIUM QUALITY METAL: Our sign is crafted from steel", "QUALITY METAL: Our sign is crafted from steel"),
    ("This chair \U0001d41f\U0001d428\U0001d42b heavy people holds 500 lbs",
     "This chair \U0001d41f\U0001d428\U0001d42b big and tall people holds 500 lbs"),
    ("It gives tall and heavy users the room they need", "It gives big and tall users the room they need"),
    ("Cloud-Like Faux Cashmere: ultimate comfort", "Cloud-Like Plush: ultimate comfort"),
])
def test_bullet_is_reworded(raw, want):
    assert c.clean_line(raw) == want
    assert c.clean_line(want) == want


@pytest.mark.parametrize("raw", [
    "【Satisfaction】 Any problem, please click \"seller contact\" button in your Amazon account to email us.",
    "Also sold in Strawberry Scent On Amazon",
    "NOTE 1 - Due to Amazon's policy we cannot reach out first: 1. Go to \"Your Orders\" on Amazon. "
    "2. Find your order and click \"Get help\". 3. Click \"Contact seller.\"",
    "#1,049,120 in Home & Kitchen (See Top 100 in Home & Kitchen)", "#4,161 inVases",
])
def test_bullet_with_nothing_else_to_say_is_dropped(raw):
    assert c.clean_line(raw) == ""


@pytest.mark.parametrize("raw", [
    "Features Amazon Parrots and macaws in full color.",
    "Inspired by the Amazon rainforest. Works with Amazon Alexa.",
    "#1 choice for teachers: sturdy and bright",
    "Dia. 3.7'' x 0.24 inch. fits U.S. outlets", "Safe for heavy users of coffee",
    "If any part is damaged, please contact us for a replacement.",
])
def test_lookalike_bullet_is_returned_byte_for_byte(raw):
    assert c.clean_line(raw) == raw


def test_long_text_loses_page_leftovers():
    got = c.clean_long("From the brand\n[Image: https://m.media-amazon.com/x.jpg]\n"
                       "Product description\n[Image: https://m.media-amazon.com/y.png] Easy to pour.\n"
                       "#21,085 in Kitchen & Dining (See Top 100)")
    assert got.strip() == "Easy to pour."


def _product(**kw):
    return {"asin": "B0TEST0001", "title": "Office Chair for Heavy People, Premium Quality",
            "brand": None, "attrs": {
                "bullet_points": ["Holds up to 500 lbs with a reinforced steel base.",
                                  "Contact us via Amazon if anything is missing.",
                                  "Soft faux cashmere seat stays cool all day long.",
                                  "Five adjustable positions fit every desk height."],
                "long_description": "Product description\n[Image: https://m.media-amazon.com/a.jpg]\n"
                                    "Assembles in about ten minutes. Ships with all tools in the box."}, **kw}


def test_payload_copy_is_clean_and_still_meets_min_items():
    """删掉一条之后要补得回来,而且补进来的不带图片链接。"""
    spec = {"properties": {"keyFeatures": {"minItems": 4}, "seatMaterial": {"type": "string"},
                           "fabric": {"type": "string", "enum": ["Faux Cashmere"]},
                           "features": {"type": "array", "items": {"type": "string"}}}}
    out = m.finalize_visible("Office Chairs", {
        "seatMaterial": "Faux Cashmere", "fabric": "Faux Cashmere",
        "features": ["Premium quality foam"]}, spec, product=_product())
    assert out["productName"] == "Office Chair"
    assert len(out["keyFeatures"]) >= 4
    text = " ".join([out["productName"], out["shortDescription"], *out["keyFeatures"]]).lower()
    for bad in ("amazon", "cashmere", "heavy people", "premium quality", "http", "[image"):
        assert bad not in text, bad
    # LLM 照抄进属性的也换;带枚举的不动(改了就不是合法取值)
    assert out["seatMaterial"] == "Plush" and out["features"] == ["Quality foam"]
    assert out["fabric"] == "Faux Cashmere"


def test_html_description_still_pads_the_bullets():
    """详情是原样 HTML 时,`<img src=https…>` 不许让整行被当成带网址的句子删掉。"""
    html = ('<p><img src="https://m.media-amazon.com/images/I/x.jpg"/>Solid oak shelf that holds 50 lbs of books.</p>'
            "<ul><li>Rounded corners keep small children safe.</li><li>Mounting hardware is in the box.</li></ul>")
    out = m.force_amazon_copy({}, {"title": "Oak Shelf", "attrs": {"bullet_points": [], "description": html}},
                              min_features=3)
    assert len(out["keyFeatures"]) >= 3 and "http" not in " ".join(out["keyFeatures"])


def test_copy_edits_reports_where_and_stays_quiet_otherwise():
    assert m.copy_edits(_product()) == ["标题", "五点 2 条"]
    assert m.copy_edits({"title": "Steel Mug", "attrs": {"bullet_points": "Keeps heat.\nEasy grip."}}) == []
