"""过季(services/season):规则里没有节日名和日期;按亚马逊排名判的那一半(季节日历那一半在 `test_season_calendar.py`)。

守的是:什么叫「大跌」(和连续四周都达到过的水平比,碰巧好一两周的不算)、什么叫「退潮词」(过半才算,到处都有的词
进不来;只算这一个季度刚掉下来的货)、在架的四条缺一条都不下而且说得出缺哪一条、还没上的怎么拦、下一季怎么放行,
以及没有任何一个节日、日期写在规则里。
"""

import ast
import contextlib
import datetime as dt
import inspect
import json
import os
import re
import socket
from collections import Counter

import pytest

from services import product_pool, season, store_review
from services.season import Off, Tide
from workflows import season_sync as wf, store_review as wf_review

WEEK = dt.date(2026, 12, 21)                  # 排名算到这一周(周一)
TODAY = dt.date(2026, 12, 29)                 # 下一周的周二
AGO = lambda weeks: WEEK - dt.timedelta(weeks=weeks)      # noqa: E731


def test_the_rank_text_gives_the_top_level_category():
    assert season.parse_rank("#16,324 in Kitchen & Dining #341 in Food Container Sets") == (16324, "Kitchen & Dining")
    assert season.parse_rank("#72,603 in Home & Kitchen (See Top 100 in Home & Kitchen) #12 in Mugs") == (72603, "Home & Kitchen")
    assert season.parse_rank("N/A") == (None, None) and season.parse_rank(None) == (None, None)


def test_a_week_starts_on_monday():
    assert season.week_of(dt.date(2026, 12, 29)) == WEEK + dt.timedelta(days=7) == dt.date(2026, 12, 28)
    assert season.week_of(dt.date(2026, 12, 27)) == WEEK and season.week_of(WEEK) == WEEK


@pytest.mark.parametrize("before,want", [
    ([900, 800, 700, 750, 5000, 6000], (900, 5000)),            # 前四周一直在 900 以内;那以后一直在 5000 开外
    ([5000, 800, 700, 750, 900, 6000], (900, None)),            # 换一段也一样:第 2~5 周;那以后只有一周,谷底还看不出
    ([5000, 100, 5000, 5000, 5000], (5000, None)),              # 只好了一周的不算数
    ([5000, 100, 120, 5000, 5000, 5000], (5000, None)),         # 好了两周也不算
    ([300, 200], (300, None)),                                  # 不满四周,有几周看几周
    ([300, 200, 250], (300, None)),
    ([300], (None, None)), ([], (None, None)),                  # 只有一周,没得比
    ([1000, 1100, 9000, 20000], (1100, 9000)),                  # 旺季里只采到两周(刚上架):开头的两周也算一段
    ([1000, 1100, 1200, 9000, 20000, 30000, 30000], (1100, 9000)),      # 采到三周;谷底要等掉下去以后满四周才看得出
    ([5000, 1000, 1100, 9000, 20000], (5000, 9000)),            # 只有开头才这样算:中间好两周的还是不算
    ([60, 50, 55, 58, 900, 4000, 4200, 3900, 4100, 1500], (60, 3900)),       # 谷底 = 旺季以后连续四周都没超过的那个数
    ([60, 50, 55, 58, 900, 4000, 80, 4200, 3900, 4100, 4000], (60, 3900)),   # 谷底里冒了一周 80 的不算数
])
def test_the_best_level_is_one_it_kept_for_four_weeks_and_the_low_comes_after_it(before, want):
    assert season.levels(before) == want


def test_only_goods_new_to_the_scrape_count_their_first_weeks_as_a_level():
    """开头两三周各算一段,只给刚开始采的货。往回还有排名史、只是被回看的周数截掉的不算:不然每过一周就有另外两周轮到当
    「开头」,半年前碰巧好过两周的常年货会被当成从那儿掉下来的(推演:常年货一周里被算成大跌的从 0.2%~1.6% 变成 0.4%~2.1%)。"""
    assert season.levels([1000, 1100, 9000, 20000], False) == (20000, None) and season.levels([1000, 1100, 9000, 20000]) == (1100, 9000)
    assert season.levels([300, 200, 250], False) == (None, None) and season.levels([900, 800, 700, 750, 5000, 6000], False) == (900, 5000)
    weeks = lambda ranks: [(AGO(len(ranks) - 1 - i), r, "Home") for i, r in enumerate(ranks)]      # noqa: E731
    old = weeks([1000, 1100] + [9000] * 25)                                                        # 27 周:头两周正好在回看的头上
    assert season._state(old, WEEK)[:2] == (9000, 9000) and season._state(old[1:], WEEK)[:2] == (9000, 9000)
    assert season._state(weeks([1000, 1100] + [9000] * 21), WEEK)[:2] == (9000, 1100)              # 23 周前才开始采:开头两周算一段
    assert season._state(weeks([1000, 1100] + [9000] * 22), WEEK)[:2] == (9000, 9000)              # 24 周前:落在回看的头四周里,不算
    assert season._state(weeks([1000, 1100] + [9000] * 12), WEEK, season.LEARN)[:2] == (9000, 1100)        # 词的统计回看 17 周:14 周前开始采
    assert season._state(weeks([1000, 1100] + [9000] * 13), WEEK, season.LEARN)[:2] == (9000, 9000)


def test_goods_with_older_ranks_are_not_new_to_the_scrape():
    """更早就有排名、回看的头四周正好断货没采到的常年货:只看回看的那半年,它像是刚开始采的,断货回来好过两周就成了「最好水平」,
    半年以后有一周被算成从那儿掉下来的(2026-12-29 复核)。读到了更早的排名就不这样算。"""
    ranks = {w: 10_000 if w in (35, 36) else 80_000 for w in range(70) if w not in (31, 32, 33, 34)}
    rows = lambda t, back: [(WEEK + dt.timedelta(weeks=w), ranks[w], "Home") for w in range(max(0, t - back), t + 1) if w in ranks]   # noqa: E731
    fallen = lambda back: [t for t in range(37, 70)                                                                                   # noqa: E731
                           if season.fell(*season._state(rows(t, back), WEEK + dt.timedelta(weeks=t))[:3])]
    assert fallen(season.MEMORY) == [57] and fallen(2 * season.MEMORY) == []
    moved = [(AGO(40 - i), 80_000, "Toys") for i in range(10)] + [(AGO(22), 10_000, "Home"), (AGO(21), 10_000, "Home")] \
        + [(AGO(20 - i), 80_000, "Home") for i in range(21)]
    assert season._state(moved, WEEK)[:2] == (80_000, 10_000)                      # 更早的排名在别的大类里:这个大类里它是刚开始采的


def test_a_fall_is_three_times_the_best_level():
    assert season.fell(3000, 1000) and season.fell(9000, 1000) and not season.fell(2999, 1000)
    assert not season.fell(3000, None) and not season.fell(None, 1000)


def test_goods_that_climbed_back_from_the_bottom_have_not_fallen():
    """下一季起来了:排名比上一个旺季还差得远,可是已经比谷底好了 3 倍。夏季、冬季的货一季好几个月,淡季没有半年长,
    光靠「只和近半年比」等不到。"""
    assert not season.fell(1200, 60, 3900) and not season.fell(1200, 60, 3600) and season.fell(1201, 60, 3600)
    assert season.fell(1200, 60, None) and season.fell(1200, 60, 3599)                       # 谷底还看不出、没回升到 3 倍:照算


def _year(kind: str, weeks: int = 104) -> list[int]:
    """两年的周排名(没有随机波动):`holiday` 旺季 4 周、之前爬坡 12 周;`summer` 旺季 16 周、前后各 8 周。"""
    lo, hi = (400_000, 6_000) if kind == "holiday" else (300_000, 15_000)
    out = []
    for w in range(weeks):
        y = w % 52
        if kind == "holiday":
            f = 1 if 47 <= y <= 50 else (y - 35) / 12 if 35 <= y < 47 else 0.5 if y == 51 else 0.2 if y == 0 else 0
        else:
            f = 1 if 18 <= y <= 33 else (y - 10) / 8 if 10 <= y < 18 else 1 - (y - 33) / 8 if 33 < y <= 41 else 0
        out.append(round(lo * (hi / lo) ** f))
    return out


def _fallen(ranks: list[int], week: int, back: int = season.MEMORY) -> bool:
    return season.fell(ranks[week], *season.levels(ranks[max(0, week - back):week], week <= back - season.SUSTAIN))


def test_next_years_season_is_let_through_before_it_starts():
    """所有者 2026-12-29:「现在圣诞节能用,但是下一次其他节日就不管用」。同一款货跑两年:旺季一过就算大跌,算半年;
    那以后到下一季爬坡、旺季,一周都不许再算(和一年前的旺季比的话,爬坡那十二周全都会被当成过季)。"""
    assert season.MEMORY == 2 * season.QUARTER == 26
    xmas = _year("holiday")                                                                   # 旺季是每年的第 47~50 周
    assert all(_fallen(xmas, w) for w in range(51, 75)) and not any(_fallen(xmas, w) for w in range(75, 52 + 51))
    pool = _year("summer")                                                                    # 旺季第 18~33 周,回落到第 41 周
    assert all(_fallen(pool, w) for w in range(36, 62)) and not any(_fallen(pool, w) for w in range(62, 52 + 36))


def test_the_word_count_only_sees_goods_that_fell_this_quarter():
    """统计退潮词只和近一个季度比(加上守住水平的那四周):旺季过后一个季度,这款货就不算「刚掉下来的」了,词也就不再退潮。
    和半年比的话,词会多退潮一个季度,全部货里大跌的占比也跟着涨。"""
    assert season.LEARN == season.QUARTER + season.SUSTAIN == 17
    xmas, pool = _year("holiday"), _year("summer")
    assert all(_fallen(xmas, w, season.LEARN) for w in range(51, 66)) and not any(_fallen(xmas, w, season.LEARN) for w in range(66, 52 + 51))
    assert all(_fallen(pool, w, season.LEARN) for w in range(36, 53)) and not any(_fallen(pool, w, season.LEARN) for w in range(53, 52 + 36))


def test_words_are_title_words_pairs_and_category_ids():
    got = season.words("Christmas Tree Topper, 12 Pcs D\u00e9cor for 2027 &quot;Xmas&quot;", "1055398, 13679381")
    assert {"christmas", "tree", "topper", "pcs", "decor", "for", "2027", "xmas"} <= got
    assert {"christmas tree", "tree topper", "topper pcs", "for 2027", "2027 xmas"} <= got       # 相邻两个词;太短的、纯数字的先去掉
    assert {"node:1055398", "node:13679381"} <= got and "12" not in got and "quot" not in got
    assert season.words(None) == season.words("") == frozenset()
    assert season.words("MEN'S Gift") == {"men", "gift", "men gift"}
    # 弯撇号、长横线当空格,和直撇号、短横线拆出来的一样:同一个词不会分成两个去凑数
    assert season.words("Valentine\u2019s Day") == season.words("Valentine's Day") == {"valentine", "day", "valentine day"}
    assert season.words("Non\u2013Stick Pan") == season.words("Non-Stick Pan") == {"non", "stick", "pan", "non stick", "stick pan"}


def test_a_term_ebbs_when_most_of_its_goods_fell():
    """过半才算退潮,而且要有把握:30 款里 15 款是碰巧也可能出现的,不算。"""
    counts = {"christmas tree": (1000, 700), "red": (5000, 1000), "velvet": (30, 21), "pine": (30, 20), "rare": (29, 29),
              "xmas": (400, 220)}
    assert set(season.ebbing(counts, 100_000, 4_000)) == {"christmas tree", "velvet", "xmas"}


