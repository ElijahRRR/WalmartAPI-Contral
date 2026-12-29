"""每周店铺诊断与下架计划(services/store_review + workflows/store_review)。

守的是口径:窗口左右端、停售日怎么扣、离开货架的款怎么算、回测时不许偷看后来的事、处置的先后次序、
过季和流量不好各在什么时候不判、流量不好的补得上才下,以及产出的 retire_plan.csv 能直接交给 retire_push。
"""

import contextlib
import csv
import datetime as dt
import json
import os
import random
import socket
from collections import Counter

import pytest

from services import listing_value as lv
from services import season
from services import store_review as sr
from workflows import retire_push, store_review as wf

AS_OF = dt.date(2026, 12, 20)
WEEK = dt.date(2026, 12, 7)             # 截止日以前最后一个整周
UTC = dt.timezone.utc


def _at(days_ago, hour=12, tz=UTC):
    return dt.datetime(2026, 12, 20, hour, tzinfo=tz) - dt.timedelta(days=days_ago)


def _raw(**kw):
    raw = {"items": [], "gaps": [], "orders": [], "kpi": [], "rates": {}, "returns": [], "queued": [], "book": {"A001": 1}, "mine": set(),
           "reported": {}, "goods": {}, "views": {}, "seen_to": {"A001": AS_OF}, "tide": season.Tide(week=WEEK),
           "tried": set(), "shelf": {}, "stale": set(), "order_sync": 1.0, "upc_free": 100, "snaps": [], "oos": [], "lost": []}
    raw.update(kw)
    raw["orders"] = [o if len(o) == 6 else (*o, f"PO{i}") for i, o in enumerate(raw["orders"])]      # 没写订单号的各算一单
    raw["kpi"] = [(s, d, x if isinstance(x, str) else "停了" * x) for s, d, x in raw["kpi"]]         # 第三项是为什么算停售
    return raw


def _item(sku="B0AAAAAAAA", store="A001", listed=100, online=True, off=None, price=20.0, title="mug"):
    return (store, sku, sku, title, price, _at(listed), online, _at(off) if off is not None else None)


def _one(**kw):
    return sr.build(_raw(**kw), AS_OF)[0]


# ── 归并 ────────────────────────────────────────────────────────────────────

def test_windows_are_whole_days_and_do_not_overlap():
    """截止日前第 30 天算近 30 天、第 31 天算更早;一单不会两边都算,也不会两边都漏。"""
    r = _one(items=[_item(listed=200)],
             orders=[("A001", "B0AAAAAAAA", "B0AAAAAAAA", _at(d, 0), 10.0) for d in (0, 1, 30, 31, 60, 61, 180, 181)])
    assert (r["o30"], r["o60"], r["sold"]) == (2, 4, 6) and r["last"] == AS_OF - dt.timedelta(days=1)      # 截止日当天、181 天前的都不算
    assert (r["gmv30"], r["gmv60"]) == (20.0, 40.0)
    assert (r["d30"], r["d60"], r["quiet"], r["sell_days"]) == (30, 60, 180, 200)


def test_days_are_cut_in_utc_whatever_the_session_time_zone():
    east = dt.timezone(dt.timedelta(hours=8))
    late = dt.datetime(2026, 11, 20, 7, 30, tzinfo=east)                # UTC 还是 11-19
    r = _one(items=[_item()], orders=[("A001", "B0AAAAAAAA", None, late, 10.0)])
    assert (r["o30"], r["o60"]) == (0, 1)


def test_stopped_days_are_not_sellable_days():
    kpi = [("A001", AS_OF - dt.timedelta(days=d), d in (5, 6, 7, 40)) for d in range(1, 91)]
    r = _one(items=[_item()], kpi=kpi)
    assert (r["d30"], r["d60"], r["sell_days"]) == (27, 56, 96)
    kpi = [("A001", AS_OF - dt.timedelta(days=d), d in (3, 4, 8)) for d in range(1, 91)]
    young = sr.build(_raw(items=[_item("OLD", listed=200), _item("YOUNG", listed=6)], kpi=kpi), AS_OF)[1]
    assert young["d30"] == 4                                             # 自己上架前的停售不扣


def test_a_store_that_had_not_listed_anything_yet_was_not_stopped():
    """新店开通到第一款上架之间,日报在线数是 0:还没开始卖,不是停售。"""
    kpi = [("A001", AS_OF - dt.timedelta(days=d), d >= 20 or d == 5) for d in range(1, 41)]
    raw = _raw(items=[_item("FIRST", listed=20), _item("LATER", listed=10)], kpi=kpi)
    assert sr.stop_days(raw, AS_OF) == {"A001": {AS_OF - dt.timedelta(days=5)}}
    assert sr.stop_days(_raw(kpi=kpi), AS_OF) == {}                      # 一款都没上过


def _kpi(store, *missing, back=90):
    return [(store, AS_OF - dt.timedelta(days=d), False) for d in range(1, back + 1) if d not in missing]


def test_a_store_without_reports_or_orders_for_three_days_counts_as_stopped():
    """店停了,日报也取不到。零星缺的、那几天还有单的、所有店都没有日报的,都不算停售。"""
    seen = lambda *kpi, **kw: _one(items=[_item()], kpi=sum(kpi, []), **kw)["d30"]      # noqa: E731
    other = _kpi("A002")
    assert seen(_kpi("A001", 8, 9, 10), other) == 27
    assert seen(_kpi("A001", 1, 2, 3, 4), other) == 26                                   # 到截止日还没恢复
    assert seen(_kpi("A001", 5, 9, 10, 20), other) == 30                                 # 零星缺一两天
    assert seen(_kpi("A001", 8, 9, 10), other, orders=[("A001", "X", "X", _at(9), 5.0)]) == 30
    assert seen(_kpi("A001", 8, 9, 10), _kpi("A002", 8, 9, 10)) == 30                    # 日报那几天根本没跑
    assert seen(_kpi("A001", back=20), other) == 30                                      # 第一份日报以前的不知道
    assert _one(items=[_item()], kpi=[])["d30"] == 30


def test_days_off_the_shelf_in_the_middle_are_not_sellable():
    """20~10 天前下过架又回来:这 10 天不算;站在下架期间往回看,它就是不在架的。"""
    gaps = [("A001", "B0AAAAAAAA", _at(20), _at(15)), ("A001", "B0AAAAAAAA", _at(15), _at(10))]
    r = _one(items=[_item()], gaps=gaps)
    assert r["online"] and (r["d30"], r["d60"], r["sell_days"]) == (20, 50, 90)
    kpi = [("A001", AS_OF - dt.timedelta(days=d), d in (12, 25)) for d in range(1, 91)]
    assert _one(items=[_item()], gaps=gaps, kpi=kpi)["d30"] == 19                         # 停售和下架重叠的那天只扣一次
    then = sr.build(_raw(items=[_item()], gaps=gaps), AS_OF - dt.timedelta(days=13))[0]
    assert not then["online"] and then["d30"] == 23                                      # 离开前还在架 23 天
    before = sr.build(_raw(items=[_item()], gaps=gaps), AS_OF - dt.timedelta(days=30))[0]
    assert before["online"] and before["d30"] == 30                                      # 那时候还没下架


def test_a_real_run_looks_at_the_shelf_as_it_is_now():
    """正式跑看此刻:今天刚回来的、今天刚上架的占着货位,今天刚下架的不占。回测站在今天零点,正好相反。"""
    items = [_item("BACK"), _item("FRESH", listed=-0.2), _item("LEFT", online=False, off=-0.2)]
    raw = _raw(items=items, gaps=[("A001", "BACK", _at(3), _at(-0.2))])
    now = {r["sku"]: r for r in sr.build(raw, AS_OF, now=True)}
    assert {k: r["online"] for k, r in now.items()} == {"BACK": True, "FRESH": True, "LEFT": False}
    assert now["BACK"]["d30"] == 27 and (now["FRESH"]["age"], now["FRESH"]["d30"]) == (0, 0) and now["LEFT"]["d30"] == 30
    then = {r["sku"]: r["online"] for r in sr.build(raw, AS_OF)}
    assert then == {"BACK": False, "LEFT": True}


def test_a_sale_after_midnight_protects_the_listing_today():
    """截止日零点以后刚卖出的:不进任何窗口,但算「卖过」,不会当成没人买的下掉。钉住截止日的跑看不见它。"""
    raw = _raw(items=[_item()], orders=[("A001", "B0AAAAAAAA", None, _at(-0.1), 9.0), ("Z999", "X", "B0AAAAAAAA", _at(-0.1), 9.0)])
    r = sr.build(raw, AS_OF, now=True)[0]
    assert (r["sold"], r["o30"], r["o60"]) == (2, 0, 0) and sr.build(raw, AS_OF)[0]["sold"] == 0


def test_listings_that_left_the_shelf_keep_their_exposure():
    r = _one(items=[_item(online=False, off=20)], orders=[("A001", "B0AAAAAAAA", "B0AAAAAAAA", _at(25), 9.0)])
    assert not r["online"] and (r["d30"], r["d60"], r["o30"]) == (10, 40, 1)


def test_an_order_in_another_store_still_marks_the_product_as_sold():
    r = _one(items=[_item()], orders=[("Z999", "X", "B0AAAAAAAA", _at(3), 9.0), ("Z999", "X", "B0AAAAAAAA", _at(9), 9.0)])
    assert r["sold"] == 2 and r["o60"] == 0 and r["last"] == AS_OF - dt.timedelta(days=3)


def test_the_amazon_title_and_category_win_over_the_walmart_name():
    """过季按亚马逊标题认,和候选池同一份;没采到过的才用沃尔玛的商品名。"""
    items = [_item("B0AAAAAAA1", title="Mug, Red"), _item("B0AAAAAAA2", title="Mug, Blue")]
    a, b = sr.build(_raw(items=items, goods={"B0AAAAAAA1": ("Christmas Mug", "1055398,13679381")}), AS_OF)
    assert (a["title"], a["node"], b["title"], b["node"]) == ("Christmas Mug", "1055398,13679381", "Mug, Blue", None)


def test_looking_back_uses_only_what_was_known_that_day():
    """站在 30 天前:之后上架的不存在,之后下架的还在架,之后的订单看不见,更早离开的照样算离开。"""
    then = AS_OF - dt.timedelta(days=30)
    raw = _raw(items=[_item("B0AAAAAAA1", listed=100), _item("B0AAAAAAA2", listed=20), _item("B0AAAAAAA3", listed=100, online=False, off=10),
                      _item("B0AAAAAAA4", listed=100, online=False, off=50), _item("B0AAAAAAA5", listed=150, online=False, off=95)],
               orders=[("A001", "B0AAAAAAA1", "B0AAAAAAA1", _at(d), 10.0) for d in (5, 29, 31, 45)],
               kpi=[("A001", AS_OF - dt.timedelta(days=d), d in (10, 55)) for d in range(1, 91)])
    got = {r["sku"][-1]: r for r in sr.build(raw, then)}
    assert set(got) == {"1", "3", "4"}                                             # 5 号在那天之前 65 天就走了
    assert (got["1"]["o30"], got["1"]["sold"], got["1"]["age"], got["1"]["d30"]) == (2, 2, 70, 29)
    assert got["3"]["online"] and not got["4"]["online"] and got["4"]["d30"] == 9  # 离开前 10 天里停过 1 天


def test_no_stock_needs_evidence():
    assert sr.no_stock("out_of_stock", None) and sr.no_stock(None, 0)
    assert not sr.no_stock("in_stock", 0) and not sr.no_stock(None, None)


def test_fixed_rules_keep_the_owner_thresholds():
    oos, bad = sr.fixed_rules(_raw(oos=[("A", 3, 7), ("B", 2, 9), ("C", 5, 6)], returns=[("D", 10, 4), ("E", 9, 9), ("F", 10, 3)]))
    assert set(oos) == {"A"} and set(bad) == {"D"}
    assert [sr.return_verdict(*x) for x in ((10, 4), (10, 3), (9, 9), (0, 0))] == ["高退货", "正常", "观察", "观察"]


# ── 数据确认 ────────────────────────────────────────────────────────────────

def test_confirm_says_which_stores_cannot_be_judged_on_traffic():
    """目录过期、没有新浏览量、突然没单的店本周不判流量;订单没同步就全部店都不判。没采到、没日报的只提示。"""
    kpi = [(s, AS_OF - dt.timedelta(days=d), False) for s in ("A001", "A002", "A003") for d in range(1, 31)]
    raw = _raw(items=[_item(), _item(store="A002"), _item(store="A003")], kpi=kpi, stale={"A002", "Z999"},
               seen_to={"A001": AS_OF, "A002": AS_OF})
    rows, stores = sr.build(raw, AS_OF), ["A001", "A002", "A003", "EMPTY"]
    checks, skip = sr.confirm(raw, rows, stores, AS_OF)
    said = {c[0]: c for c in checks}
    assert skip == {"A002", "A003"} and said["目录同步"][3] == said["浏览量"][3] == "不通过" and said["订单同步"][3] == "通过"
    assert said["浏览量"][1] == "没有近 60 天浏览量的店:A003"                       # 一款都没在架的店不算
    assert said["采集新鲜"][3] == said["字段齐全"][3] == "提示"                      # 没采到只提示,不挡
    assert said["整店停售"][3] == said["离开货架的日子"][3] == "通过"
    for bad in (None, 40.0):
        assert sr.confirm(dict(raw, order_sync=bad), rows, stores, AS_OF)[1] == set(stores)
    quiet = dict(raw, stale=set(), orders=_pace(4, A001=(0, 6), A002=(3, 3), S9=(3, 3)))
    assert sr.confirm(quiet, rows, stores, AS_OF)[1] == {"A001", "A003"}             # 多半被暂停了,没人看不赖货


