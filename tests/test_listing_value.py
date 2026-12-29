"""货位产出模型(services/listing_value):产出表、补货方向、单款预计额、回测、逐店诊断。

用造出来的数据验证两件事:真有差别时认得出来;没有差别时**不许**说哪一格更好。
"""

import datetime as dt
import random

import pytest

from services import listing_value as lv

AS_OF = dt.date(2026, 12, 20)


def _row(i, cat="Home", cost=8.0, price=20.0, age=90, **kw):
    r = {"store": "A001", "sku": f"S{i}", "asin": f"B{i:09d}", "online": True, "cat": cat, "cost": cost,
         "price": price, "listed": AS_OF - dt.timedelta(days=age), "age": age, "sell_days": age, "quiet": min(age, 180),
         "d60": min(age, 60), "d30": min(age, 30), "o60": 0, "gmv60": 0.0, "o30": 0, "gmv30": 0.0, "own": 0, "sold": 0}
    r.update(kw)
    return r


def _world(rates, n=6000, seed=1):
    """每个类目按给定的月出单率随机出单;近 30 天出过单的计进 o30/o60。"""
    rng, rows = random.Random(seed), []
    for cat, rate in rates.items():
        for _ in range(n):
            r = _row(len(rows), cat=cat, age=rng.choice((30, 45, 70, 90, 100)))
            old = sum(rng.random() < rate / 30 for _ in range(r["age"] - 30))
            new = sum(rng.random() < rate / 30 for _ in range(30))
            in60 = sum(rng.random() < 0.5 for _ in range(old)) if r["age"] > 60 else old
            r.update(o30=new, gmv30=new * 20.0, o60=new + in60, gmv60=(new + in60) * 20.0, sold=old + new)
            rows.append(r)
    return rows


def _gap(a, b):
    return lv.gaps([(a, b)])


def _rate(money, orders, n=1000, days=30):
    r = lv.Rate()
    for i in range(n):
        r.add(money / orders if i < orders else 0.0, days, int(i < orders))
    return r


# ── 产出表与补货方向 ────────────────────────────────────────────────────────

def test_bands_are_left_closed_and_none_is_unknown_not_zero():
    assert lv.price_band(4.99) == "$0-5" and lv.price_band(5) == "$5-10" and lv.price_band(999) == "$40以上"
    assert lv.price_band(None) == lv.UNKNOWN


def test_fit_recovers_which_category_sells_and_falls_back_for_unseen_cells():
    t = lv.fit(_world({"Home": 0.01, "Office": 0.08}))
    home, office = t.orders(_row(0, "Home")), t.orders(_row(0, "Office"))
    assert 0.006 < home < 0.016 and 0.06 < office < 0.10
    unseen = _row(0, "Office", cost=35.0)                      # 这个价带一款都没有
    assert t.cell(unseen) not in t.rate and t.orders(unseen) == pytest.approx(office, rel=0.6)


def test_small_categories_are_pooled():
    rows = _world({"Home": 0.03}) + [_row(90_000 + i, "Rare") for i in range(50)]
    t = lv.fit(rows)
    assert t.cell(_row(0, "Rare"))[0] == lv.OTHER and t.cell(_row(0, "Home"))[0] == "Home"


def test_a_small_category_with_no_order_is_not_written_off():
    """一千款、本来就该只出十来单的类目,碰巧一单没出:往平均水平拉,不许估成几乎不出单。"""
    rows = _world({"Home": 0.01}) + [_row(80_000 + i, "Tiny", age=30) for i in range(1000)]
    t = lv.fit(rows)
    home, tiny = t.orders(_row(0, "Home")), t.orders(_row(0, "Tiny"))
    assert 0.15 * home < tiny < 0.6 * home


def test_fit_without_any_order_fails_loudly():
    with pytest.raises(ValueError, match="没有任何订单"):
        lv.fit([_row(i) for i in range(900)])


def test_silence_lowers_the_estimate_but_never_to_zero():
    t = lv.fit(_world({"Home": 0.03}))
    r = _row(0)
    assert t.orders(r) > t.after_record(r, 0, 30) > t.after_record(r, 0, 90) > 0
    assert t.after_record(r, 0, 0) == t.after_record(r, 0, -5) == pytest.approx(t.orders(r))   # 还没可卖过:就是同类款的平均