def test_no_term_ebbs_when_everything_is_falling():
    """全部货里三成都大跌,是行情不好,不是哪一类货过了季:谁也过不了线。"""
    counts = {"christmas tree": (1000, 700)}
    assert season.ebbing(counts, 100_000, 20_000) == counts          # 平均两成:要到六成
    assert season.ebbing(counts, 100_000, 25_000) == {}              # 平均两成半:要到七成半
    assert season.ebbing(counts, 0, 0) == {}


def test_words_halfway_to_the_line_are_kept_and_reported_not_used():
    """到了线的一半的词也记在表里:报告里说得出「带 xmas 的货四成大跌,还没过半」,可是不拿来判。过没过线读的时候再判,
    头一次过线是哪一周也在这时候算(候选整类拦一个季度,从那一周算起)。"""
    assert set(season.ebbing({"xmas": (400, 150), "gift": (600, 120), "red": (5000, 1000)}, 100_000, 4_000, season.MOST / 2)) == {"xmas"}
    rows = [("", AGO(2), 100_000, 4_000), ("pumpkin", AGO(2), 400, 300),
            ("", AGO(1), 100_000, 4_000), ("pumpkin", AGO(1), 400, 150), ("xmas", AGO(1), 400, 150),      # 这一周南瓜没过线
            ("", WEEK, 100_000, 30_000), ("pumpkin", WEEK, 380, 290), ("xmas", WEEK, 400, 250), ("gift", WEEK, 600, 240)]
    tide = season._tide(rows)
    assert (tide.week, tide.goods, tide.down) == (WEEK, 100_000, 30_000)
    assert tide.terms == {"pumpkin": (400, 300, AGO(2), AGO(2))}             # 这一周全部货里三成大跌:线抬到九成,谁也没过
    assert tide.near == {"pumpkin": (380, 290), "xmas": (400, 250), "gift": (600, 240)}
    calm = season._tide([*rows[:5], ("", WEEK, 100_000, 4_000), *rows[6:]])
    assert calm.terms == {"pumpkin": (380, 290, WEEK, AGO(2)), "xmas": (400, 250, WEEK, WEEK)} and calm.near == {"gift": (600, 240)}
    assert season._tide([]).week is None and season._tide([("xmas", WEEK, 400, 250)]).week is None


def _tide(**kw):
    base = dict(week=WEEK, goods=100_000, down=4_000, tops={"Home & Kitchen": 50_000},
                terms={"christmas tree": (1000, 700, WEEK, WEEK), "tree": (3000, 1700, WEEK, WEEK), "node:13679381": (5000, 3000, WEEK, WEEK)},
                own={"B0TREE": (300_000, 60_000, None, "Home & Kitchen", WEEK, WEEK), "B0MUG": (300_000, 60_000, None, "Home & Kitchen", WEEK, WEEK)})
    return Tide(**{**base, **kw})


def test_a_listed_product_needs_all_of_them_and_says_which_one_is_missing():
    t = _tide()
    off = t.off("B0TREE", "Pre-Lit Christmas Tree 6ft", None, TODAY)
    assert off == Off("christmas tree", 1000, 700, None, 300_000, 60_000) == t.judge("B0TREE", "Pre-Lit Christmas Tree 6ft", None, TODAY)
    assert off.drop == 5.0 and str(off) == "排名从 #60,000 掉到 #300,000;带「christmas tree」的 1,000 款里 70% 的排名比近一个季度掉了 3 倍以上"
    mug = ("B0MUG", "Ceramic Coffee Mug", None, TODAY)
    assert t.off(*mug) is None and t.judge(*mug) is None                                     # 自己掉了,可是没有退潮词:常年货,不用解释
    tree = ("B0TREE", "Christmas Tree", None, TODAY)
    for own, why in (((170_000, 60_000, None), season.NOT_FALLEN), ((300_000, None, None), season.TOO_NEW),
                     ((300_000, 60_000, 900_000), season.NOT_FALLEN), ((45_000, 9_000, None), season.STILL_TOP)):
        lone = _tide(own={"B0TREE": (*own, "Home & Kitchen", WEEK, WEEK)})                          # 没掉到 3 倍;没得比;已经从谷底回升;掉了 5 倍还在前一成
        assert lone.off(*tree) is None and lone.judge(*tree) == why
    assert _tide(tops={}).off(*tree) is None and _tide(tops={}).judge(*tree) == season.NO_LINE      # 这个大类太小,没有线:不判
    assert t.off("B0NEW", *tree[1:]) is None and t.judge("B0NEW", *tree[1:]) == season.NO_RANK      # 没有自己的排名


def test_the_control_count_asks_the_same_things_without_the_word():
    """对照:不带退潮词的款,不看词、只看它自己那三条(排名大跌、掉出前一成、掉下来以后没卖出过)。常年货里碰巧三条都满足的占多少,
    带退潮词的常年货被错当成过季的机会就拿它估(2026-12-29 统计评审:「不到百分之四」是看一眼的机会,规则每周都看、看半年)。"""
    t = _tide()
    assert t.judge("B0MUG", "Ceramic Coffee Mug", None, TODAY) is None and t.alone("B0MUG", TODAY) is None      # 咖啡杯:自己三条都满足
    assert t.alone("B0MUG", TODAY, TODAY - dt.timedelta(days=3)) == season.STILL_SOLD and t.alone("B0NEW", TODAY) == season.NO_RANK
    assert _tide(tops={}).alone("B0MUG", TODAY) == season.NO_LINE and Tide().alone("B0MUG", TODAY) == season.NO_RANK
    for own, why in (((170_000, 60_000, None), season.NOT_FALLEN), ((300_000, None, None), season.TOO_NEW), ((45_000, 9_000, None), season.STILL_TOP)):
        assert _tide(own={"B0MUG": (*own, "Home & Kitchen", WEEK, WEEK)}).alone("B0MUG", TODAY) == why


def test_each_listed_good_tells_what_its_own_rank_did():
    """在架逐款里只给人看的三件事(`Tide.facts`):第一次有排名的那一周、自己的排名跌没跌、从哪一周起大跌。不带退潮词的款也答
    (别处看不到它自己掉没掉)。跌没跌就是 `alone` 的那一句,三条都满足的另有一句;从哪一周起只有现在还算大跌的才写,别的款那一项
    只是排名所在的那一周。**排名不够新的时候后两项不写**(旧数不当成现在的结论),第一次有排名的那一周照写。"""
    since, first = AGO(8), {"B0MUG": AGO(40), "B0OLD": AGO(60)}
    own = lambda *x: {"B0MUG": (*x, "Home & Kitchen", WEEK, since)}      # noqa: E731
    t = _tide(own=own(300_000, 60_000, None), first=first, start=AGO(60))
    assert t.alone("B0MUG", TODAY) is None and t.facts("B0MUG", TODAY) == (AGO(40), season.FALLEN, since)
    assert season.FALLEN == "自己大跌了、掉出了本大类前一成、掉下来以后没卖出过"
    assert t.facts("B0MUG", TODAY, TODAY - dt.timedelta(days=3)) == (AGO(40), season.STILL_SOLD, since)      # 大跌了、只是还卖得动:从哪一周起照写
    assert _tide(own=own(45_000, 9_000, None), first=first).facts("B0MUG", TODAY) == (AGO(40), season.STILL_TOP, since)
    assert _tide(own=own(300_000, 60_000, None), tops={}).facts("B0MUG", TODAY) == (None, season.NO_LINE, since)
    for x, why in (((170_000, 60_000, None), season.NOT_FALLEN), ((300_000, None, None), season.TOO_NEW), ((300_000, 60_000, 900_000), season.NOT_FALLEN)):
        assert _tide(own=own(*x), first=first).facts("B0MUG", TODAY) == (AGO(40), why, None)                 # 没大跌、没得比、已经回升:不写从哪一周起
    assert t.facts("B0OLD", TODAY) == (AGO(60), season.NO_RANK, None)                                        # 以前有过排名,上周和上上周没有
    assert t.facts("B0NEW", TODAY) == t.facts(None, TODAY) == (None, season.NO_RANK, None)                   # 一行排名都没有
    old = _tide(own={"B0MUG": (300_000, 60_000, None, "Home & Kitchen", AGO(2), AGO(9))}, first=first)
    assert old.facts("B0MUG", TODAY) == (AGO(40), season.NO_RANK, None)                                      # 排名是两周以前的:不拿它说现在大跌
    stale = WEEK + dt.timedelta(days=21)
    assert not t.fresh(stale) and t.facts("B0MUG", stale) == (AGO(40), "", None)
    assert Tide(first=first, start=AGO(60)).facts("B0MUG", TODAY) == (AGO(40), "", None) and Tide().facts("B0MUG", TODAY) == (None, "", None)
    assert (t.judge("B0MUG", "Ceramic Coffee Mug", None, TODAY), t.alone("B0MUG", TODAY)) == (None, None)    # 问过以后,判的还是原来那样


def test_the_category_id_counts_as_a_word():
    off = _tide().off("B0MUG", "Glitter Reindeer Figurine", "1055398,13679381", TODAY)
    assert off.term == "node:13679381" and "带「亚马逊类目 13679381」的 5,000 款" in str(off)


def test_goods_some_store_just_sold_stay_this_week():
    t, args = _tide(), ("B0TREE", "Christmas Tree", None, TODAY)
    assert t.off(*args, last=TODAY - dt.timedelta(days=14)) is None and t.judge(*args, last=TODAY - dt.timedelta(days=14)) == season.STILL_SOLD
    assert t.off(*args, last=TODAY - dt.timedelta(days=15)) and t.off(*args, last=None)


def test_goods_that_sold_two_weeks_after_they_fell_are_ordinary_goods():
    """掉下来以后还卖得动的不是过季货:大跌满 14 天以后有店卖出过,这一轮大跌里都不下,哪怕那一单已经过去很久。
    头两周卖出的是旺季的尾单,不算数;大跌以前卖出的更不算。"""
    since = AGO(8)                                                                           # 八周前开始一直大跌
    t = _tide(own={"B0TREE": (300_000, 60_000, None, "Home & Kitchen", WEEK, since)})
    args, day = ("B0TREE", "Christmas Tree", None, TODAY), lambda n: since + dt.timedelta(days=n)      # noqa: E731
    assert t.off(*args, last=day(14)) is None and t.judge(*args, last=day(14)) == season.STILL_SOLD
    assert t.off(*args, last=day(13)) and t.off(*args, last=day(-30))
    assert season.STILL_SOLD == "近 14 天、或大跌满 14 天以后有店卖出过"


def test_the_fall_is_dated_from_the_first_week_of_the_unbroken_run():
    """从哪一周起一直大跌:往回数,连着比最好水平差三倍的那几周的头一周。中间回到三倍以内的,从那以后重新算。"""
    weeks = lambda ranks: [(AGO(len(ranks) - 1 - i), r, "Home") for i, r in enumerate(ranks)]      # noqa: E731
    state = lambda ranks: season._state(weeks(ranks), WEEK)                                        # noqa: E731
    assert state([1000, 1000, 1000, 1000, 5000, 6000, 7000]) == (7000, 1000, 5000, "Home", WEEK, AGO(2))
    assert state([1000, 1000, 1000, 1000, 5000, 2000, 7000])[5] == WEEK                           # 上一周回到两倍:这一周才重新掉下去
    assert state([1000, 1000, 1000, 1000, 1200])[5] == WEEK and state([1000, 5000])[5] == WEEK    # 没大跌的、没得比的:就是这一周
    assert state([1000, 1000, 1000, 1000, 5000, 6000])[:5] == (6000, 1000, None, "Home", WEEK)
    assert season._state(weeks([1000, 1000, 1000, 1000, 5000, 6000, 7000]), WEEK, dated=False)[5] == WEEK      # 不问从哪一周起的(统计退潮词)