def test_confirm_does_not_blame_a_new_store_for_its_age():
    """12 天前才上第一款的店:目录不算过期,日报只有 12 天也不算缺。"""
    kpi = _kpi("A001", back=40) + _kpi("NEW", back=12)
    raw = _raw(items=[_item(), _item(store="NEW", listed=12)], kpi=kpi)
    said = {c[0]: c for c in sr.confirm(raw, sr.build(raw, AS_OF), ["A001", "NEW", "EMPTY"], AS_OF)[0]}
    assert said["目录同步"][3] == said["日报覆盖"][3] == "通过"
    raw["kpi"] = _kpi("A001", back=40) + _kpi("NEW", back=5)
    assert "NEW" in {c[0]: c for c in sr.confirm(raw, [], ["A001", "NEW"], AS_OF)[0]}["日报覆盖"][1]


def test_confirm_reports_what_the_model_cannot_see():
    """按停售推断的天数、查不到哪天离开的款,都要说出来。"""
    orders = [("A001", f"K{i}", None, _at(5), 9.0) for i in range(4)] + [("A001", "OLD", None, _at(70), 9.0)]
    gaps = [("A001", "K0", _at(40), _at(30)), ("A001", "K1", _at(40), _at(30))]                    # K1 后来又走了
    raw = _raw(items=[_item("K0"), _item("K1", online=False, off=3)], gaps=gaps,
               orders=orders, kpi=_kpi("A001", 11, 12, 13) + _kpi("A002"))
    said = {c[0]: c for c in sr.confirm(raw, sr.build(raw, AS_OF), ["A001"], AS_OF)[0]}
    assert said["整店停售"][1] == "A001 3 天(12-07~12-09,没有日报也没有订单)" and said["突然没单"][3] == "通过"
    assert "不在架的 3 款里,2 款查不到" in said["离开货架的日子"][1] and "又回来的 1 款" in said["离开货架的日子"][1]
    assert said["离开货架的日子"][3] == "提示"


def test_confirm_counts_how_many_listed_goods_have_a_rank():
    """数据确认里「亚马逊排名」那个比例是数出来的:在架款里上一周或上上周有排名的占多少,不到一半是提示。"""
    items = [_item(f"B0{i:08d}") for i in range(10)]
    def said(ranked):
        raw = _raw(items=items, kpi=_kpi("A001"), tide=_tide([f"B0{i:08d}" for i in range(ranked)]))
        return {c[0]: c for c in sr.confirm(raw, sr.build(raw, AS_OF), ["A001"], AS_OF)[0]}["亚马逊排名"]
    assert said(4)[1] == "收到 12-07 那一周,40% 的在架款那一周或前一周有排名" and said(4)[3] == "提示"
    assert said(5)[3] == "通过" and said(10)[1].startswith("收到 12-07 那一周,100% 的在架款")


def test_confirm_catches_a_renamed_rank_field_and_old_out_of_stock_readings():
    """采到过的款几乎都认不出类目 = 排名字段改了名,补货方向用不了,流量照判;一款都没采到过的不赖它。
    最近一次采到缺货、但那次在 3 天以前的:说出来有几款,不当断货。"""
    items = [_item(f"B0{i:08d}") for i in range(20)]
    snap = lambda i, text, ago=1, state="in_stock": (f"B0{i:08d}", 9.0, state, None, _at(ago), text)      # noqa: E731
    def said(snaps):
        raw = _raw(items=items, snaps=snaps, kpi=_kpi("A001"))
        checks, skip = sr.confirm(raw, sr.build(raw, AS_OF), ["A001"], AS_OF)
        assert not skip
        return {c[0]: c for c in checks}
    good = said([snap(i, "#9 in Office Products") for i in range(20)])
    assert good["字段齐全"][3] == "通过" and "算断货" not in good["采集新鲜"][1]
    bad = said([snap(i, None) for i in range(20)])
    assert bad["字段齐全"][3] == "不通过" and "best_sellers_rank" in bad["字段齐全"][1]
    assert said([])["字段齐全"][3] == "提示"
    dry = said([snap(i, "#9 in Office Products", 9 if i < 3 else 2, "out_of_stock") for i in range(5)])
    assert "3 款最后一次采到时缺货,但那次在 3 天以前,没算断货" in dry["采集新鲜"][1]


@pytest.mark.parametrize("days, want", [((), ""), ((3,), "12-17"), ((16, 15, 14, 3), "12-04~12-06、12-17"), ((21, 20), "11-29~11-30")])
def test_spans_joins_consecutive_days(days, want):
    assert sr.spans({AS_OF - dt.timedelta(days=d) for d in days}) == want


CFG = {"gmv": 10.0, "orders": 2.0, "most": 250, "limit": 9000, "cap": 250}


def test_measure_counts_slots_by_days_on_the_shelf():
    """刚补满的店不算「店弱」:货位数按近 30 天真正在架的天数算,离开的款也算它在架的那几天。"""
    items = [_item(f"B0OLD{i:05d}") for i in range(100)] + [_item(f"B0NEW{i:05d}", listed=3) for i in range(100)]
    items += [_item(f"B0OFF{i:05d}", online=False, off=15) for i in range(60)]
    items += [_item(f"B0OTH{i:05d}", store="A002") for i in range(140)]
    orders = [("A001", f"B0OLD{i:05d}", None, _at(5), 20.0) for i in range(7)] + [("A001", "B0OFF00000", None, _at(20), 20.0)]
    orders += [("A002", f"B0OTH{i:05d}", None, _at(5), 20.0) for i in range(7)] + [("A002", "B0OTH00001", None, _at(0), 99.0)]
    raw = _raw(items=items, orders=orders)
    rows = sr.build(raw, AS_OF)
    m, avg = sr.measure(raw, rows, lv.fit(rows), {s: CFG for s in ("A001", "A002")}, AS_OF)
    a, b = m["A001"], m["A002"]
    assert (a["online"], a["gmv30"], b["gmv30"]) == (200, 160.0, 140.0)                  # 截止日当天的单不算
    assert a["slots"] == pytest.approx(140) and b["slots"] == pytest.approx(140)         # 100 + 100×3/30 + 60×15/30
    assert avg == pytest.approx(300 / 280)
    for x in (a, b):
        d = lv.diagnose(x, avg)
        assert d["达成率"] == pytest.approx(d["上满率"] * d["可卖天数率"] * d["结构系数"] * d["店铺系数"] * d["公司产出÷所需"])
        assert d["上满率"] == pytest.approx(140 / 250)
    assert a["young"] == pytest.approx(10 / 140) and b["young"] == 0                     # 刚上架 3 天的那 100 款占的货位


def test_a_store_with_hardly_any_order_is_not_called_weak():
    """货位不多、碰巧一单没出:照实际销售额算误差会显得毫无误差,要照预计销售额算。"""
    items = [_item(f"B0BIG{i:05d}") for i in range(3000)] + [_item(f"B0FEW{i:05d}", store="A002") for i in range(150)]
    orders = [("A001", f"B0BIG{i:05d}", None, _at(5), 20.0) for i in range(45)]
    raw = _raw(items=items, orders=orders)
    rows = sr.build(raw, AS_OF)
    m, avg = sr.measure(raw, rows, lv.fit(rows), {s: dict(CFG, cap=200) for s in ("A001", "A002")}, AS_OF)
    assert m["A002"]["gmv30"] == 0 and m["A002"]["spread"] == pytest.approx((20 / (avg * 150)) ** 0.5)      # 本该出两三单
    d = lv.diagnose(m["A002"], avg)
    assert d["店铺系数"] == 0 and "店铺自身偏弱" not in d["主要短板"] + d["其余短板"] and "还不能确定" in d["其余短板"]


def test_measure_counts_orders_by_purchase_order_and_splits_the_windows():
    """单数按订单号数:一张单里两款算一单。近 15 天、近 30 天、之前 30 天各数各的;停售期写成日期。"""
    orders = [("A001", "B0ONE00001", None, _at(d), 20.0, po) for d, po in ((3, "P1"), (3, "P1"), (20, "P2"), (45, "P3"), (61, "P4"))]
    raw = _raw(items=[_item("B0ONE00001")], orders=orders, kpi=[(s, d, x and d.day in (17, 18)) for s, d, x in
                                                               [("A001", AS_OF - dt.timedelta(days=n), True) for n in range(1, 91)]])
    rows = sr.build(raw, AS_OF)
    m = sr.measure(raw, rows, lv.fit(rows), {"A001": CFG}, AS_OF)[0]["A001"]
    assert (m["o30"], m["o15"], m["o_before"]) == (2, 1, 1) and (m["gmv30"], m["gmv_before"]) == (60.0, 20.0)
    assert m["stops"] == "11-17~11-18、12-17~12-18" and m["sell30"] == 28 and m["trend"] == "单太少,看不出"


def test_a_store_that_follows_the_company_is_not_called_falling():
    """节后大家一起掉一半,不是哪家店的事;只有掉得比公司多的才说在掉。停售过的店按它能卖的天数比。"""
    pace = {**{f"S{i}": (1, 2) for i in range(8)}, "FALL": (0, 2), "STOP": (1, 2)}               # (近 15 天, 之前) 每天几单
    orders = [(s, "K", None, _at(d), 20.0, f"{s}{d}{i}") for s, (near, far) in pace.items() for d in range(1, 61)
              for i in range(near if d <= 15 else far) if s != "STOP" or d > 8]
    orders.append(("FALL", "K", None, _at(1), 20.0, "FALL-last"))                              # 昨天还有一单,不算突然没单
    raw = _raw(items=[_item("K", store=s) for s in pace], orders=orders,
               kpi=[(s, AS_OF - dt.timedelta(days=d), s == "STOP" and d <= 8) for s in pace for d in range(1, 91)])
    rows = sr.build(raw, AS_OF)
    m, _avg = sr.measure(raw, rows, lv.fit(rows), {s: CFG for s in pace}, AS_OF)
    assert m["S0"]["trend"] == m["STOP"]["trend"] == "跟公司一样" and m["FALL"]["trend"].startswith("在掉(近 15 天 1 单")


def test_a_new_store_is_not_called_rising():
    """开店 30 天、每天单量没变过的店:之前那 45 天没卖满,没得比,不许写在涨。"""
    ages = {**{f"S{i}": 200 for i in range(8)}, "NEW": 30, "OLD": 60}
    raw = _raw(items=[_item("K", store=s, listed=n) for s, n in ages.items()],
               orders=[(s, "K", None, _at(d), 20.0, f"{s}{d}{i}") for s, n in ages.items() for d in range(1, min(n, 60) + 1) for i in range(3)])
    rows = sr.build(raw, AS_OF)
    m, _avg = sr.measure(raw, rows, lv.fit(rows), {s: CFG for s in ages}, AS_OF)
    assert m["NEW"]["trend"] == "开店不满 60 天,看不出" and m["OLD"]["trend"] == m["S0"]["trend"] == "跟公司一样"


def _pace(days, **stores):
    """每家店每天几单:{店: (最近 `days` 天, 之前)}。"""
    return [(s, "K", None, _at(d), 20.0, f"{s}{d}-{i}") for s, (near, far) in stores.items() for d in range(1, 61)
            for i in range(near if d <= days else far)]


def test_a_store_that_suddenly_stops_selling_is_named_first():
    """货在架、状态正常,却一连几天没单:15 天的走势还看不出来,要单独点名,而且排在所有短板前面。"""
    orders = _pace(4, S1=(3, 3), S2=(3, 3), DEAD=(0, 4), SLOW=(0, 1), OFF=(0, 4))                 # DEAD 最后一单:北京时间 12-15 20:00
    names, day = ["S1", "S2", "DEAD", "SLOW", "OFF"], lambda d: AS_OF - dt.timedelta(days=d)      # noqa: E731
    kpi = [(s, day(d), "库存清零" if s == "OFF" and d <= 4 else "") for s in names for d in range(1, 91)]
    raw = _raw(items=[_item("K", store=s) for s in names], orders=orders, kpi=kpi,
               reported={("DEAD", day(d)): x for d, x in ((4, (3, "可售")), (3, (0, "可售")), (2, (None, "不可售")), (1, (0, "")))})
    got = sr.silent(raw, names, AS_OF)
    assert set(got) == {"DEAD"}                             # 单少的店几天没单很平常;已经认出停售的不重复报
    assert got["DEAD"] == ("最后一单在 12-15,之后 4 天一单都没有(照别的店的走势该有 16 单;"
                           "日报直接问沃尔玛,也是 0 单;前台不可售)")                                # 12-16 那份日报还含着最后一单,不看
    raw["reported"]["DEAD", day(2)] = (6, "可售")
    assert "日报却有 6 单,不是都取消了就是没进订单库;前台可售" in sr.silent(raw, names, AS_OF)["DEAD"]
    rows = sr.build(raw, AS_OF)
    said = {c[0]: c for c in sr.confirm(raw, rows, names, AS_OF)[0]}
    assert said["突然没单"][1].startswith("DEAD 最后一单在 12-15") and said["突然没单"][3] == "提示"
    m, avg = sr.measure(raw, rows, lv.fit(rows), {s: CFG for s in names}, AS_OF)
    d = lv.diagnose(m["DEAD"], avg)
    assert d["主要短板"] == "突然没单" and m["DEAD"]["trend"].startswith("最后一单在 12-15") and not m["OFF"]["silent"]
    today = _raw(items=raw["items"], orders=orders + [("DEAD", "K", None, _at(0), 20.0)], kpi=kpi)
    assert not sr.silent(today, names, AS_OF)               # 今天又有单了
    big = _raw(items=[_item("K", store=s) for s in ("S1", "S2", "BIG")], orders=_pace(1, S1=(3, 3), S2=(3, 3), BIG=(0, 8)))
    assert set(sr.silent(big, ["S1", "S2", "BIG"], AS_OF)) == {"BIG"}                                                       # 单多的店一天就看得出
    everyone = _raw(items=raw["items"], orders=_pace(5, S1=(0, 3), S2=(0, 3), DEAD=(0, 4)), kpi=[])
    assert not sr.silent(everyone, names, AS_OF)            # 大家都没单:没有别的店可比,不点名(订单没同步的由「订单同步」那一项管)
    assert not sr.silent(_raw(), names, AS_OF)


