"""货位产出模型(services/listing_value):产出表、补货方向、批次回看、单款处置、回测、逐店诊断。

用造出来的数据验证三件事:真有差别时认得出来;没有差别时**不许**判低产;
判过「卖过」「不满 60 天」「缺价格」的款永远不会被判低产。
"""

import datetime as dt
import random

import pytest

from services import listing_value as lv

AS_OF = dt.date(2026, 12, 20)


def _row(i, cat="Home", cost=8.0, price=20.0, age=90, **kw):
    r = {"store": "A001", "sku": f"S{i}", "asin": f"B{i:09d}", "online": True, "cat": cat, "cost": cost,
         "price": price, "listed": AS_OF - dt.timedelta(days=age), "age": age, "sell_days": age, "quiet": min(age, 180),
         "d60": min(age, 60), "d30": min(age, 30), "o60": 0, "gmv60": 0.0, "o30": 0, "gmv30": 0.0,
         "o_prev": 0, "sold": 0}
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
            r.update(o_prev=old, o30=new, gmv30=new * 20.0, o60=new + in60, gmv60=(new + in60) * 20.0, sold=old + new)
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


def test_batch_is_half_a_month():
    assert lv.batch_of(dt.date(2026, 10, 15)) == "2026-10上" and lv.batch_of(dt.date(2026, 10, 16)) == "2026-10下"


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
    assert t.orders(r) > t.after_silence(r, 30) > t.after_silence(r, 90) > 0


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


def test_new_yield_does_not_let_new_listings_grade_themselves():
    """同一个出单率拆成 12 个类目:高产格子全是运气,用另一半 ASIN 定格子就分不出高低。"""
    good, rest = lv.new_yield(_world({f"C{i}": 0.03 for i in range(12)}, 2000))
    lo, hi = _gap(good, rest)
    assert good.n and rest.n and lo < 0 < hi
    good, rest = lv.new_yield(_world({"Home": 0.005, "Office": 0.06}))
    assert _gap(good, rest)[0] > 0 and good.value == pytest.approx(1.2, rel=0.3)


# ── 批次回看 ────────────────────────────────────────────────────────────────

def test_new_yield_counts_everything_as_ordinary_when_one_half_has_no_orders():
    """单子碰巧全落在一半 ASIN 上:另一半算不出产出表,只是没有高产格子,不许整轮报错。"""
    rows = [dict(r, o60=1 if i < 40 else 0, gmv60=20.0 if i < 40 else 0.0, o30=0, gmv30=0.0)
            for i, r in enumerate(sorted(_world({"Home": 0.0}, 2000), key=lv._half))]
    assert {lv._half(r) for r in rows if r["o60"]} == {0} and {lv._half(r) for r in rows} == {0, 1}
    good, rest = lv.new_yield(rows)
    assert rest.n == sum(lv.is_new(r) and not lv._half(r) for r in rows) > 0 and good.n == sum(lv.is_new(r) and lv._half(r) for r in rows)


def test_lookback_factor_shrinks_when_a_batch_has_few_orders():
    rows = _world({"Home": 0.03})
    t = lv.fit(rows)
    for r in rows:                                              # 100 天前那批卖得好一倍
        if r["age"] == 100 and r["o_prev"] == 0:
            r["gmv30"] *= 2
    b = lv.lookback(rows, t)
    good, normal = b[lv.batch_of(AS_OF - dt.timedelta(days=100))], b[lv.batch_of(AS_OF - dt.timedelta(days=70))]
    assert good.factor > normal.factor and good.factor > 1.2
    few = lv.lookback(rows[:40], t)
    assert all(0.7 < x.factor < 1.5 for x in few.values())


def test_a_busy_month_for_every_store_stays_in_the_batch_factor():
    """近 30 天所有店都多卖一倍:这不是哪家店的事,要留在批次系数里,预计额才和基准在同一个单量水平上。"""
    rows = _world({"Home": 0.03})
    for i, r in enumerate(rows):
        r["store"] = "AB"[i % 2]
    t = lv.fit(rows)
    calm = lv.lookback(rows, t)
    for r in rows:
        r.update(o30=r["o30"] * 2, gmv30=r["gmv30"] * 2)
    busy = lv.lookback(rows, t)
    for k in calm:
        assert busy[k].factor == pytest.approx(2 * calm[k].factor, rel=0.12)