def test_levels_are_only_compared_within_one_category():
    """换过大类的款,只和它在现在这个大类里的排名比:两个大类的名次不是一回事。"""
    rows = [(AGO(8 - i), 1000, "Toys") for i in range(4)] + [(AGO(4 - i), 9000, "Home") for i in range(5)]
    assert season._state(rows, WEEK) == (9000, 9000, None, "Home", WEEK, WEEK) and not season.fell(9000, 9000)


def test_the_fall_keeps_its_date_while_the_lookback_slides():
    """从哪一周起大跌,要站在以前各周、用各周自己的回看去问。拿现在的最好水平去量的话,旺季的水平一出回看,「最好水平」换成
    回落途中的某一段,开头就一周一周往后挪:掉下来以后卖出过、留了一个淡季的货,在下一季开头被判成过季(2026-12-29 评审,
    夏季货第 57~61 周)。两年的排名一周一周走:只要还算大跌,开头一直是同一周。"""
    for kind, start, last in (("summer", 36, 61), ("holiday", 51, 74)):
        ranks = _year(kind)
        rows = lambda t: [(WEEK + dt.timedelta(weeks=i), ranks[i], "Home") for i in range(max(0, t - 53), t + 1)]      # noqa: E731
        states = {t: season._state(rows(t), WEEK + dt.timedelta(weeks=t)) for t in range(start - 2, last + 3)}
        assert [t for t, x in states.items() if season.fell(*x[:3])] == list(range(start, last + 1))
        assert {x[5] for t, x in states.items() if start <= t <= last} == {WEEK + dt.timedelta(weeks=start)}
        assert len({x[1] for t, x in states.items() if start <= t <= last}) > 1                # 这期间「最好水平」确实换过


class _Rows:
    """假连接:不管问什么都回同一批行,记下问过的参数。"""

    def __init__(self, rows):
        self.rows, self.asked = rows, []

    def cursor(self, name=None):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=None):
        self.asked.append(args)

    def fetchall(self):
        return self.rows


def test_goods_without_an_asin_do_not_break_the_lookup():
    """找回清单里认不出 ASIN 的款(None)和别的款放在一起:不出错,也不拿它去查(2026-12-29 评审:整轮 store_review 会死在这里)。"""
    conn, tide = _Rows([("B0MUG", AGO(3), 100, "Home"), ("B0MUG", AGO(2), 120, "Home")]), Tide(week=WEEK)
    season.recall(conn, tide, TODAY, [None, "B0MUG", ""])
    assert tide.past == {"B0MUG": {"Home": (120, None)}} and [a["asins"] for a in conn.asked] == [["B0MUG"]]
    assert list(season._series(_Rows([]), [None, ""], AGO(3), WEEK)) == []


def test_stale_ranks_judge_nobody():
    """排名只算到三周以前(这两周没跑 season_sync):不拿旧数去下架。这一款上周、上上周都没有排名的也不判。"""
    args = ("B0TREE", "Christmas Tree", None)
    assert _tide().off(*args, WEEK + dt.timedelta(days=20)) and _tide().off(*args, WEEK + dt.timedelta(days=21)) is None
    assert _tide().fresh(WEEK + dt.timedelta(days=20)) and not _tide().fresh(WEEK + dt.timedelta(days=21)) and not Tide().fresh(TODAY)
    old = lambda weeks: _tide(own={"B0TREE": (300_000, 60_000, None, "Home & Kitchen", AGO(weeks), AGO(weeks))})      # noqa: E731
    assert old(1).off(*args, TODAY) and old(2).off(*args, TODAY) is None
    assert Tide().off(*args, TODAY) is None and Tide().late("B0TREE", "Christmas Tree", None, TODAY) is None
    assert _tide().judge(*args, WEEK + dt.timedelta(days=21)) is None                         # 排名不够新:一款都不判,也不逐款解释
    assert (_tide().gap(TODAY), _tide().gap(WEEK + dt.timedelta(days=21)), Tide().gap(TODAY)) == (
        None, "亚马逊排名只收到 12-21 那一周", "亚马逊排名一周都没收过")


def test_a_listed_product_remembers_the_term_for_half_a_year():
    """过季货下掉以后没人再采,带这个词的货不够数了;过了一个季度,还在的那些也不算「刚掉下来的」了:词就「不退潮」了。
    留下来的那几款(当时刚卖出过)不能因此一直留着。退过潮的词记半年(`load` 只取这么久),在架的照旧凭它下,理由里写明是哪一周的数。"""
    own = lambda since: {"B0TREE": (300_000, 60_000, None, "Home & Kitchen", WEEK, since)}      # noqa: E731
    t = _tide(terms={"christmas tree": (1000, 700, AGO(20), AGO(24))}, own=own(AGO(23)))        # 它自己也是那一阵掉下去的,一直没回来
    off = t.off("B0TREE", "Christmas Tree", None, TODAY)
    assert off == Off("christmas tree", 1000, 700, AGO(20), 300_000, 60_000)
    assert str(off) == "排名从 #60,000 掉到 #300,000;08-03 那一周,带「christmas tree」的 1,000 款里 70% 的排名比近一个季度掉了 3 倍以上"


def test_the_products_fall_and_the_words_ebb_must_be_the_same_spell():
    """词要记半年。这半年里带这个词的常年货因为别的事大跌(断供、被跟卖)的不少,那不是过季:它开始大跌那一周,
    不早于这个词开始退潮前一个季度,不晚于这个词最后一次退潮后两周,才算同一阵。带好几个退潮词的,有一个对得上就算。"""
    own = lambda since: {"B0TREE": (300_000, 60_000, None, "Home & Kitchen", WEEK, since)}      # noqa: E731
    ebb = {"christmas tree": (1000, 700, AGO(20), AGO(24))}                                    # 24 周前开始退潮,20 周前最后一次
    args = ("B0TREE", "Christmas Tree", None, TODAY)
    for since, same in ((AGO(37), True), (AGO(38), False), (AGO(24), True), (AGO(18), True), (AGO(17), False), (WEEK, False)):
        t = _tide(terms=ebb, own=own(since))
        assert bool(t.off(*args)) is same and (same or t.judge(*args) == season.NOT_TOGETHER), since
    both = _tide(terms={**ebb, "tree": (3000, 1700, WEEK, AGO(2))}, own=own(WEEK))               # 另一个词这两周才退潮:凭它算
    assert both.off(*args) == Off("tree", 3000, 1700, None, 300_000, 60_000)
    assert _tide(terms={**ebb, "tree": (3000, 1700, WEEK, AGO(2))}, own=own(AGO(23))).off(*args).term == "christmas tree"


def test_a_candidate_waits_while_its_word_is_ebbing():
    """它的词开始退潮还不到一个季度:这一类还在往下掉,自己还没掉下来的也不上(圣诞后四天,八成圣诞货还没掉到 3 倍)。"""
    t, good = _tide(), ("B0NEW", "Christmas Tree Skirt", None, TODAY)
    late = t.late(*good, 80_000, "Home & Kitchen")
    assert late == Off("christmas tree", 1000, 700, how=season.HELD_CLASS)
    assert str(late) == late.kind == "带「christmas tree」的 1,000 款里 70% 的排名比近一个季度掉了 3 倍以上;这一类刚过季"
    assert t.late(*good, 50_000, "Home & Kitchen") is None                                    # 还在前一成:一年到头都好卖
    assert t.late(*good) and t.late(*good, 10, "Tiny Category")                               # 没采到排名、大类没有线
    assert t.late("B0NEW", "Ceramic Coffee Mug", None, TODAY, 900_000, "Home & Kitchen") is None


def test_a_rank_scraped_before_the_word_ebbed_says_nothing_about_now():
    """候选只采一次。排名是这个词开始退潮以前采的 = 旺季里的数:旺季里排在前一成的圣诞货,过了节拿着那个排名照样像好货
    (2026-12-29 评审:硬闸拦下的是旺季里一般的款,放过去的正好是旺季里最热的)。这种先不上,等重新采到再按新排名判;
    一直没重采的,按一年一季,到上次采集满一年前 8 周放行,那以后当它没有排名。"""
    t, good = _tide(), ("B0NEW", "Christmas Tree Skirt", None)                                # 词是 WEEK 那一周开始退潮的
    before, top = WEEK - dt.timedelta(days=1), (800, "Home & Kitchen")                        # 退潮前一天采的,排名在前一成里
    held = t.late(*good, TODAY, *top, before)
    assert held == Off("christmas tree", 1000, 700, how=season.HELD_STALE, back=before + dt.timedelta(weeks=44))
    assert held.kind == "带「christmas tree」的 1,000 款里 70% 的排名比近一个季度掉了 3 倍以上;它的排名是这个词退潮以前采的,说明不了现在"
    assert str(held) == held.kind + f"(估计 {before + dt.timedelta(weeks=44):%Y-%m-%d} 以后放行)"
    assert t.late(*good, TODAY, *top, WEEK) is None                                           # 退潮那一周采的还在前一成:照常上
    old = _tide(terms={"christmas tree": (1000, 700, AGO(6), AGO(20))})                       # 开始退潮已经二十周,整类早不拦了
    seen = AGO(22)
    assert old.late(*good, TODAY, *top, seen).how == season.HELD_STALE                        # 旧排名照样不算数
    assert old.late(*good, seen + dt.timedelta(weeks=44, days=-1), *top, seen).how == season.HELD_STALE
    assert old.late(*good, seen + dt.timedelta(weeks=44), *top, seen) is None                 # 满一年前 8 周:放行(没有排名史)
    assert old.late(*good, TODAY, 80_000, "Home & Kitchen", AGO(20)) is None                  # 退潮以后采的、没有排名史的新款:照常上
    assert t.late(*good, TODAY, *top, WEEK - dt.timedelta(weeks=50)).how == season.HELD_CLASS  # 一年前采的:当它没有排名,这一类刚过季


def test_the_quarter_runs_from_when_the_word_started_ebbing():
    """整类拦一个季度,从这个词**开始**退潮那一周算起。旺季长的货退潮会拖好几个月:从最后一次算的话,十六周的旺季会一直拦到
    下一季开头,半年的旺季拦到下一季过了八周(两年推演,二十次里二十次)。"""
    good = ("B0NEW", "Christmas Tree Skirt", None, TODAY, 80_000, "Home & Kitchen")
    for weeks, held in ((13, True), (14, False)):
        still = _tide(terms={"christmas tree": (1000, 700, WEEK, AGO(weeks))})                # 上一周还在退潮,头一次是 13 / 14 周以前
        assert bool(still.late(*good)) is held