def test_a_store_known_to_be_stopped_is_not_called_silent():
    """认出停售的不再点名:停了很久的、从半天里开始停的都一样;空了几个月、刚换一批货重开的也不点。
    停过又恢复的店、刚开的店突然没单,照样点得出来,单数按能卖的日子算。"""
    day, back = lambda d: AS_OF - dt.timedelta(days=d), 200      # noqa: E731
    off = {"LONG": range(1, 91), "BIG": range(1, 5), "BACK": range(10, 50), "AGAIN": range(11, 190)}              # 日报里停售的日子
    sold = {"S1": range(back), "S2": range(back), "LONG": range(91, back), "BIG": range(6, back),
            "BACK": [*range(5, 10), *range(51, back)], "NEW": range(5, 12), "AGAIN": range(190, back)}
    orders = [(s, "K", None, _at(d), 20.0, f"{s}{d}-{i}") for s, days in sold.items() for d in days for i in range(8 if s == "BIG" else 3)]
    raw = _raw(items=[_item("K", store=s, listed={"NEW": 12, "AGAIN": 10}.get(s, back)) for s in sold], orders=orders,
               kpi=[(s, day(d), "库存清零" if d in off.get(s, ()) else "") for s in sold for d in range(1, back)])
    got = sr.silent(raw, sold, AS_OF)
    assert set(got) == {"BACK", "NEW"}
    assert all("该有 15 单;还没有能对的日报,也可能是订单没取到)" in got[s] for s in got)


def test_last_month_says_how_strong_each_store_was_then():
    """30 天前 A002 卖得和别家一样,近 30 天一单没有:上个月不弱。那时还没上架的店没有数。"""
    stores = ("A001", "A002", "A003")
    items = [_item(f"B0{s}{i:05d}", store=s) for s in stores[:2] for i in range(900)] + [_item("B0NEW", store="A003", listed=20)]
    orders = [(s, f"B0{s}{i:05d}", None, _at(d), 20.0) for s in stores[:2] for i, d in enumerate((35, 40, 45, 50, 55, 58) * 6)]
    raw = _raw(items=items, orders=orders)
    got = sr.last_month(raw, {s: CFG for s in stores}, AS_OF)
    assert set(got) == {"A001", "A002"} and got["A002"] == pytest.approx(1.0)
    assert sr.last_month(_raw(items=items), {s: CFG for s in stores}, AS_OF) == {}                 # 那时一单都没有


def test_openings_take_the_smaller_limit_and_leave_room_for_what_is_on_the_way():
    """单店最大在线数减在架、商品上限减目录总数,取小的;派了工、还没上架的再扣掉,已经进了目录的不扣第二次。"""
    live, held = [{"store": "A001"}] * 60, {"W1": [("A001", "待上架")], "W2": [("A001", "在途"), ("NEW", "待上架")], "W3": [("A001", "待上架")]}
    raw = _raw(book={"A001": 95}, shelf={"W3": {"A001"}, "W1": {"A009"}})                       # W3 已经上架了,不再扣
    cfg = {"most": 100, "limit": 200}
    assert sr.openings(raw, live, {"A001": cfg, "NEW": cfg}, held) == {
        "A001": {"gap": 38, "most": 38, "limit": 103, "waiting": 2}, "NEW": {"gap": 99, "most": 99, "limit": 199, "waiting": 1}}
    assert sr.openings(raw, live, {"A001": dict(cfg, limit=100)}, {}) == {"A001": {"gap": 5, "most": 40, "limit": 5, "waiting": 0}}
    assert sr.openings(raw, live, {"A001": dict(cfg, limit=100)}, held)["A001"]["gap"] == 3
    raw["mine"] = {("A001", "W2")}                                                              # W2 已经进了目录:目录总数里算过了
    assert sr.openings(raw, live, {"A001": dict(cfg, limit=100)}, held)["A001"]["gap"] == 4
    assert sr.openings(raw, live, {"A001": dict(cfg, most=50)}, {})["A001"]["gap"] == -10       # 已经超出上限
    raw["items"] = [_item(f"B0ONE{i:05d}") for i in range(60)]
    raw["orders"] = [("A001", "B0ONE00001", None, _at(5), 20.0, "P")]
    rows = sr.build(raw, AS_OF)
    m = [sr.measure(raw, rows, lv.fit(rows), {"A001": dict(CFG, limit=x, most=500)}, AS_OF)[0]["A001"]["blocked"] for x in (100, 9000)]
    assert m == [True, False]


# ── 处置 ────────────────────────────────────────────────────────────────────

def _row(i, verdict=lv.KEEP, **kw):
    """一款可卖满 60 天、一直没卖过的普通货。"""
    return {"store": "A001", "sku": f"S{i}", "asin": f"B{i}", "verdict": verdict, "why": "没单", "est": 0.1, "d60": 60,
            "title": "mug", "node": None, "last": None, **kw}


def _open(gap=0, waiting=0, limit=9999):
    return {"A001": {"gap": min(gap, limit), "most": gap, "limit": limit, "waiting": waiting}}


LIMIT = {"A001": {"retire": 300, "list": 999}}


GONE = "Pumpkin Mug"
FELL = "排名从 #1,000 掉到 #9,000;带「pumpkin」的 40 款里 75% 的排名比近一个季度掉了 3 倍以上"


def _tide(rows=(), week=WEEK, **own):
    """带 pumpkin 的货上一周过半大跌;`rows` 这几款(行或 ASIN)自己的排名也从 #1,000 掉到了 #9,000,掉出了本大类前一成(#500)。
    另给 `ASIN=几倍` 的,掉到最好水平的那么多倍。"""
    at = lambda rank: (rank, 1000, None, "Home & Kitchen", week, week)      # noqa: E731
    return season.Tide(week=week, terms={"pumpkin": (40, 30, week, week)}, goods=4000, down=160, tops={"Home & Kitchen": 500},
                       own={**{r["asin"] if isinstance(r, dict) else r: at(9000) for r in rows}, **{a: at(1000 * x) for a, x in own.items()}})


def _arrange(rows, seen=0, queued=None, oos=None, returns=None, limits=LIMIT, opens=None, **kw):
    """`seen`:每一款的浏览量(近 30 天, 再往前 30 天),给一个数的话两份都是它。每一款自己的排名都大跌了:标题里带不带
    退潮词(`GONE`),就是它过不过季。"""
    pair = lambda v: v if isinstance(v, tuple) else (v, v)      # noqa: E731
    views = {("A001", r["sku"]): pair(seen[i] if isinstance(seen, list) else seen) for i, r in enumerate(rows)}
    kw.setdefault("tide", _tide(rows))
    return sr.arrange(rows, queued or {}, oos or {}, returns or {}, views, limits, opens or _open(60), AS_OF, **kw)["A001"]


def _acts(rows):
    return [r["act"] for r in rows]


def test_first_matching_rule_wins():
    rows = [_row(i, title=GONE) for i in range(4)] + [_row(4), _row(5, lv.SOLD)]
    fill = _arrange(rows, queued={("A001", "S0"): ("q", "停用")}, oos={"B0": "o", "B1": "o"}, returns={"B1": "r", "B2": "r"})
    assert _acts(rows) == [sr.QUEUED, sr.OOS, sr.RETURNS, sr.SEASON, sr.UNSEEN, lv.SOLD]
    assert [r["why"] for r in rows] == ["q", "o", "r", FELL, "近 60 天浏览 0 次;没单", "没单"]
    assert [r["do"] for r in rows] == ["停用"] + ["删除"] * 5                      # 已排队的照原来的动作写,不改成删除
    assert [r["hit"] for r in rows] == ["", "", "", sr.SEASON, sr.UNSEEN, ""] and str(rows[0]["season"]) == FELL
    assert fill == 65


def test_out_of_season_needs_its_own_fall_and_no_recent_sale():
    """带退潮词还不够:自己的排名没大跌的、还排在本大类前一成的、近 14 天还有店卖出的,都当普通货;没给排名的谁也不判。
    大跌满 14 天以后还卖出过的也是普通货,哪怕那一单已经过去一个月。"""
    last = lambda n: _row(n, lv.SOLD, title=GONE, last=AS_OF - dt.timedelta(days=n))      # noqa: E731
    rows = [last(1), last(14), last(15), last(90)]
    _arrange(rows)
    assert _acts(rows) == [lv.SOLD, lv.SOLD, sr.SEASON, sr.SEASON]
    rows, tide = [last(30), last(50)], _tide()
    since = AS_OF - dt.timedelta(days=45)                                         # 两款都是 45 天前掉下去的:一款掉了半个月以后还卖出过,一款是掉以前卖的
    tide.own.update({r["asin"]: (9000, 1000, None, "Home & Kitchen", WEEK, since) for r in rows})
    _arrange(rows, tide=tide)
    assert _acts(rows) == [lv.SOLD, sr.SEASON] and rows[0]["spared"] == season.STILL_SOLD
    rows = [_row(i, lv.SOLD, title=GONE) for i in range(4)]
    tide = _tide(rows[:1], B1=2.9, B2=3)
    tide.own["B3"] = (480, 100, None, "Home & Kitchen", WEEK, WEEK)                      # 掉了快五倍,可是还在前一成里
    _arrange(rows, tide=tide)
    assert _acts(rows) == [sr.SEASON, lv.SOLD, sr.SEASON, lv.SOLD]
    for none in (None, season.Tide(), _tide(rows, week=WEEK - dt.timedelta(days=14))):      # 不给、一周都没收过、收到的太旧
        rows = [_row(0, title=GONE)]
        _arrange(rows, 5, tide=none)
        assert _acts(rows) == [lv.KEEP] and rows[0]["season"] is None


def test_poor_traffic_needs_both_months_and_a_fair_chance():
    """两个月都没人看、一直没卖过、真的在卖了 45 天以上,才算流量不好。缺一份报表、报表里是空白的不猜。"""
    rows = [_row(0), _row(1), _row(2), _row(3), _row(4, d60=44), _row(5, lv.WATCH), _row(6, lv.SOLD), _row(7), _row(8)]
    seen = [(0, 0), (None, 0), (0, None), (1, 0), 0, 0, 0, (0, 2), (3, 0)]
    _arrange(rows, seen)
    assert _acts(rows) == [sr.UNSEEN, *[lv.KEEP] * 4, lv.WATCH, lv.SOLD, lv.KEEP, lv.KEEP]
    assert rows[1]["views"] == (None, 0)
    _arrange(rows, seen, poor=2)
    assert [i for i, r in enumerate(rows) if r["act"] == sr.UNSEEN] == [0, 3, 7]
    rows = [_row(0), _row(1, title=GONE), _row(2)]
    assert sr.arrange(rows, {}, {"B2": "o"}, {}, {}, LIMIT, _open(60), AS_OF, tide=_tide(rows)) == {"A001": 62}       # 报表里没有这个 SKU
    assert _acts(rows) == [lv.KEEP, sr.SEASON, sr.OOS]
    _arrange(rows, skip={"A001"}, oos={"B2": "o"})
    assert _acts(rows) == [lv.KEEP, sr.SEASON, sr.OOS]                                             # 不判流量的店,另外两类照下


def test_poor_traffic_goes_only_as_far_as_the_week_can_refill():
    """一周的上架额度先留给在途的、空位和前几类腾出来的;剩几款的额度,流量不好的就下几款,没人看的先下。"""
    def removed(limits, opens, **kw):
        rows = [_row(0), _row(1, title=GONE)] + [_row(i, est=1 - i / 100) for i in range(2, 42)]
        fill = _arrange(rows, limits={"A001": limits}, opens=opens, oos={"B0": "o"}, **kw)
        assert [r["hit"] for r in rows] == ["", sr.SEASON] + [sr.UNSEEN] * 40
        return fill, sum(r["act"] == sr.UNSEEN for r in rows)
    assert removed({"retire": 300, "list": 1}, _open(2, waiting=1)) == (6, 2)        # 7 − 在途 1 − 空位 2 − 断货 1 − 过季 1
    assert removed({"retire": 300, "list": 1}, _open(9)) == (11, 0)                  # 空位都补不满,一款不下
    assert removed({"retire": 1, "list": 999}, _open(0)) == (7, 5)                   # 下架额度 7 − 断货 1 − 过季 1
    assert removed({"retire": 300, "list": 999}, _open(0)) == (42, 40)
    assert removed({"retire": 300, "list": 0}, _open(-12)) == (0, 10)                # 还超着上限:先降到上限以内
    assert removed({"retire": 0, "list": 999}, _open(0))[1] == 0
    rows = [_row(0, est=0.1), _row(1, est=0.3), _row(2, est=None), _row(3, est=0.2)]
    _arrange(rows, [(1, 0), (0, 0), (0, 0), (0, 0)], limits={"A001": {"retire": 300, "list": 1}}, opens=_open(4), poor=1)
    assert [r["sku"] for r in rows if r["act"] == sr.UNSEEN] == ["S1", "S2", "S3"]
    assert rows[0]["act"] == sr.WAIT and rows[0]["hit"] == sr.UNSEEN and rows[0]["why"] == "流量不好(近 60 天浏览 1 次;没单),本周额度不够"


def test_out_of_season_goods_go_worst_fall_first():
    """过季的空着也比摆着强,不看补不补得上,只受一周的下架额度管;额度不够,排名掉得多的先下,一样的下预计卖得少的。"""
    rows = [_row(0, title=GONE), _row(1, title=GONE), _row(2, title=GONE, est=0.01), *(_row(i) for i in range(3, 9))]
    fill = sr.arrange(rows, {}, {f"B{i}": "o" for i in range(3, 8)}, {}, {}, {"A001": {"retire": 1, "list": 0}}, _open(0), AS_OF,
                      tide=_tide(B0=4, B1=9, B2=4))
    assert fill == {"A001": 7} and [r["act"] for r in rows[:3]] == [sr.WAIT, sr.SEASON, sr.SEASON]
    assert rows[0]["why"] == "过季(排名从 #1,000 掉到 #4,000;带「pumpkin」的 40 款里 75% 的排名比近一个季度掉了 3 倍以上),本周额度不够"