def test_a_weak_store_does_not_drag_down_the_batch_it_holds():
    """10 月上那批货全在一家弱店里:差的是店,批次系数不许跟着掉。"""
    rows = _world({"Home": 0.05})
    for i, r in enumerate(rows):
        r["store"] = "WEAK" if r["age"] == 70 or i % 3 == 0 else "OK"
        if r["store"] == "WEAK" and int(r["sku"][1:]) % 4:          # 弱店只卖得出四分之一
            r.update(o30=0, gmv30=0.0)
    b = lv.lookback(rows, lv.fit(rows))
    alone, mixed = (b[lv.batch_of(AS_OF - dt.timedelta(days=d))] for d in (70, 100))
    assert alone.actual / alone.expected < 0.6 * mixed.actual / mixed.expected        # 不分店看,这批货像是差很多
    assert alone.factor == pytest.approx(mixed.factor, rel=0.25)


# ── 单款处置 ────────────────────────────────────────────────────────────────

def _decided(rows, below=lv.BELOW, on=True):
    t = lv.fit(rows)
    lv.decide(rows, t, lv.directions(rows, t), lv.lookback(rows, t), lv.new_yield(rows)[0].value, below, on)
    return rows


def test_decide_never_flags_sold_young_or_incomplete_listings():
    rows = _world({"Home": 0.004, "Office": 0.12})
    rows += [_row(50_001, sold=1), _row(50_002, o_prev=1), _row(50_003, age=59), _row(50_004, price=None),
             _row(50_005, age=100, sell_days=59), _row(50_006, cost=None), _row(50_007, cat=None)]
    got = {r["sku"]: r["verdict"] for r in _decided(rows)}
    assert got["S50001"] == got["S50002"] == lv.SOLD                # 别的店卖过也算
    assert got["S50003"] == got["S50005"] == lv.WATCH               # 停过售的,可卖天数不够也不判
    assert got["S50004"] == got["S50006"] == got["S50007"] == lv.WATCH          # 缺字段的不拿平均数硬估
    low = [r for r in rows if r["verdict"] == lv.LOW]
    assert low and all(r["cat"] == "Home" and r["sell_days"] >= 60 and not r["sold"] for r in low)
    assert all(r["ratio"] < lv.BELOW for r in low)


def test_silence_longer_than_the_order_window_is_said_as_at_least():
    rows = _world({"Home": 0.004, "Office": 0.12}) + [_row(50_010, age=400, quiet=180)]
    why = next(r["why"] for r in _decided(rows) if r["sku"] == "S50010")
    assert why.startswith("可卖 180 天以上没出过单")                    # 订单只看得见 180 天
    assert any(r["why"].startswith("可卖 90 天没出过单") for r in rows)


def test_listings_in_a_good_cell_are_kept_even_when_the_estimate_is_low():
    """办公那格整体是「多补」:单款便宜、又久没单,估出来不到一半也不下 —— 下了还得补同一格的货。"""
    rows = _world({"Home": 0.004, "Office": 0.12})
    rows += [_row(60_000 + i, "Office", price=6.0, age=100) for i in range(50)]
    cheap = [r for r in _decided(rows) if r["sku"] >= "S60000" and r["price"] == 6.0]
    assert cheap and all(r["ratio"] < lv.BELOW and r["verdict"] == lv.KEEP for r in cheap)
    assert "多补" in cheap[0]["why"]


def test_switched_off_means_no_low_listings_and_a_stricter_threshold_flags_fewer():
    world = lambda: _world({"Home": 0.01, "Office": 0.05})      # noqa: E731
    off = _decided(world(), on=False)
    assert not [r for r in off if r["verdict"] == lv.LOW] and any("停用" in r["why"] for r in off)
    n = [sum(r["verdict"] == lv.LOW for r in _decided(world(), b)) for b in (0.1, 0.5, 1.0)]
    assert n[0] <= n[1] <= n[2] and n[2] > n[0]


def test_one_in_ten_is_held_out_and_never_changes():
    rows = [_row(i) for i in range(5000)]
    held = [lv.held_out(r) for r in rows]
    assert 0.08 < sum(held) / len(held) < 0.12 and held == [lv.held_out(r) for r in rows]