def test_a_word_starts_a_new_spell_only_after_half_a_year_of_quiet():
    """整类拦的那一个季度从这一阵头一次退潮算起。只看半年的话,早先那几周一过期,后面零星的一周就成了「头一次」,隔了半年又拦一回
    (两年推演:半年一季的货下掉以后又被采到,二十次里二十次拦进下一季)。所以词的行往回多读一个季度;词本身还是只记半年。
    **一阵**:还记着的词(上一次退潮在半年以内)再退潮是同一阵;安静了半年以后再退潮才是新的一阵。第二年同一个节日过完,上一年拖到
    最后的那几周还在这 40 周里,不能因为它们就不拦(推演:不这样第二年要晚一到三周才开始拦)。"""
    week = lambda n, *terms: [("", AGO(n), 100_000, 4_000), *((t, AGO(n), 400, 300) for t in terms)]      # noqa: E731
    rows = [*week(35, "pool"), *week(30, "xmas"), *week(5, "xmas")]
    tide = season._tide(rows, AGO(25))
    assert tide.terms == {"xmas": (400, 300, AGO(5), AGO(30))}                 # pool 最后一次退潮在 35 周前:不记了;xmas 是 30 周前开始的
    good = ("B0NEW", "Xmas Tree Skirt", None, TODAY, 80_000, "Home & Kitchen")
    assert _tide(terms=tide.terms).late(*good) is None                         # 不是新的一阵:不整类拦
    alone = season._tide(week(5, "xmas"), AGO(25))                             # 此前 40 周都没退过潮:这才是头一次
    assert alone.terms == {"xmas": (400, 300, AGO(5), AGO(5))} and _tide(terms=alone.terms).late(*good)
    year2 = season._tide([*week(39, "xmas"), *week(32, "xmas"), *week(5, "xmas"), *week(2, "xmas")], AGO(25))
    assert year2.terms == {"xmas": (400, 300, AGO(2), AGO(5))} and _tide(terms=year2.terms).late(*good)      # 安静了 27 周:新的一阵
    same = season._tide([*week(31, "xmas"), *week(5, "xmas")], AGO(25))                                        # 隔 26 周:还记着,同一阵
    assert same.terms == {"xmas": (400, 300, AGO(5), AGO(31))} and _tide(terms=same.terms).late(*good) is None


def test_after_a_quarter_a_candidate_is_held_only_if_it_fell_itself():
    """开始退潮一个季度以后:自己也比近半年的最好水平掉了 3 倍的才不上(刚当过季下掉的款有排名史,不会又分出去);
    带同一个词的常年货、没有排名史的新款照常上。以前有排名、现在连排名都采不到的也不上。"""
    t = _tide(terms={"christmas tree": (1000, 700, AGO(6), AGO(20))},
              past={"B0OLD": {"Home & Kitchen": (60_000, None)}, "B0BAG": {"Home & Kitchen": (90_000, None)}, "B0UP": {"Home & Kitchen": (60_000, 900_000)},
                    "B0NEW": {}})
    old = t.late("B0OLD", "Christmas Tree Skirt", None, TODAY, 300_000, "Home & Kitchen")
    assert old == Off("christmas tree", 1000, 700, AGO(6), 300_000, 60_000, how=season.HELD_OWN)
    assert str(old) == "排名从 #60,000 掉到 #300,000;11-09 那一周,带「christmas tree」的 1,000 款里 70% 的排名比近一个季度掉了 3 倍以上;这一款自己也掉了"
    assert t.late("B0BAG", "Christmas Tree Storage Bag", None, TODAY, 100_000, "Home & Kitchen") is None      # 没掉
    assert t.late("B0NEW", "Christmas Tree Skirt", None, TODAY, 300_000, "Home & Kitchen") is None           # 没有排名史
    assert t.late("B0UP", "Christmas Tree Skirt", None, TODAY, 300_000, "Home & Kitchen") is None            # 已经从谷底回升
    assert t.late("B0OLD", "Christmas Tree Skirt", None, TODAY, 300_000, "Toys & Games") is None             # 换了大类,没得比
    assert t.late("B0OLD", "Christmas Tree Skirt", None, TODAY, 40_000, "Home & Kitchen") is None            # 前一成
    lost = t.late("B0OLD", "Christmas Tree Skirt", None, TODAY)                                               # 现在采不到排名了
    assert lost == Off("christmas tree", 1000, 700, AGO(6), how=season.HELD_LOST) and lost.kind.endswith(";以前有排名、现在采不到排名了")
    assert t.late("B0NEW", "Christmas Tree Skirt", None, TODAY) is None and t.late(None, "Christmas Tree Skirt", None, TODAY) is None


def test_goods_taken_down_as_out_of_season_wait_for_their_next_season():
    """当过季下掉的,拦到它下一季开卖前:不看词还记不记得,也不看那个旧排名(下掉以后不再采它,半年后它旺季的水平就不在
    「近半年」里了)。只有新采到的排名回到原来水平的 3 倍以内、或者回到本大类前一成,才提前放行。"""
    until, ago = WEEK + dt.timedelta(weeks=30), lambda days: TODAY - dt.timedelta(days=days)      # noqa: E731
    t = _tide(terms={}, gone={"B0GONE": (until, 60_000, "Home & Kitchen")})
    good = ("B0GONE", "Pre-Lit Christmas Tree 6ft", None, TODAY)
    held = t.late(*good, 300_000, "Home & Kitchen", ago(200))
    assert held == Off("", 0, 0, back=until, how=season.HELD_GONE) and held.kind == "当过季下掉的,还没到它下一季开卖前 8 周"
    assert str(held) == f"当过季下掉的,还没到它下一季开卖前 8 周(估计 {until:%Y-%m-%d} 以后放行)"
    assert t.late(*good) == held                                                                  # 没采到排名
    assert t.late(*good, 100_000, "Home & Kitchen", ago(15)) == held                              # 排名回来了,可是半个月以前采的
    assert t.late(*good, 200_000, "Home & Kitchen", ago(3)) == held                               # 新采的,还在 3 倍以外
    assert t.late(*good, 100_000, "Toys & Games", ago(3)) == held                                 # 换了大类,没得比
    assert t.late(*good, 40_000, "Home & Kitchen", ago(15)) == held                               # 前一成,可是半个月以前采的
    assert t.late(*good, 170_000, "Home & Kitchen", ago(3)) is None                               # 新采的,回到 3 倍以内:它那一季回来了
    assert t.late(*good, 40_000, "Home & Kitchen", ago(0)) is None                                # 新采的,回到前一成
    assert t.late(*good[:3], until - dt.timedelta(days=1), 300_000, "Home & Kitchen") == held     # 前一周的周日
    assert t.late(*good[:3], until, 300_000, "Home & Kitchen") is None                            # 到了那一周:放行
    assert t.late("B0NEW", "Pre-Lit Christmas Tree 6ft", None, TODAY, 300_000, "Home & Kitchen") is None


def test_which_word_is_named_when_a_title_has_several():
    """先取开始退潮最晚的(刚过的那一季),一样晚的先取标题里的词(比类目编号好认),再取大跌占比高的。"""
    t = _tide(terms={"christmas tree": (1000, 700, AGO(2), AGO(20)), "tree": (3000, 1700, WEEK, WEEK), "skirt": (9000, 6000, AGO(2), AGO(20))})
    assert t.term("Christmas Tree Skirt", None) == ("tree", 3000, 1700, WEEK, WEEK)
    older = _tide(terms={"christmas tree": (1000, 700, AGO(2), AGO(20)), "skirt": (9000, 6000, AGO(2), AGO(20)), "node:7": (50_000, 49_000, AGO(2), AGO(20))})
    assert older.term("Christmas Tree Skirt", "7")[0] == "christmas tree" and older.term("Velvet Skirt", "7")[0] == "skirt"
    assert older.term("Velvet Ribbon", "7")[0] == "node:7"


def test_the_quick_filter_never_drops_a_hit():
    """先粗筛再拆词,粗筛只许多不许少:重音、大小写、转义、只靠类目 ID 命中的都要过。"""
    t = _tide(terms={"decor": (100, 80, WEEK, WEEK), "tree topper": (100, 80, WEEK, WEEK), "node:9": (100, 80, WEEK, WEEK)})
    assert [bool(t.term(x, c)) for x, c in (("Holiday D\u00c9COR", None), ("TREE&nbsp;TOPPER", None), ("mug", "1,9"), ("mug", "1,99"),
                                           ("decorative tree", None))] == [True, True, True, False, False]
    assert t.term("Xmas_Tree Topper_Gold", None) and t.term("home_decor", None) and not t.term("homedecor", None)      # 下划线也是分隔符,和拆词一致


def _rule_text(module) -> str:
    """模块里除了文档和注释以外的全部:代码和每一个字符串(SQL 也在里面)。"""
    tree = ast.parse(inspect.getsource(module))
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if (isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str)):
            body[0] = ast.Pass()
    return ast.unparse(tree)


_NAMES = (r"christmas|xmas|halloween|easter|valentine|thanksgiving|santa|holiday|hanukkah|black.?friday|cyber.?monday|mother'?s?.day"
          r"|father'?s?.day|new.?year|4th.of.july|july.4|back.to.school|圣诞|万圣|感恩节|复活节|情人节|母亲节|父亲节|黑五|网一|春节|新年|元旦|国庆|返校")
_DATES = (r"date\(\s*\d|datetime\(\s*\d|fromisoformat\(\s*['\"]|isocalendar|tm_yday|tm_mon|strftime|strptime|extract\s*\(|date_part|to_char"
          r"|month|\.year\b|['\"]\d{1,2}-\d{1,2}['\"]|\d{4}-\d{1,2}-\d{1,2}")


def test_the_rules_name_no_holiday_and_no_date():
    """所有者 2026-12-29:「你写的过季是写死的,不是通用的」。规则里不许再出现节日名、月份和日期:代码和字符串都查,SQL 也查
    (原来按三引号切,SQL 整段被当成文档跳过)。用到这条规则的三处也不许出现节日名。光查字面拦不住换个写法的,所以另有一条
    按结果守的:`test_another_word_at_another_time_of_year_is_judged_the_same`。"""
    for module in (season, wf):
        assert not re.search(_NAMES + "|" + _DATES, _rule_text(module), re.I), module.__name__
    for module in (store_review, product_pool, wf_review):
        assert not re.search(_NAMES, _rule_text(module), re.I), module.__name__
    assert re.search(_NAMES, "TITLES = ('万圣节', 'Mothers Day')", re.I) and re.search(_DATES, "WHERE extract(doy FROM scraped_at) > 300")
    assert re.search(_DATES, "date.fromisoformat('2026-12-26')") and re.search(_DATES, "if day.isocalendar()[1] in (52, 1)")