def test_places_freed_by_retiring_do_not_count_against_the_item_cap():
    """停用的款还占着目录名额,只有删除才腾得出来;两个上限都快满的,各算各的,取小的。"""
    for limit, fill in ((9999, 13), (11, 13), (10, 12), (5, 7)):
        rows = [_row(i, title=GONE if i == 2 else "mug") for i in range(4)]
        assert _arrange(rows, 5, queued={("A001", "S0"): ("q", "停用")}, oos={"B1": "o"}, opens=_open(10, limit=limit)) == fill


def test_traffic_bands_look_at_what_sold_afterwards():
    """按 31~60 天前的浏览量分档,看之后 30 天卖得怎样;已经下掉的也算,前一个月没卖满半个月的、报表里没有的不算。"""
    seen, rows = {}, []

    def add(older, d60=60, d30=30, o30=0, online=True):
        rows.append({"store": "A001", "sku": f"S{len(rows)}", "online": online, "d60": d60, "d30": d30, "o30": o30, "gmv30": 20.0 * o30})
        seen["A001", rows[-1]["sku"]] = (0, older)
    add(0), add(7, o30=1), add(500), add(None)
    add(0, d60=44), add(0, d60=30, d30=0)                                    # 前一个月只卖了 14 天;近 30 天一天都没卖
    add(0, d60=40, d30=10, online=False), add(None, d60=40, d30=10, online=False)
    got, lost = sr.by_views(rows, seen)
    assert {k: (x.n, x.orders) for k, x in got.items()} == {"0 次": (2, 0), "3~9 次": (1, 1), "30 次以上": (1, 0)} and lost == 1


def test_lost_items_say_who_took_them_down():
    keys = [("A001", f"K{i}") for i in range(5)]
    raw = _raw(orders=[(s, k, f"B0{k}", _at(5), 10.0 + i) for i, (s, k) in enumerate(keys)]
               + [("A001", "K0", "B0K0", _at(120), 99.0)],                                  # 90 天以前的成交不算
               lost=[("A001", "K0", "Mug", _at(2), None, None, _at(3), "断货", None, None),
                     ("A001", "K1", "Mug", _at(2), None, None, None, "持续断货", _at(3), "product_clear"),
                     ("A001", "K2", "Mug", None, "UNPUBLISHED", "Price rule", None, None, None, None),
                     ("A001", "K3", "Mug", _at(2), None, None, None, None, None, None),
                     ("A001", "K4", None, _at(2), None, None, None, None, None, None)],
               snaps=[("B0K3", 9.0, "in_stock", 5, _at(1), ""), ("B0K4", 9.0, "in_stock", 5, _at(40), "")], shelf={"B0K2": {"A009"}})
    raw["goods"] = {"B0K0": ("Mug", None)}
    got = {x["sku"]: x for x in sr.lost_items(raw, AS_OF)}
    assert len(got) == 5
    assert [got[k]["who"] for k in ("K0", "K1", "K2", "K3")] == ["系统删除链", "删除表", "沃尔玛下架", "没有删除记录"]
    assert got["K2"]["elsewhere"] == "A009" and got["K3"]["stock_ok"] and not got["K0"]["stock_ok"]
    assert (got["K0"]["orders"], got["K0"]["money"]) == (1, 10.0) and got["K1"]["why"] == "持续断货"
    assert not got["K4"]["stock_ok"]                                                    # 40 天前采到的「有货」说明不了现在


def test_lost_items_that_are_out_of_season_are_not_worth_bringing_back():
    """同词的货刚退潮的找回来也卖不了,不列,刚卖出过也一样;产品库里没有标题的看沃尔玛的品名。还排在本大类前一成的照列。
    开始退潮已经一个季度以上的词,只拦自己的排名也大跌了的。排名是这个词退潮以前采的不算数:排在前一成也不列。"""
    keys = ("GONE", "NAME", "SOLD", "TOP", "PLAIN", "OLD", "BACK", "STALE")
    tide = _tide()
    tide.terms["skull"] = (50, 40, WEEK - dt.timedelta(weeks=6), WEEK - dt.timedelta(weeks=20))
    tide.past = {"B0OLD": {"Home & Kitchen": (1000, None)}, "B0BACK": {"Home & Kitchen": (1000, 30000)}}
    raw = _raw(orders=[("A001", k, f"B0{k}", _at(60), 10.0) for k in keys] + [("A001", "SOLD", "B0SOLD", _at(2), 10.0)],
               lost=[("A001", k, GONE if k == "NAME" else None, _at(2), None, None, None, "过季", _at(3), "product_clear") for k in keys],
               goods={"B0GONE": (GONE, None), "B0SOLD": (GONE, None), "B0TOP": (GONE, None), "B0STALE": (GONE, None), "B0PLAIN": ("Mug", None),
                      "B0OLD": ("Skull Mug", None), "B0BACK": ("Skull Mug", None)},
               snaps=[("B0TOP", 9.0, "in_stock", 5, _at(1), "#480 in Home & Kitchen"), ("B0GONE", 9.0, "in_stock", 5, _at(1), "#501 in Home & Kitchen"),
                      ("B0STALE", 9.0, "in_stock", 5, _at(20), "#480 in Home & Kitchen"),                 # 20 天前采的:词还没退潮
                      ("B0OLD", 9.0, "in_stock", 5, _at(1), "#9,000 in Home & Kitchen"), ("B0BACK", 9.0, "in_stock", 5, _at(1), "#9,000 in Home & Kitchen")],
               tide=tide)
    late = []
    assert sorted(x["sku"] for x in sr.lost_items(raw, AS_OF, late)) == ["BACK", "PLAIN", "TOP"]      # BACK 已经从 #30,000 的谷底爬回来了
    assert sorted(k for _s, k in late) == ["GONE", "NAME", "OLD", "SOLD", "STALE"]                    # 没列的要数得出来:静默的闸没人记得它关着


# ── 工作流 ──────────────────────────────────────────────────────────────────

def test_scope_says_why_a_store_is_left_out(monkeypatch):
    monkeypatch.setattr(wf.sv, "is_excluded", lambda s: s == "X")
    full = {"gmv": 500.0, "orders": 12.0, "max_online": 5000.0, "setup_limit": 4000.0, "categories": ["Home"], "channel": "FBA"}
    take, skip = wf.scope({"A": full, "B": dict(full, setup_limit=0.0), "C": dict(full, setup_limit=None),
                           "D": dict(full, gmv=None, setup_limit=9000.0), "E": full, "F": full, "G": full, "X": full},
                          set("ABCDEFGXY"), {"A": ("ACTIVE", "ACTIVE"), "D": ("", ""), "E": ("SUSPENDED", "ACTIVE"),
                                             "F": ("ACTIVE", "INACTIVE"), "G": ("ACTIVE", "")})
    assert set(take) == {"A", "D", "G"}                                     # 支付状态没拿到(G)不算停
    assert take["A"] == {"gmv": 500.0, "orders": 12.0, "most": 5000.0, "limit": 4000.0, "cap": 4000.0, "list": wf.LIST_PER_DAY,
                         "retire": 300, "categories": ["Home"], "channel": "FBA", "lead_limit": None}
    assert take["D"]["gmv"] is None                                         # 没填目标、状态没拿到的店照样算
    assert skip["B"] == skip["C"] == skip["Y"] == "有效目标为 0 或没填"      # 没填和填 0 都不参与
    assert skip["E"] == "店铺状态 SUSPENDED" and skip["X"] == "规划外"
    assert skip["F"] == "支付状态 INACTIVE"                                  # 支付状态掉了的店不再补货(标准选品技能 A1)


@pytest.mark.parametrize("bad", [{"days": "30"}, {"share": "0.1"}, {"views": "-1"}, {"views": "少"}, {"as_of": "昨天"}, {"held_csv": ""}])
def test_bad_params_are_rejected(bad):
    with pytest.raises(ValueError):
        wf.run(bad)


class _Conn:
    read_only = False


def _ready(i, store="A001", fit=sr.FITS):
    """一款手里的高产货;每 20 款有 1 款是以前卖过的。"""
    return {"asin": f"B1{i:08d}", "store": store, "fit": fit, "first": True, "way": "多补", "value": 2.5, "sold": int(i % 20 == 0),
            "cat": "Office Products", "cost": 8.0, "scraped": AS_OF, "walmart": "Office", "lead": 4, "score": 61.25}


@pytest.fixture
def world(monkeypatch):
    """一家店 9,000 款,一半上架 130 天、一半 45 天:家居几乎不出单,办公出单多;外加一款断货、一款高退货、一款过季的、
    两款已经在删除链里。每 4 款有 1 款近 60 天没人看,其余的都有人看(两款在报表里是空白、一款不在报表里)。
    上限 9,500,手里有 1,000 款收得了的高产货、另有 60 款没有归属店、5 款货期超了。
    前 8,000 款上周有亚马逊排名;带退潮词的有三款:一款自己也大跌了(过季),一款没动,一款上周没有排名。"""
    rng, items, snaps, orders = random.Random(1), [], [], []
    for i in range(9000):
        sku, office, age = f"B{i:09d}", i % 3 == 0, 45 if i % 2 else 130
        items.append(_item(sku, listed=age))
        snaps.append((sku, 8.0, "out_of_stock" if i == 20 else "in_stock", 0 if i == 20 else 9, _at(1),
                      f"#30,000 in {'Office Products' if office else 'Home & Kitchen'}"))
        orders += [("A001", sku, sku, _at(d), 20.0) for d in range(1, age) if rng.random() < (0.12 if office else 0.004) / 30]
    kpi = [("A001", AS_OF - dt.timedelta(days=d), False) for d in range(1, 91)]
    views = {("A001", f"B{i:09d}"): (0, 0) if i % 4 == 0 else (3, 1) for i in range(9000)}
    views["A001", "B000000044"], views["A001", "B000000052"] = (None, 0), (0, None)
    del views["A001", "B000000056"]
    raw = _raw(items=items, snaps=snaps, orders=orders, kpi=kpi, book={"A001": 9100}, oos=[("B000000020", 5, 9)], views=views,
               shelf={i[1]: {"A001"} for i in items}, rates={"A001": (99.5, 1.25, None)},
               goods={"B000000010": (GONE, None), "B000000011": (GONE, None), "B000008999": (GONE, None)},
               tide=_tide(["B000000010"], **{i[1]: 1 for i in items[:8000] if i[1] != "B000000010"}),
               returns=[("B000000022", 10, 4), ("B000000023", 5, 5), ("B0RETURNED", 10, 4)], queued=[("A001", "B000000041", "缺货", "停用")])
    raw["ready"] = [_ready(i) for i in range(1000)] + [_ready(i, store="", fit=sr.NO_OWNER) for i in range(1000, 1060)] + [
        _ready(i, fit="货期超出归属店现在的配送时长限制") for i in range(1060, 1065)]
    conn = _Conn()

    def stock(c, cfg, taken, mine, look, today, tide, late):
        assert c is conn and set(cfg) == {"A001"} and "B000000000" in taken and mine is raw["mine"] and today == AS_OF
        assert tide is raw["tide"]                                              # 在架的和手里的按同一周的排名判
        raw["taken"], raw["look"] = taken, look
        late.extend(raw.get("gated", ()))
        return [x for x in raw["ready"] if x["asin"] not in taken and (x["sold"] or look("#9 in Office Products", 8.0)[0] in lv.GOOD)]
    monkeypatch.setattr(wf.db, "pg_conn", lambda **k: contextlib.nullcontext(conn))
    monkeypatch.setattr(wf.kpi, "latest_status", lambda c: {"A001": ("ACTIVE", "ACTIVE")})
    monkeypatch.setattr(wf.sr, "load", lambda c, stores, selling, win, now: raw)
    monkeypatch.setattr(wf.sr, "stock", stock)
    monkeypatch.setattr(wf.walmart_catalog, "shelf", lambda c, stores: {a: on & set(stores) for a, on in raw["shelf"].items() if on & set(stores)})
    _limits(monkeypatch)
    monkeypatch.setattr(wf.stores_svc, "enabled_names", lambda: {"A001"})
    monkeypatch.setattr(wf.clear_sheet, "read_rows", lambda: [
        {"rownum": 2, "store": "A001", "sku": "B000000040", "action": "", "reason": "人工", "result": ""},
        {"rownum": 3, "store": "A001", "sku": "B000000046", "action": "删除", "reason": "人工", "result": "成功"}])
    return raw, conn


def _limits(monkeypatch, **kw):
    """限额表那一行:空位 500,每天最多上 150 款。"""
    row = {"gmv": 500.0, "orders": 40.0, "max_online": 9500.0, "setup_limit": 9900.0, "daily_list": 150.0, **kw}
    monkeypatch.setattr(wf.store_targets, "load_targets", lambda: {"A001": row})