# ── 回测 ────────────────────────────────────────────────────────────────────

def _replayed(rates, seed=1):
    """同一批款:先按 past 判,之后 30 天再按同样的出单率出单。"""
    rng, past = random.Random(seed + 100), _world(rates, 4000, seed)
    later = []
    for r in past:
        n = sum(rng.random() < rates[r["cat"]] / 30 for _ in range(30))
        later.append(dict(r, age=r["age"] + 30, listed=r["listed"], d30=30, o30=n, gmv30=n * 20.0))
    for i in range(6000):                                        # 这 30 天里新上的
        cat = rng.choice(list(rates))
        n = sum(rng.random() < rates[cat] / 30 for _ in range(20))
        later.append(_row(70_000 + i, cat, age=20, d30=20, o30=n, gmv30=n * 20.0))
    return lv.Check(lv.replay(past, later))


def test_replay_passes_when_one_kind_is_really_worse():
    c = _replayed({"Home": 0.004, "Office": 0.12})
    low, old, good = c.total("low"), c.total("old"), c.total("good")
    assert c.passed and c.way_ok and low.value < good.value
    assert lv.MIN_CHECK < old.n < low.n                          # 当时可卖满 30 天就回测,满 60 天的另报一个数


def test_replay_judges_as_of_the_real_decision_day():
    """那天可卖 40 天没单的款,到真要判的那天是 70 天没单:按 70 天估,不按 40 天估。"""
    past = _world({"Home": 0.004, "Office": 0.12}, 4000)
    seen, real = [], lv.decide
    try:
        lv.decide = lambda rows, *a, **k: (seen.extend((r["quiet"], r["sell_days"], k["min_days"]) for r in rows), real(rows, *a, **k))
        lv.replay(past, past)
    finally:
        lv.decide = real
    assert {(q - s, m) for q, s, m in seen} == {(30, 30)} and all(r["quiet"] == min(r["age"], 180) for r in past)


def test_replay_compares_inside_each_store():
    """弱店只卖得出四分之一,而低产款(家居)多半在弱店里、两类货其实一样好:不许说低产款更差。"""
    rng = random.Random(5)
    sales = lambda r, days: sum(rng.random() < 0.06 * (0.25 if r["store"] == "WEAK" else 1) / 30 for _ in range(days))      # noqa: E731

    def one(i, age):
        home = i % 2
        return _row(i, "Home" if home else "Office", age=age, store="WEAK" if rng.random() < (0.9 if home else 0.1) else "OK")

    past = [one(i, rng.choice((30, 45, 70, 90))) for i in range(16_000)]
    for r in past:
        old, new = sales(r, r["age"] - 30), sales(r, 30)
        r.update(o_prev=old, o30=new, gmv30=new * 20.0, o60=old + new, gmv60=(old + new) * 20.0, sold=old + new)
    later = [dict(r, age=r["age"] + 30) for r in past] + [one(70_000 + i, 20) for i in range(6000)]
    for r in later:
        n = sales(r, r["d30"])
        r.update(o30=n, gmv30=n * 20.0)
    c = lv.Check(lv.replay(past, later))
    pooled = lv.gaps([(c.total("good"), c.total("low"))])
    assert c.total("low").n > lv.MIN_CHECK and pooled[0] > 0 and not c.passed


def test_replay_blocks_the_rule_when_nothing_really_differs():
    """两类货其实一样:不管随机种子怎么撒,都不许说「低产明显不如新款」。"""
    got = [_replayed({"Home": 0.03, "Office": 0.03}, seed) for seed in range(6)]
    assert not any(c.passed for c in got) and sum(c.way_ok for c in got) <= 1


def test_the_rule_needs_enough_listings_and_a_clear_gap():
    good, same, bad, few = _rate(800.0, 40), _rate(700.0, 35), _rate(100.0, 5), _rate(0.0001, 1, n=400)
    check = lambda low, g=good: lv.Check([lv.Month(low=low, good=g)])      # noqa: E731
    assert check(bad).passed and not check(same).passed
    assert not check(few).passed                                                          # 不到 500 款次不下结论
    assert not check(bad, lv.Rate()).passed and not check(bad, lv.Rate()).way_ok          # 没有新款可比
    assert not lv.Check().passed and not lv.Check().way_ok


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