def _replay(a: str, b: str, shift: int) -> list:
    """同一批货换一个词、整体挪 `shift` 周再走一遍:60 款标题是「a b」的货旺季 6 周排在 #1,000,然后掉到 #9,000;300 款常年货不动。
    从大跌那一周起每周:统计退潮词 → 判在架的一款、常年货一款、三种候选。词换成 <a> <b>、日期换成距大跌那一周几天再交出去。"""
    base = WEEK + dt.timedelta(weeks=shift)
    wk = lambda n: base + dt.timedelta(weeks=n)          # noqa: E731
    goods = {f"S{i:03d}": (f"{a} {b}", [(wk(n), 1000 if n < 0 else 9000, "Home") for n in range(-6, 34)]) for i in range(60)}
    goods.update({f"P{i:03d}": ("Coffee Mug", [(wk(n), 100 * (i + 1), "Home") for n in range(-6, 34)]) for i in range(300)})
    plain = lambda x: (x.replace(b.lower(), "<b>").replace(a.lower(), "<a>") if isinstance(x, str)      # noqa: E731
                       else (x - base).days if isinstance(x, dt.date) else x)
    flat = lambda got: (tuple(plain(getattr(got, f)) for f in ("term", "goods", "down", "week", "rank", "peak", "back", "how"))      # noqa: E731
                        if isinstance(got, Off) else got)
    rows, out = [], []
    for n in range(34):
        week, today = wk(n), wk(n) + dt.timedelta(days=8)
        upto = {x: [r for r in series if r[0] <= week] for x, (_t, series) in goods.items()}
        states = {x: st for x, st in ((x, season._state(r, week, season.LEARN, dated=False)) for x, r in upto.items()) if st and st[1]}
        down = Counter(t for x, st in states.items() if season.fell(*st[:3]) for t in season.words(goods[x][0]))
        have = Counter(t for x in states for t in season.words(goods[x][0]) if t in down)
        total, fallen = len(states), sum(season.fell(*st[:3]) for st in states.values())
        rows += [("", week, total, fallen), *((t, week, m, k) for t, (m, k) in sorted(
            season.ebbing({t: (have[t], down[t]) for t in down}, total, fallen, season.MOST / 2).items()))]
        monday = season.week_of(today)
        tide = season._tide([r for r in rows if r[1] >= monday - dt.timedelta(weeks=40)], monday - dt.timedelta(weeks=season.MEMORY))
        tide.tops, tide.own = {"Home": 3600}, {x: season._state(upto[x], week) for x in ("S000", "P299")}
        mine = [(w, r) for w, r, _c in upto["S001"] if (monday - w).days <= season.MEMORY * 7]
        tide.past = {"OLD": {"Home": season.levels([r for _w, r in mine], season._whole(mine, monday, season.MEMORY))}}
        fresh = today - dt.timedelta(days=1)
        out.append((sorted(plain(t) for t in tide.terms if tide.terms[t][2] == week),                    # 这一周退潮的词
                    flat(tide.judge("S000", f"{a} {b}", None, today)), flat(tide.judge("P299", "Coffee Mug", None, today)),
                    flat(tide.late("NEW", f"{a} {b}", None, today, 20000, "Home", fresh)),               # 刚采到的新候选,没有排名史
                    flat(tide.late("PEAK", f"{a} {b}", None, today, 800, "Home", wk(-3))),               # 旺季里采过一次,那时排在前一成
                    flat(tide.late("OLD", f"{a} {b}", None, today, 9000, "Home", fresh))))               # 有排名史,自己也掉了
    return out


def test_another_word_at_another_time_of_year_is_judged_the_same():
    """所有者 2026-12-29:「现在圣诞节能用,但是下一次其他节日就不管用」。同一批货,把词换成别的节日、换成乱码,把日子整体挪到
    一年里别的时候,每一周的结论必须一模一样:规则里藏着词表或日历的话,这里就对不上。顺带守住一整季的时间线。"""
    got = _replay("Christmas", "Garland", 0)
    for a, b, shift in (("Blorp", "Fnarg", 23), ("Easter", "Egg", 37), ("Halloween", "Hat", 9), ("Pool", "Skimmer", 30)):
        assert _replay(a, b, shift) == got, (a, b, shift)
    ebbs, listed, perennial, new, peak, old = zip(*got)
    words = ["<a>", "<a> <b>", "<b>"]
    assert list(ebbs) == [words] * 14 + [[]] * 20                                               # 掉下来以后退潮 14 周(一个季度,加上判大跌那一周)
    assert set(perennial) == {None}
    assert [x[7] if isinstance(x, tuple) else x for x in listed] == [""] * 23 + [season.NOT_FALLEN] * 11      # 在架的:23 周里都判得出
    assert listed[0] == ("<b>", 60, 60, None, 9000, 1000, None, "") and listed[22][3] == 13 * 7  # 理由里写的是最后一次退潮那一周的数
    assert [x and x[7] for x in new] == [season.HELD_CLASS] * 14 + [None] * 20                  # 新候选:整类拦一个季度,以后照常上
    assert {x[7] for x in peak} == {season.HELD_STALE} and {x[6] for x in peak} == {(44 - 3) * 7}      # 旺季里采的:一直等到满一年前 8 周
    assert [x and x[7] for x in old] == [season.HELD_CLASS] * 14 + [season.HELD_OWN] * 8 + [None] * 12


# ── 每周收一次(workflows/season_sync)────────────────────────────────────────

@pytest.mark.parametrize("bad", [{"week": "1"}, {"weeks": "-1"}, {"weeks": "两"}])
def test_bad_params_are_rejected(bad):
    with pytest.raises(ValueError):
        wf.run(bad)


@pytest.mark.parametrize("value,relearn", [("1", True), ("true", True), ("0", False), ("false", False), ("No", False)])
def test_relearn_reads_yes_and_no_like_the_other_workflows(monkeypatch, value, relearn):
    """`-p relearn=false` 不能当成「要重算」(2026-12-29 评审:原来只认空和 0,false / no 会重算全部周、还不收这一周)。"""
    monkeypatch.setattr(wf.db, "pg_conn", lambda **k: contextlib.nullcontext(None))
    monkeypatch.setattr(season, "pending", lambda conn, today: [])
    monkeypatch.setattr(season, "covered", lambda conn, week: 100)
    monkeypatch.setattr(season, "load", lambda conn, today: Tide(week=WEEK, goods=10, down=1))
    monkeypatch.setattr(wf, "_relearn", lambda: "重算")
    assert (wf.run({"relearn": value}) == "重算") is relearn


def test_a_run_that_stops_early_still_lists_the_weeks_it_collected(monkeypatch):
    """分几次收(`-p weeks=`)、中途断过的:这一次收的各周照样一周一行列出来,不然头几周的词哪一次都看不到(2026-12-29 评审)。"""
    tides = {AGO(3): Tide(week=AGO(3), goods=5000, down=400, terms={"pumpkin": (400, 300, AGO(3), AGO(3))}),
             AGO(2): Tide(week=AGO(2), goods=5000, down=50)}
    monkeypatch.setattr(wf.db, "pg_conn", lambda **k: contextlib.nullcontext(None))
    monkeypatch.setattr(season, "pending", lambda conn, today: [AGO(3), AGO(2), AGO(1)])
    monkeypatch.setattr(season, "roll", lambda conn, week: 5000)
    monkeypatch.setattr(season, "learn", lambda conn, week: tides[week])
    text = wf.run({"weeks": "2"}).splitlines()
    assert text[0] == "⚠ season_sync:收了 2 周的排名(最近的:11-30 5,000 款、12-07 5,000 款),还剩 1 周没收。重跑同一条命令接着收"
    assert text[1:] == ["  这一次收的 2 周里有 1 周出过词(一周一行):", "    11-30:5,000 款里 8.0% 大跌;退潮 pumpkin 400 款 75%"]


# ── 真库 ────────────────────────────────────────────────────────────────────
# ⚠ 测试夹具地址(非标准端口 55432,不可能连到生产库);整场事务最后一律回滚。
# 日子都放在 2021 年:沙箱里就算有别的采集数据,也落不进这几周。

_DSN = os.environ.get("WALMART_TEST_PG_DSN", "host=127.0.0.1 port=55432 user=postgres dbname=walmart_data")
CN = dt.timezone(dt.timedelta(hours=8))
W = dt.date(2021, 3, 1)                       # 周一
DAY = dt.date(2021, 3, 9)                     # 下一周的周二
HOME = "Home & Kitchen"
PUMPKINS, MUGS = [f"B0SEASP{i:03d}" for i in range(40)], [f"B0SEASM{i:03d}" for i in range(300)]
GNOMES = [f"B0SEASV{i:03d}" for i in range(35)]              # 同一个父 ASIN 的 35 个变体
WITCHES = [f"B0SEASW{i:03d}" for i in range(40)]             # 上一季的货:四个多月以前就掉下去了,一直躺在底下


@pytest.fixture
def conn(monkeypatch):
    try:
        socket.create_connection(("127.0.0.1", 55432), timeout=1).close()
    except OSError:
        pytest.skip("沙箱 PG 127.0.0.1:55432 未启动")
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    from registry import db
    with db.pg_conn() as c:
        c.execute("DELETE FROM catalog.season_terms")
        c.execute("DELETE FROM catalog.rank_weekly")
        yield c
        c.rollback()


class _Shots:
    """往沙箱库里放采集快照。`at` = 那一周的第几天(0 = 周一)、北京时间几点。"""

    def __init__(self, conn):
        self.cur, self.n, self.rows = conn.cursor(), 0, []

    def add(self, asin, rank, week=W, day=0, hour=12, cat=HOME, stock="in_stock", outcome="ok", zip_ok=True, parent=None, market="US"):
        self.n += 1
        at = dt.datetime.combine(week, dt.time(0), CN) + dt.timedelta(days=day, hours=hour)
        raw = {"best_sellers_rank": rank if isinstance(rank, str) else f"#{rank:,} in {cat} (See Top 100 in {cat}) #3 in Sub", "parent_asin": parent}
        self.rows.append((market, asin, json.dumps({} if zip_ok else {"zip_verify": "mismatch"}), stock, json.dumps(raw), at,
                          f"SEAS{self.n}", outcome))

    def save(self):
        self.cur.executemany("INSERT INTO catalog.snapshots(marketplace,asin,scrape_params,stock_state,raw,scraped_at,source_id,outcome)"
                             " VALUES (%s,%s,%s,%s,%s,%s,%s,%s)", self.rows)
        self.rows = []

    def titles(self, asins, title, chain=None):
        self.cur.executemany("INSERT INTO catalog.products(marketplace,asin,title,browse_node_chain,audit_status) VALUES ('US',%s,%s,%s,'approved')",
                             [(a, title, chain) for a in asins])

    def history(self, ranks: dict, weeks=range(1, 7), family=None):
        """前几周的排名直接写进周表(一周 7 天都采到)。"""
        self.cur.executemany("INSERT INTO catalog.rank_weekly(asin,week,rank,cat,days,family) VALUES (%s,%s,%s,%s,7,%s)",
                             [(a, W - dt.timedelta(weeks=n), r, HOME, family or a) for a, r in ranks.items() for n in weeks])


def _a_season_just_ended(conn, weeks=range(1, 7)) -> _Shots:
    """40 款南瓜灯上一周从 #1,000 掉到 #9,000;300 款杯子(#100 ~ #30,000)没动,那一周采到了 3 天;一款 35 个变体的地精摆件也掉了;
    40 款女巫帽 18 周以前就从 #1,000 掉到了 #9,000,那以后没再动。"""
    shots = _Shots(conn)
    shots.titles(PUMPKINS, "Pumpkin Lantern"), shots.titles(MUGS, "Coffee Mug"), shots.titles(GNOMES, "Gnome Statue"), shots.titles(WITCHES, "Witch Hat")
    mugs = {a: 100 * (i + 1) for i, a in enumerate(MUGS)}
    shots.history({a: 1000 for a in PUMPKINS}, weeks), shots.history(mugs, weeks), shots.history({a: 1000 for a in GNOMES}, weeks, "B0SEASVPAR")
    shots.history({a: 1000 for a in WITCHES}, range(19, 25)), shots.history({a: 9000 for a in WITCHES}, range(1, 19))
    for a in PUMPKINS + WITCHES:
        shots.add(a, 9000)
    for a in GNOMES:
        shots.add(a, 9000, parent="B0SEASVPAR")
    for a, rank in mugs.items():
        for day in (0, 2, 4):
            shots.add(a, rank, day=day)
    shots.save()
    return shots