def _read(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _run(tmp_path, **kw):
    return wf.run({"as_of": "2026-12-20", "out": str(tmp_path), **kw})


def test_run_writes_a_plan_that_retire_push_accepts(world, tmp_path):
    raw, conn = world
    text = _run(tmp_path, execute=True)
    act = {r["SKU"]: r for r in _read(tmp_path / "在架逐款.csv")}
    poor = {k for k, r in act.items() if r["处置"] in (sr.UNSEEN, sr.WAIT)}
    assert conn.read_only is True and "$-" not in text and "inf" not in text
    # 每周能上 1,050 款:先补 500 个空位和前几类腾出来的 5 个,剩下 545 款的额度才轮到流量不好的
    assert text.splitlines()[0] == ("✅ 本周下架 550 款(1 家店,截止 2026-12-20):周初已排队 2、持续断货 1、高退货 1、过季 1、流量不好 545")
    assert ("▍过季 1 款(排名收到 12-07 那一周,全部货里 4.0% 的排名比近一个季度掉了 3 倍以上;按带的词分:「pumpkin」1):本周下 1 款\n"
            "  带退潮词、没算过季的在架款 2 款:自己没大跌 1、上周和上上周都没有排名 1\n"
            "  对照:不带退潮词的在架款 8,997 款里,0 款(0.0%)自己的排名也大跌、掉出了前一成、掉下来以后没卖出过;带退潮词的常年货被错判的机会拿这个比例估\n▍") in text
    assert (f"▍流量不好 {len(poor):,} 款(可卖满 60 天、近 180 天没有店卖出过、近 60 天浏览不超过 0 次;浏览量看到 12-20):"
            f"本周下 545 款,{len(poor) - 545:,} 款排到下周(本周的额度补得上才下)") in text and len(poor) > 1500
    assert "另有 3 款也一直没卖过,但两张报表里至少一张没有它的浏览量,没判" in text
    assert "按 31~60 天前的浏览量分档,之后 30 天每千款卖出 0 次的 " in text and "1~2 次的 " in text
    assert "Office Products > Home & Kitchen" in text and "1 家店自己的高产货不够,一共还缺 50 款" in text
    assert "手里的高产货 1,065 款(过审、两周内采到过、还没上架;其中卖过的 54)" in text
    assert "收得了 1,000、没有归属店 60、货期超出归属店现在的配送时长限制 5" in text
    assert "大约要 1,050 个 ⚠ 不够" in text
    assert "截止日钉在 2026-12-20" in text and "没给 held_csv" in text and "明细 7 份" in text
    checks = _read(tmp_path / "数据确认.csv")
    assert checks[0]["检查"] == "参与的店" and checks[-1]["检查"] == "补货方向回测" and all(c["状态"] == "通过" for c in checks)

    plan = _read(tmp_path / "retire_plan.csv")
    assert len(act) == 9000 and act["B000000010"]["过季"] == FELL and act["B000000010"]["标题"] == GONE
    by = {r["SKU"]: r for r in plan}
    assert [by[f"B0000000{n}"]["原因"] for n in (10, 20, 22)] == ["过季", "持续断货", "高退货"] and by["B000000020"]["状态"] == "计划"
    assert by["B000000040"]["来源"] == "周初已排队" and by["B000000040"]["状态"] == "已写入"
    assert (by["B000000040"]["动作"], by["B000000041"]["动作"], by["B000000020"]["动作"]) == ("删除", "停用", "删除")
    assert [act[k]["退货判定"] for k in ("B000000022", "B000000023", "B000000024")] == ["高退货", "观察", ""]
    assert "B0RETURNED" in raw["taken"]                                      # 高退货的 ASIN 不在架了也不算手里的高产货
    assert act["B000000046"]["处置"] != sr.QUEUED                          # 已经执行过的行不算排队
    down = [r for r in plan if r["原因"] == "流量不好"]
    est = {k: float(act[k]["预计月销售额(美元)"]) for k in poor}
    assert len(down) == 545 and down[0]["证据"].startswith("近 60 天浏览 0 次;可卖 130 天没出过单")
    assert max(est[r["SKU"]] for r in down) <= min(est[k] for k in poor - {r["SKU"] for r in down})      # 一样没人看的,预计卖得少的先下
    assert all(act[k]["近30天浏览量"] == act[k]["31~60天前浏览量"] == "0" for k in poor)
    assert [(act[k]["近30天浏览量"], act[k]["31~60天前浏览量"], act[k]["处置"]) for k in ("B000000044", "B000000052", "B000000056")] == [
        ("", "0", lv.KEEP), ("0", "", lv.KEEP), ("", "", lv.KEEP)]
    todo = [r for r in plan if r["状态"] == "计划"]
    p = tmp_path / "todo.csv"
    with p.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, plan[0].keys())
        w.writeheader()
        w.writerows(todo)
    assert len(retire_push.read_plan(p)) == len(todo)


def test_run_says_where_to_restock(world, tmp_path):
    _run(tmp_path)
    got = _read(tmp_path / "货位产出表.csv")
    assert [(r["亚马逊类目"], r["采购价(美元)"], r["补货方向"]) for r in got] == [
        ("Office Products", "整个类目", "多补"), ("Office Products", "$5-10", "多补"),
        ("Home & Kitchen", "整个类目", "不再补"), ("Home & Kitchen", "$5-10", "不再补")]
    assert int(got[0]["近两个月新上"]) == 1500 and int(got[2]["近两个月新上"]) == 3000
    look = sr.refill(got)                                                    # 写出去的表读得回来
    assert look("#9 in Office Products", 8.0)[0] == "多补" and look("#9 in Home & Kitchen", 8.0)[0] == "不再补"
    row, = _read(tmp_path / "店铺诊断.csv")
    assert row["先做什么"] == wf.FIRST[row["主要短板"]] and row["近30天可卖天数"] == "30" and row["停售日期(近60天)"] == ""
    assert [row[k] for k in ("在架", "有效目标", "待上架", "空位", "计划下架数", "周目标补货量", "手里的高产货", "还缺几款高产货")] == [
        "9000", "9500", "0", "500", "550", "1050", "1000", "50"]                     # 周目标补货量 = 空位 + 计划下架数
    assert [row[k] for k in sr.REMOVE] == ["2", "1", "1", "1", "545"] and int(row[sr.WAIT]) > 1000
    assert row["每款近30天浏览量"] == "2.25"                                          # 四分之三的款 3 次,其余 0 次
    assert [row[k] for k in ("准时送达率(%)", "取消率(%)", "退款率(%)")] == ["99.5", "1.25", ""]
    assert float(row["单量达成率"]) == pytest.approx(float(row["近30天日均单"]) / 40, abs=0.001) and float(row["上个月店铺系数"]) == 1.0
    ready = _read(tmp_path / "高产候选.csv")
    assert len(ready) == 1065 and Counter(r["收不收得了"] for r in ready)["收得了"] == 1000
    assert list(ready[0].values()) == ["B100000000", "A001", "收得了", "多补", "2.5", "1", "Office Products", "8.0", "Office", "4",
                                       "61.2", "2026-12-20"]


def test_goods_the_season_gate_keeps_out_are_counted(world, tmp_path):
    """过季闸拦下的款,摘要里要有个数(conventions「静默的闸没人记得它关着」):手里的高产货少了多少、找回清单少了多少。
    一家店「还缺几款高产货」变多了,得看得出是不是因为整类被拦。"""
    raw = world[0]
    text = _run(tmp_path)
    assert "被过季闸拦下" not in text and "过了季,没算进来" not in text
    raw["gated"] = ["B0HELD0001", "B0HELD0002"]
    raw["orders"] = [*raw["orders"], ("A001", "LOSTPUMPKIN", "B0LOSTPUMP", sr.datetime(2026, 12, 1, tzinfo=sr.timezone.utc), 30.0, "PO-LOST")]
    raw["lost"] = [("A001", "LOSTPUMPKIN", "Pumpkin Lantern", sr.datetime(2026, 12, 5, tzinfo=sr.timezone.utc), None, None, None, None, None, None)]
    text = _run(tmp_path)
    assert "收得了 1,000、没有归属店 60、货期超出归属店现在的配送时长限制 5。另有 2 款被过季闸拦下,没算在里面" in text
    assert "▍近 90 天卖过、现在不在架 0 款(共卖过 $0;另有 1 款过了季,没算进来):" in text


def test_goods_already_sent_to_a_store_take_a_place_and_are_not_counted_again(world, tmp_path):
    """派了工、还没上架的 100 款:空位少 100,也不再算手里的高产货。"""
    held = tmp_path / "held.csv"
    held.write_text("店铺,ASIN,状态\n" + "".join(f"A001,B1{i:08d},待上架\n" for i in range(100)), encoding="utf-8")
    text = _run(tmp_path / "out", held_csv=str(held))
    row, = _read(tmp_path / "out" / "店铺诊断.csv")
    assert [row[k] for k in ("待上架", "空位", "周目标补货量", "手里的高产货")] == ["100", "400", "950", "900"] and "没给 held_csv" not in text


def test_goods_that_cannot_be_listed_again_are_not_in_hand(world, tmp_path, monkeypatch):
    """暂停的店里还挂着的,和刚因为没人看下掉的,都不算手里的高产货;停用的店、规划外的店里挂着的不管(同 alloc_plan)。"""
    raw, _ = world
    monkeypatch.setattr(wf.stores_svc, "enabled_names", lambda: {"A001", "PAUSED", "OUTSIDE"})
    monkeypatch.setattr(wf.kpi, "latest_status", lambda c: {"A001": ("ACTIVE", "ACTIVE"), "PAUSED": ("SUSPENDED", "ACTIVE"),
                                                            "OUTSIDE": ("ACTIVE", "")})
    monkeypatch.setattr(wf.sv, "is_excluded", lambda s: s == "OUTSIDE")
    raw["shelf"] = {**raw["shelf"], "B100000001": {"PAUSED"}, "B100000002": {"OUTSIDE"}, "B100000003": {"CLOSED"}}
    raw["tried"] = {"B100000004"}
    _run(tmp_path)
    assert {"B100000001", "B100000004"} <= raw["taken"] and not raw["taken"] & {"B100000002", "B100000003"}


def test_brands_held_by_a_store_that_takes_no_part_are_named(world, tmp_path):
    raw, _ = world
    assert "品牌占在不参与分配的店名下" not in _run(tmp_path)
    raw["ready"] += [_ready(i, store="GONE", fit=sr.AWAY) for i in range(2000, 2030)] + [_ready(2030, store="AWOL", fit=sr.AWAY)]
    text = _run(tmp_path)
    assert "有 31 款的品牌占在不参与分配的店名下,谁也分不到:GONE 30、AWOL 1。" in text and "store_release" in text
    row, = _read(tmp_path / "店铺诊断.csv")
    assert row["手里的高产货"] == "1000"                                       # 不算进任何一家店


def test_what_counts_as_poor_traffic_can_be_changed_for_one_run(world, tmp_path):
    """其余的款近 60 天都有 4 次浏览:门槛放到 4 次,就全算流量不好了;本周下多少还是看补得上多少。"""
    hit = lambda: Counter(r["处置"] for r in _read(tmp_path / "在架逐款.csv"))      # noqa: E731
    _run(tmp_path, views="3")
    few = hit()
    text = _run(tmp_path, views=4)
    many = hit()
    assert few[sr.UNSEEN] == many[sr.UNSEEN] == 545 and few[lv.KEEP] > 1500 and many[lv.KEEP] == 3 and "近 60 天浏览不超过 4 次" in text
    assert many[sr.WAIT] - few[sr.WAIT] == few[lv.KEEP] - 3


def test_a_store_with_more_poor_goods_than_it_can_refill_keeps_the_rest(world, tmp_path, monkeypatch):
    """没填上架限制的店一次下得完,只受一周的下架额度管;一天只能上 50 款的,空位都补不满,流量不好的一款不下。"""
    n = []
    for quota in ({"daily_list": None}, {"daily_list": None, "daily_retire": 100}, {"daily_list": 50}):
        _limits(monkeypatch, **quota)
        _run(tmp_path)
        n.append(sum(r["原因"] == "流量不好" for r in _read(tmp_path / "retire_plan.csv")))
    assert n[0] > 1500 and n[1:] == [700 - 5, 0]


def test_without_page_views_only_that_class_is_skipped(world, tmp_path):
    """没跑过 traffic_sync:断货、高退货、过季照下,流量不好整类不判,第一行就说出来;重看以前的那天,补跑也没用。"""
    world[0].update(views={}, seen_to={})
    text = _run(tmp_path)
    assert text.startswith("⚠ 本周下架 5 款") and "过季 1;浏览量没过" in text.splitlines()[0]
    assert "没有近 60 天的浏览量,一款没判。那时候的没有留着" in text and "没有近 60 天浏览量的店:A001" in text
    assert "先跑 traffic_sync" in wf._traffic_lines([], world[0], set(), 0, True)[0]
    row, = _read(tmp_path / "店铺诊断.csv")
    assert row["每款近30天浏览量"] == "" and row[sr.UNSEEN] == row[sr.WAIT] == "0" and row["周目标补货量"] == "505"


@pytest.mark.parametrize("week, said", [(None, "一周都没收过"), (WEEK - dt.timedelta(days=14), "只收到 11-23 那一周")])
def test_without_fresh_amazon_ranks_only_that_class_is_skipped(world, tmp_path, week, said):
    """没跑 season_sync(或者落下了两周以上):过季整类不判,第一行就说出来,其余四类照下。"""
    world[0]["tide"] = _tide(["B000000010"], week=week) if week else season.Tide()
    text = _run(tmp_path)
    assert text.startswith("⚠ 本周下架 550 款") and "流量不好 546;亚马逊排名没过" in text.splitlines()[0] and "过季 1" not in text
    assert f"▍过季:本周不判(亚马逊排名{said},先跑 season_sync)" in text
    assert "全部店本周不判过季,先跑 season_sync" in text
    assert {r["SKU"]: r for r in _read(tmp_path / "在架逐款.csv")}["B000000010"]["过季"] == ""


def test_without_any_category_bar_the_report_says_it_cannot_judge(world, tmp_path):
    """排名收到了、可是一个大类的排名线都算不出来(那一周采集停过):过季写「本周判不了」,不写「没有」。"""
    world[0]["tide"].tops = {}
    text = _run(tmp_path)
    assert "▍过季:本周判不了(排名收到 12-07 那一周,可是各大类前一成的排名线算不出来,见数据确认)\n▍" in text
    assert "亚马逊排名没过" in text.splitlines()[0] and "过季 1" not in text and "过季:没有" not in text


