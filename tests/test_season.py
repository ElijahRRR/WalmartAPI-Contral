"""过季判定(services/season):标题怎么认季节、每一季哪天卖完、写明年份的、送礼的说法不算。

标题都照真实在架款的写法编(去掉了品牌)。季节词蹭在后面的、颜色叫 fall 的,误下一款就是白丢一个货位;
真过了季的漏掉,货位就要空占大半年。
"""

import datetime as dt
import re

import pytest

from services import season

XMAS = dt.date(2026, 12, 24)
DECOR = "1055398,13679381,2229575011"


def _seasons(title, node="1055398"):
    return season.seasons(title, node)


# ── 是不是季节款 ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("title, want", [
    ("Christmas Silicone Molds for Chocolate, Baking & Plaster Crafts", ("圣诞",)),
    ("60PCS Wooden Christmas Ornaments for Crafts, DIY Wood Slices", ("圣诞",)),
    ("Stocking Stuffers for Kids Christmas Crafts, 24 Pack Foam Ornaments", ("圣诞",)),
    ("Halloween Crow Raven Static Window Clings, 6Pcs Spooky Black Bird Window Stickers", ("万圣节",)),
    ("Fall Tablecloth Round 60 Inch Plaid Thanksgiving Table Cloth | Autumn Polyester Table Cover", ("秋季",)),
    ("Graduation Decorations Maroon White Graduation Party Decorations", ("毕业季",)),
    ("Happy New Year Banner Backdrop, New Years Eve Party Supplies", ("跨年",)),
    ("Easter Basket Grass, 6 Colors Shredded Paper", ("复活节",)),
    ("St Patricks Day Garland Shamrock Bunting", ("圣帕特里克节",)),
    ("4th of July Bunting Flags, Patriotic Porch Fans", ("独立日",)),
    # 同一个节的别的写法
    ("New Year Eyeglasses Noise Makers Top Hats, Black Gold NYE Party Favors, 12 Guests", ("跨年",)),
    ("New Year’s Party Supplies, Photo Booth Props", ("跨年",)),
    ("Lunar New Year Red Envelopes", ("农历新年",)),
    ("July 4th Decorations Wreath for Front Door", ("独立日",)),
    ("Saint Patrick's Day Decorations Green Garland", ("圣帕特里克节",)), ("St. Patty’s Day Bead Necklaces", ("圣帕特里克节",)),
    ("Happy Thanksgiving Banner, Give Thanks Party Decorations", ("秋季",)),                                                 # 写明感恩节的,一个词就够
    ("Hanukkah Decorations, Hanukkah Kitchen Bathroom Decor, 2 Pack Towels", ("光明节",)),
])
def test_a_title_that_leads_with_the_season_is_seasonal(title, want):
    assert _seasons(title) == want


@pytest.mark.parametrize("title", [
    "Dog 16oz Water Bottle with Handle & Straw for Boys, Dog Tumblers for Men | Christmas Birthday Gifts, Double Wall",      # 后面蹭一次
    "Nurse Gifts for Women, Throw Blankets 50x60, RN Gifts, Christmas Thanksgiving Birthday Gifts for Coworkers",
    "Christmas Gifts for Dad, Funny Coffee Mug from Daughter",                                                              # 送礼的说法
    "Stocking Stuffers for Men, Multitool Pen Set", "Stocking Stuffers for Adults Christmas, Mini Flashlight Keychain",
    "Secret Santa Gifts for Coworkers, Funny Office Desk Sign", "Christmas White Elephant Gifts for Adults, Funny Mug",
    "Christmas Housewarming Gifts for Women, Bamboo Cutting Board Set", "New Year's Gifts for Women, Spa Basket",
    "Christmas Tree Storage Bag, Waterproof Xmas Tree Bag for 9ft Artificial Christmas Trees",                               # 过了节才是买的时候
    "Storage Bins with Lids for Christmas Decorations 3 Pack",
    "Fall Protection Harness Kit with Lanyard", "Fall Limiter 11 ft Self-Retracting Lanyard, Personal Fall Limiter",         # 防坠落
    "Bed Alarms and Fall Prevention for Elderly, Fall Alarm Mat", "Roofing Harness Kit, Fall-Protection Harness, Fall-Arrest Lanyard",
    "Horizontal Burnt Orange Fall Sheer Curtains for Window 52x63in",                                                        # 只有一个 fall
    "Fall Winter Spring Summer Four Seasons Wreath with Maple Leaves", "Fall Winter Throw Blanket Sherpa Fleece Cozy Autumn Winter Blanket",
    "Santa Fe Style Area Rug 5x7", "Santa Muerte Statue Resin Figurine 9 Inch", "Reindeer Moss Preserved 8oz for Planters",
    "Arctic Goddess Reindeer Organ Supplement for Women, 90 Caps",
    "Shamrock Green Satin Ribbon 1 Inch x 50 Yards", "Glass Beaker with Graduation Marks 500ml",
    "250 Pack American Flag Toothpicks", "Map of America 250 Piece Jigsaw Puzzle for Adults", "250 Birthday Party Invitations with Envelopes",
    "", "Large Floor Squeegee for Concrete"])