def test_a_week_of_scrapes_becomes_one_row_per_product(conn):
    """一天采几次的先取当天的中位数,再取各天的中位数;换过大类的取天数多的;只算有货、有效、美国站、那一周(北京时间)采到的。"""
    shots = _Shots(conn)
    for hour, rank in ((0.5, 100), (12, 300), (18, 200)):
        shots.add("B0SEASR001", rank, hour=hour)
    shots.add("B0SEASR001", 400, day=2)
    shots.add("B0SEASR001", 50, day=3, stock="out_of_stock"), shots.add("B0SEASR001", 1, day=4, outcome="blocked")
    shots.add("B0SEASR001", 2, day=5, zip_ok=False), shots.add("B0SEASR001", 3, day=5, market="CA")
    shots.add("B0SEASR002", 10, day=1, cat="Toys & Games", parent="B0SEASRPAR"), shots.add("B0SEASR002", 20, day=2, cat="Toys & Games")
    shots.add("B0SEASR002", 999, day=3)
    shots.add("B0SEASR003", 7, day=1, cat="Toys & Games"), shots.add("B0SEASR003", 8, day=2)          # 各一天:取后出现的
    shots.add("B0SEASR004", 5, day=-1, hour=23.5), shots.add("B0SEASR004", 6, day=7, hour=0.5)      # 前一周的周日、下一周的周一
    shots.add("B0SEASR005", "N/A")
    shots.add("B0SEASR007", "#3,000,000,000 in Home & Kitchen")                                      # 采坏了的天文数字:不收,也不让整周写不进库
    for day in (0, 3, 6):
        shots.add("B0SEASR006", 70 + day, day=day)
    shots.save()
    assert season.roll(conn, W) == 4 and season.covered(conn, W) == 1                                 # 常采的(采到三天以上)只有一款
    rows = conn.execute("SELECT asin, rank, cat, days, family FROM catalog.rank_weekly WHERE week = %s ORDER BY asin", (W,)).fetchall()
    assert rows == [("B0SEASR001", 200, HOME, 2, "B0SEASR001"), ("B0SEASR002", 10, "Toys & Games", 2, "B0SEASRPAR"),
                    ("B0SEASR003", 8, HOME, 1, "B0SEASR003"), ("B0SEASR006", 73, HOME, 3, "B0SEASR006")]
    assert season.roll(conn, W) == 4 and season.covered(conn, W) == 1                                 # 重跑:整份替换
    assert season.roll(conn, W - dt.timedelta(weeks=1)) == 1 and season.roll(conn, W + dt.timedelta(weeks=1)) == 1


def test_a_season_ends_on_a_real_database(conn):
    """真库一轮:收一周 → 统计退潮词 → 在架的判过季 → 还没上的拦在外面;开始退潮一个季度以后只拦自己也掉了的。"""
    shots = _a_season_just_ended(conn)
    assert season.pending(conn, DAY)[0] == W - dt.timedelta(weeks=26) and len(season.pending(conn, DAY)) == 27
    assert season.roll(conn, W) == 415
    learned = season.learn(conn, W)
    words = {"pumpkin": (40, 40, W, W), "lantern": (40, 40, W, W), "pumpkin lantern": (40, 40, W, W)}
    # 35 个变体只算一款,成不了词;女巫帽和半年比是大跌,和这一个季度比没动:不是刚掉下来的,不算
    assert (learned.week, learned.terms, learned.near, learned.goods, learned.down) == (W, words, {}, 381, 41)
    assert season.learn(conn, W).terms == words and season.learned(conn) == [W]                           # 重算:整份替换
    assert season.pending(conn, DAY) == [] and season.pending(conn, DAY + dt.timedelta(days=7)) == [W + dt.timedelta(weeks=1)]

    assert season.load(conn, W + dt.timedelta(days=6)).week is None                                       # 站在那一周的周日:那一周还没过完
    tide = season.load(conn, DAY, [PUMPKINS[0], MUGS[299], GNOMES[0], WITCHES[0], "B0SEASNONE", None])
    assert (tide.week, tide.terms, tide.goods, tide.down, tide.tops) == (W, words, 381, 41, {HOME: 3000})  # 线只按采满三天的 300 款算
    assert tide.own == {PUMPKINS[0]: (9000, 1000, None, HOME, W, W), MUGS[299]: (30000, 30000, None, HOME, W, W),
                        GNOMES[0]: (9000, 1000, None, HOME, W, W),
                        WITCHES[0]: (9000, 1000, 9000, HOME, W, W - dt.timedelta(weeks=18))}                # 女巫帽十八周前就掉下去了
    off = tide.off(PUMPKINS[0], "Pumpkin Lantern", None, DAY)
    assert off == Off("pumpkin lantern", 40, 40, None, 9000, 1000)
    assert tide.off(PUMPKINS[0], "Pumpkin Lantern", None, DAY, DAY - dt.timedelta(days=3)) is None        # 三天前还有店卖出
    assert tide.off(MUGS[299], "Coffee Mug", None, DAY) is None and tide.off(GNOMES[0], "Gnome Statue", None, DAY) is None
    assert season.fell(*tide.own[WITCHES[0]][:3]) and tide.judge(WITCHES[0], "Witch Hat", None, DAY) is None      # 自己大跌,词没退潮:不算
    shots.history({MUGS[0]: 10}, range(28, 33)), shots.history({MUGS[0]: 5000}, (-1, -2))                 # 半年以前的、今天所在那一周和以后的:都不读
    season.recall(conn, tide, DAY, {None, MUGS[0]})                                                       # 没有 ASIN 的(找回清单里认不出码的款)不出错
    assert tide.past == {MUGS[0]: {HOME: (100, None)}}

    shots.add("B0SEASC001", 20000, week=W, day=3)
    shots.add("B0SEASC002", 50000, week=W, day=1), shots.add("B0SEASC002", 500, week=W, day=4)             # 最新一次有效采集在前一成里
    shots.add("B0SEASC002", 99999, week=W, day=5, outcome="blocked")
    shots.save()
    new = {"B0SEASC001": ("Pumpkin Lantern Set", None), "B0SEASC002": ("Pumpkin Lantern", None), "B0SEASC003": ("Coffee Mug", None),
           "B0SEASC004": ("Glass Lantern", "1,2")}                                                        # C004 一次都没采到过
    held = season.held_back(conn, tide, DAY, new)
    assert held == {"B0SEASC001": Off("pumpkin lantern", 40, 40, how=season.HELD_CLASS), "B0SEASC004": Off("lantern", 40, 40, how=season.HELD_CLASS)}

    shots.add(PUMPKINS[1], "N/A", week=W + dt.timedelta(weeks=1), day=1)                                  # 后来再采,连排名都没有了
    shots.save()
    later = DAY + dt.timedelta(weeks=20)                                                                  # 开始退潮已经一个季度以上
    then = season.load(conn, later)
    assert then.week == W and not then.fresh(later) and then.terms == words
    assert season.held_back(conn, then, later, {**new, **{a: ("Pumpkin Lantern", None) for a in PUMPKINS[:2]}}) == {
        PUMPKINS[0]: Off("pumpkin lantern", 40, 40, None, 9000, 1000, how=season.HELD_OWN),
        PUMPKINS[1]: Off("pumpkin lantern", 40, 40, how=season.HELD_LOST)}                                # 没有排名史的新款照常上
    assert season.load(conn, DAY + dt.timedelta(weeks=25)).terms == words
    assert season.load(conn, DAY + dt.timedelta(weeks=27)).terms == {}                                    # 半年以后,词不记了
    assert season.load(conn, DAY + dt.timedelta(weeks=39)).week == W and season.load(conn, DAY + dt.timedelta(weeks=40)).week is None


def test_what_the_word_count_leaves_out_on_a_real_database(conn):
    """到了半条线、还没过线的词也存下来,读的时候进 `near`(报告里的「快到线的词」);一个家族过半的变体大跌才算它大跌;
    没得比的货(只有这一周有排名)不算进全部货;常采的货不到 30 款的大类没有前一成的排名线。"""
    shots = _Shots(conn)
    skulls, mugs = [f"B0SEASK{i:03d}" for i in range(40)], [f"B0SEASM{i:03d}" for i in range(300)]
    family, fresh, toys = [f"B0SEASF{i:03d}" for i in range(3)], [f"B0SEASN{i:03d}" for i in range(5)], [f"B0SEAST{i:03d}" for i in range(29)]
    shots.titles(skulls, "Skull Candle"), shots.titles(mugs, "Coffee Mug"), shots.titles(family, "Gnome Statue"), shots.titles(fresh, "Fresh Item")
    shots.history({a: 1000 for a in skulls + family}, range(1, 7), None)
    shots.history({a: 9000 for a in skulls[:20]}, [0]), shots.history({a: 1000 for a in skulls[20:]}, [0])      # 一半大跌:到了半条线,没过线
    shots.history({a: 100 * (i + 1) for i, a in enumerate(mugs)}, range(0, 7))
    shots.cur.execute("UPDATE catalog.rank_weekly SET family = 'B0SEASFPAR' WHERE asin = ANY(%s)", (family,))
    shots.cur.executemany("INSERT INTO catalog.rank_weekly(asin,week,rank,cat,days,family) VALUES (%s,%s,%s,%s,7,%s)",
                          [(a, W, 9000 if a == family[0] else 1000, HOME, "B0SEASFPAR") for a in family]       # 三个变体里只有一个大跌
                          + [(a, W, 500, HOME, a) for a in fresh] + [(a, W, 50, "Toys & Games", a) for a in toys])
    learned = season.learn(conn, W)
    near = {"skull": (40, 20), "candle": (40, 20), "skull candle": (40, 20)}
    assert (learned.goods, learned.down, learned.terms, learned.near) == (341, 20, {}, near)
    tide = season.load(conn, DAY)
    assert (tide.terms, tide.near) == ({}, near) and set(tide.tops) == {HOME}