def test_directions_compare_each_cell_with_the_company_average():
    rows = _world({"Home": 0.01, "Office": 0.05})
    for r in rows:                                              # 同样的出单率,贵一倍的货每货位卖得多一倍
        if r["cat"] == "Office" and int(r["sku"][1:]) % 2:
            r.update(cost=25.0, price=60.0)
    rows += [_row(90_000 + i, None) for i in range(900)] + [_row(95_000 + i, "Home", cost=45.0) for i in range(50)]
    way = lv.directions(rows, lv.fit(rows))
    assert way["Home", "$5-10"].way == way["Home", None].way == "不再补" and way["Office", "$20-30"].way == "多补"
    assert way["Office", "$20-30"].value > 1.5 * way["Office", "$5-10"].value
    assert way[lv.UNKNOWN, "$5-10"].way == way["Home", "$40以上"].way == lv.THIN      # 没类目、款数太少的不下结论
    a, b, both = way["Office", "$5-10"], way["Office", "$20-30"], way["Office", None]
    assert both.value == pytest.approx((a.listings * a.value + b.listings * b.value) / both.listings)
    n = sum(x.listings for c, x in way.items() if c[1])
    assert sum(x.listings * x.rel for c, x in way.items() if c[1]) / n == pytest.approx(1)


def test_departed_listings_feed_the_table_but_are_not_counted_as_slots():
    rows = _world({"Home": 0.02})
    rows += [_row(80_000 + i, online=False, d60=20, d30=0, o60=1, gmv60=20.0) for i in range(300)]
    t = lv.fit(rows)
    assert t.base > 1.5 * lv.fit([r for r in rows if r["online"]]).base
    assert lv.directions([r for r in rows if r["online"]], t)["Home", None].listings == 6000


# ── 实测与区间 ──────────────────────────────────────────────────────────────

def test_rate_is_money_over_sellable_months_and_the_interval_matches_theory():
    r = _rate(600.0, 30)
    assert r.value == pytest.approx(0.6) and (r.n, r.orders) == (1000, 30)
    r.add(50.0, 0, 1)
    assert r.n == 1000                                                                   # 一天都没可卖过的不算
    lo, hi = _gap(_rate(600.0, 30), _rate(600.0, 30))
    assert (lo + hi) / 2 == pytest.approx(0) and hi == pytest.approx(1.96 * 20 * (0.03 * 2 / 1000) ** 0.5)      # 每款 0 或 20 美元
    assert _gap(lv.Rate(), r)[0] == float("-inf")
    both = _rate(600.0, 30) + _rate(900.0, 10)
    assert (both.n, both.orders, both.value) == (2000, 40, 0.75) and both.square == 30 * 20.0 ** 2 + 10 * 90.0 ** 2


def test_a_group_that_happened_to_sell_little_does_not_look_exact():
    """款少的那组碰巧一单没出:误差按两组合起来的波动算,不许因为它全是 0 就当成毫无误差。"""
    lucky, many = _rate(0.0, 1, 100), _rate(2000.0, 100, 2000)
    lo, hi = _gap(many, lucky)
    assert (hi - lo) / 2 == pytest.approx(1.96 * (100 * 400.0 / (2000 * 100)) ** 0.5)
    lo, hi = _gap(_rate(400.0, 20, 100), many)                   # 款少又卖得多的那组:各算各的更大,用大的
    assert (hi - lo) / 2 == pytest.approx(1.96 * (20 * 400.0 / 100 ** 2 + 100 * 400.0 / 2000 ** 2) ** 0.5)


def test_an_interval_covers_the_truth_about_95_times_in_100():
    """真实差是 0.4 美元:反复抽样,区间包住它的次数在九成二到九成八之间。"""
    rng, hit = random.Random(3), 0
    for _ in range(300):
        pairs = []
        for season in (1.0, 2.0):
            a, b = lv.Rate(), lv.Rate()
            for r, rate, n in ((a, 0.05 * season, 400), (b, 0.03 * season, 900)):
                for _i in range(n):
                    k = rng.random() < rate
                    r.add(20.0 * k, 30, int(k))
            pairs.append((a, b))
        lo, hi = lv.gaps(pairs)
        hit += lo <= 0.4 * (1 + 2) / 2 <= hi
    assert 0.92 <= hit / 300 <= 0.98