def test_a_week_with_nothing_out_of_season_says_so_and_names_the_words_that_are_close(world, tmp_path):
    """一款都没判出来的那一周,看得出是「还没到」还是「没有」:快到线的词连同占比列出来(节后头两周排名还在往下掉)。"""
    world[0]["goods"] = {}
    text = _run(tmp_path)
    # 标题读不到了,南瓜那一款认不出词:它自己三条都满足,落进对照里(常年货里碰巧满足的就是这样数出来的)
    control = "  对照:不带退潮词的在架款 9,000 款里,1 款(0.0%)自己的排名也大跌、掉出了前一成、掉下来以后没卖出过;带退潮词的常年货被错判的机会拿这个比例估\n"
    assert ("▍过季:没有(排名收到 12-07 那一周,全部货里 4.0% 的排名比近一个季度掉了 3 倍以上)\n" + control + "▍") in text and "快到线的词" not in text
    world[0]["tide"].near = {"xmas": (400, 150), "node:77": (90, 40), "gift": (600, 180)}
    assert ("▍过季:没有(排名收到 12-07 那一周,全部货里 4.0% 的排名比近一个季度掉了 3 倍以上)\n" + control
            + "  快到线的词(带这个词的货要过半大跌才算退潮):「亚马逊类目 77」90 款里 44%、「xmas」400 款里 38%、「gift」600 款里 30%\n▍") in _run(tmp_path)
    world[0]["tide"].terms = {}
    assert control in _run(tmp_path)                                            # 一个退潮词都没有的那几个月也照数:平时的底数就是这么来的
    world[0]["orders"] = [*world[0]["orders"], ("A001", "B000000010", "B000000010", _at(3), 20.0, "PO-JUST-SOLD")]
    assert control.replace("1 款(0.0%)", "0 款(0.0%)") in _run(tmp_path)        # 三天前还卖出过的不算:和判过季问的是同一句


def test_the_rank_check_fails_only_when_nothing_can_be_judged():
    """数据确认里「亚马逊排名」那一行:没收到上一周或上上周、或者一条排名线都算不出来,是不通过(本周谁也判不了过季);
    只是有排名的在架款不到一半,是提示。"""
    check = lambda tide, weekly=0.9: sr._ranks_check(tide, weekly, AS_OF)[1:]      # noqa: E731
    line = "收到上一周或上上周,50% 以上的在架款有排名"
    assert check(_tide()) == ("收到 12-07 那一周,90% 的在架款那一周或前一周有排名", line, "通过", "没有排名的在架款本周判不了过季")
    assert check(_tide(), 0.49)[2] == "提示" and check(_tide(), 0.5)[2] == "通过"
    assert check(season.Tide()) == ("一周都没收过", line, "不通过", "全部店本周不判过季,先跑 season_sync")
    assert check(_tide(week=WEEK - dt.timedelta(days=14)))[::2] == ("只收到 11-23 那一周", "不通过")
    bare = _tide()
    bare.tops = {}
    assert check(bare) == ("收到 12-07 那一周,90% 的在架款那一周或前一周有排名;没有哪个大类常采的货够 30 款,前一成的排名线算不出来", line,
                           "不通过", "全部店本周判不了过季,先查采集和 season_sync 的摘要")


def test_the_summary_owns_up_to_goods_nobody_saw_that_were_not_judged():
    """没人看却没判的点名在哪家店;后来下掉、报表里又没有的,提醒「0 次」那一档偏高。"""
    base = {"verdict": lv.KEEP, "online": True, "d30": 30, "o30": 0, "gmv30": 0.0}
    rows = [_row(0, **base), _row(1, **{**base, "store": "STALE"}), _row(2, **{**base, "store": "PAUSED", "d60": 44, "d30": 14}),
            _row(3, **{**base, "store": "PAUSED", "d60": 44, "d30": 14}), _row(4, **{**base, "store": "STALE"})]
    views = {(r["store"], r["sku"]): (0, 0) for r in rows[:4]} | {("STALE", "S4"): (0, 7)}
    limits, opens = {s: LIMIT["A001"] for s in ("A001", "STALE", "PAUSED")}, {s: _open(60)["A001"] for s in ("A001", "STALE", "PAUSED")}
    sr.arrange(rows, {}, {}, {}, views, limits, opens, AS_OF, {"STALE"})
    gone = [_row(i, **{**base, "online": False, "d30": 10}) for i in (5, 6)]
    said = "\n".join(wf._traffic_lines(rows + gone, {"views": {**views, ("A001", "S5"): (0, 0)}, "seen_to": {"A001": AS_OF}}, {"STALE"}, 0, True))
    assert "▍流量不好 1 款" in said and "另有 3 款也没人看,没判:PAUSED 2、STALE 1(这家店没过上面的检查" in said
    assert "0 次的 0.0 单(5 款)、3~9 次的 0.0 单(1 款)。后来下掉的有 1 款报表里没有" in said


def test_refill_finds_the_cell_of_a_candidate():
    row = lambda c, p, v, w: {"亚马逊类目": c, "采购价(美元)": p, "每货位月销售额(美元)": v, "补货方向": w}      # noqa: E731
    look = sr.refill([row("Pet Supplies", "整个类目", "2.0", "多补"), row("Pet Supplies", "$5-10", "0.4", "不再补"),
                      row("Pet Supplies", "$10-15", "3.1", "数据太少"),
                      row("其他类目", "整个类目", "0.9", "少补"), row("其他类目", "$5-10", "1.1", "照常")])
    assert look("#812 in Pet Supplies #3 in Dog Bowls", 7.5) == ("不再补", 0.4)
    assert look("#812 in Pet Supplies", 12) == ("多补", 2.0)                 # 这一格数据太少:看整个类目
    assert look("#812 in Pet Supplies", 33) == ("多补", 2.0)                 # 没有这个价带
    assert look("#5 in Musical Instruments", 7.5) == ("照常", 1.1)           # 没有单独成行的类目
    assert look("#5 in Musical Instruments", 33) == ("少补", 0.9)
    for blank in (None, "", float("nan")):
        assert look("#5 in Pet Supplies", blank) == ("数据太少", 0.0)
    assert look(None, 7.5) == look("N/A", 7.5) == ("数据太少", 0.0) and look("#812 in Pet Supplies", " 7.50") == ("不再补", 0.4)
    with pytest.raises(ValueError):                                          # 拿错了列,别当成没采到
        look("#5 in Pet Supplies", "$7.50")
    assert sr.refill([])("#5 in Pet Supplies", 7.5) == ("数据太少", 0.0)


def test_every_weak_point_has_a_first_step():
    """`diagnose` 能说出的每一种短板,都要有「先做什么」。"""
    s = {"target": 100.0, "cap": 1000, "online": 950, "slots": 950.0, "gmv30": 1500.0, "sell30": 30, "mix": 1.0, "spread": 0.05,
         "young": 0.0, "blocked": False, "before": None, "silent": False}
    said = {lv.diagnose(dict(s, **kw), 1.6)["主要短板"] for kw in (
        {}, {"sell30": 18}, {"slots": 500.0}, {"slots": 500.0, "blocked": True}, {"mix": 0.5, "gmv30": 750.0},
        {"gmv30": 500.0}, {"gmv30": 500.0, "before": 0.5}, {"gmv30": 500.0, "young": 0.9}, {"target": 9000.0}, {"target": None},
        {"silent": True})}
    assert said == set(wf.FIRST)


def test_a_store_without_a_target_is_still_reviewed(world, tmp_path, monkeypatch):
    _limits(monkeypatch, gmv=None, orders=None)
    text = _run(tmp_path)
    assert "没有一家店填了目标销售额" in text and "没填目标" in text and "流量不好 545" in text
    row = _read(tmp_path / "店铺诊断.csv")[0]
    assert row["达成率"] == row["目标(美元/天)"] == row["公司产出÷所需"] == row["目标(单/天)"] == row["单量达成率"] == ""
    assert float(row["上满率"]) > 0.8
    assert _read(tmp_path / "数据确认.csv")[0]["状态"] == "提示"
    one = dict(gmv30=900.0, o30=60, cap=100, target=10.0, goal=4.0)
    said = wf._company({"A": one, "B": dict(one, target=None, goal=None)}, 0.5)
    assert "达成 300%;目标 4 单,达成 50%" in said and "(1 家没填目标" in said and "一单 $15.00" in said


def test_a_run_without_a_pinned_day_uses_the_present(world, tmp_path, monkeypatch):
    raw, _ = world
    seen = []
    monkeypatch.setattr(wf.sv, "sales_window", lambda *a: {"as_of": "2026-12-20 00:00:00+00", "days": 90, "day": "2026-12-20"})
    monkeypatch.setattr(wf.sr, "load", lambda c, stores, selling, win, now: seen.append((now, selling)) or raw)
    wf.run({"out": str(tmp_path)})
    low = next(r["SKU"] for r in _read(tmp_path / "retire_plan.csv") if r["原因"] == "流量不好")
    raw["orders"].append(("A001", low, low, _at(-0.1), 20.0, "TODAY"))
    wf.run({"out": str(tmp_path)})
    assert seen == [(True, {"A001"})] * 2
    assert {r["SKU"]: r["处置"] for r in _read(tmp_path / "在架逐款.csv")}[low] == lv.SOLD         # 今天刚卖出的不下


def test_no_orders_at_all_still_leaves_the_data_check(world, tmp_path):
    world[0]["orders"] = []
    text = _run(tmp_path)
    assert text.startswith("⛔") and "没有任何订单" in text
    assert [p.name for p in tmp_path.iterdir()] == ["数据确认.csv"] and len(_read(tmp_path / "数据确认.csv")) == 11


def test_stale_orders_stop_the_traffic_class_only(world, tmp_path):
    world[0]["order_sync"] = None
    text = _run(tmp_path)
    assert text.startswith("⚠") and "订单同步" in text.splitlines()[0] and "流量不好" not in text.splitlines()[0]
    assert {r["原因"] for r in _read(tmp_path / "retire_plan.csv")} == {"周初已排队", "持续断货", "高退货", "过季"}


def _rate(money, orders, n=1000):
    r = lv.Rate()
    for i in range(n):
        r.add(money / orders if i < orders else 0.0, 30, int(i < orders))
    return r


def test_a_restock_direction_that_fails_the_replay_is_not_used(world, tmp_path, monkeypatch):
    """高产格子的新款没有明显卖得更好:本周谁也不算高产格子,下架照旧。"""
    monkeypatch.setattr(wf.sr, "backtest", lambda *a: (lv.Check([lv.Month(good=_rate(800.0, 40), rest=_rate(780.0, 39))]), [AS_OF]))
    text = _run(tmp_path)
    assert "补货方向回测没过" in text.splitlines()[0] and "流量不好 545" in text.splitlines()[0] and "没过回测,本周不用" in text
    assert {r["补货方向"] for r in _read(tmp_path / "货位产出表.csv")} == {lv.OFF}
    assert "手里的高产货 54 款" in text                                                              # 只剩卖过的


def test_the_replay_never_prints_an_infinite_gap():
    """两组分在两家店:没有哪家店比得了,要说清楚,不许印出无穷大。"""
    good, rest = _rate(800.0, 40), _rate(100.0, 5)
    apart = wf._way_check(lv.Check([lv.Month(good=good), lv.Month(rest=rest)]), [AS_OF])
    assert "没有哪家店在同一个月里两组都有" in apart[1] and apart[3] == "不通过" and "inf" not in str(apart)
    fine = wf._way_check(lv.Check([lv.Month(good=good, rest=rest)]), [AS_OF, AS_OF - dt.timedelta(days=30)])
    assert "回到 11-20、12-20 各跑一遍" in fine[1] and "前者多 $" in fine[1] and fine[3] == "通过"
    assert wf._way_check(lv.Check(), [])[1] == "历史太短,一次都跑不起来"


def test_unreadable_feishu_refuses_instead_of_guessing(monkeypatch):
    def boom():
        raise LookupError("表未登记")
    monkeypatch.setattr(wf.store_targets, "load_targets", boom)
    assert wf.run({}).startswith("⛔")


# ── 真库 ────────────────────────────────────────────────────────────────────
# ⚠ 测试夹具地址(非标准端口 55432,不可能连到生产库);整场事务最后一律回滚。

_DSN = os.environ.get("WALMART_TEST_PG_DSN", "host=127.0.0.1 port=55432 user=postgres dbname=walmart_data")


def _pg_up() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 55432), timeout=1):
            return True
    except OSError:
        return False


class _Shop:
    """往沙箱库里造一家店:在架款、事件、订单、日报。"""
    st = "SR_SANDBOX"

    def __init__(self, cur):
        self.cur, self.n = cur, 0

    def item(self, sku, listed, status="PUBLISHED", missing=None, events=(), replaces=None, asin=None):
        self.cur.execute("INSERT INTO catalog.walmart_items(store,sku,product_name,price,published_status,last_seen_at,"
                         "missing_since,created_at) VALUES (%s,%s,'t',20,%s,now(),%s,%s)",
                         (self.st, sku, None if missing is not None else status, None if missing is None else _at(missing), _at(listed)))
        self.source(sku, asin, replaces)
        for ago, event, detail in events:
            self.event(sku, ago, event, detail)

    def source(self, sku, asin=None, replaces=None):
        self.cur.execute("INSERT INTO catalog.listing_sources(store,sku,source_type,source_key,replaces) VALUES (%s,%s,'amz',%s,%s)",
                         (self.st, sku, asin or sku, replaces))

    def event(self, sku, ago, event, detail, source="t"):
        self.cur.execute("INSERT INTO catalog.product_events(store,sku,event,source,detail,occurred_at) VALUES (%s,%s,%s,%s,%s,%s)",
                         (self.st, sku, event, source, json.dumps(detail), _at(ago)))

    def order(self, sku, ago, asin=None, status="Delivered"):
        self.n += 1
        self.cur.execute("INSERT INTO orders.order_lines(order_line_id,store,po_id,line_number,sku,asin,qty,sale_status,order_date,"
                         "product_amount) VALUES (%s,%s,%s,'1',%s,%s,1,%s,%s,20)",
                         (f"SR{self.n}", self.st, f"SR{self.n}", sku, asin, status, _at(ago)))
        return f"SR{self.n}"

    def day(self, ago, status, online, stock=None, orders=None, front=None):
        self.cur.execute("INSERT INTO ops.store_kpi_daily(store,data_date,store_status,items_online,items_in_stock,orders_count,sales_status)"
                         " VALUES (%s,%s,%s,%s,%s,%s,%s)", (self.st, AS_OF - dt.timedelta(days=ago), status, online, stock, orders, front))

    def load(self, now=False):
        win = {"as_of": "2026-12-20 00:00:00+00", "days": 90, "day": "2026-12-20"}
        return sr.load(self.cur.connection, [self.st], {self.st}, win, now)