def test_goods_taken_down_as_out_of_season_are_held_by_the_length_of_their_own_season(conn):
    """当过季下掉的款(事件账本里下架原因是「过季」),按一年一季拦到下一季开卖前 8 周:开始大跌那一周 + (52 − 守了几周 − 8) 周,
    最短一个季度、最长三个季度。旺季四到八周的货下掉 30 周以后还拦着,那时词早就不记得了。
    排名史里读不出大跌的(季后才来的货)说不出下一季在什么时候:从下掉那一周起拦一个季度。"""
    shots, down = _Shots(conn), W + dt.timedelta(days=1)                         # 都在 W 那一周的周二下的架
    goods = {"B0SEASG001": range(4, 10),       # 守了 6 周(W−9 ~ W−4),W−3 起大跌
             "B0SEASG002": range(4, 25),       # 守了 21 周:一季好几个月的货
             "B0SEASG003": range(4, 6),        # 旺季过了一半才开始采:只看得到 2 周
             "B0SEASG004": range(4, 10),       # 下架原因不是过季
             "B0SEASG005": range(1, 10),       # 排名史里读不出大跌
             "B0SEASG007": range(14, 40)}      # 守了 26 周,W−13 起大跌,掉下来 13 周才下掉:守的那半年一周都不能少数
    for asin, weeks in goods.items():
        shots.history({asin: 1000}, weeks)
        if asin != "B0SEASG005":
            shots.history({asin: 9000}, range(1, min(weeks)))
    shots.history({"B0SEASG001": 500}, [-1])                                     # 下架以后那一周又采到的不算进去
    event = ("INSERT INTO catalog.product_events(store,sku,asin,event,source,detail,occurred_at) "
             "VALUES ('t',%s,%s,%s,'t',%s,%s)")
    at = dt.datetime.combine(down, dt.time(15), CN)
    for asin in goods:
        why = "流量不好(近 60 天浏览 0 次)" if asin == "B0SEASG004" else "过季(排名从 #1,000 掉到 #9,000)"
        shots.cur.execute(event, (f"SKU-{asin}", asin, "delete_submitted", json.dumps({"reason": why}), at))
    shots.cur.execute(event, ("B0SEASG006", None, "retire_submitted", json.dumps({"reason": "过季"}),
                              at - dt.timedelta(weeks=45)))                      # 四十五周以前下的:早过了
    shots.cur.execute("INSERT INTO catalog.season_terms(week,term,n,fell) VALUES (%s,'',400,16),(%s,'',400,16)", (W - dt.timedelta(weeks=1), W))
    since = W - dt.timedelta(weeks=3)
    want = {"B0SEASG001": (since + dt.timedelta(weeks=38), 1000, HOME), "B0SEASG002": (since + dt.timedelta(weeks=23), 1000, HOME),
            "B0SEASG003": (since + dt.timedelta(weeks=39), 1000, HOME),
            "B0SEASG007": (W + dt.timedelta(weeks=5), 1000, HOME)}                # W−13 + (52 − 26 − 8) 周
    before = season.load(conn, down - dt.timedelta(days=1))                      # 站在下架的前一天:还没下
    assert before.week == W - dt.timedelta(weeks=1) and before.gone == {}
    tide = season.load(conn, DAY)
    kept = {"B0SEASG005": (W + dt.timedelta(weeks=13), None, None)}
    assert tide.gone == {**want, **kept} and tide.terms == {}
    plain = {a: ("Plain Lantern", None) for a in goods}
    held = season.held_back(conn, tide, DAY, plain)                              # 一个退潮词都不记得,照样拦
    assert held == {a: Off("", 0, 0, back=until, how=season.HELD_GONE) for a, (until, _peak, _cat) in want.items()} | {
        a: Off("", 0, 0, back=until, how=season.HELD_KEPT) for a, (until, _peak, _cat) in kept.items()}
    later = DAY + dt.timedelta(weeks=30)                                         # 30 周以后:一季好几个月的那款已经放行
    then = season.load(conn, later)
    assert set(then.gone) == {"B0SEASG001", "B0SEASG003"} and set(season.held_back(conn, then, later, plain)) == set(then.gone)
    assert season.load(conn, DAY + dt.timedelta(weeks=36)).gone == {}            # 到了下一季开卖前 8 周:都放行
    shots.add("B0SEASG003", 2500, week=W + dt.timedelta(weeks=1), day=0)         # 新采到的排名回到原来水平的 3 倍以内:提前放行
    shots.save()
    assert set(season.held_back(conn, tide, DAY, plain)) == {"B0SEASG001", "B0SEASG002", "B0SEASG005", "B0SEASG007"}


def test_listed_goods_that_fell_are_asked_whether_they_had_ranks_before(conn):
    """在架的款先只读回看的那半年;算出大跌的再往回多读半年:更早就有排名的(中间断货五周),不当成刚开始采的。"""
    shots, old, new = _Shots(conn), "B0SEASO001", "B0SEASO002"
    for asin in (old, new):
        shots.history({asin: 10_000}, (22, 21)), shots.history({asin: 80_000}, range(0, 21))
    shots.history({old: 80_000}, range(28, 51))
    shots.cur.execute("INSERT INTO catalog.season_terms(week,term,n,fell) VALUES (%s,'',400,16)", (W,))
    tide = season.load(conn, DAY, [old, new])
    assert tide.own[new] == (80_000, 10_000, 80_000, HOME, W, W - dt.timedelta(weeks=20))      # 22 周前才开始采:头两周算一段
    assert tide.own[old][:2] == (80_000, 80_000) and not season.fell(*tide.own[old][:3])


def test_the_first_ranked_week_is_looked_up_over_the_whole_table(conn, monkeypatch):
    """第一次有排名的那一周 = 排名周表里这一款最早的一行:整张表里找,回看的那半年以外的也算;一行都没有的款不出现。表里最早的
    一周另外交出来:第一次有排名的那一周等于它的款,只是至少从那时起就有排名。只看站着的那一周以前的:钉住截止日回放的时候,
    看不见后来的事;站着的那一周自己的行已经在表里的也不算(正式跑什么时候会这样,见
    `test_on_monday_before_eight_beijing_time_the_week_just_collected_is_not_seen_yet`)。"""
    shots, ago = _Shots(conn), lambda n: W - dt.timedelta(weeks=n)      # noqa: E731
    old, mid, new, late = (f"B0SEASA00{i}" for i in range(1, 5))
    shots.history({old: 500}, (90, 60, 3, 0))                                # 最早的一行在 90 周以前:整张表也是从那一周开始有的
    shots.history({mid: 500}, (40, 2)), shots.history({new: 500}, (5, 4, 0))
    shots.history({late: 500}, [-1])                                         # 下一周才第一次有排名
    asked = [new, None, old, "", "B0SEASNONE", mid, late, old]
    want = {old: ago(90), mid: ago(40), new: ago(5)}
    assert season._earliest(conn, asked, ago(-1)) == (want, ago(90))            # 站在下一周:那一周的行已经在表里了,也不算
    assert season._earliest(conn, asked, ago(-2)) == ({**want, late: ago(-1)}, ago(90))
    assert season._earliest(conn, asked, ago(40)) == ({old: ago(90)}, ago(90)) and season._earliest(conn, asked, ago(90)) == ({}, None)
    assert season._earliest(conn, [], ago(-1)) == ({}, ago(90)) and season._earliest(conn, [None, ""], ago(-1)) == ({}, ago(90))
    monkeypatch.setattr(season, "_CHUNK", 2)                                 # 分几批问:答得一样
    assert season._earliest(conn, asked, ago(-1)) == (want, ago(90))
    conn.execute("DELETE FROM catalog.rank_weekly")
    assert season._earliest(conn, asked, ago(-1)) == ({}, None)                 # 表是空的


def test_the_week_a_good_was_first_collected_daily_is_not_its_first_ranked_week(conn, monkeypatch):
    """`since` = 头一个采满 `STEADY` 天的周:当候选只采过一两天的那几周不算,那时候还没上架。和第一次有排名的那一周同一次读回来,
    也只看站着的那一周以前的;一周都没采满的不出现。上架日期是调用方给的,原样带着。"""
    ago = lambda n: W - dt.timedelta(weeks=n)      # noqa: E731
    rows = {"B0SEASC001": {40: 1, 30: 2, 6: 3, 5: 7}, "B0SEASC002": {3: 7, 2: 1}, "B0SEASC003": {9: 2, 0: 2}, "B0SEASC004": {8: 1, -1: 7}}
    conn.cursor().executemany("INSERT INTO catalog.rank_weekly(asin,week,rank,cat,days,family) VALUES (%s,%s,500,%s,%s,%s)",
                              [(a, ago(n), HOME, days, a) for a, weeks in rows.items() for n, days in weeks.items()])
    first, since = {"B0SEASC001": ago(40), "B0SEASC002": ago(3), "B0SEASC003": ago(9), "B0SEASC004": ago(8)}, {"B0SEASC001": ago(6), "B0SEASC002": ago(3)}
    listed = {"B0SEASC001": ago(7), "B0SEASC002": None, "B0SEASNONE": ago(1), None: ago(1)}
    for chunk in (season._CHUNK, 2):
        monkeypatch.setattr(season, "_CHUNK", chunk)
        tide = season.load(conn, DAY, {**dict.fromkeys(rows), **listed})
        assert (tide.first, tide.since) == (first, since)
        assert tide.listed == {"B0SEASC001": ago(7), "B0SEASNONE": ago(1)}
    assert season.load(conn, DAY + dt.timedelta(days=7), rows.keys()).since == {**since, "B0SEASC004": ago(-1)}      # 过了一周才看得见的
    plain = season.load(conn, DAY, list(rows))                               # 只给 ASIN 也行:没有上架日期
    assert plain.since == since and plain.listed == {} and season.load(conn, DAY).since == {}


def test_the_last_sale_counts_every_store_but_not_cancelled_orders(conn):
    """候选近半年卖没卖过(季末照不照常上看它):哪家店卖的都算,取消的不算;日子按北京时间切,钉住的那天以后的单看不见。"""
    at = lambda days, hour=12: dt.datetime.combine(DAY - dt.timedelta(days=days), dt.time(hour), CN)      # noqa: E731
    ok = "Delivered"
    orders = [("A", 200, 12, ok), ("A", 100, 12, ok), ("B", 180, 0, ok), ("C", 181, 23, ok), ("D", 5, 12, "Cancelled"), ("E", 0, 23, ok), ("E", 9, 12, ok),
              ("F", -1, 0, ok)]
    for i, (a, days, hour, status) in enumerate(orders):
        conn.execute("INSERT INTO orders.order_lines(order_line_id,store,po_id,line_number,sku,asin,qty,sale_status,order_date,product_amount)"
                     " VALUES (%s,%s,%s,'1','K',%s,1,%s,%s,20)", (f"SEASL{i}", f"S{i}", f"P{i}", f"B0SEASL00{a}", status, at(days, hour)))
    day = lambda n: DAY - dt.timedelta(days=n)      # noqa: E731
    asked = {f"B0SEASL00{a}" for a in "ABCDEFG"}
    assert season._last_sold(conn, asked, DAY) == {"B0SEASL00A": day(100), "B0SEASL00B": day(180), "B0SEASL00E": DAY}
    assert season._last_sold(conn, set(), DAY) == {}


def test_listed_goods_carry_their_own_rank_history_on_a_real_database(conn):
    """`load` 把在架各款最早哪一周有排名、排名周表最早的一周一起带回来(`first` `start`),`facts` 照判过季的同一份排名答那三件事。
    词算没算过、排名够不够新,第一次有排名的那一周都在;跌没跌、从哪一周起只在排名够新的时候答。"""
    shots, ago, fresh = _a_season_just_ended(conn), lambda n: W - dt.timedelta(weeks=n), "B0SEASA009"      # noqa: E731
    shots.add(fresh, 700)                                                    # 上一周才第一次采到排名
    shots.save()
    assert season.roll(conn, W) == 416
    asins = [PUMPKINS[0], MUGS[299], WITCHES[0], fresh, "B0SEASNONE", None]
    first = {PUMPKINS[0]: ago(6), MUGS[299]: ago(6), WITCHES[0]: ago(24), fresh: W}
    never = season.load(conn, DAY, asins)                                    # 排名收了,词一周都还没算过
    assert never.week is None and never.own == {} and (never.first, never.start) == (first, ago(24))
    assert never.facts(PUMPKINS[0], DAY) == (ago(6), "", None)
    season.learn(conn, W)
    tide = season.load(conn, DAY, iter(asins))                               # 给的是只能读一遍的也行
    assert tide.week == W and (tide.first, tide.start) == (first, ago(24)) and set(tide.own) == set(first)
    assert tide.facts(PUMPKINS[0], DAY) == (ago(6), season.FALLEN, W)
    assert tide.facts(PUMPKINS[0], DAY, DAY - dt.timedelta(days=3)) == (ago(6), season.STILL_SOLD, W)
    assert tide.facts(MUGS[299], DAY) == (ago(6), season.NOT_FALLEN, None) and tide.facts(fresh, DAY) == (W, season.TOO_NEW, None)
    # 女巫帽不带退潮词,不算过季;可是它自己十八周前就掉下去了,这里看得出来。它第一次有排名的那一周就是表里最早的一周:至少从那时起
    assert tide.judge(WITCHES[0], "Witch Hat", None, DAY) is None and tide.facts(WITCHES[0], DAY) == (ago(24), season.FALLEN, ago(18))
    assert tide.facts("B0SEASNONE", DAY) == (None, season.NO_RANK, None)
    assert tide.off(PUMPKINS[0], "Pumpkin Lantern", None, DAY) == Off("pumpkin lantern", 40, 40, None, 9000, 1000)      # 判的还是原来那样
    later = DAY + dt.timedelta(weeks=20)                                     # 二十周没再收排名:旧数不当成现在的结论
    then = season.load(conn, later, asins)
    assert then.week == W and not then.fresh(later) and (then.first, then.start) == (first, ago(24))
    assert then.facts(PUMPKINS[0], later) == (ago(6), "", None) and then.facts(WITCHES[0], later) == (ago(24), "", None)
    before = season.load(conn, W + dt.timedelta(days=6), asins)              # 站在那一周的周日:只看那一周以前的,那一周才有排名的款还没有
    assert before.week is None and (before.first, before.start) == ({a: w for a, w in first.items() if a != fresh}, ago(24))