def test_a_passing_mention_is_not_seasonal(title):
    assert _seasons(title) == () and season.off(title, None, XMAS) is None


def test_gift_bags_and_wrap_are_real_christmas_goods():
    """「Christmas gifts for women」是送礼的说法,「Christmas gift bags」是圣诞用品。"""
    assert _seasons("Christmas Gift Bags Assorted Sizes 24 Pack with Tags") == ("圣诞",)
    assert _seasons("Unique Christmas Gifts for Women, Spa Basket") == ()


def test_the_seasonal_decor_category_counts_wherever_the_word_is():
    late = "20 Inch Plush Faux Fur Tree Skirt with Snowflakes and Sequins, Double Layer Backing for Christmas"
    assert len(late[:late.index("Christmas")]) > season.FRONT
    assert _seasons(late) == () and _seasons(late, DECOR) == ("圣诞",)
    assert _seasons("Plain Faux Fur Tree Skirt", DECOR) == ()                       # 类目对,标题里没有季节词:认不出是哪一季


def test_the_library_filter_never_drops_a_seasonal_title():
    """`MAYBE` 在库里先筛一遍:每一季的词它都要认得,漏了的款候选池里就拦不住。"""
    maybe = re.compile(season.MAYBE, re.I)
    for words in ("Christmas", "Xmas", "X-Mas", "Santa Claus", "Reindeer", "Advent Calendar", "Nativity", "Gingerbread", "Grinch",
                  "Happy Holidays", "Halloween", "Trick or Treat", "Trunk or Treat", "Jack O Lantern", "Thanksgiving", "Autumn", "Pumpkin",
                  "Fall", "Hanukkah", "Chanukah", "New Years Eve", "Happy New Year", "Chinese New Year", "Lunar New Year", "Valentine",
                  "Mardi Gras", "St. Patricks", "Saint Patrick", "St. Patty", "Shamrock", "Leprechaun", "Easter", "Graduation",
                  "Class of 2027", "4th of July", "4th July", "Fourth of July", "July 4th", "Independence Day",
                  "250th Anniversary", "America 250", "1776-2026", "2026 Wall Calendar", "2026 Weekly Planner", "2026 Agenda",
                  "2026 Appointment Book"):
        assert maybe.search(words), words


# ── 过没过季 ────────────────────────────────────────────────────────────────

def _off(title, y, m, d, node="1055398"):
    x = season.off(title, node, dt.date(y, m, d))
    return x and (x.name, str(x.ended)[5:], x.back and str(x.back)[5:])


@pytest.mark.parametrize("day, want", [
    ((2026, 9, 1), None), ((2026, 12, 20), None), ((2026, 12, 21), ("圣诞", "12-20", "09-01")),
    ((2027, 7, 2), ("圣诞", "12-20", "09-01")), ((2027, 7, 3), None), ((2027, 9, 1), None)])      # 离开卖 60 天以内不算
def test_christmas_goods_expire_five_days_before_christmas_and_return_in_july(day, want):
    assert _off("Christmas Silicone Molds for Chocolate", *day) == want


@pytest.mark.parametrize("title, day, want", [
    ("Halloween Window Clings", (2026, 10, 26), None), ("Halloween Window Clings", (2026, 10, 27), ("万圣节", "10-26", "08-01")),
    ("Fall Autumn Maple Leaf Table Runner", (2026, 11, 21), None), ("Fall Autumn Maple Leaf Table Runner", (2026, 11, 22), ("秋季", "11-21", "08-01")),
    ("Easter Basket Grass", (2027, 3, 23), None), ("Easter Basket Grass", (2027, 3, 24), ("复活节", "03-23", "02-14")),
    ("Easter Basket Grass", (2026, 12, 24), None), ("Valentines Day Garland", (2026, 12, 24), None),                      # 马上要开卖的
    ("4th of July Bunting", (2026, 12, 24), ("独立日", "06-29", "04-15")), ("4th of July Bunting", (2027, 2, 14), None)])
def test_each_season_has_its_own_last_day(title, day, want):
    assert _off(title, *day) == want


