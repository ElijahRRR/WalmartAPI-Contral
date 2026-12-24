"""过季款:标题写的是哪个节日、季节的货,今天还在不在它的销售期里。

输入→输出:标题 + 亚马逊类目 ID 链 + 哪一天(+ 最近一次卖出是哪天)→ `Off`(哪一季、哪天过的、下一季哪天开卖);
不是季节款、正在季内、离下一季开卖不远、或者过了季还在卖的 = None。
**纯函数**:不连库、不调接口。「什么算过季」只有这一处:在架的该不该下看 `off()`(`services/store_review`),
还没上的该不该上看 `too_late()`(`store_review.ahead` 的高产货、`services/product_pool` 的候选池)。

怎么认(2026-12-24 用 2,833 个在架款的真标题核对过,其中 1,000 款是随机抽的):
  · 季节词写在标题**前 45 个字符**里,或者前 150 个字符里写了两次以上。只在后面提一次的多半是蹭词
    (「马克杯……Christmas Birthday Gift」),不算;
  · 在亚马逊「节日装饰」类目里的,写在哪都算;
  · 「Christmas gifts for dad」「stocking stuffers」这种**送礼的说法不算**:礼物一年四季都卖。
    后面跟着袋子、盒子、标签的(「Christmas gift bags」)是真的圣诞货,照算;
  · 收纳圣诞树、彩灯的袋子箱子不算:过了节正是买的时候;
  · 秋季要有两个秋天的词(fall、pumpkin、maple……),或者写明感恩节:只写一个 fall 的多半是颜色或花环,
    冬天也在卖;同时写了 winter、spring、summer 的不止卖一季;
  · 标题写明年份的只看那一年,过了就没有下一季(「Class of 2026」「Advent Calendar 2026」)。
    写着年份的日历、计划本也按这个算。

**不按日历判的**:泳池、花园、露营、暖冬这类夏天冬天的货。它们整年都有人买,量少的时候也没有「过了就没人要」
的那一天;真没人看的,由流量那一条去下。母亲节、父亲节的礼物同理。
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta

from services.category_blacklist import chain_ids

#: 季节词要写在标题的前这么多个字符里;再往后的,在前 `HEAD` 个字符里写了两次以上才算
FRONT, HEAD = 45, 150
#: 节日前这么多天算过季:再晚下单,多半送不到了
CUTOFF = 5
#: 离下一季开卖不到这么多天的不算过季:下掉过不了多久又要重新上
NEAR = 60
#: 从上架到有人看大约要这么多天:到那时已经过季的,现在就不该再上
LEAD = 21
#: 过季满这么多天以后还有店卖出过的,是当普通货在卖,不算过季
STILL_SELLS = 14
#: 亚马逊「节日装饰」(Seasonal Décor)的类目 ID
DECOR_NODE = "13679381"

_DAY = r"christmas|xmas|holiday|new year'?s?|thanksgiving|valentine'?s?(?: day)?|easter|graduation|secret santa|white elephant"
_WHO = (r"new|expecting|dads?|moms?|cat|dog|men|mens|men's|women|womens|women's|bulk|gag|birthday|coworkers?|teachers?|nurse|boss"
        r"|family|kids?|funny|unique|day|fathers?|father's|mothers?|mother's|diy|fiance|small|cute|and|or|for|secret santa|stocking stuffers?"
        r"|white elephant|anniversary|housewarming|hostess|thank you")
_PACK = r"bag|tag|box|boxe|wrap|wrapping|card|basket|sack|envelope|holder|ribbon|bow|label|sticker|tissue"
#: 送礼的说法:先从标题里抹掉,再找季节词
_GIFT = re.compile(
    rf"\b(?:{_DAY})\b(?:[ ,&/-]+(?:{_WHO})){{0,4}}[ ,&/-]+(?:gifts?|presents?)\b(?!(?:[ -]+\w+){{0,2}}[ -]+(?:{_PACK})s?\b)"
    rf"|\b(?:gifts?|presents?)(?: ideas)? for (?:{_DAY})s?\b"
    r"|\b(?:(?:christmas|xmas) )?stocking stuffers?\b(?: for(?: \w+){0,2} (?:christmas|xmas)\b(?! \w))?", re.I)
#: 收纳节日装饰的袋子箱子
_PUT_AWAY = re.compile(r"\b(?:christmas|xmas|holiday)(?: \w+){0,2} storage\b|\bstorage(?: \w+){0,3} for (?:\w+ )?(?:christmas|xmas|holiday)\b", re.I)

_FALL = (r"thanksgiving|\bautumn\b|\bpumpkins?\b|(?<!anti[ -])\bfall\b"
         r"(?![ -](?:protection|prevention|arrest|risk|alarm|mats?|detect\w*|safety|restraint|limiter|monitor|sensor|proof|resistant))")
_AUTUMN = re.compile(_FALL + r"|\bmaple\b|\bharvest\b|\bscarecrows?\b|\bacorns?\b|\bturkeys?\b|halloween", re.I)
_NOT_AUTUMN = re.compile(r"\b(?:winter|spring|summer|all[ -]seasons?|four seasons|year[ -]round)\b", re.I)

#: 「2026 Upgraded」「New 2026」说的是哪年出的款,「2032 Batteries」是电池的型号,都不算写明年份
_YEAR = re.compile(r"(?<!new )(?<!newest )(?<!latest )(?<!updated )(?<!upgraded )(?<!cr[ -])\b(20[2-9]\d)\b"
                   r"(?!\s*(?:new(?! year)|newest|upgrade\w*|updated?|version|model|latest|batter\w+)\b)", re.I)
#: 「2026-27」是两年
_SHORT_YEAR = re.compile(r"\b(20)(\d\d[-/])(\d\d)\b(?![-/])")
_DATED = re.compile(r"(?<!advent )\b(?:calendars?|planners?|agendas?|appointment books?)\b", re.I)


def easter(y: int) -> date:
    """输入:年份 → 输出:那年的复活节(公历,Butcher 算法)。"""
    a, b, c = y % 19, y // 100, y % 100
    d = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    e = (32 + 2 * (b % 4) + 2 * (c // 4) - d - c % 4) % 7
    f = d + e - 7 * ((a + 11 * d + 22 * e) // 451) + 114
    return date(y, f // 31, f % 31 + 1)


def _thanksgiving(y: int) -> date:
    """输入:年份 → 输出:十一月的第四个星期四。"""
    return date(y, 11, 22 + (3 - date(y, 11, 1).weekday()) % 7)


def _until(day: date) -> date:
    return day - timedelta(days=CUTOFF)


#: 季节名 → (标题里的词, 那一年的销售期:从哪天开卖、哪天是最后一天)。跨年份的按节日当天的年份算
SEASONS = {
    "圣诞": (r"christmas|\bx-?mas\b|\bsanta\b(?! (?:fe|cruz|monica|barbara|clara|maria|ana|rosa|muerte|lucia|teresa)\b)|reindeer(?! (?:moss|organ))"
             r"|advent calendar|nativity|gingerbread|\bgrinch\b|happy holidays",
             lambda y: (date(y, 9, 1), _until(date(y, 12, 25)))),
    "光明节": (r"hanukkah|chanukah", lambda y: (date(y, 9, 1), _until(date(y, 12, 25)))),      # 日子每年不同,同圣诞算
    "万圣节": (r"halloween|trick or treat|trunk or treat|jack.?o.?.?lantern",
               lambda y: (date(y, 8, 1), _until(date(y, 10, 31)))),
    "秋季": (_FALL, lambda y: (date(y, 8, 1), _until(_thanksgiving(y)))),
    "跨年": (r"(?<!chinese )(?<!lunar )new year'?s?\b", lambda y: (date(y - 1, 11, 15), _until(date(y - 1, 12, 31)))),
    "农历新年": (r"(?:chinese|lunar) new year", lambda y: (date(y - 1, 12, 1), date(y, 1, 31))),
    "情人节": (r"valentine", lambda y: (date(y - 1, 12, 26), _until(date(y, 2, 14)))),
    "狂欢节": (r"mardi gras", lambda y: (date(y, 1, 1), _until(easter(y) - timedelta(days=47)))),
    "圣帕特里克节": (r"\b(?:st\.?|saint) patrick|\bst\.? patty|shamrock(?! green)|leprechaun", lambda y: (date(y, 1, 15), _until(date(y, 3, 17)))),
    "复活节": (r"\beaster\b(?! island)", lambda y: (easter(y) - timedelta(days=62), _until(easter(y)))),
    "毕业季": (r"\bgraduation\b(?! (?:mark|line))|class of 20\d\d", lambda y: (date(y, 3, 1), date(y, 6, 20))),
    "独立日": (r"4th (?:of )?july|fourth of july|\bjuly (?:4(?:th)?|fourth)\b|independence day", lambda y: (date(y, 4, 15), _until(date(y, 7, 4)))),
}
#: 只有 2026 年这一次的
_ONCE = re.compile(r"\b250th\b|\b250 (?:(?:years?|usa?|american?'?s?) )?anniversary|\b250 (?:years?|usa?|american?'?s?) birthday"
                   r"|america'?s? 250\b(?! ?(?:pieces?|pcs?|packs?|counts?)\b)|1776\W{0,3}2026", re.I)
_WORDS = {name: re.compile(words, re.I) for name, (words, _) in SEASONS.items()}

#: 标题里有没有可能是季节款(在库里先筛一遍用,PostgreSQL 与 Python 都认):比 `seasons()` 宽,只多不少
MAYBE = (r"christmas|x-?mas|santa|reindeer|advent|nativity|gingerbread|grinch|holidays|halloween|treat|lantern|thanksgiving|autumn"
         r"|pumpkin|fall|hanukkah|chanukah|new year|valentine|mardi|patrick|patty|shamrock|leprechaun|easter|graduation|class of|july"
         r"|independence|250|1776"
         r"|calendar|planner|agenda|appointment")


@dataclass(frozen=True)
class Off:
    """过了季的一款。`ended` 最后一季哪天结束;`back` 下一季哪天开卖(写死了年份、不会再有的 = None)。"""
    name: str
    ended: date
    back: date | None

    def __str__(self) -> str:
        return f"{self.name},{self.ended:%m-%d} 过季," + (f"{self.back:%m-%d} 再开卖" if self.back else "以后没有这一季了")


def seasons(title: str, node_chain: str | None = "") -> tuple[str, ...]:
    """输入:标题 + 亚马逊类目 ID 链(`catalog.products.browse_node_chain`)→ 输出:是哪几季的货;不是季节款 = 空。"""
    text = _GIFT.sub(lambda m: "·" * len(m.group()), title.replace("’", "'"))[:HEAD]
    if _PUT_AWAY.search(text):
        return ()
    decor = DECOR_NODE in chain_ids(node_chain)
    names = []
    for name, words in _WORDS.items():
        at = [m.start() for m in words.finditer(text)]
        if at and (decor or at[0] < FRONT or len(at) > 1):
            names.append(name)
    if "秋季" in names and (len(_AUTUMN.findall(text)) < 2 and "thanksgiving" not in text.lower() or _NOT_AUTUMN.search(text)):
        names.remove("秋季")
    return tuple(names)


def _windows(title: str, names: tuple[str, ...], today: date) -> Iterator[tuple[str, date, date]]:
    """输入:标题 + 哪几季 + 今天 → 输出:各个销售期 (季节, 开卖, 最后一天):标题写明年份的只看那几年,没写的看前后两年。"""
    years = [int(y) for y in _YEAR.findall(_SHORT_YEAR.sub(r"\1\2\1\3", title[:HEAD]))]
    for name in names:
        for y in years or range(today.year - 2, today.year + 3):
            yield name, *SEASONS[name][1](y)
    if _ONCE.search(title[:FRONT + 15]):
        yield "建国 250 年", date(2025, 9, 1), _until(date(2026, 7, 4))
    if years and (m := _DATED.search(title)) and m.start() < FRONT + 15:
        yield f"{max(years)} 年的日历、计划本", date(min(years) - 1, 7, 1), date(max(years), 3, 1)


def off(title: str | None, node_chain: str | None, today: date, last: date | None = None) -> Off | None:
    """输入:标题 + 亚马逊类目 ID 链 + 哪一天 + 最近一次有店卖出是哪天(没卖过 = None)→ 输出:过了哪一季;
    不是季节款、在季内、`NEAR` 天内就要开卖的、过季以后还当普通货在卖的(`STILL_SELLS`)= None。

    一款占了好几季的(「万圣节 / 感恩节通用」),有一季还在卖就不算过季;都过了的,报最近结束的那一季。
    """
    title = title or ""
    spans = list(_windows(title, seasons(title, node_chain), today))
    if any(a <= today <= b or 0 < (a - today).days <= NEAR for _, a, b in spans):
        return None
    past = [(b, name) for name, _, b in spans if b < today]
    if not past:
        return None
    ended, name = max(past)
    if last and (last - ended).days >= STILL_SELLS:
        return None
    return Off(name, ended, min((a for _, a, _ in spans if a > today), default=None))


def too_late(title: str | None, node_chain: str | None, today: date, last: date | None = None) -> Off | None:
    """输入:同 `off()` → 输出:现在再上架已经来不及的是哪一季:已经过季,或者 `LEAD` 天以内就要过季;来得及 = None。"""
    return off(title, node_chain, today, last) or off(title, node_chain, today + timedelta(days=LEAD), last)