def test_on_monday_before_eight_beijing_time_the_week_just_collected_is_not_seen_yet(conn, monkeypatch):
    """排名周表按北京时间收(`season_sync`),`store_review` 的截止日是 UTC 的日期。周一北京时间 8 点以前:上一周已经收进来了,
    截止日却还是周日、还在那一周里,这一趟只看那一周以前的。那一周才第一次有排名的款,第一次有排名的那一周这一趟还空着(表里
    其实有它一行);判过季用的排名也一样,晚一周。过了 8 点再跑就都有了。**正式跑只有这一个时候「只看站着的那一周以前的」
    挡得着东西**(`season._earliest` 的文档写着;在架逐款那三列的说明也照这个写)。"""
    shots, ago, fresh = _a_season_just_ended(conn), lambda n: W - dt.timedelta(weeks=n), "B0SEASA009"      # noqa: E731
    shots.add(fresh, 700)                                                    # W 那一周才第一次采到排名
    shots.save()
    season.learn(conn, ago(1))                                               # 再前一周是按时收了的
    early = dt.datetime.combine(W + dt.timedelta(days=7), dt.time(1), CN)   # 下一周周一、北京时间凌晨 1 点
    sunday = early.astimezone(dt.timezone.utc).date()                        # 同一时刻,UTC 的日期还是周日
    assert (early.date(), sunday) == (W + dt.timedelta(days=7), W + dt.timedelta(days=6))
    monkeypatch.setattr(wf.db, "pg_conn", lambda **k: contextlib.nullcontext(conn))
    monkeypatch.setattr(wf, "datetime", type("T", (), {"now": staticmethod(lambda tz: early.astimezone(tz))}))
    assert wf.run({"dry_run": True}) == "🧪 [DRY-RUN] season_sync:还有 1 周没收(03-01 ~ 03-01 那一周)。不写库"
    assert "排名收到 03-01 那一周" in wf.run({}).splitlines()[0] and season.learned(conn)[-2:] == [ago(1), W]
    assert conn.execute("SELECT week FROM catalog.rank_weekly WHERE asin = %s", (fresh,)).fetchall() == [(W,)]
    asins = [PUMPKINS[0], fresh, "B0SEASNONE"]
    seen = season.load(conn, sunday, asins)                                  # `store_review` 这时候跑:截止日是 UTC 的周日
    assert seen.week == ago(1) and seen.fresh(sunday) and (seen.first, seen.start) == ({PUMPKINS[0]: ago(6)}, ago(24))
    assert seen.facts(fresh, sunday) == (None, season.NO_RANK, None)         # 表里有它 W 那一周的一行,这一趟看不见
    assert seen.facts(PUMPKINS[0], sunday) == (ago(6), season.NOT_FALLEN, None)      # 判过季用的排名也晚一周:W 那一周才掉下去的,还看不出
    monday = sunday + dt.timedelta(days=1)                                   # 过了北京时间 8 点,UTC 也到了周一
    then = season.load(conn, monday, asins)
    assert then.week == W and (then.first, then.start) == ({PUMPKINS[0]: ago(6), fresh: W}, ago(24))
    assert then.facts(fresh, monday) == (W, season.TOO_NEW, None) and then.facts(PUMPKINS[0], monday) == (ago(6), season.FALLEN, W)


def _clock(monkeypatch, conn, day):
    monkeypatch.setattr(wf.db, "pg_conn", lambda **k: contextlib.nullcontext(conn))
    monkeypatch.setattr(wf, "datetime", type("T", (), {"now": staticmethod(lambda tz: dt.datetime.combine(day, dt.time(9), tz))}))


def test_a_catch_up_run_lists_each_past_week_on_one_line():
    """一次收了好几周(头一次)和重算的摘要:此前各周一周一行,回放时看哪个词哪一周开始退潮;没出过词的周不列。"""
    quiet = Tide(week=AGO(3), goods=5000, down=50)
    ebb = Tide(week=AGO(2), goods=5000, down=400, near={"lantern": (100, 45)},
               terms={"pumpkin": (400, 300, AGO(2), AGO(2)), "node:77": (90, 80, AGO(2), AGO(2))})
    close = Tide(week=AGO(1), goods=5200, down=100, near={"xmas": (400, 150)})
    assert wf._past([quiet, ebb, close]) == [
        "  此前 3 周里有 2 周出过词(一周一行):",
        "    12-07:5,000 款里 8.0% 大跌;退潮 pumpkin 400 款 75%、亚马逊类目 77 90 款 89%;快到线 lantern 100 款 45%(保守估计 36%)",
        "    12-14:5,200 款里 1.9% 大跌;快到线 xmas 400 款 38%(保守估计 33%)"]
    assert wf._past([quiet]) == [] and wf._past([]) == []
    # 此前各周那一行也两个数都写:只写实际占比的话,62% 看着像过了线、却没算退潮
    assert wf._past([Tide(week=AGO(1), goods=5200, down=100, near={"few": (40, 25)})])[1].endswith(";快到线 few 40 款 62%(保守估计 47%)")
    # 当周的摘要:快到线的词两个数都写。40 款里 25 款大跌,实际占比过了半,没过线的是保守估计;
    # 上一行「没有」也要写明看的是保守估计,不然「没有哪个词过半」底下紧跟着一个 62%
    assert wf._terms(Tide(week=AGO(1), goods=5200, down=100, near={"few": (40, 25), "xmas": (400, 150)})) == [
        "  退潮词:没有(按保守估计,没有哪个词的货过半大跌)",
        "  快到线的词 2 个(不算:看的是保守估计,就是 95% 把握的下限,它还没到线;款数少的词实际占比过了半也可能是碰巧):"
        "few 40 款 62%(保守估计 47%)、xmas 400 款 38%(保守估计 33%)"]


def test_the_weekly_run_on_a_real_database(conn, monkeypatch):
    """第一次分几次收齐、空跑不写库、重跑什么都不做、改了数字只重算词;上一周一条排名都没有 = 失败,不落库。"""
    shots = _Shots(conn)
    shots.titles(PUMPKINS, "Pumpkin Lantern"), shots.titles(MUGS, "Coffee Mug")
    for n in range(4):                                                    # 四周的采集,每周采到三天:前三周都是 #1,000,上一周南瓜灯掉到 #9,000
        for a in PUMPKINS + MUGS:
            for day in (0, 2, 4):
                shots.add(a, 9000 if a in PUMPKINS and not n else 1000, week=W - dt.timedelta(weeks=n), day=day)
    shots.save()
    _clock(monkeypatch, conn, DAY)
    count = lambda: conn.execute("SELECT (SELECT count(*) FROM catalog.rank_weekly), (SELECT count(*) FROM catalog.season_terms)").fetchone()      # noqa: E731
    assert wf.run({"dry_run": True}) == "🧪 [DRY-RUN] season_sync:还有 27 周没收(08-31 ~ 03-01 那一周)。不写库" and count() == (0, 0)
    text = wf.run({"weeks": "25"})
    assert text == ("⚠ season_sync:收了 25 周的排名(最近的:02-08 340 款、02-15 340 款),其中 23 周采集里一条排名都没有,"
                    "还剩 2 周没收。重跑同一条命令接着收") and count() == (680, 25)
    text = wf.run({}).splitlines()
    assert text[0] == "✅ season_sync:收了 2 周的排名(最近的:02-22 340 款、03-01 340 款);排名收到 03-01 那一周(常采的货 340 款),用时 0 分钟"
    said = ["  那一周或前一周有排名、有得比的货 340 款(变体合并以后),其中 11.8% 的排名比近一个季度掉了 3 倍以上",
            "  退潮词 3 个(带这个词的货过半大跌):lantern 40 款 100%、pumpkin 40 款 100%、pumpkin lantern 40 款 100%"]
    assert text[1:] == said and count() == (1360, 30)
    again = wf.run({}).splitlines()
    assert again[0].startswith("✅ season_sync:没有要收的;排名收到 03-01 那一周(常采的货 340 款)") and again[1:] == said and count() == (1360, 30)
    assert wf.run({"dry_run": True}) == "🧪 [DRY-RUN] season_sync:已经收到 03-01 那一周,没有要收的。不写库"

    with monkeypatch.context() as m:                                      # 不用 undo():那会把 conftest 换上的季节日历也撤掉
        m.setattr(season, "MOST", 0.95)                                   # 把线抬到九成五:表里记的不用动,读的时候就不算退潮了
        assert season.load(conn, DAY).terms == {} and set(season.load(conn, DAY).near) == {"lantern", "pumpkin", "pumpkin lantern"}
        m.setattr(season, "MIN_GOODS", 41)                                # 改了统计的口径(一个词至少 41 款):只重算,不重读采集
        relearned = wf.run({"relearn": "1"}).splitlines()
        assert relearned == ["✅ season_sync:重算了 27 周的退潮词(08-31 ~ 03-01 那一周),没有重读采集",
                             "  退潮词:没有(按保守估计,没有哪个词的货过半大跌)"]
        assert count() == (1360, 27)

    _clock(monkeypatch, conn, DAY + dt.timedelta(days=7))                 # 下一周:03-08 那一周一条都没采到
    with pytest.raises(RuntimeError, match="03-08 那一周一条排名都没收到"):
        wf.run({})
    assert season.learned(conn)[-1] == W
    for a in PUMPKINS + MUGS[:60]:                                        # 只采到了 100 款
        for day in (0, 2, 4):
            shots.add(a, 1000, week=W + dt.timedelta(weeks=1), day=day)
    for a in MUGS[60:]:                                                   # 其余的只采到一天:不算常采的
        shots.add(a, 1000, week=W + dt.timedelta(weeks=1))
    shots.save()
    thin = wf.run({}).splitlines()
    assert thin[0].startswith("⚠ season_sync:收了 1 周的排名(最近的:03-08 340 款);排名收到 03-08 那一周(常采的货 100 款)")
    assert thin[1] == "  ⚠ 这一周常采的货只收到 100 款,前一周 340 款:采集可能停过。没采到的款按前一周的排名判,两周都没采到的不判"