def test_a_product_for_two_seasons_stays_while_either_is_open():
    title = "Halloween Thanksgiving Fall Pumpkin Garland"
    assert _seasons(title) == ("万圣节", "秋季")
    assert _off(title, 2026, 11, 10) is None and _off(title, 2026, 12, 24) == ("秋季", "11-21", "08-01")              # 报最近结束的那一季


def test_goods_that_sell_long_after_the_season_are_ordinary_goods():
    """过季满 14 天以后还有店卖出过的,当普通货:在架的不下,没上的也照常能上。"""
    title, today = "Halloween Coffin Shelf", dt.date(2026, 12, 24)                                                     # 10-26 过季
    for f in (season.off, season.too_late):
        assert f(title, None, today, dt.date(2026, 11, 8)) and f(title, None, today, dt.date(2026, 11, 9)) is None
    assert season.too_late("Christmas Mug", None, dt.date(2026, 12, 5), dt.date(2026, 12, 4))                         # 季末卖得好不算


def test_a_year_in_the_title_means_that_year_only():
    assert _off("Christmas Gift Baskets 2026, Xmas Hamper", 2026, 12, 10) is None
    assert _off("Christmas Ornament 2026 Keepsake", 2026, 12, 24) == ("圣诞", "12-20", None)                          # 明年没人买 2026 年的
    assert _off("Class of 2026 Graduation Banner", 2026, 12, 24) == ("毕业季", "06-20", None)
    assert _off("Class of 2027 Graduation Banner", 2026, 12, 24) is None                                              # 还没到它的那一季
    for title in ("Christmas Lights Timer 2026 Upgraded", "Christmas Projector Lights Newest 2026 Snowflake"):
        assert _off(title, 2026, 12, 24) == ("圣诞", "12-20", "09-01"), title                                          # 说的是哪年出的款
    for title in ("Christmas Tea Lights Battery Operated, 2032 Batteries Included", "Christmas Candles with CR-2032 Cells"):
        assert _off(title, 2026, 12, 24) == ("圣诞", "12-20", "09-01"), title                                          # 电池型号
    assert _off("2026 New Years Eve Party Hats", 2026, 12, 24) == ("跨年", "12-26", None)                             # 「New Year」不是「新款」
    assert _off("2027 New Year’s Party Hats", 2026, 12, 24) is None


def test_calendars_and_planners_expire_with_their_year():
    """卖到写的那一年 3 月 1 日:年都过了两个月,没人再买这一年的日历。"""
    assert _off("2027 Wall Calendar Monthly", 2026, 12, 24) is None and _off("2027 Wall Calendar Monthly", 2027, 3, 1) is None
    for title in ("2027 Wall Calendar Monthly", "2026-2027 Academic Planner", "Academic Planner 2026-27, July to June"):
        assert _off(title, 2027, 3, 2) == ("2027 年的日历、计划本", "03-01", None) and _off(title, 2026, 8, 1) is None, title
    assert _off("2026 Wall Calendar Monthly", 2026, 12, 24) == ("2026 年的日历、计划本", "03-01", None)
    assert _off("2027 Calendar with Christmas Scenes", 2026, 12, 24) is None
    assert _off("Undated Weekly Planner Notebook", 2027, 3, 2) is None
    assert _off("Advent Calendar 2026 for Kids", 2026, 12, 24) == ("圣诞", "12-20", None)


def test_the_250th_anniversary_happens_once():
    for title in ("America 250th Anniversary Garden Flag", "USA 250 Anniversary Keepsake Box", "USA 250 Years Anniversary Flag",
                  "1776-2026 Patriotic Banner"):
        assert _off(title, 2026, 5, 1) is None and _off(title, 2026, 12, 24) == ("建国 250 年", "06-29", None), title


@pytest.mark.parametrize("year, easter, thanksgiving", [(2025, "04-20", "11-27"), (2026, "04-05", "11-26"), (2027, "03-28", "11-25"),
                                                        (2028, "04-16", "11-23")])
def test_moving_holidays(year, easter, thanksgiving):
    assert str(season.easter(year))[5:] == easter and str(season._thanksgiving(year))[5:] == thanksgiving


def test_nothing_is_listed_three_weeks_before_its_season_ends():
    """12-05 上架的圣诞款,等有人看就过季了:在架的留着,新的不再上。"""
    title, day = "Christmas Silicone Molds for Chocolate", dt.date(2026, 12, 5)
    assert season.off(title, None, day) is None and str(season.too_late(title, None, day)) == "圣诞,12-20 过季,09-01 再开卖"
    assert season.too_late(title, None, dt.date(2026, 11, 29)) is None and season.too_late("Coffee Mug", None, day) is None
    assert str(season.too_late("Christmas Ornament 2026", None, day)) == "圣诞,12-20 过季,以后没有这一季了"