def test_months_and_stores_are_compared_one_by_one():
    """旺季大家都卖 $2、淡季都卖 $0.5,而低产款多半在淡季那个月:混在一起比像是差很多,逐月比没有差别。
    强店和弱店同理:低产款多半在弱店,差的是店,不是货。"""
    busy = (_rate(8000.0, 400, 4000), _rate(1000.0, 50, 500))
    slow = (_rate(250.0, 25, 500), _rate(2000.0, 200, 4000))
    mixed = _gap(busy[0] + slow[0], busy[1] + slow[1])
    lo, hi = lv.gaps([busy, slow])
    assert mixed[0] > 0 and lo < 0 < hi


# ── 单款 ────────────────────────────────────────────────────────────────────

def test_judge_says_who_sold_who_is_new_and_who_never_sold():
    rows = _world({"Home": 0.02, "Office": 0.12})
    extra = [_row(50_001, sold=1), _row(50_002, age=59), _row(50_003, age=100, sell_days=59), _row(50_004, price=None),
             _row(50_005, cat=None, cost=None), _row(50_006, age=400, quiet=180), _row(50_007, "Office")]
    lv.judge(rows + extra, lv.fit(rows))
    sold, young, stopped, blank, unknown, old, office = extra
    assert (sold["verdict"], sold["why"]) == (lv.SOLD, "有店铺卖出过")                         # 别的店卖过也算
    assert young["verdict"] == stopped["verdict"] == lv.WATCH and "真正可卖 59 天" in stopped["why"]      # 停过售的,可卖天数不够
    assert blank["est"] is None and blank["verdict"] == lv.KEEP                              # 没有售价:估不出,不影响别的
    assert unknown["est"] > 0
    assert old["why"] == "可卖 180 天以上没出过单" and office["why"] == "可卖 90 天没出过单"        # 订单只看得见 180 天
    assert office["est"] > 3 * _judged(_row(1, "Home"), rows)["est"] > 0


def _judged(row, rows):
    lv.judge([row], lv.fit(rows))
    return row


def test_the_estimate_counts_what_the_listing_itself_sold_in_this_store():
    """手算:格子每月 0.02 单、形状参数 0.1、售价 20 美元。预计每月单数 = 0.02 × (0.1 + 自己的单数) ÷ (0.1 + 0.02 × 可卖月数)。
    可卖 90 天一单没出:0.02 × 0.1 ÷ 0.16 = 0.0125 单 = $0.25;同样 90 天出过 1 单:0.02 × 1.1 ÷ 0.16 = 0.1375 单 = $2.75(11 倍);
    才可卖 10 天就出了 2 单:0.02 × 2.1 ÷ (0.1 + 0.02 ÷ 3) = 0.39375 单 = $7.875。
    **单数和可卖天数是同一家店的**:别的店卖了 5 单、本店 90 天一单没出的,照本店一单没出算($0.25),只是判成「卖过」。
    原来不管卖没卖过都按一单没出算,卖过的款和没卖过的估出来一样多。这个数不进判定:卖过 / 保留照旧只看 `sold`。"""
    t = lv.Table(0.02, ({}, {}), {("Home", "$5-10"): 0.02}, {}, 0.1, {"Home"})
    silent, once, fast, elsewhere = _row(1), _row(2, own=1, sold=1), _row(3, age=10, own=2, sold=2), _row(4, sold=5)
    lv.judge([silent, once, fast, elsewhere], t)
    assert [r["est"] for r in (silent, once, fast, elsewhere)] == pytest.approx([0.25, 2.75, 7.875, 0.25])
    assert [r["verdict"] for r in (silent, once, fast, elsewhere)] == [lv.KEEP, lv.SOLD, lv.SOLD, lv.SOLD]
    assert t.after_record(once, 1, 90) == pytest.approx(0.1375) and t.after_record(once, 0, 90) == pytest.approx(0.0125)


# ── 回测 ────────────────────────────────────────────────────────────────────