@pytest.fixture
def shop(monkeypatch):
    if not _pg_up():
        pytest.skip("沙箱 PG 127.0.0.1:55432 未启动")
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    from registry import db
    from services import stores
    monkeypatch.setattr(stores, "enabled_names", lambda: {_Shop.st})
    with db.pg_conn() as conn:
        try:
            yield _Shop(conn.cursor())
        finally:
            conn.rollback()


def test_high_yield_goods_in_hand_on_a_real_database(shop, monkeypatch):
    """手里的高产货:卖过的、落在高产格子里的;过审、两周内采到过、过得了硬闸的才算,过季款不算。
    归属店按品牌、再按产品占位找,收不收得了走发牌那四道闸。"""
    cur, today = shop.cur, dt.datetime.now(UTC).date()
    pt, category = "Sandbox Mugs", "Home"
    cur.execute("INSERT INTO catalog.risk_product_types(product_type,category) VALUES (%s,%s)", (pt, category))
    last = season.week_of(today) - dt.timedelta(days=7)                        # 上一周:带 pumpkin 的货过半大跌;skull 是 20 周以前退的潮
    cur.execute("DELETE FROM catalog.season_terms")
    cur.execute("DELETE FROM catalog.rank_weekly")
    cur.execute("INSERT INTO catalog.season_terms(week,term,n,fell) VALUES (%s,'',4000,160),(%s,'pumpkin',40,30),(%s,'',4000,160),(%s,'skull',50,40)",
                (last, last, last - dt.timedelta(weeks=20), last - dt.timedelta(weeks=20)))
    cur.executemany("INSERT INTO catalog.rank_weekly(asin,week,rank,cat,days,family) VALUES (%s,%s,%s,'Office Products',7,%s)",
                    [(f"B0SRRANK{i:02d}", last, 100 * (i + 1), f"B0SRRANK{i:02d}") for i in range(30)])       # 办公类前一成的线 = #300

    def goods(asin, rank="#9 in Office Products", brand="", ago=1, status="approved", title="mug", lead=3, sold=0, sold_ago=40, stock=50):
        cur.execute("INSERT INTO catalog.products(marketplace,asin,title,brand,walmart_pt,audit_status) VALUES ('US',%s,%s,%s,%s,%s)",
                    (asin, title, brand, pt, status))
        cur.execute("INSERT INTO catalog.snapshots(asin,price,shipping,stock_state,stock_count,delivery_days,raw,scraped_at,source_id,outcome)"
                    " VALUES (%s,8,0,'in_stock',%s,%s,%s,now() - %s * interval '1 day',%s,'ok')",
                    (asin, stock, lead, json.dumps({"best_sellers_rank": rank, "is_fba": "FBA"}), ago, f"S{asin}"))
        for i in range(sold):
            cur.execute("INSERT INTO orders.order_lines(order_line_id,store,po_id,line_number,sku,asin,qty,sale_status,order_date,product_amount)"
                        " VALUES (%s,'Z','P',%s,%s,%s,1,'Delivered',now() - %s * interval '1 day',20)",
                        (f"{asin}{i}", str(i), f"{asin}-{i}", asin, sold_ago))
    goods("B0STOCKNEW", brand="Mine")                                          # 归 SR_SANDBOX
    goods("B0STOCKOLD", rank="#9 in Home & Kitchen", sold=2)                   # 格子不高产,但卖过;同一张单两行 = 1 单
    goods("B0STOCKLOW", rank="#9 in Home & Kitchen")
    goods("B0STOCKAGO", ago=20)
    goods("B0STOCKREJ", status="rejected")
    goods("B0STOCKOUT", stock=0)
    goods("B0STOCKXMS", title="Pumpkin Mug", rank="#5,000 in Office Products", sold=1)      # 同词的货刚退潮:卖过也不算
    goods("B0STOCKTOP", title="Pumpkin Bowl")                                  # 一样的词,可是还排在本大类前一成
    goods("B0STOCKSTL", title="Skull Mug", rank="#5,000 in Office Products")   # 退潮一个季度以上、自己没有排名史:普通货
    goods("B0STOCKLAT", brand="Mine", lead=9)                                  # 归属店货期不收
    goods("B0STOCKOTH", brand="Theirs")                                        # 归一家不参与的店
    goods("B0STOCKHAS")                                                        # 已在架
    goods("B0STOCKPIN")                                                        # 品牌没主,这一款占在本店
    goods("B0STOCKUNP", brand="Mine")                                          # 归属店目录里已经有、不可售:派不了工
    monkeypatch.setattr(sr.claims, "load_active", lambda conn, kind: (
        {sr.brand_key.brand_key("Mine", None): shop.st, sr.brand_key.brand_key("Theirs", None): "GONE"} if kind == sr.claims.BRAND
        else {"B0STOCKPIN": shop.st}))
    row = lambda c, w: {"亚马逊类目": c, "采购价(美元)": "整个类目", "每货位月销售额(美元)": 1.2, "补货方向": w}      # noqa: E731
    look = sr.refill([row("Office Products", "多补"), row("Home & Kitchen", "不再补")])
    cfg = {shop.st: {"categories": [], "channel": "FBA", "lead_limit": 5.0}}
    mine = {(shop.st, "B0STOCKUNP"), ("OTHER", "B0STOCKNEW")}                  # 别家店目录里有不碍事
    got = {x["asin"]: x for x in sr.stock(cur.connection, cfg, {"B0STOCKHAS"}, mine, look, today) if x["asin"].startswith("B0STOCK")}
    assert {a: (x["store"], x["fit"]) for a, x in got.items()} == {
        "B0STOCKNEW": (shop.st, sr.FITS), "B0STOCKPIN": (shop.st, sr.FITS), "B0STOCKOLD": ("", sr.NO_OWNER), "B0STOCKSTL": ("", sr.NO_OWNER),
        "B0STOCKTOP": ("", sr.NO_OWNER),
        "B0STOCKLAT": (shop.st, "货期超出归属店现在的配送时长限制"), "B0STOCKOTH": ("GONE", sr.AWAY),
        "B0STOCKUNP": (shop.st, sr.HERE)}
    old = got["B0STOCKOLD"]
    assert (old["sold"], old["way"], old["cost"], old["walmart"], old["lead"], old["scraped"]) == (
        1, "不再补", 8.0, category, 3, today - dt.timedelta(days=1)) and old["score"] > 0
    more = sr.ahead(cur.connection, ["B0STOCKLOW", "B0STOCKXMS", "B0NEVERSAW"], look, today)
    assert [more[a]["first"] for a in ("B0STOCKLOW", "B0STOCKXMS", "B0NEVERSAW")] == [False] * 3
    assert more["B0STOCKXMS"]["sold"] == 1 and more["B0NEVERSAW"]["way"] == lv.THIN
    pool = sr.product_pool.load(cur.connection, sr.alloc_survey.sales_window(), asins=["B0STOCKXMS", "B0STOCKSTL", "B0STOCKNEW", "B0STOCKTOP"])
    assert pool["season"] == {"B0STOCKXMS": "过季(带「pumpkin」的 40 款里 75% 的排名比近一个季度掉了 3 倍以上;这一类刚过季,先不上)"}      # 分配用的是同一条
    assert len(pool["pool"]) == 4


UP, DOWN = {"published_status": "PUBLISHED"}, {"old": "PUBLISHED", "new": "UNPUBLISHED"}
BACK = {"old": "UNPUBLISHED", "new": "PUBLISHED"}


def test_every_query_on_a_real_database(shop):
    """真库一轮:离开货架的四种情形、下了又回来、改过码的合成一款、连续缺货、成熟退货、在途删除、掉线原因。"""
    st, cur, item, order = shop.st, shop.cur, shop.item, shop.order

    item("B0ONLINE01", 90)
    item("B0GONE0001", 90, missing=10, events=[(90, "item_appeared", UP)])                      # 在售时直接消失
    item("B0DOWN0001", 90, "UNPUBLISHED", events=[(90, "item_appeared", UP), (20, "status_changed", DOWN)])
    item("B0DOWNGONE", 90, missing=5, events=[(90, "item_appeared", UP), (30, "status_changed", DOWN)])  # 先下架后消失:按下架那天
    item("B0NEVERUP1", 90, missing=5, events=[(90, "item_appeared", {"published_status": "UNPUBLISHED"})])  # 从没在售:不算
    item("B0LONGGONE", 200, missing=70, events=[(200, "item_appeared", UP)])                    # 60 天以前就走了:现在不算,回测算
    item("B0ANCIENT1", 250, missing=160, events=[(250, "item_appeared", UP)])                   # 150 天以前走的:取都不取
    item("B0BACK0001", 90, events=[(90, "item_appeared", UP), (40, "status_changed", DOWN),       # 下架 10 天又上来
                                   (30, "status_changed", BACK),
                                   (25, "item_missing", {}), (20, "item_reappeared", UP)])           # 又消失 5 天
    cur.execute("UPDATE catalog.walmart_items SET price=0 WHERE store=%s AND sku='B0BACK0001'", (st,))
    item("OLDCODE00001", 100, missing=20, asin="B0NEWCODE1")
    item("NEWCODE00001", 20, replaces="OLDCODE00001", asin="B0NEWCODE1")

    order("OLDCODE00001", 50, "B0NEWCODE1")
    order("B0GONE0001", 15, "B0GONE0001")
    order("B0ONLINE01", 3, "B0ONLINE01", "Cancelled")
    for n in range(10):
        line = order("B0RETURN01", 40, "B0RETURN01")
        if n < 4:
            cur.execute("INSERT INTO orders.return_lines(return_order_id,order_line_id,store,po_id,line_number,qty,return_method,is_keep_it)"
                        " VALUES (%s,%s,%s,%s,'1',1,%s,false)", (f"R{n}", line, st, line, "KEEP_ITEM" if n == 3 else "MAIL"))
    for ago, state in ((20, "in_stock"), (12, "out_of_stock"), (8, "out_of_stock"), (2, "out_of_stock")):
        cur.execute("INSERT INTO catalog.snapshots(asin,price,stock_state,raw,scraped_at,source_id,outcome) VALUES "
                    "('B0ONLINE01',8,%s,%s,%s,%s,'ok')", (state, json.dumps({"best_sellers_rank": "#1,234 in Office Products"}), _at(ago), f"SR{ago}"))
    for sku, action, ago, settled, status in (
            ("B0ONLINE01", "delete", 3, None, "suggested"), ("B0ONLINE01", "retire", 2, None, "executing"),          # 两种都有的算删除
            ("B0BACK0001", "retire", 3, -1, "confirmed"), ("B0DOWN0001", "delete", 9, 5, "confirmed"),              # 那天还没落定的也算
            ("NEWCODE00001", "delete", -1, None, "suggested")):                                                     # 那天还没有的不算
        cur.execute("INSERT INTO ops.dispositions(store,sku,source,action,category,reason,status,suggested_at,settled_at) VALUES "
                    "(%s,%s,'maint',%s,'x','缺货',%s,%s,%s)", (st, sku, action, status, _at(ago), None if settled is None else _at(settled)))
    cur.execute("INSERT INTO ops.dispositions(store,sku,source,action,category,reason,status,executed_at) VALUES "
                "(%s,'B0GONE0001','scan','delete','PRICE','价格规则','confirmed',%s)", (st, _at(11)))
    shop.day(2, "SUSPENDED", 5)
    shop.day(1, None, 5)

    raw = shop.load()
    rows = {r["sku"]: r for r in sr.build(raw, AS_OF)}
    assert set(rows) == {"B0ONLINE01", "B0GONE0001", "B0DOWN0001", "B0DOWNGONE", "B0BACK0001", "NEWCODE00001"}
    back = rows["B0BACK0001"]
    assert (back["online"], back["sell_days"], back["d60"], back["d30"]) == (True, 74, 44, 24)    # 12-18 停售那天也扣了
    assert back["price"] is None                                                                  # 售价 0 = 没有售价
    past = {r["sku"]: r["online"] for r in sr.build(raw, AS_OF - dt.timedelta(days=30))}
    assert past == {"B0ONLINE01": True, "B0GONE0001": True, "B0DOWN0001": True, "B0DOWNGONE": True, "NEWCODE00001": True,
                    "B0LONGGONE": False, "B0BACK0001": False}                                     # 11-20 零点它正好在下架
    assert [rows[k]["d60"] for k in ("B0GONE0001", "B0DOWN0001", "B0DOWNGONE")] == [50, 40, 30]
    new = rows["NEWCODE00001"]
    assert new["age"] == 100 and new["o60"] == 1 and new["asin"] == "B0NEWCODE1"                # 沿用旧码的上架日期和订单
    on = rows["B0ONLINE01"]
    assert (on["cat"], on["bsr"], on["cost"], on["sold"]) == ("Office Products", 1234, 8.0, 0)
    assert on["d30"] == 29                                                                       # 12-18 停过一天
    oos, bad = sr.fixed_rules(raw)
    assert "3 个采集日" in oos["B0ONLINE01"] and not bad                                       # 退货率刚好三成,不超过不算
    assert dict(((a, (n, r)) for a, n, r in raw["returns"]))["B0RETURN01"] == (10, 3)            # 留着不退的不算
    assert dict(((s, k), do) for s, k, _why, do in raw["queued"]) == {(st, "B0ONLINE01"): "删除", (st, "B0BACK0001"): "停用"}
    assert raw["stale"] == set() and raw["shelf"]["B0ONLINE01"] == {st} and "B0DOWN0001" not in raw["shelf"]
    lost = {x["sku"]: x for x in sr.lost_items(raw, AS_OF)}
    assert lost["B0GONE0001"]["who"] == "系统删除链" and lost["B0GONE0001"]["why"] == "价格规则"
    assert "B0ONLINE01" not in lost and wf.scope({st: {"max_online": 9.0, "setup_limit": 9.0}}, {st},
                                                 wf.kpi.latest_status(cur.connection))[0]            # 最新一天两个状态都是空的:照算


def test_titles_ranks_and_page_views_come_from_the_database(shop):
    """真库一轮:过季按亚马逊标题和每周收的排名认(沃尔玛的商品名里看不出来),没人看的按两张浏览量表认,都进处置;卖过的不下。"""
    from services import item_traffic
    for sku in ("B0SRXMASS1", "B0SRNOVIEW", "B0SRSEEN01", "B0SRSOLD01"):
        shop.item(sku, 90, events=[(90, "item_appeared", UP)])
    shop.cur.execute("INSERT INTO catalog.products(marketplace,asin,title,browse_node_chain) VALUES ('US','B0SRXMASS1','Pumpkin Mug','1055398,284507'),"
                     "('US','B0SRNOVIEW',' ',NULL)")
    shop.cur.execute("DELETE FROM catalog.season_terms")
    shop.cur.execute("DELETE FROM catalog.rank_weekly")
    shop.cur.execute("INSERT INTO catalog.season_terms(week,term,n,fell) VALUES (%s,'',4000,160),(%s,'pumpkin',40,30)", (WEEK, WEEK))
    weekly = [(f"B0SRRANK{i:02d}", WEEK, 100 * (i + 1)) for i in range(30)]                             # 加上下面两款,本大类前一成的线 = #400
    weekly += [(a, WEEK - dt.timedelta(weeks=n), 9000 if n == 0 else 1000) for a in ("B0SRXMASS1", "B0SRSEEN01") for n in range(5)]
    shop.item("B0SRLOST01", 90, missing=4)                                                             # 卖过、现在不在架:找回清单要它的排名史
    shop.order("B0SRLOST01", 20, "B0SRLOST01")
    weekly += [("B0SRLOST01", WEEK - dt.timedelta(weeks=n), 700) for n in range(4)]
    ahead = [WEEK + dt.timedelta(weeks=1), WEEK + dt.timedelta(weeks=2)]                               # 截止日那一周和下一周:那天还不知道
    weekly += [("B0SRXMASS1", w, 1000) for w in ahead]
    shop.cur.execute("INSERT INTO catalog.season_terms(week,term,n,fell) VALUES (%s,'',4000,160),(%s,'mug',40,30),(%s,'',4000,160)",
                     (ahead[0], ahead[0], ahead[1]))
    shop.cur.executemany("INSERT INTO catalog.rank_weekly(asin,week,rank,cat,days,family) VALUES (%s,%s,%s,'Home & Kitchen',7,%s)",
                         [(a, w, r, a) for a, w, r in weekly])
    shop.order("B0SRSOLD01", 50, "B0SRSOLD01")
    seen = {"B0SRXMASS1": 9, "B0SRNOVIEW": 0, "B0SRSEEN01": 1, "B0SRSOLD01": 0}
    last = AS_OF - dt.timedelta(days=2)
    item_traffic.save(shop.cur.connection, shop.st, last, seen, [last])
    assert shop.load()["seen_to"] == {}                                                          # 只有近 30 天那张:不够判
    before = last - dt.timedelta(days=30)
    item_traffic.save(shop.cur.connection, shop.st, before, dict(seen, B0SRSEEN01=0), [last, before])
    raw = shop.load()
    assert raw["seen_to"] == {shop.st: last} and raw["views"][shop.st, "B0SRSEEN01"] == (1, 0)
    rows = {r["sku"]: r for r in sr.build(raw, AS_OF)}
    assert (rows["B0SRXMASS1"]["title"], rows["B0SRXMASS1"]["node"], rows["B0SRNOVIEW"]["title"]) == ("Pumpkin Mug", "1055398,284507", "t")
    tide = raw["tide"]
    assert (tide.week, tide.tops, tide.terms) == (WEEK, {"Home & Kitchen": 400}, {"pumpkin": (40, 30, WEEK, WEEK)})
    assert tide.own == {**{a: (9000, 1000, None, "Home & Kitchen", WEEK, WEEK) for a in ("B0SRXMASS1", "B0SRSEEN01")},     # 两款都掉了,带退潮词的只有一款
                        "B0SRLOST01": (700, 700, None, "Home & Kitchen", WEEK, WEEK)}
    assert tide.past == {"B0SRLOST01": {"Home & Kitchen": (700, None)}}                             # 不在架的那一款:近半年的水平读进来了
    assert [c[3] for c in sr.confirm(raw, list(rows.values()), [shop.st], AS_OF)[0] if c[0] == "亚马逊排名"] == ["通过"]
    lv.judge(rows.values(), lv.fit(list(rows.values())))
    fill = sr.arrange(list(rows.values()), {}, {}, {}, raw["views"], {shop.st: {"retire": 300, "list": 999}},
                      {shop.st: {"most": 5, "limit": 5, "waiting": 0}}, AS_OF, tide=tide)
    assert {k: r["act"] for k, r in rows.items() if r["online"]} == {
        "B0SRXMASS1": sr.SEASON, "B0SRNOVIEW": sr.UNSEEN, "B0SRSEEN01": lv.KEEP, "B0SRSOLD01": lv.SOLD} and fill == {shop.st: 7}
    assert rows["B0SRXMASS1"]["why"] == FELL


def test_empty_shelves_count_as_stopped_on_a_real_database(shop):
    """货在架、店铺状态也正常,库存却清了零:买不了,按停售算。从没读到过库存的、那天没拿到的不算。"""
    shop.item("B0NOSTOCK1", 90, events=[(90, "item_appeared", UP)])
    for ago, stock, orders in ((9, 0, None), (8, None, None), (7, 40, 2), (6, 4, 0), (5, 0, 0), (4, None, None), (3, 5, 1), (2, 0, 0)):
        shop.day(ago, "ACTIVE", 50, stock, orders, "不可售" if ago == 2 else None)
    raw = shop.load()
    dry = {AS_OF - dt.timedelta(days=d) for d in (6, 5, 2)}
    assert sr.stop_days(raw, AS_OF) == {shop.st: dry}
    assert {why for _s, d, why in raw["kpi"] if d in dry} == {"库存清零"}
    assert {(AS_OF - d).days: x for (_s, d), x in raw["reported"].items()} == {
        9: (None, ""), 8: (None, ""), 7: (2, ""), 6: (0, ""), 5: (0, ""), 4: (None, ""), 3: (1, ""), 2: (0, "不可售")}
    rows = {r["sku"]: r for r in sr.build(raw, AS_OF)}
    assert rows["B0NOSTOCK1"]["d30"] == 27                                                       # 三天都从可卖天数里扣了
    said = {c[0]: c for c in sr.confirm(raw, list(rows.values()), [shop.st], AS_OF)[0]}
    assert said["整店停售"][1] == f"{shop.st} 3 天(12-14~12-15、12-18,库存清零)"


def test_a_storefront_that_cannot_take_orders_counts_as_stopped_on_a_real_database(shop):
    """店铺状态、在线数、库存都正常,前台却不可售、沃尔玛报 0 单:连着两份日报这样才算停售。
    孤零零一份、那天其实有单、单数没拿到的,都不算。"""
    shop.item("B0FRONTOFF", 90, events=[(90, "item_appeared", UP)])
    front = {12: ("不可售", 0), 9: ("不可售", 0), 8: ("不可售", 0), 7: ("不可售", 2), 6: ("不可售", None), 5: ("不可售", 0), 2: ("不可售", 0)}
    for ago in range(14, 0, -1):
        state, orders = front.get(ago, ("可售", 1))
        shop.day(ago, "ACTIVE", 50, 45, orders, state)
    raw = shop.load()
    off = {AS_OF - dt.timedelta(days=d) for d in (9, 8, 5)}              # 12 天前、2 天前各只有一份;7 天前有单;6 天前没拿到单数
    assert sr.stop_days(raw, AS_OF) == {shop.st: off}
    assert {why for _s, d, why in raw["kpi"] if d in off} == {sr.FRONT_OFF}
    rows = {r["sku"]: r for r in sr.build(raw, AS_OF)}
    assert rows["B0FRONTOFF"]["d30"] == 27
    said = {c[0]: c for c in sr.confirm(raw, list(rows.values()), [shop.st], AS_OF)[0]}
    assert said["整店停售"][1] == f"{shop.st} 3 天(12-11~12-12、12-15,前台不可售)"


def test_awkward_shelf_histories_on_a_real_database(shop):
    """今天刚回来 / 刚走、第一条记录就是「回来了」、改过码的接着旧码看、正在改码的照旧、消失后以不可售回来。"""
    item = shop.item
    item("B0BACKNOW1", 90, events=[(90, "item_appeared", UP), (3, "status_changed", DOWN), (-0.2, "status_changed", BACK)])
    item("B0GONENOW1", 90, missing=-0.2, events=[(90, "item_appeared", UP), (-0.2, "item_missing", {})])
    item("B0NEWTODAY", -0.2, events=[(-0.2, "item_appeared", UP)])
    item("B0FIRSTBAK", 90, events=[(10, "status_changed", BACK)])                                # 账本从半路才开始记
    item("B0HALFGONE", 90, "UNPUBLISHED", events=[(90, "item_appeared", UP), (12, "item_missing", {}),
                                                  (8, "item_reappeared", {"published_status": "UNPUBLISHED"})])
    item("OLDCODE00001", 100, missing=20, asin="B0RECODED1",
         events=[(100, "item_appeared", UP), (60, "status_changed", DOWN), (50, "status_changed", BACK), (20, "item_missing", {})])
    item("NEWCODE00001", 20.1, replaces="OLDCODE00001", asin="B0RECODED1", events=[(20.1, "item_appeared", UP), (20, "sku_replaced", {})])
    item("OLDCODE00002", 100, missing=20, asin="B0RECODED2")                                    # 改过码、后来新码也没了
    item("NEWCODE00002", 20.1, missing=5, replaces="OLDCODE00002", asin="B0RECODED2", events=[(20, "sku_replaced", {})])
    item("OLDCODE00003", 100, asin="B0RECODED3", events=[(100, "item_appeared", UP)])           # 新码还没进目录
    shop.source("NEWCODE00003", "B0RECODED3", replaces="OLDCODE00003")
    shop.order("OLDCODE00003", 5)
    shop.order("B0BACKNOW1", -0.1)
    shop.event("B0GONE0002", 6, "delete_submitted", {"reason": "持续断货"}, "product_clear")
    shop.event("B0NOVIEWS1", 6, "delete_submitted", {"reason": sr.UNSEEN}, "product_clear")
    shop.event("B0NOVIEWS2", 95, "retire_submitted", {"reason": sr.UNSEEN}, "product_clear")          # 满 90 天了,可以再选
    shop.order("B0GONE0002", 30)
    for ago, status, online in ((1, "", 5), (2, "ACTIVE", 5), (4, "ACTIVE", 0), (100, "ACTIVE", 0), (110, "ACTIVE", 0)):
        shop.day(ago, status, online)
    for ahead, params in ((1, {}), (5, {"store": "X"})):                                          # 单店补单不算同步过
        shop.cur.execute("INSERT INTO ops.runs(workflow,params,status,started_at,finished_at) VALUES "
                         "('order_sync',%s,'success',now(),now() + %s * interval '1 hour')", (json.dumps(params), ahead))

    raw = shop.load(now=True)
    rows = {r["sku"]: r for r in sr.build(raw, AS_OF, now=True)}
    assert {k for k, r in rows.items() if r["online"]} == {"B0BACKNOW1", "B0NEWTODAY", "B0FIRSTBAK", "NEWCODE00001", "OLDCODE00003"}
    assert set(rows) - {k for k, r in rows.items() if r["online"]} == {"B0GONENOW1", "B0HALFGONE", "NEWCODE00002"}
    days = {k: (r["sell_days"], r["d30"]) for k, r in rows.items()}                               # 4 天前整店 0 款在线,都扣一天
    assert days["B0BACKNOW1"] == (86, 26) and days["B0GONENOW1"] == (89, 29) and days["B0NEWTODAY"] == (0, 0)
    assert days["B0FIRSTBAK"] == (9, 9)                                                          # 回来以前都不在售
    assert days["B0HALFGONE"] == (78, 18)                                                        # 消失那天就算走了
    assert days["NEWCODE00001"] == (89, 29) and rows["NEWCODE00001"]["age"] == 100               # 旧码下架过的 10 天也扣
    assert days["NEWCODE00002"] == (95, 25) and rows["OLDCODE00003"]["o30"] == 1
    assert rows["B0BACKNOW1"]["sold"] == 1 and rows["B0BACKNOW1"]["o30"] == 0
    assert sr.stop_days(raw, AS_OF) == {shop.st: {AS_OF - dt.timedelta(days=4)}}                 # 空状态、开店以前的 0 款都不算停售
    assert raw["book"][shop.st] == 6 and raw["order_sync"] == pytest.approx(-1)                  # 目录总数含不可售的
    assert {(shop.st, "B0HALFGONE"), (shop.st, "B0RECODED1")} <= raw["mine"] and (shop.st, "B0GONENOW1") not in raw["mine"]
    assert {"B0NOVIEWS1"} == {a for a in raw["tried"] if a.startswith("B0NOVIEWS")}
    assert {x["sku"]: x["why"] for x in sr.lost_items(raw, AS_OF)} == {"B0GONE0002": "持续断货"}

    pinned = shop.load()
    then = {r["sku"]: r["online"] for r in sr.build(pinned, AS_OF)}
    assert not then["B0BACKNOW1"] and then["B0GONENOW1"] and "B0NEWTODAY" not in then              # 钉在今天零点,今天的事都不知道
    assert len(pinned["orders"]) == len(raw["orders"]) - 1