def _replayed(rates, seed=1):
    """先按 past 定补货方向,之后 30 天里新上的款再按同样的出单率出单。"""
    rng, later = random.Random(seed + 100), []
    for i in range(6000):
        cat = rng.choice(list(rates))
        n = sum(rng.random() < rates[cat] / 30 for _ in range(20))
        later.append(_row(70_000 + i, cat, age=20, d30=20, o30=n, gmv30=n * 20.0))
    return lv.Check(lv.replay(_world(rates, 4000, seed), later))


def test_replay_passes_when_one_kind_is_really_better():
    c = _replayed({"Home": 0.004, "Office": 0.12})
    assert c.way_ok and c.good.n > lv.MIN_NEW and c.rest.value < c.good.value and c.gap[0] > 0


def test_replay_blocks_the_direction_when_nothing_really_differs():
    """两类货其实一样:不管随机种子怎么撒,都很少说得出「高产格子更好」。"""
    assert sum(_replayed({"Home": 0.03, "Office": 0.03}, seed).way_ok for seed in range(6)) <= 1


def test_replay_compares_inside_each_store():
    """弱店只卖得出四分之一,而办公货多半在强店里、两类货其实一样好:不许说办公格子更好。"""
    rng = random.Random(5)
    sales = lambda r, days: sum(rng.random() < 0.06 * (0.25 if r["store"] == "WEAK" else 1) / 30 for _ in range(days))      # noqa: E731

    def one(i, age):
        home = i % 2
        return _row(i, "Home" if home else "Office", age=age, store="WEAK" if rng.random() < (0.9 if home else 0.1) else "OK")

    past, later = [one(i, 90) for i in range(16_000)], [one(70_000 + i, 20) for i in range(9000)]
    for r in past:
        n = sales(r, 60)
        r.update(o60=n, gmv60=n * 20.0, sold=n)
    for r in later:
        n = sales(r, r["d30"])
        r.update(o30=n, gmv30=n * 20.0)
    c = lv.Check(lv.replay(past, later))
    assert lv.gaps([(c.good, c.rest)])[0] > 0 and not c.way_ok                                  # 不分店比就会看走眼


def test_the_direction_needs_enough_new_listings():
    good, bad = _rate(800.0, 40), _rate(100.0, 5)
    assert lv.Check([lv.Month(good=good, rest=bad)]).way_ok and not lv.Check([lv.Month(good=good, rest=good)]).way_ok
    assert not lv.Check([lv.Month(good=_rate(80.0, 4, 100), rest=bad)]).way_ok                  # 不到 200 款次不下结论
    assert not lv.Check([lv.Month(good=good)]).way_ok and not lv.Check().way_ok                 # 没有别的新款可比


# ── 逐店诊断 ────────────────────────────────────────────────────────────────

def _store(**kw):
    s = {"target": 100.0, "cap": 1000, "online": 950, "slots": 950.0, "gmv30": 1500.0, "sell30": 30, "mix": 1.0, "spread": 0.05,
         "young": 0.1, "blocked": False, "before": 0.5, "silent": False}
    s.update(kw)
    return s


@pytest.mark.parametrize("kw, want", [
    ({}, "没有单店短板"), ({"sell30": 18, "slots": 570.0, "gmv30": 900.0}, "停售过"),
    ({"slots": 600.0, "gmv30": 950.0}, "没上满"), ({"slots": 600.0, "gmv30": 950.0, "blocked": True}, "名额被不可售的款占着"),
    ({"mix": 0.7, "gmv30": 1050.0}, "货的结构偏低"), ({"gmv30": 800.0}, "店铺自身偏弱"),
    ({"gmv30": 800.0, "before": 0.95}, "店铺近 30 天偏弱"), ({"gmv30": 800.0, "before": None}, "店铺近 30 天偏弱"),     # 只有一个月弱
    ({"gmv30": 800.0, "spread": 0.3}, "店铺可能偏弱,单太少或刚补满,还不能确定"),    # 差距在误差里
    ({"gmv30": 0.0, "spread": 0.6}, "店铺可能偏弱,单太少或刚补满,还不能确定"),      # 一单都没有,但货位也少:说不准
    ({"gmv30": 800.0, "young": 0.6}, "店铺可能偏弱,单太少或刚补满,还不能确定"),     # 一大半是新上的
    ({"target": 900.0, "cap": 250, "slots": 240.0, "gmv30": 900.0}, "目标与上限不匹配")])
def test_diagnose_names_the_shortest_factor(kw, want):
    d = lv.diagnose(_store(**kw), avg_yield=1.6)
    assert d["主要短板"] == want
    assert d["达成率"] == pytest.approx(d["上满率"] * d["可卖天数率"] * d["结构系数"] * d["店铺系数"] * d["公司产出÷所需"])


def test_diagnose_also_lists_the_other_short_factors():
    d = lv.diagnose(_store(sell30=22, slots=690.0, mix=0.8, gmv30=400.0), avg_yield=1.6)
    assert d["主要短板"] == "店铺自身偏弱" and d["其余短板"] == "停售过、货的结构偏低"
    assert lv.diagnose(_store(), avg_yield=1.6)["其余短板"] == ""
    quiet = lv.diagnose(_store(sell30=22, slots=690.0, mix=0.8, gmv30=400.0, silent=True), avg_yield=1.6)
    assert (quiet["主要短板"], quiet["其余短板"]) == ("突然没单", "店铺自身偏弱、停售过、货的结构偏低")
    both = lv.diagnose(_store(target=900.0, cap=250, slots=240.0, gmv30=900.0, silent=True), avg_yield=1.6)
    assert (both["主要短板"], both["其余短板"]) == ("突然没单", "目标与上限不匹配")


def test_diagnose_without_a_target_leaves_two_numbers_blank():
    d = lv.diagnose(_store(target=None, mix=0.7, gmv30=1050.0), avg_yield=1.6)
    assert d["达成率"] is d["目标所需每货位"] is d["公司产出÷所需"] is None
    assert d["主要短板"] == "货的结构偏低" and d["上满率"] == 0.95


def test_a_store_with_nothing_listed_and_no_sale_has_not_started_selling():
    """现在一款都不在架、近 30 天也没有销售额(比如刚恢复的店):还没开卖,不点短板,突然没单、目标配不上也不提;数照算。"""
    new = lv.diagnose(_store(online=0, slots=0.0, gmv30=0.0, mix=0.0, spread=1.0, silent=True, target=9000.0), avg_yield=1.6)
    assert (new["主要短板"], new["其余短板"], new["达成率"], new["上满率"]) == (lv.UNOPENED, "", 0, 0)
    assert lv.diagnose(_store(online=0, slots=200.0, gmv30=300.0), avg_yield=1.6)["主要短板"] != lv.UNOPENED      # 这 30 天卖出过:货是后来才没的
    assert lv.diagnose(_store(online=3, slots=0.0, gmv30=0.0, mix=0.0), avg_yield=1.6)["主要短板"] == "没上满"      # 已经有款在架了


def test_diagnose_survives_an_empty_store():
    d = lv.diagnose(_store(slots=0.0, gmv30=0.0, mix=0.0, spread=1.0, young=0.0), avg_yield=1.6)
    assert d["达成率"] == 0 and d["主要短板"] == "没上满" and d["其余短板"] == ""      # 一款都没在架过,不说货和店不好
    gone = lv.diagnose(_store(sell30=0, slots=0.0, gmv30=0.0), avg_yield=1.6)                              # 停了整整一个月
    assert gone["主要短板"] == "停售过" and gone["其余短板"] == "" and gone["上满率"] == 0.95 and gone["达成率"] == 0


@pytest.mark.parametrize("near, before, share, want", [
    (20, 60, 0.25, "跟公司一样"), (35, 60, 0.25, "在涨(近 15 天 35 单,跟公司一样的话是 24 单)"),
    (8, 60, 0.25, "在掉(近 15 天 8 单,跟公司一样的话是 17 单)"),
    (3, 14, 0.25, "单太少,看不出"), (0, 0, 0.25, "单太少,看不出"), (0, 40, 0.0, "单太少,看不出"), (40, 0, 1.0, "单太少,看不出")])
def test_trend_compares_with_the_company_and_stays_quiet_on_few_orders(near, before, share, want):
    assert lv.trend(near, before, share) == want
