"""每周店铺诊断与下架计划(services/store_review + workflows/store_review)。

守的是口径:窗口左右端、停售日怎么扣、离开货架的款怎么算、回测时不许偷看后来的事、处置的先后次序、
过季和流量不好各在什么时候不判、流量不好的判出来的全下(只受一周的下架额度管,不看补不补得上),以及产出的 retire_plan.csv
能直接交给 retire_push。
"""

import contextlib
import csv
import dataclasses
import datetime as dt
import inspect
import json
import os
import random
import socket
from collections import Counter
from types import SimpleNamespace

import pytest

from registry import resources
from services import listing_value as lv
from services import season
from services import store_review as sr
from workflows import retire_push, store_review as wf

AS_OF = dt.date(2026, 12, 20)
WEEK = dt.date(2026, 12, 7)             # 截止日以前最后一个整周
UTC = dt.timezone.utc
#: 和 conftest 那份季节日历里的词是同一个:站在截止日那天已经过季,哪条用例的标题都不带它
CAL = (season.Mark("zzyx qwib", (("zzyx", "qwib"),), True, dt.date(2026, 8, 22), weeks=6),)
CAL_SAID = ("  季节日历 1 个词(日子都是按往年推的):\n"
            "    已经过季 1 个,候选不上(季后采到的排名在前一成的照常上);在架的里标题认得准、季后没卖出过、又不在前一成的下掉:「zzyx qwib」(05-16 起放行)\n")
#: 排名判不了的那一周:候选照拦,在架的不判
CAL_WAIT = CAL_SAID.replace("里标题认得准、季后没卖出过、又不在前一成的下掉", "本周不判")


def _at(days_ago, hour=12, tz=UTC):
    return dt.datetime(2026, 12, 20, hour, tzinfo=tz) - dt.timedelta(days=days_ago)


def _raw(**kw):
    raw = {"items": [], "gaps": [], "orders": [], "kpi": [], "rates": {}, "returns": [], "queued": [], "book": {"A001": 1}, "mine": set(),
           "reported": {}, "in_stock": {}, "stocked": {}, "qty": {}, "empty": [], "zeroed": {}, "stopped": {}, "goods": {}, "views": {}, "seen_to": {"A001": AS_OF},
           "seen_days": {}, "tide": season.Tide(week=WEEK, marks=CAL),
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
    assert (r["d30"], r["d60"], r["quiet"], r["sell_days"]) == (30, 60, 180, 200) and r["own"] == 6      # 本店的单,和 quiet 同一段日子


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


def test_a_listings_own_orders_cover_the_same_store_and_days_as_its_sellable_days():
    """单款的预计月销售额拿 `own`(单数)配 `quiet`(可卖天数):要是同一家店、同一段日子(近 180 天)。别的店卖的、181 天以前卖的
    不算进 `own`,虽然别的店卖的照样让它算「卖过」。拿 `sold` 去配,别的店卖了 5 单、本店才上架 10 天的款会估得离谱。"""
    mine = [("A001", "B0AAAAAAAA", "B0AAAAAAAA", _at(d), 10.0) for d in (3, 100, 180, 181)]
    r = _one(items=[_item(listed=300)], orders=mine + [("Z999", "X", "B0AAAAAAAA", _at(d), 9.0) for d in (2, 5, 9)])
    assert (r["own"], r["sold"], r["quiet"]) == (3, 6, 180)
    young = _one(items=[_item(listed=10)], orders=[("Z999", "X", "B0AAAAAAAA", _at(d), 9.0) for d in range(20, 25)])
    assert (young["own"], young["sold"], young["quiet"]) == (0, 5, 10)
    kpi = [("A001", AS_OF - dt.timedelta(days=d), d in (5, 6)) for d in range(1, 91)]
    stopped = _one(items=[_item(listed=50)], orders=mine[:1], kpi=kpi)
    assert (stopped["own"], stopped["quiet"]) == (1, 48)                                # 停售的两天不算可卖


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
    half = dict(raw, seen_to={"A001": AS_OF}, seen_days={"A002": (None, AS_OF - dt.timedelta(days=31)), "A001": (AS_OF, AS_OF)})
    checks, skip = sr.confirm(half, rows, stores, AS_OF)
    assert skip == {"A002", "A003"}                                                  # 只到一份的店照样不判
    assert {c[0]: c for c in checks}["浏览量"][1] == "没有近 60 天浏览量的店:A002、A003(其中只到了一份的:A002;两份都齐才判)"
    assert said["采集新鲜"][3] == said["字段齐全"][3] == "提示"                      # 没采到只提示,不挡
    assert said["整店停售"][3] == said["离开货架的日子"][3] == "通过"
    for bad in (None, 40.0):
        assert sr.confirm(dict(raw, order_sync=bad), rows, stores, AS_OF)[1] == set(stores)
    quiet = dict(raw, stale=set(), orders=_pace(4, A001=(0, 6), A002=(3, 3), S9=(3, 3)))
    assert sr.confirm(quiet, rows, stores, AS_OF)[1] == {"A001", "A003"}             # 多半被暂停了,没人看不赖货


def test_confirm_says_how_many_sold_goods_are_gone_and_which_stores_have_empty_stock():
    """「卖过的款还在不在架」「有库存的在架款」:数得出来、点得出店名,可是只说给人听,不往「本周不判流量的店」里加店。"""
    stores, kpi = ["A001", "A002", "A003", "A004"], [(s, AS_OF - dt.timedelta(days=d), False) for s in ("A001", "A002", "A003", "A004") for d in range(1, 31)]
    items = [_item(f"{s}-{i}", store=s, online=i >= gone, off=None if i >= gone else 3)
             for s, gone in (("A001", 0), ("A002", 6), ("A003", 2), ("A004", 1)) for i in range(10)]
    orders = [(i[0], i[1], None, _at(5), 9.0) for i in items] + [("A001", "OLD", None, _at(31), 9.0), ("Z999", "X", None, _at(5), 9.0)]
    lost = [(i[0], i[1], "Mug", None, "UNPUBLISHED", ENDED if i[0] == "A002" and i[1] < "A002-5" else "Price rule", None, None, None, None)
            for i in items if not i[6]]
    raw = _raw(items=items, orders=orders, kpi=kpi, lost=lost, seen_to=dict.fromkeys(stores, AS_OF),
               stocked={"A001": (900, 50, 50), "A002": (350, 650, 0), "A003": (630, 370, 5), "A004": (0, 0, 40), "Z999": (0, 500, 0)})
    rows = sr.build(raw, AS_OF)
    checks, skip = sr.confirm(raw, rows, stores, AS_OF)
    said = {c[0]: c for c in checks}
    assert said["卖过的款还在不在架"][1:4] == (
        "近 30 天卖过的 40 款里,9 款(22%)现在不在架,其中 5 款是结束日期已过;占比最高的店:A002 60%(10 款里 6 款)、A003 20%(10 款里 2 款)、"
        "A004 10%(10 款里 1 款)", "不在架的不超过 20%", "提示")
    # 通过线是「全公司占比的 0.85 倍」,连同这一周算出来的数:不是「低于 85% 就点名」。A003 有 63%,在 54% 的线以上,不点名
    assert said["有库存的在架款"][1:4] == ("全公司 64% 的在架款有库存(95 款没读到库存,没算);偏低的店:A002 35%",
                                     "每家店不低于全公司占比的 0.85 倍(本周是 54%)", "提示")
    assert said["有库存的在架款"][4].startswith("这些店有不少在架的款库存是 0、买不了,")      # 被点名的店不一定多半买不了
    assert skip == set()                                                              # 两行都是提示:哪家店都照判流量
    raw["stocked"]["A003"] = (530, 470, 5)                                            # 全公司 60%,线是 51%
    low = {c[0]: c for c in sr.confirm(raw, rows, stores, AS_OF)[0]}["有库存的在架款"]
    assert low[1] == "全公司 60% 的在架款有库存(95 款没读到库存,没算);偏低的店:A002 35%" and sr.confirm(raw, rows, stores, AS_OF)[1] == set()
    assert low[2] == "每家店不低于全公司占比的 0.85 倍(本周是 51%)"
    raw["stocked"].update(A001=(850, 150, 0), A002=(880, 120, 0), A003=(630, 370, 0))  # 全公司 79%,线是 67%:六成三的店也点名
    most = {c[0]: c for c in sr.confirm(raw, rows, stores, AS_OF)[0]}["有库存的在架款"]
    assert most[1:3] == ("全公司 79% 的在架款有库存(40 款没读到库存,没算);偏低的店:A003 63%", "每家店不低于全公司占比的 0.85 倍(本周是 67%)")
    fine = _raw(items=items[:10], orders=orders[:10], kpi=kpi, stocked={"A001": (900, 100, 0)})
    good = {c[0]: c for c in sr.confirm(fine, sr.build(fine, AS_OF), ["A001"], AS_OF)[0]}
    assert good["卖过的款还在不在架"][1] == "近 30 天卖过的 10 款里,0 款(0%)现在不在架,其中 0 款是结束日期已过" and good["卖过的款还在不在架"][3] == "通过"
    assert good["有库存的在架款"][1] == "全公司 90% 的在架款有库存" and good["有库存的在架款"][3] == "通过"
    none = {c[0]: c for c in sr.confirm(_raw(items=items[:10], kpi=kpi), sr.build(fine, AS_OF), ["A001"], AS_OF)[0]}
    assert none["卖过的款还在不在架"][1] == "近 30 天没有卖出过"
    assert none["有库存的在架款"][1:4] == ("在架款的库存一款都没读到", "每家店不低于全公司占比的 0.85 倍", "提示")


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
    raw["in_stock"] = {("DEAD", day(d)): n for d, n in ((6, 4100), (5, None), (4, 4000), (3, 3900), (2, 1400), (1, None))}
    assert sr.silent(raw, names, AS_OF)["DEAD"].endswith(";前台可售;日报里有库存的款从 4,000 款掉到 1,400 款)")      # 最后一单以前、以后各取最近的一份
    raw["in_stock"]["DEAD", day(2)] = 3500
    assert "有库存的款" not in sr.silent(raw, names, AS_OF)["DEAD"]             # 掉了不到一成半的不提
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
    return {"store": "A001", "sku": f"S{i}", "asin": f"B{i}", "verdict": verdict, "why": "没单", "est": 0.1, "d60": 60, "sell_days": 100,
            "title": "mug", "node": None, "last": None, "bsr": None, "cat": None, "qty": 7, "zeroed": "", "empty": 0, **kw}


def _open(gap=0, waiting=0, limit=9999):
    return {"A001": {"gap": min(gap, limit), "most": gap, "limit": limit, "waiting": waiting}}


LIMIT = {"A001": {"retire": 300}}          # 每日下架额度;一周 2,100 款


GONE = "Pumpkin Mug"
FELL = "排名从 #1,000 掉到 #9,000;带「pumpkin」的 40 款里 75% 的排名比近一个季度掉了 3 倍以上"


def _tide(rows=(), week=WEEK, **own):
    """带 pumpkin 的货上一周过半大跌;`rows` 这几款(行或 ASIN)自己的排名也从 #1,000 掉到了 #9,000,掉出了本大类前一成(#500)。
    另给 `ASIN=几倍` 的,掉到最好水平的那么多倍。"""
    at = lambda rank: (rank, 1000, None, "Home & Kitchen", week, week)      # noqa: E731
    return season.Tide(week=week, terms={"pumpkin": (40, 30, week, week)}, goods=4000, down=160, tops={"Home & Kitchen": 500}, marks=CAL,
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


def test_goods_nobody_could_buy_are_not_poor_traffic():
    """买不了的没人看不赖货:库存是 0、又不是系统清的不判;没读到库存的不判;此刻有了、可是近 60 天里扣掉库存是 0 的日子就不到 45 天的
    也不判(店里一批货放着不卖、后来再放开,放开以后头一周不能整批当没人看的下掉)。别的几类照旧。"""
    rows = [_row(0), _row(1, qty=0), _row(2, empty=15), _row(3, empty=16), _row(4, qty=None), _row(5, d60=50, empty=6),
            _row(6, qty=0), _row(7, qty=0, title=GONE), _row(8, lv.SOLD, qty=0), _row(9, qty=0)]
    fill = _arrange(rows, [0] * 9 + [5], oos={"B6": "o"}, tide=_tide(rows[7:8]))
    assert _acts(rows) == [sr.UNSEEN, lv.KEEP, sr.UNSEEN, lv.KEEP, lv.KEEP, lv.KEEP, sr.OOS, sr.SEASON, lv.SOLD, lv.KEEP]
    assert [rows[i]["why"] for i in (1, 3, 4)] == [f"没人看,可是{x},不判流量;没单" for x in
                                                   ("沃尔玛库存是 0、不是系统清的", "近 60 天里有 16 天沃尔玛库存是 0", "没读到沃尔玛库存")]
    assert [i for i, r in enumerate(rows) if r["bare"]] == [1, 3, 4, 5] and rows[9]["why"] == "没单"      # 有人看的那一款本来就不算,不提库存
    assert fill == 64                                                                  # 留着的不腾位置:60 + 下掉的 4 款


def test_stock_the_system_zeroed_does_not_excuse_poor_traffic():
    """维护链因为卖不了清的零照判:配送超过本店上限这一类,亚马逊那头算有货,断货那一类管不到,不判就永远没有哪一类会下它。
    依据里写明是系统清的、为什么;不认识的原因码也照判。有人看的、卖过的照旧留着。"""
    rows = [_row(i, qty=0, zeroed=code, empty=60) for i, code in enumerate((*sr.ZEROED, "out_of_stock", "?"))] + [
        _row(8, lv.SOLD, qty=0, zeroed="lead_days"), _row(9, qty=0, zeroed="lead_days")]
    _arrange(rows, [0] * 8 + [5])
    assert _acts(rows) == [sr.UNSEEN] * 7 + [lv.SOLD, lv.KEEP] and not any(r["bare"] for r in rows)
    assert rows[0]["why"] == "近 60 天浏览 0 次;沃尔玛库存被系统清零(配送超过本店上限);没单"
    assert rows[5]["why"] == rows[6]["why"] == "近 60 天浏览 0 次;沃尔玛库存被系统清零(亚马逊缺货、不可售等);没单"
    from services import maintenance_intents as mi, store_limits
    codes = {store_limits.QTY_NO_COUNT, store_limits.QTY_BELOW_MIN, mi.classify(over_lead=True)[1], mi.classify(channel_bad=True)[1],
             mi.classify(offer_condition="Used - Good")[1]}
    assert set(sr.ZEROED) == codes                                                     # 原因码是维护链的,那边改了名这边要跟着改


def test_all_poor_traffic_goods_go_within_the_weekly_removal_quota():
    """所有者 2026-12-30:流量不好的判出来的全下,不管补不补得上。只受一周的下架额度管(每日下架额度 × 7,前三类和过季先用);
    额度不够的排到下周,依据里写「本周额度不够」。要补的数 = 都下完以后空着几个位置。"""
    def removed(retire, opens):
        rows = [_row(0), _row(1, title=GONE)] + [_row(i) for i in range(2, 42)]
        fill = _arrange(rows, limits={"A001": {"retire": retire}}, opens=opens, oos={"B0": "o"})
        assert [r["hit"] for r in rows] == ["", sr.SEASON] + [sr.UNSEEN] * 40
        late = {r["why"] for r in rows[2:] if r["act"] == sr.WAIT}
        assert late <= {"流量不好(近 60 天浏览 0 次;没单),本周额度不够"}
        return fill, sum(r["act"] == sr.UNSEEN for r in rows), sum(r["act"] == sr.WAIT for r in rows[2:])
    assert removed(300, _open(0)) == (42, 40, 0)                     # 40 款全下;加上断货 1、过季 1,腾出 42 个位置
    assert removed(300, _open(9, waiting=1)) == (51, 40, 0)          # 原来空位都补不满就一款不下;现在照样全下
    assert removed(6, _open(0)) == (42, 40, 0)                       # 一周的下架额度 42 款,正好用完
    assert removed(1, _open(0)) == (7, 5, 35)                        # 下架额度 7 − 断货 1 − 过季 1 = 5 款,其余 35 款排到下周
    assert removed(0, _open(0)) == (1, 0, 40)                        # 下架额度是 0:一款不下(断货的那一款不归这一条管)
    # 没人看的先下:额度只够三款的时候,有人看过一次的那一款排到下周
    rows = [_row(0, est=0.1), _row(1, est=0.3), _row(2, est=None), _row(3, est=0.2)] + [_row(i) for i in range(4, 8)]
    _arrange(rows, [(1, 0), (0, 0), (0, 0), (0, 0)] + [0] * 4, limits={"A001": {"retire": 1}}, oos={f"B{i}": "o" for i in range(4, 8)}, poor=1)
    assert [r["sku"] for r in rows if r["act"] == sr.UNSEEN] == ["S1", "S2", "S3"]
    assert rows[0]["act"] == sr.WAIT and rows[0]["hit"] == sr.UNSEEN and rows[0]["why"] == "流量不好(近 60 天浏览 1 次;没单),本周额度不够"


def test_poor_traffic_goes_fewest_views_first_then_longest_on_sale():
    """没人看的先下;一样的,真正可卖得久的先下。不看预计月销售额:按它排是便宜的先下,而便宜的款出了一半以上的单。"""
    rows = [_row(0, sell_days=90, est=0.01), _row(1, sell_days=300, est=9.0), _row(2, sell_days=120, est=None), _row(3, sell_days=400, est=0.0),
            _row(4, sell_days=120, est=5.0)] + [_row(i) for i in range(5, 10)]
    seen = [(0, 0), (0, 0), (0, 0), (1, 0), (0, 0)] + [0] * 5
    _arrange(rows, seen, limits={"A001": {"retire": 1}}, oos={f"B{i}": "o" for i in range(5, 10)}, poor=1)      # 下架额度 7 − 断货 5:只下得了两款
    assert [r["sku"] for r in rows if r["act"] == sr.UNSEEN] == ["S1", "S2"]                              # 预计卖得最多的那一款先下,最少的排到下周
    assert [r["sku"] for r in sorted(rows[:5], key=sr.poor_first)] == ["S1", "S2", "S4", "S0", "S3"]      # 一样久的按 SKU:每次跑都一样


@pytest.mark.parametrize("limits, more", [
    ({"retire": 300, "list": 0}, {}),                                # 上架额度是 0
    ({"retire": 300, "list": 1}, {"waiting": 10}),                   # 一周只上得了 7 款,在途的就有 10 款
    ({"retire": 300}, {"best": 0}),                                  # 近 8 周一款都没上架过
    ({"retire": 300}, {"best": 6, "have": 0}),                       # 手里一款收得了的高产货都没有
    ({"retire": 300, "list": 999}, {"best": 999, "have": 999}),      # 样样都宽
])
def test_poor_traffic_does_not_wait_for_refills(limits, more):
    """下多少不看补不补得上:上架额度、在途的、实际上架的快慢、手里的货怎么给(原来量「补得上几款」的四样),结果都一样:
    40 款全下、同一个先后、要补的数一样。UPC 池、量法、收集器这三个参数已经没有了,传不进来。"""
    rows = [_row(i, sell_days=200 - i) for i in range(40)]
    views, opens = {("A001", r["sku"]): (0, 0) for r in rows}, {"A001": {**_open(3)["A001"], **more}}
    assert sr.arrange(rows, {}, {}, {}, views, {"A001": limits}, opens, AS_OF) == {"A001": 43}
    assert _acts(rows) == [sr.UNSEEN] * 40 and {r["why"] for r in rows} == {"近 60 天浏览 0 次;没单"}
    assert not {"upc", "by", "caps"} & set(inspect.signature(sr.arrange).parameters)
    assert not any(hasattr(sr, name) for name in ("REFILL_BY", "PACE", "UPC", "HAND"))      # 三种量法连同开关一起拿掉了,不留第二条路


def test_the_listing_pace_counts_each_week_on_its_own():
    """实际上架得有多快:按系统第一次看到这一款的日子,从截止日往回七天一段,一段一个数,只数近 8 段。截止日当天才上的、
    57 天以前上的不算;第 7 天还在最近一周,第 8 天是上一周。近 8 周一款都没上过的店不在里面。"""
    ages = {"A001": (0, 1, 7, 8, 14, 56, 57), "A002": (15, 21, 21, 50), "A003": (0, 57, 300)}
    got = sr.pace([{"store": s, "age": age} for s, xs in ages.items() for age in xs])
    assert got == {"A001": Counter({0: 2, 1: 2, 7: 1}), "A002": Counter({2: 3, 7: 1})}
    assert sr.PACE_WEEKS == 8 and max(week for c in got.values() for week in c) == 7      # 没有第九段
    rows = sr.build(_raw(items=[_item(listed=3), _item("B0GONE0000", listed=10, online=False, off=2)]), AS_OF)
    assert sr.pace(rows) == {"A001": Counter({0: 1, 1: 1})}                               # 离开货架的也是那一周上的,照数


def test_each_store_removes_its_poor_traffic_goods_on_its_own_quota():
    """一家一家算:各店只受自己一周的下架额度管,不是全公司放在一起分。还超着上限的店照样全下:单店最大在线数超着的、
    商品上限超着的都一样;下完才轮到补,下完还超着的不用补。"""
    limits = {"A001": {"retire": 300}, "A002": {"retire": 1}, "A003": {"retire": 300}, "A004": {"retire": 300}}
    opens = {"A001": _open(4)["A001"], "A002": _open(0)["A001"], "A003": _open(-2)["A001"], "A004": _open(60, limit=-9)["A001"]}
    rows = ([_row(i, sell_days=100 + i) for i in range(5)] + [_row(i, store="A002", sell_days=200 + i) for i in range(5, 15)]
            + [_row(i, store="A003") for i in range(15, 20)] + [_row(i, store="A004") for i in range(20, 25)]
            + [_row(25, store="A002"), _row(26, store="A002", sell_days=999)])
    views = {(r["store"], r["sku"]): (0, 0) for r in rows} | {("A002", "S26"): (1, 0)}
    fill = sr.arrange(rows, {}, {"B25": "o"}, {}, views, limits, opens, AS_OF, poor=1)
    down = lambda store: [r["sku"] for r in rows if r["store"] == store and r["act"] == sr.UNSEEN]      # noqa: E731
    assert [len(down(s)) for s in ("A001", "A003", "A004")] == [5, 5, 5]                    # 额度够的店全下,超着上限的两家也是
    # A002 一周只下得了 7 款,断货的先用 1 款:剩 6 款给可卖得最久的,有人看过一次的那一款(可卖得再久)排在最后
    assert down("A002") == [f"S{i}" for i in range(9, 15)]
    why = {r["sku"]: r["why"].split(",")[-1] for r in rows if r["act"] == sr.WAIT}
    assert set(why) == {"S5", "S6", "S7", "S8", "S26"} and set(why.values()) == {"本周额度不够"}
    # 要补 = 都下完以后空着的位置:4 + 5;0 + 7;超着 2 款的下完 5 款空 3 个;商品上限超着 9 款的下完 5 款还超着,不用补
    assert fill == {"A001": 9, "A002": 7, "A003": 3, "A004": 0}


def test_out_of_season_goods_go_worst_fall_first():
    """过季的空着也比摆着强,不看补不补得上,只受一周的下架额度管;额度不够,排名掉得多的先下,一样的下预计卖得少的。"""
    rows = [_row(0, title=GONE), _row(1, title=GONE), _row(2, title=GONE, est=0.01), *(_row(i) for i in range(3, 9))]
    fill = sr.arrange(rows, {}, {f"B{i}": "o" for i in range(3, 8)}, {}, {}, {"A001": {"retire": 1}}, _open(0), AS_OF,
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
    # 只用得上远的那份:只到了它的店照算;它还没到的店整家不看,那家店离开货架的款也不算「报表里没有」
    row = lambda store, sku, **kw: {"store": store, "sku": sku, "online": True, "d60": 60, "d30": 30, "o30": 0, "gmv30": 0.0, **kw}      # noqa: E731
    rows += [row("FAR", "A", o30=2, gmv30=40.0), row("FAR", "B", online=False), row("NEAR", "A"), row("NEAR", "B", online=False)]
    seen.update({("FAR", "A"): (None, 0), ("NEAR", "A"): (5, None)})
    got, lost = sr.by_views(rows, seen)
    assert {k: (x.n, x.orders) for k, x in got.items()} == {"0 次": (3, 2), "3~9 次": (1, 1), "30 次以上": (1, 0)} and lost == 2


#: 沃尔玛给「结束日期已过」写的不可售原因(一句就两百多个字)
ENDED = ("This item is unpublished because the End Date has passed. Update the item's 'Site End Date' field to a future date "
         "to publish the item again. You can update the end date in Seller Center or with a bulk update, and the change may take up to 48 hours.")


def test_lost_items_say_who_took_them_down():
    """谁下的、哪天下的。事件账本里记的是流程的英文名,写进清单要换成话:认得的三种各有叫法,认不得的写「系统的其他流程」。"""
    keys = [("A001", f"K{i}") for i in range(11)]
    lost = lambda k, missing=None, status=None, why=None, d_at=None, d_why=None, e_at=None, src=None: (      # noqa: E731
        "A001", k, "Mug", missing, status, why, d_at, d_why, e_at, src)
    raw = _raw(orders=[(s, k, f"B0{k}", _at(5), 10.0 + i) for i, (s, k) in enumerate(keys)]
               + [("A001", "K0", "B0K0", _at(120), 99.0)],                                  # 90 天以前的成交不算
               items=[_item("K2", online=False, off=4), _item("K5", online=False, off=3), _item("K7", online=False, off=9)],
               lost=[lost("K0", _at(2), d_at=_at(3), d_why="断货"), lost("K1", _at(2), d_why="持续断货", e_at=_at(3), src="product_clear"),
                     lost("K2", status="UNPUBLISHED", why="Price rule"), lost("K3", _at(2)), ("A001", "K4", None, _at(2), *[None] * 6),
                     lost("K5", status="UNPUBLISHED", why=ENDED),
                     lost("K6", status="UNPUBLISHED", why=ENDED + "; This item is prohibited and not eligible for appeal."),
                     lost("K7", status="UNPUBLISHED", why=ENDED, d_at=_at(8), d_why="断货"),           # 我们自己停用的也留下这句话
                     lost("K8", _at(2), e_at=_at(3), src="problem_product_cleanup"), lost("K9", _at(2), e_at=_at(3), src="sku_locked_heal"),
                     lost("K10", _at(2), e_at=_at(3), src="some_later_flow")],
               snaps=[("B0K3", 9.0, "in_stock", 5, _at(1), ""), ("B0K4", 9.0, "in_stock", 5, _at(40), ""),
                      ("B0K5", 9.0, "out_of_stock", 0, _at(1), "")], shelf={"B0K2": {"A009"}})
    raw["goods"] = {"B0K0": ("Mug", None)}
    got = {x["sku"]: x for x in sr.lost_items(raw, AS_OF)}
    assert len(got) == 11 and len(ENDED) > 200
    assert [got[f"K{i}"]["who"] for i in range(8)] == ["系统删除链", "删除表", "沃尔玛下架", "没有删除记录", "没有删除记录",
                                                         "结束日期已过", "沃尔玛下架", "系统删除链"]      # 还写着别的原因的不算结束日期已过
    assert [got[f"K{i}"]["who"] for i in (8, 9, 10)] == ["系统删除链", "系统换码重上(原码被锁)", "系统的其他流程"]
    assert not any(c.isascii() and c.isalpha() for x in got.values() for c in x["who"])      # 给所有者看的一列:不许有英文流程名
    assert got["K5"]["why"] == ENDED[:200] and len(got["K6"]["why"]) == 200                   # 认的时候看全文,写进清单才截
    day = lambda n: AS_OF - dt.timedelta(days=n)      # noqa: E731
    assert [got[f"K{i}"]["at"] for i in (0, 1, 2, 3, 5, 6, 7)] == [day(3), day(3), day(4), day(2), day(3), None, day(8)]      # 离开货架的那一刻;查不到的空着
    assert got["K2"]["elsewhere"] == "A009" and (got["K0"]["orders"], got["K0"]["money"]) == (1, 10.0) and got["K1"]["why"] == "持续断货"
    assert [got[k]["stock"] for k in ("K3", "K5", "K4", "K0")] == ["有货", "没货", "采集过期", "采集过期"]      # 40 天前采到的「有货」说明不了现在
    assert got["K3"]["again"] is None and got["K3"]["how"] == ""                              # 没给手里的高产货 = 没问


def test_lost_items_say_whether_the_allocation_could_list_them_again():
    """「现在能不能重新上」和发牌是同一道闸:在手里的高产货里、归属店收得了或者没有归属店的才能上;不在里面的写卡在哪一步。"""
    keys = ["FIT", "FREE", "HERE", "AWAY", "LEAD", "SHELF", "GATE", "GONE", ""]
    raw = _raw(orders=[("A001", f"S{k}", f"B0{k}" if k else None, _at(5), 10.0) for k in keys],
               lost=[("A001", f"S{k}", "Mug", None, "UNPUBLISHED", ENDED, None, None, None, None) for k in keys])
    hand = lambda k, **kw: dict(_ready(1), asin=f"B0{k}", **kw)      # noqa: E731
    ready = [hand("FIT", store="A002"), hand("FREE", store="", fit=sr.NO_OWNER), hand("HERE", fit=sr.HERE), hand("AWAY", store="Z9", fit=sr.AWAY),
             hand("LEAD", fit="货期超出归属店现在的配送时长限制")]
    why = {"B0SHELF": "A009 还挂着这一款", "B0GATE": sr.GATE + "库存不足"}
    got = {x["sku"][1:]: (x["again"], x["how"]) for x in sr.lost_items(raw, AS_OF, None, ready, why)}
    assert got == {"FIT": (True, "归属店 A002 收得了"), "FREE": (True, "没有归属店,发牌时分给收得了的店"), "HERE": (False, sr.HERE),
                   "AWAY": (False, sr.AWAY), "LEAD": (False, "货期超出归属店现在的配送时长限制"), "SHELF": (False, "A009 还挂着这一款"),
                   "GATE": (False, "候选池硬闸:库存不足"), "GONE": (False, "没过审,或者近两周没采到"), "": (False, "认不出是哪一款")}


def test_goods_sold_by_a_store_that_has_stopped_are_listed_whatever_their_state():
    """店铺或支付状态不正常、本周没参与的店:近 90 天卖过的款都列,还挂在目录里的、已经删掉的都算,原因写那家店停在哪个状态。"""
    raw = _raw(orders=[("A001", "K1", "B0K1", _at(5), 10.0), ("OFF1", "K2", "B0K2", _at(5), 30.0), ("OFF1", "K3", "B0K3", _at(80), 20.0),
                       ("OFF1", "K4", "B0K4", _at(7), 15.0)],
               lost=[("A001", "K1", "Mug", _at(2), None, None, None, None, None, None),
                     ("OFF1", "K2", "Mug", None, "PUBLISHED", None, None, None, None, None),
                     ("OFF1", "K3", "Mug", _at(9), None, None, _at(9), "断货", None, None),
                     ("OFF1", "K4", "Mug", None, "PUBLISHED", None, None, "断货", _at(50), "product_clear")],
               stopped={"OFF1": "支付状态 INACTIVE"})
    ready = [dict(_ready(1), asin="B0K3", store="OFF1", fit=sr.AWAY)]
    got = sr.lost_items(raw, AS_OF, None, ready, {"B0K2": "OFF1 还挂着这一款"})
    # K2 还挂在那家店里(状态是在售):它没被下架,原因后面写明,下架日期空着;以前有过删除记录、现在又挂上的(K4)也一样
    assert [(x["store"], x["sku"], x["who"], x["why"], x["at"]) for x in got] == [
        ("OFF1", "K2", "店铺停了", "支付状态 INACTIVE;这一款在店里还挂着,没被下架", None),
        ("OFF1", "K3", "店铺停了", "支付状态 INACTIVE", AS_OF - dt.timedelta(days=9)),
        ("OFF1", "K4", "店铺停了", "支付状态 INACTIVE;这一款在店里还挂着,没被下架", None),
        ("A001", "K1", "没有删除记录", "", AS_OF - dt.timedelta(days=2))]
    assert [x["on"] for x in got] == [True, False, True, False]
    assert [(x["again"], x["how"]) for x in got[:2]] == [(False, "OFF1 还挂着这一款"), (False, sr.AWAY)]      # 同一道「能不能重新上」
    said = wf._lost_lines(got, 2)
    assert said[1] == ("▍近 90 天卖过、现在不在架 1 款(共卖过 $10;另有 2 款过了季,没算进来):没有删除记录 1;"
                       "其中分配现在能重新上的 0 款(和发牌同一道闸;其余的各卡在哪,见找回清单)")
    assert said[2] == "  另有 3 款是停了、本周没参与的店近 90 天卖过的(共卖过 $65):OFF1 3;其中 2 款在那家店里还挂着、没被下架,分配现在能上到别的店的 0 款"
    assert wf._lost_lines(got[1:2], 0)[-1].endswith("OFF1 1;其中分配现在能上到别的店的 0 款")      # 一款都没挂着的就不提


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
    assert sorted(k for _s, k, _name in late) == ["GONE", "NAME", "OLD", "SOLD", "STALE"]             # 没列的要数得出来:静默的闸没人记得它关着
    assert {name for *_x, name in late} == {season.NAME}


# ── 工作流 ──────────────────────────────────────────────────────────────────

def test_scope_says_why_a_store_is_left_out(monkeypatch):
    monkeypatch.setattr(wf.sv, "is_excluded", lambda s: s == "X")
    full = {"gmv": 500.0, "orders": 12.0, "max_online": 5000.0, "setup_limit": 4000.0, "categories": ["Home"], "channel": "FBA"}
    take, skip, stopped = wf.scope({"A": full, "B": dict(full, setup_limit=0.0), "C": dict(full, setup_limit=None),
                                    "D": dict(full, gmv=None, setup_limit=9000.0, daily_list=150.0), "E": full, "F": full, "G": full,
                                    "X": full, "Z": dict(full, setup_limit=0.0)},
                                   set("ABCDEFGXYZ"), {"A": ("ACTIVE", "ACTIVE"), "D": ("", ""), "E": ("SUSPENDED", "ACTIVE"),
                                                       "F": ("ACTIVE", "INACTIVE"), "G": ("ACTIVE", ""), "X": ("SUSPENDED", "ACTIVE"),
                                                       "Z": ("SUSPENDED", "ACTIVE")})
    assert set(take) == {"A", "D", "G"}                                     # 支付状态没拿到(G)不算停
    assert take["A"] == {"gmv": 500.0, "orders": 12.0, "most": 5000.0, "limit": 4000.0, "cap": 4000.0,
                         "retire": 300, "categories": ["Home"], "channel": "FBA", "lead_limit": None}
    assert take["D"] == dict(take["A"], gmv=None, limit=9000.0, cap=5000.0)      # 那一行就算带着上架限制也不读:下多少不看补不补得上
    assert stopped == {"E": "店铺状态 SUSPENDED", "F": "支付状态 INACTIVE", "Z": "店铺状态 SUSPENDED"}      # 规划外的(X)、只是有效目标 0 的不在里面
    assert take["D"]["gmv"] is None                                         # 没填目标、状态没拿到的店照样算
    assert skip["B"] == skip["C"] == skip["Y"] == "有效目标为 0 或没填"      # 没填和填 0 都不参与
    assert skip["E"] == "店铺状态 SUSPENDED" and skip["X"] == "规划外"
    assert skip["F"] == "支付状态 INACTIVE"                                  # 支付状态掉了的店不再补货(标准选品技能 A1)


def test_a_store_that_was_unticked_is_still_named(world, tmp_path, monkeypatch):
    """取消了「启用」的店 `scope` 根本看不见:近 30 天还有单的要点名,不然它的货和单数从报告里整个消失(2026-12-31 实跑)。"""
    raw = world[0]
    raw["orders"] = [*raw["orders"], *(("GONE", f"G{i}", "B1GONE0000", _at(d), 9.0, po) for i, (d, po) in enumerate(((3, "P1"), (3, "P1"), (30, "P2"), (31, "P3")))),
                     ("LONGGONE", "G9", "B1GONE0000", _at(31), 9.0, "P4"), ("OUTSIDE", "G8", "B1GONE0000", _at(2), 9.0, "P5")]
    monkeypatch.setattr(wf.sv, "is_excluded", lambda s: s == "OUTSIDE")
    text = _run(tmp_path)
    assert "▍没算的店:GONE(不在启用的店里,近 30 天还有 2 单)\n" in text      # 一张单两行只算一单;规划外的、30 天以前才有单的不写
    assert "没算的:GONE(不在启用的店里,近 30 天还有 2 单)" in _read(tmp_path / "数据确认.csv")[0]["结果"]


def test_the_limits_loader_does_not_fetch_the_listing_limit(monkeypatch):
    """限额表的「上架限制」原来只有流量不好的「补得上才下」用;所有者 2026-12-30 定了判出来的全下,没有人读它了。所以
    `load_targets` 不向飞书要这一列、不回 `daily_list` 这个键(每天上几款由 list_new 自己读);本流程用的「商品上限」「下架限制」照取。"""
    st, f, asked = wf.store_targets, resources.RETIRE_LIMITS.fields, []
    table = dataclasses.replace(resources.RETIRE_LIMITS, app_token="x", table_id="y")      # 造一个"已登记"的副本,不动进程里那一份
    monkeypatch.setattr(st, "resources", SimpleNamespace(RETIRE_LIMITS=table))
    monkeypatch.setattr(st.feishu, "list_records", lambda t, field_names: asked.extend(field_names) or [
        {"fields": {f.store: "A001", f.max_online: "9500", f.item_setup_limit: "9900", f.max_daily_list: "1", f.max_daily_retire: "100"}}])
    row = st.load_targets()["A001"]
    assert f.max_daily_list not in asked and "daily_list" not in row
    assert {f.item_setup_limit, f.max_daily_retire} <= set(asked) and (row["setup_limit"], row["daily_retire"]) == (9900.0, 100.0)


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
    上限 9,500,手里有 1,000 款收得了的高产货、另有 60 款没有归属店、5 款货期超了。UPC 池 9,000 个,够用。
    每日下架额度没填(缺省 300,一周 2,100 款):流量不好的 1,908 款一周下得完。
    每 8 款有 1 款沃尔玛库存是 0、每 100 款有 1 款没读到库存(都是还没满 60 天的)。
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
               shelf={i[1]: {"A001"} for i in items}, rates={"A001": (99.5, 1.25, None)}, stocked={"A001": (8900, 100, 0)}, upc_free=9000,
               seen_days={"A001": (AS_OF, AS_OF - dt.timedelta(days=30))},
               qty={("A001", i[1]): None if n % 100 == 97 else 0 if n % 8 == 1 else 7 for n, i in enumerate(items)},
               goods={"B000000010": (GONE, None), "B000000011": (GONE, None), "B000008999": (GONE, None)},
               tide=_tide(["B000000010"], **{i[1]: 1 for i in items[:8000] if i[1] != "B000000010"}),
               returns=[("B000000022", 10, 4), ("B000000023", 5, 5), ("B0RETURNED", 10, 4)], queued=[("A001", "B000000041", "缺货", "停用")])
    raw["ready"] = [_ready(i) for i in range(1000)] + [_ready(i, store="", fit=sr.NO_OWNER) for i in range(1000, 1060)] + [
        _ready(i, fit="货期超出归属店现在的配送时长限制") for i in range(1060, 1065)]
    conn = _Conn()

    def stock(c, cfg, taken, mine, look, today, tide, late, dropped):
        assert c is conn and set(cfg) == raw.get("cfg", {"A001"}) and "B000000000" in taken and mine is raw["mine"] and today == AS_OF
        assert tide is raw["tide"]                                              # 在架的和手里的按同一周的排名判
        raw["taken"], raw["look"] = taken, look
        late.extend(raw.get("gated", ()))
        dropped.update(raw.get("dropped", {}))
        return [x for x in raw["ready"] if x["asin"] not in taken and (x["sold"] or look("#9 in Office Products", 8.0)[0] in lv.GOOD)]
    monkeypatch.setattr(wf.db, "pg_conn", lambda **k: contextlib.nullcontext(conn))
    monkeypatch.setattr(wf.kpi, "latest_status", lambda c: {"A001": ("ACTIVE", "ACTIVE")})
    monkeypatch.setattr(wf.sr, "load", lambda c, stores, selling, win, now, stopped: raw.update(stopped=stopped) or raw)
    monkeypatch.setattr(wf.sr, "stock", stock)
    monkeypatch.setattr(wf.walmart_catalog, "shelf", lambda c, stores: {a: on & set(stores) for a, on in raw["shelf"].items() if on & set(stores)})
    _limits(monkeypatch)
    monkeypatch.setattr(wf.stores_svc, "enabled_names", lambda: {"A001"})
    monkeypatch.setattr(wf.clear_sheet, "read_rows", lambda: [
        {"rownum": 2, "store": "A001", "sku": "B000000040", "action": "", "reason": "人工", "result": ""},
        {"rownum": 3, "store": "A001", "sku": "B000000046", "action": "删除", "reason": "人工", "result": "成功"}])
    return raw, conn


def _limits(monkeypatch, **kw):
    """限额表那一行(`load_targets` 回的样子):空位 500。「上架限制」不在里面,那一列已经不取了。"""
    row = {"gmv": 500.0, "orders": 40.0, "max_online": 9500.0, "setup_limit": 9900.0, **kw}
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
    # 流量不好的判出来的全下(所有者 2026-12-30):一周的下架额度 2,100 款,前四类用 5 款,1,908 款都轮得到
    assert text.splitlines()[0] == ("✅ 本周下架 1,913 款(1 家店,截止 2026-12-20):周初已排队 2、持续断货 1、高退货 1、过季 1、流量不好 1,908")
    assert ("▍过季 1 款(排名收到 12-07 那一周,全部货里 4.0% 的排名比近一个季度掉了 3 倍以上;按带的词分:「pumpkin」1):本周下 1 款\n"
            + CAL_SAID +
            "  带退潮词或季节词、没算过季的在架款 2 款:自己没大跌 1、上周和上上周都没有排名 1\n"
            "  对照:不带退潮词也不带季节词的在架款 8,997 款里,0 款(0.0%)自己的排名也大跌、掉出了前一成、掉下来以后没卖出过;带退潮词的常年货被错判的机会拿这个比例估\n▍") in text
    # 判出来几款、本周下几款写在一行;下面一句写明是所有者哪天定的、补不补得上去哪两行看
    assert ("▍流量不好 1,908 款(可卖满 60 天、近 180 天没有店卖出过、近 60 天浏览不超过 0 次;浏览量看到 12-20):本周下 1,908 款\n"
            "  判出来的全下,不管补不补得上(所有者 2026-12-30 定):只受一周的下架额度管,额度不够的排到下周。"
            "腾出来的位置本周补不补得上,看下面「补货的三个数」和「UPC 池」两行\n") in text
    assert len(poor) == 1908 and "补得上才下" not in text and "暂定" not in text
    assert "另有 3 款也一直没卖过,但两张报表里至少一张没有它的浏览量,没判" in text
    assert "按 31~60 天前的浏览量分档,之后 30 天每千款卖出 0 次的 " in text and "1~2 次的 " in text
    # 本周要补 2,413 款 = 空位 500 + 下架腾出来的 1,913:手里收得了的只有 1,000 款,还缺 1,413 款(下架不等它)
    assert "Office Products > Home & Kitchen" in text and "  本周要补 2,413 款,1 家店自己的高产货不够,一共还缺 1,413 款" in text
    # 补货方向值多少钱:只按收得进来的 1,000 款算(要补 2,413 款);近两个月上架的 4,500 款里家居 3,000 款不在高产格子里
    assert ("\n  照这个方向补,本周大约每天多卖 $" in text and "):只算各店真正收得进来的高产货 1,000 款(每家店手里归属店收得了的,不超过它本周要补的;"
            "本周一共要补 2,413 款,手里没有那么多);不照方向补,照近两个月上架的样子其中 67% 会是高产格子以外的款," in text)
    assert "手里的高产货 1,065 款(过审、两周内采到过、还没上架;其中卖过的 54)" in text
    assert "收得了 1,000、没有归属店 60、货期超出归属店现在的配送时长限制 5" in text
    # 补不补得上只在这两行看得见,三处的「要补」是同一个数。UPC 池 9,000 个够补 2,413 个位置,不标 ⚠
    assert "▍UPC 池剩 9,000 个,补满空位和下架腾出来的大约要 2,413 个\n" in text
    # 一半的款是 45 天前一起上的:最多的一周 4,500 款,最近一周一款没上。限额表的上架限制不读,这一行也不提它
    assert ("▍补货的三个数放在一起看:本周要补 2,413 款(空位 500 + 本周下架腾出来的 1,913);参与的店近 8 周实际上架最多的一周 4,500 款、"
            "最近一周 0 款;手里归属店收得了的高产货 1,000 款(另有没有归属店的 60 款)\n") in text and "上架限制" not in text
    assert "A001         50%" in text and text.count("没有单店短板;货架上满、每款按全公司平均卖,也只到目标的 53%") == 1
    assert ("\n  · 截止日钉在 2026-12-20,但删除表、目录总数、UPC、沃尔玛库存、手里的高产货只有此刻的数,浏览量只留着最近一次取的;季节日历也是现在这一份\n" in text
            and "没给 held_csv" in text and "明细 7 份" in text)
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
    assert len(down) == 1908 and down[0]["证据"].startswith("近 60 天浏览 0 次;可卖 130 天没出过单")
    assert {act[k]["可卖天数"] for k in poor} == {"130"} and [r["SKU"] for r in down] == sorted(poor)      # 一样没人看、可卖得一样久:按 SKU,不看预计卖多少
    assert {act[k]["处置"] for k in poor} == {sr.UNSEEN}                      # 没有一款排到下周
    assert all(act[k]["近30天浏览量"] == act[k]["31~60天前浏览量"] == "0" for k in poor)
    assert {r["浏览量报表(两份都有才判流量)"] for r in act.values()} == {"两份都有:截到 2026-12-20、2026-11-20"}
    # 沃尔玛库存一列没读到的空着;这一周没人看的都有库存,摘要里不提库存
    assert [act[k]["沃尔玛库存"] for k in ("B000000001", "B000000004", "B000000097")] == ["0", "7", ""]
    assert {act[k]["沃尔玛库存"] for k in poor} == {"7"} and "系统清的" not in text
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
    assert row["主要短板"] == lv.EVEN and row["先做什么"] == wf.FIRST[lv.EVEN] + ";货架上满、每款按全公司平均卖,也只到目标的 53%"
    assert row["近30天可卖天数"] == "30" and row["停售日期(近60天)"] == ""
    assert [row[k] for k in ("在架", "有效目标", "待上架", "空位", "计划下架数", "周目标补货量", "手里的高产货", "还缺几款高产货")] == [
        "9000", "9500", "0", "500", "1913", "2413", "1000", "1413"]                  # 周目标补货量 = 空位 + 计划下架数
    assert [row[k] for k in sr.REMOVE] == ["2", "1", "1", "1", "1908"] and row[sr.WAIT] == "0"
    assert row["每款近30天浏览量"] == "2.25"                                          # 四分之三的款 3 次,其余 0 次
    assert [row[k] for k in ("准时送达率(%)", "取消率(%)", "退款率(%)")] == ["99.5", "1.25", ""]
    assert float(row["单量达成率"]) == pytest.approx(float(row["近30天日均单"]) / 40, abs=0.001) and float(row["上个月店铺系数"]) == 1.0
    ready = _read(tmp_path / "高产候选.csv")
    assert len(ready) == 1065 and Counter(r["收不收得了"] for r in ready)["收得了"] == 1000
    assert list(ready[0].values()) == ["B100000000", "A001", "收得了", "多补", "2.5", "1", "Office Products", "8.0", "Office", "4",
                                       "61.2", "2026-12-20"]


def test_the_estimate_in_the_listing_file_counts_what_the_good_sold_in_this_store(world, tmp_path):
    """预计月销售额照这一款在本店自己的记录修正。三款同类、同样上架 130 天、原来都一单没出的家居款:本店卖了 2 单的那一款
    是一单没出的 (形状参数 + 2) ÷ 形状参数 倍(形状参数限在 0.05~0.4,所以是 6~41 倍);别的店卖了 5 单、本店一单没出的,
    估得和一单没出的一样,只是处置是「卖过」。两列单数分开写:本店近 180 天、全店近 180 天。"""
    raw = world[0]
    sold = {o[1] for o in raw["orders"]}
    here, there, none = [k for k in (f"B{i:09d}" for i in range(602, 9000, 6)) if k not in sold][:3]
    raw["orders"] += [("A001", here, here, _at(d), 20.0, f"PO-H{d}") for d in (40, 100)]
    raw["orders"] += [("Z999", "X", there, _at(40 + d), 20.0, f"PO-T{d}") for d in range(5)]
    _run(tmp_path)
    act = {r["SKU"]: r for r in _read(tmp_path / "在架逐款.csv")}
    est = lambda k: float(act[k]["预计月销售额(美元,只排先后,数没校准)"])      # noqa: E731     表头就写明别当金额用
    assert [(act[k]["本店近180天单数"], act[k]["全店近180天单数"]) for k in (here, there, none)] == [("2", "2"), ("0", "5"), ("0", "0")]
    assert est(there) == est(none) > 0 and 5.9 < est(here) / est(none) < 41.5
    assert (act[here]["处置"], act[there]["处置"]) == (lv.SOLD, lv.SOLD) and act[none]["处置"] != lv.SOLD


def test_the_restock_direction_is_priced_on_the_goods_that_can_really_be_received():
    """照补货方向补值多少钱,只按本周真正收得进来的高产货算:每家店手里归属店收得了的,不超过它本周要补的。
    手算:甲店手里 3,000 款、要补 1,000 款 → 1,000;乙店手里 500 款、要补 4,000 款 → 500;一共 1,500 款,不是要补的 5,000 款。
    近两个月上架的 4 款里 3 款不在高产格子里(75%)。回测:高产格子的新款每货位每月 $0.80,其余 $0.10,同一家店同一个月里差
    $0.70,区间 ± 1.96 × √4500 ÷ 500 = ± $0.263。1,500 × 75% × 0.70 ÷ 30 = 每天 $26;少则 × 0.437 = $16,多则 × 0.963 = $36。"""
    test = lv.Check([lv.Month(good=_rate(800.0, 40), rest=_rate(100.0, 5))])
    table = lv.Table(0.0, ({}, {}), {}, {}, 0.1, {"Office", "Home"})
    cell = lambda way, value=1.0: lv.Cell(500, 20, 0.02, value, 1.0, way)      # noqa: E731
    way = {("Office", "$5-10"): cell("多补"), ("Home", "$5-10"): cell("不再补"), ("Office", None): cell("多补", 2.0), ("Home", None): cell("不再补", 0.5)}
    one = lambda cat, age=30: {"age": age, "price": 20.0, "cat": cat, "cost": 8.0}      # noqa: E731
    live = [one("Office"), one("Home"), one("Home"), one("Home"), one("Home", 90)]
    head, worth = wf._refill_lines(test, way, table, live, {"甲": {"have": 3000, "fill": 1000}, "乙": {"have": 500, "fill": 4000}})
    assert head == ("▍补货方向:近两个月上架的 4 款里,75% 不在高产格子里。回测里高产格子的新款每个货位每月卖 $0.80,其余的 $0.10。"
                    "类目从高到低:Office > Home")
    assert worth == ("  照这个方向补,本周大约每天多卖 $26(少则 $16,多则 $36):只算各店真正收得进来的高产货 1,500 款"
                     "(每家店手里归属店收得了的,不超过它本周要补的;本周一共要补 5,000 款,手里没有那么多);"
                     "不照方向补,照近两个月上架的样子其中 75% 会是高产格子以外的款,"
                     "把这些换成高产格子的款,每个货位每月多卖 $0.70($0.44~$0.96,回测里同一家店同一个月的差距)")
    said = lambda opens, rows=live: wf._refill_lines(test, way, table, rows, opens)[1]      # noqa: E731
    assert "高产货 600 款(每家店手里归属店收得了的,不超过它本周要补的);不照方向补" in said({"甲": {"have": 900, "fill": 600}})      # 手里的比要补的多
    none = {"甲": {"have": 0, "fill": 600}, "乙": {"have": 80, "fill": 0}}                  # 要补的店手里没有,手里有的店不用补
    assert said(none) == "  照这个方向补,本周多卖不了钱:要补的店手里一款收得进来的高产货都没有(本周一共要补 600 款)"
    assert said({"乙": {"have": 80, "fill": 0}}) == "  照这个方向补,本周多卖不了钱:本周没有要补的位置"
    assert "算不出来:近两个月没有新上架的款" in said({"甲": {"have": 900, "fill": 600}}, live[-1:])
    assert wf._refill_lines(lv.Check(), way, table, live, {}) == ["▍补货方向:没过回测,本周不用。补货照旧按产品分排,货位产出表只供参考"]


def test_the_three_refill_numbers_add_up():
    """下架不看补不补得上,补不补得上就看这一行,所以本周要补的拆开写:原有的空位 + 本周下架腾出来的,加起来就是要补的。
    还超着上限的店没有空位;下架先抵掉超出的,抵完剩下的才算腾出来(乙超着 50 款、要补 30 款),抵不完的一个不算(丙)。"""
    opens = {"甲": {"gap": 100, "fill": 400}, "乙": {"gap": -50, "fill": 30}, "丙": {"gap": -50, "fill": 0}}
    rows = [{"store": "甲", "age": 3}] * 4 + [{"store": "乙", "age": 20}] * 9 + [{"store": "乙", "age": 60}]      # 60 天前上的不在近 8 周里
    ready = [{"fit": sr.FITS}] * 7 + [{"fit": sr.NO_OWNER}] * 2
    line, = wf._pace_lines(rows, opens, {s: {"主要短板": lv.EVEN} for s in opens}, ready)
    assert line == ("▍补货的三个数放在一起看:本周要补 430 款(空位 100 + 本周下架腾出来的 330);参与的店近 8 周实际上架最多的一周 9 款、最近一周 4 款;"
                    "手里归属店收得了的高产货 7 款(另有没有归属店的 2 款)")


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
    raw["dropped"] = {"B0HELD0001": sr.HELD_AS[season.SOON], "B0HELD0002": sr.HELD_AS[season.NAME]}      # 只是季末的分开数,不叫过季
    assert "另有 1 款被过季闸拦下、1 款在季末、现在先不上,没算在里面" in _run(tmp_path)
    assert "▍近 90 天卖过、现在不在架 0 款(共卖过 $0;另有 1 款过了季,没算进来):;其中分配现在能重新上的 0 款" in text


def test_the_recover_list_says_who_took_each_good_down_and_whether_it_can_be_listed_again(world, tmp_path, monkeypatch):
    """找回清单从头到尾走一遍:结束日期已过的单列、下架日期填上、「能不能重新上」用的是手里的高产货那一份(和发牌同一道闸),
    停了的店里卖过的款另数;采购有没有货三种写法。"""
    raw = world[0]
    monkeypatch.setattr(wf.stores_svc, "enabled_names", lambda: {"A001", "PAUSED"})
    monkeypatch.setattr(wf.kpi, "latest_status", lambda c: {"A001": ("ACTIVE", "ACTIVE"), "PAUSED": ("ACTIVE", "INACTIVE")})
    keys = {"L1": "B100000000", "L2": "B100001000", "L3": "B100001060", "L4": "B1SHELF000", "L5": "B1DROPPED0", "L6": "B1NOWHERE0"}
    lost = lambda store, k, why: (store, k, "Mug", None, "UNPUBLISHED", why, None, None, None, None)      # noqa: E731
    raw["orders"] = [*raw["orders"], *(("A001", k, a, _at(3), 25.0, f"PO-{k}") for k, a in keys.items()), ("PAUSED", "P1", "B1PAUSED00", _at(9), 40.0, "PO-P1")]
    raw["items"] = [*raw["items"], _item("L1", online=False, off=2), _item("L2", online=False, off=1)]
    raw["lost"] = [*(lost("A001", k, ENDED if k != "L6" else "Price rule") for k in keys), lost("PAUSED", "P1", None)]
    raw["snaps"] = [*raw["snaps"], ("B100000000", 8.0, "in_stock", 9, _at(1), ""), ("B100001000", 8.0, "out_of_stock", 0, _at(1), "")]
    raw["shelf"] = {**raw["shelf"], "B1SHELF000": {"PAUSED"}, "B1PAUSED00": {"PAUSED"}}
    raw["dropped"] = {"B1DROPPED0": sr.GATE + "库存不足"}
    text = _run(tmp_path)
    assert ("▍近 90 天卖过、现在不在架 6 款(共卖过 $150;另有 0 款过了季,没算进来):结束日期已过 5、沃尔玛下架 1;"
            "其中分配现在能重新上的 2 款(和发牌同一道闸;其余的各卡在哪,见找回清单)\n"
            "  「结束日期已过」的 5 款目录里还在、只是不可售,本系统的删除和停用记录里都没有:多半是卖出以后一两天被改了结束日期,谁改的要查;"
            "本程序不把结束日期改回去\n"
            "  另有 1 款是停了、本周没参与的店近 90 天卖过的(共卖过 $40):PAUSED 1;其中分配现在能上到别的店的 0 款\n") in text
    assert "▍没算的店:PAUSED(支付状态 INACTIVE)" in text
    got = {r["SKU"]: r for r in _read(tmp_path / "找回清单.csv")}
    col = lambda name: [got[k][name] for k in (*keys, "P1")]      # noqa: E731
    assert col("谁下的") == ["结束日期已过"] * 5 + ["沃尔玛下架", "店铺停了"] and got["P1"]["原因"] == "支付状态 INACTIVE"
    assert col("下架日期") == ["2026-12-18", "2026-12-19", "", "", "", "", ""]
    assert col("采购现在有货") == ["有货", "没货", "采集过期", "采集过期", "采集过期", "采集过期", "采集过期"]
    assert col("分配现在能不能上") == ["能", "能", "不能", "不能", "不能", "不能", "不能"]
    assert col("能上给谁、不能卡在哪") == ["归属店 A001 收得了", "没有归属店,发牌时分给收得了的店", "货期超出归属店现在的配送时长限制", "PAUSED 还挂着这一款",
                                    "候选池硬闸:库存不足", "没过审,或者近两周没采到", "PAUSED 还挂着这一款"]
    assert _read(tmp_path / "店铺诊断.csv")[0]["卖过但已不在架"] == "6"                # 停了的店那一款不算在参与的店头上


def test_a_store_that_has_not_started_selling_is_not_diagnosed(world, tmp_path, monkeypatch):
    """一款都不在架、近 30 天也没有单的店(比如刚恢复):写「还没开卖」,不拿短板去说它;它照样参与、数一个不改,
    摘要里说出本周要补的有多少是它的。"""
    raw = world[0]
    monkeypatch.setattr(wf.stores_svc, "enabled_names", lambda: {"A001", "NEW"})
    monkeypatch.setattr(wf.kpi, "latest_status", lambda c: {})
    row = {"gmv": 500.0, "orders": 40.0, "max_online": 9500.0, "setup_limit": 9900.0}
    monkeypatch.setattr(wf.store_targets, "load_targets", lambda: {"A001": row, "NEW": dict(row, max_online=3000.0)})
    raw["book"], raw["cfg"] = {"A001": 9100, "NEW": 0}, {"A001", "NEW"}
    text = _run(tmp_path)
    assert ("▍补货的三个数放在一起看:本周要补 5,413 款(空位 3,500 + 本周下架腾出来的 1,913);参与的店近 8 周实际上架最多的一周 4,500 款、"
            "最近一周 0 款;手里归属店收得了的高产货 1,000 款(另有没有归属店的 60 款)\n"
            "  要补的里面 3,000 款(55%)是还没开卖的店的(NEW 3,000):先上多少由所有者在确认预览时定\n") in text
    assert "NEW           0%" in text and text.count(" 还没开卖\n") == 1
    new = {r["店铺"]: r for r in _read(tmp_path / "店铺诊断.csv")}["NEW"]
    assert (new["主要短板"], new["其余短板"], new["先做什么"]) == (lv.UNOPENED, "", wf.FIRST[lv.UNOPENED])
    assert [new[k] for k in ("在架", "有效目标", "空位", "周目标补货量")] == ["0", "3000", "3000", "3000"]      # 数照算,店照样参与


def test_goods_already_sent_to_a_store_take_a_place_and_are_not_counted_again(world, tmp_path):
    """派了工、还没上架的 100 款:空位少 100,也不再算手里的高产货。它们上架时才领号,UPC 那一行另算;UPC 不够只标出来,
    下架照下(流量不好的判出来的全下,不管补不补得上)。"""
    held = tmp_path / "held.csv"
    held.write_text("店铺,ASIN,状态\n" + "".join(f"A001,B1{i:08d},待上架\n" for i in range(100)), encoding="utf-8")
    text = _run(tmp_path / "out", held_csv=str(held))
    row, = _read(tmp_path / "out" / "店铺诊断.csv")
    assert [row[k] for k in ("待上架", "空位", "周目标补货量", "手里的高产货")] == ["100", "400", "2313", "900"] and "没给 held_csv" not in text
    # 这 100 款不在空位里,可是上架时才领号:要 2,313 个补位置,另要 100 个给它们
    assert "▍UPC 池剩 9,000 个,补满空位和下架腾出来的大约要 2,313 个,已派工、还没上架的另要 100 个\n" in text
    world[0]["upc_free"] = 2413                                              # 两样加起来正好够
    text = _run(tmp_path / "out", held_csv=str(held))
    assert "▍UPC 池剩 2,413 个,补满空位和下架腾出来的大约要 2,313 个,已派工、还没上架的另要 100 个\n" in text
    world[0]["upc_free"] = 2412                                              # 够补 2,313 个位置,可是加上在途的 100 款就差一个:点出不够
    text = _run(tmp_path / "out", held_csv=str(held))
    assert "▍UPC 池剩 2,412 个,补满空位和下架腾出来的大约要 2,313 个,已派工、还没上架的另要 100 个 ⚠ 不够\n" in text
    assert "流量不好 1,908" in text.splitlines()[0]                           # UPC 不够不压下架:原来会少下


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
    """其余的款近 60 天都有 4 次浏览:门槛放到 4 次,就全算流量不好了;判出来的全下,只是这一周的下架额度(2,100 款,
    前四类用 5 款)不够了,剩下的排到下周。"""
    hit = lambda: Counter(r["处置"] for r in _read(tmp_path / "在架逐款.csv"))      # noqa: E731
    _run(tmp_path, views="3")
    few = hit()
    text = _run(tmp_path, views=4)
    many = hit()
    assert (few[sr.UNSEEN], few[sr.WAIT]) == (1908, 0) and few[lv.KEEP] > 1500 and many[lv.KEEP] == 3 and "近 60 天浏览不超过 4 次" in text
    assert many[sr.UNSEEN] == 2095 and many[sr.WAIT] == few[sr.UNSEEN] + few[lv.KEEP] - 3 - 2095      # 多判出来的也都要下,下不完的才等


def test_poor_traffic_beyond_the_weekly_removal_quota_waits_for_next_week(world, tmp_path, monkeypatch):
    """能压住流量不好的只有一周的下架额度(限额表「下架限制」× 7):一天只许下 100 款的店,一周 700 款,前四类先用 5 款,
    流量不好的下 695 款,其余的排到下周,逐款写着「本周额度不够」;摘要里判出来几款、本周下几款、几款排到下周都说出来。"""
    _limits(monkeypatch, daily_retire=100)
    text = _run(tmp_path)
    assert text.splitlines()[0] == "✅ 本周下架 700 款(1 家店,截止 2026-12-20):周初已排队 2、持续断货 1、高退货 1、过季 1、流量不好 695"
    assert ("▍流量不好 1,908 款(可卖满 60 天、近 180 天没有店卖出过、近 60 天浏览不超过 0 次;浏览量看到 12-20):"
            "本周下 695 款,1,213 款排到下周(本周的下架额度不够)\n"
            "  判出来的全下,不管补不补得上(所有者 2026-12-30 定):只受一周的下架额度管,额度不够的排到下周。") in text
    act = _read(tmp_path / "在架逐款.csv")
    assert Counter(r["依据"].split(",")[-1] for r in act if r["处置"] == sr.WAIT) == {"本周额度不够": 1213}
    plan = [r["SKU"] for r in _read(tmp_path / "retire_plan.csv") if r["原因"] == "流量不好"]
    poor = sorted(r["SKU"] for r in act if r["处置"] in (sr.UNSEEN, sr.WAIT))
    assert plan == poor[:695]                                                 # 一样没人看、可卖得一样久:按 SKU,排在前面的先下
    row, = _read(tmp_path / "店铺诊断.csv")
    assert [row[k] for k in ("计划下架数", "周目标补货量", sr.UNSEEN, sr.WAIT)] == ["700", "1200", "695", "1213"]
    assert "▍补货的三个数放在一起看:本周要补 1,200 款(空位 500 + 本周下架腾出来的 700);" in text
    assert "▍UPC 池剩 9,000 个,补满空位和下架腾出来的大约要 1,200 个\n" in text


def test_goods_with_no_stock_are_counted_by_why(world, tmp_path):
    """没人看、库存又是 0 的:不是系统清的不下、不进计划,摘要里按店另报一行,上面那一句「也没人看,没判(店停着)」不再数一遍;
    系统因为卖不了清的零照下,摘要里按原因报。两种都在逐款里写明。"""
    raw = world[0]
    _run(tmp_path)
    shut = [r["SKU"] for r in _read(tmp_path / "retire_plan.csv") if r["原因"] == sr.UNSEEN][:7]      # 有库存的话这七款这一周都下了
    raw["qty"].update({("A001", k): 0 for k in shut[:6]} | {("A001", shut[2]): None})
    raw["zeroed"].update({("A001", shut[3]): "lead_days", ("A001", shut[4]): "lead_days", ("A001", shut[5]): "out_of_stock"})
    raw["empty"].append(("A001", shut[6], _at(70), _at(10)))                  # 刚放开卖的:此刻有库存,可是 60 天里只卖了 10 天
    text = _run(tmp_path)
    assert text.splitlines()[0].endswith("过季 1、流量不好 1,904") and "▍流量不好 1,904 款(" in text
    assert "\n  其中 3 款的沃尔玛库存是系统清的零:配送超过本店上限 2、亚马逊缺货、不可售等 1;放着也卖不了,照判\n" in text
    assert ("\n  另有 2 款也没人看,没判:沃尔玛库存是 0、又不是系统清的,买不了,没人看不赖货。A001 2。有意不卖的不用管;不是的话要查库存为什么是 0,"
            "不处理它们会一直占着位置\n  另有 1 款也没人看,没判:此刻有库存,可是近 60 天里有库存的日子不到 45 天,等卖满了再判\n"
            "  另有 1 款也没人看,没判:没读到沃尔玛库存,不知道买不买得了\n") in text and "款也没人看,没判:A001" not in text
    act = {r["SKU"]: r for r in _read(tmp_path / "在架逐款.csv")}
    assert act[shut[0]]["依据"].startswith("没人看,可是沃尔玛库存是 0、不是系统清的,不判流量;可卖 130 天没出过单")
    assert act[shut[6]]["依据"].startswith("没人看,可是近 60 天里有 50 天沃尔玛库存是 0,不判流量;")
    assert act[shut[3]]["依据"].startswith("近 60 天浏览 0 次;沃尔玛库存被系统清零(配送超过本店上限);")
    assert [act[k]["处置"] for k in shut] == [lv.KEEP] * 3 + [sr.UNSEEN] * 3 + [lv.KEEP]
    assert set(shut) & {r["SKU"] for r in _read(tmp_path / "retire_plan.csv")} == set(shut[3:6])


def test_a_week_with_no_poor_traffic_goods_does_not_say_that_all_of_them_go(world, tmp_path):
    """每一款都有人看、一款都没判成流量不好的那一周:照样写判出来 0 款、本周下 0 款,可是不写「判出来的全下」那一句 ——
    那一句叫人去看腾出来的位置补不补得上,这一周没有一个位置是流量不好的腾的(要补的 505 款 = 空位 500 + 前四类的 5 款)。"""
    raw = world[0]
    raw["views"] = {k: (3, 1) for k in raw["views"]}
    text = _run(tmp_path)
    assert text.splitlines()[0] == "✅ 本周下架 5 款(1 家店,截止 2026-12-20):周初已排队 2、持续断货 1、高退货 1、过季 1"
    assert ("▍流量不好 0 款(可卖满 60 天、近 180 天没有店卖出过、近 60 天浏览不超过 0 次;浏览量看到 12-20):本周下 0 款\n"
            "  另有 1 款也一直没卖过,但两张报表里至少一张没有它的浏览量,没判\n") in text and "判出来的全下" not in text
    assert "▍补货的三个数放在一起看:本周要补 505 款(空位 500 + 本周下架腾出来的 5);" in text
    row, = _read(tmp_path / "店铺诊断.csv")
    assert [row[k] for k in ("计划下架数", "周目标补货量", sr.UNSEEN, sr.WAIT)] == ["5", "505", "0", "0"]


def _few_listings_allowed(raw, monkeypatch):
    """限额表那一行硬带上「上架限制」一天只许上 1 款(`load_targets` 已经不取这一列;谁把它接回来,也不该少下一款)。"""
    _limits(monkeypatch, daily_list=1)


def _no_codes_left(raw, monkeypatch):
    """UPC 池一个不剩。"""
    raw["upc_free"] = 0


def _nothing_listed_lately(raw, monkeypatch):
    """45 天前上的那 4,500 款改成 59 天前上的:近 8 周(56 天)里这家店一款都没上架过。"""
    raw["items"] = [(*i[:5], i[5] - dt.timedelta(days=14), *i[6:]) if n % 2 else i for n, i in enumerate(raw["items"])]


def _nothing_in_hand(raw, monkeypatch):
    """手里一款高产货都没有。"""
    raw["ready"] = []


@pytest.mark.parametrize("short, said", [
    pytest.param(_few_listings_allowed, "▍补货的三个数放在一起看:本周要补 2,413 款(空位 500 + 本周下架腾出来的 1,913);"
                 "参与的店近 8 周实际上架最多的一周 4,500 款、最近一周 0 款;", id="listing_allowance"),
    pytest.param(_no_codes_left, "▍UPC 池剩 0 个,补满空位和下架腾出来的大约要 2,413 个 ⚠ 不够\n", id="upc_pool"),
    pytest.param(_nothing_listed_lately, "▍补货的三个数放在一起看:本周要补 2,413 款(空位 500 + 本周下架腾出来的 1,913);"
                 "参与的店近 8 周实际上架最多的一周 0 款、最近一周 0 款;", id="listing_pace"),
    pytest.param(_nothing_in_hand, "  本周要补 2,413 款,1 家店自己的高产货不够,一共还缺 2,413 款(没有归属店的 0 款能补上一部分)\n", id="goods_in_hand"),
])
def test_what_can_be_refilled_does_not_change_what_is_removed(world, tmp_path, monkeypatch, short, said):
    """所有者 2026-12-30:判出来的全下,不管补不补得上。上架限制、UPC 池、实际上架的快慢、手里的货,哪一样不够都不少下一款
    (原来的几种量法各拿其中几样来压);不够的只在摘要里看得见:补货的三个数那一行、手里的高产货还缺几款,和 UPC 池那一行的 ⚠。"""
    short(world[0], monkeypatch)
    text = _run(tmp_path)
    assert text.splitlines()[0].endswith("周初已排队 2、持续断货 1、高退货 1、过季 1、流量不好 1,908") and said in text
    act = _read(tmp_path / "在架逐款.csv")
    assert Counter(r["处置"] for r in act)[sr.WAIT] == 0
    down = [r["SKU"] for r in _read(tmp_path / "retire_plan.csv") if r["原因"] == "流量不好"]
    assert len(down) == 1908 and down == sorted(r["SKU"] for r in act if r["处置"] == sr.UNSEEN)      # 同一批款、同一个先后
    row, = _read(tmp_path / "店铺诊断.csv")
    assert [row[k] for k in ("计划下架数", "周目标补货量")] == ["1913", "2413"]       # 腾出来的位置都算进本周要补的


def test_a_store_with_one_of_the_two_reports_is_not_judged_but_its_numbers_are_shown(world, tmp_path):
    """两份浏览量只到了远的那份(traffic_sync 先要它):照样不判流量,可是有的那一份逐款写出来,「浏览量说不说明问题」那一行也有数,
    所有者定门槛看的就是它。只到近的那份的,写得出逐款的数,分档那一行没有。"""
    raw, far = world[0], AS_OF - dt.timedelta(days=31)
    both = dict(raw["views"])
    raw.update(seen_to={}, seen_days={"A001": (None, far)}, views={k: (None, v[1]) for k, v in both.items()})
    text = _run(tmp_path)
    assert text.startswith("⚠ 本周下架 5 款") and "过季 1;浏览量没过" in text.splitlines()[0]
    assert "没有近 60 天浏览量的店:A001(其中只到了一份的:A001;两份都齐才判)" in text
    assert ("▍流量不好:没有哪家店两份浏览量都齐,一款没判。那时候的没有留着\n"
            "  两份浏览量只到了一份的店 1 家(两份都齐才判;有的那份已经写进在架逐款):A001 只有 31~60 天前那份:截到 2026-11-19\n"
            "  浏览量说不说明问题:按 31~60 天前的浏览量分档,之后 30 天每千款卖出 0 次的 ") in text
    act = {r["SKU"]: r for r in _read(tmp_path / "在架逐款.csv")}
    assert [(act[k]["近30天浏览量"], act[k]["31~60天前浏览量"], act[k]["处置"]) for k in ("B000000004", "B000000001", "B000000056")] == [
        ("", "0", lv.KEEP), ("", "1", lv.WATCH), ("", "", lv.KEEP)]
    assert {r["浏览量报表(两份都有才判流量)"] for r in act.values()} == {"只有 31~60 天前那份:截到 2026-11-19"}
    raw.update(seen_days={"A001": (AS_OF, None)}, views={k: (v[0], None) for k, v in both.items()})
    text = _run(tmp_path)
    assert "A001 只有近 30 天那份:截到 2026-12-20\n▍在架的其余款" in text and "浏览量说不说明问题" not in text
    act = {r["SKU"]: r for r in _read(tmp_path / "在架逐款.csv")}
    assert (act["B000000001"]["近30天浏览量"], act["B000000001"]["31~60天前浏览量"]) == ("3", "") and sr.UNSEEN not in {r["处置"] for r in act.values()}
    row, = _read(tmp_path / "店铺诊断.csv")
    assert row["每款近30天浏览量"] == "2.25"                                          # 只到近的那份,这一列也有数
    raw.update(seen_days={}, views={})
    _run(tmp_path)
    assert {r["浏览量报表(两份都有才判流量)"] for r in _read(tmp_path / "在架逐款.csv")} == {"没有,或者太旧"}


def test_without_page_views_only_that_class_is_skipped(world, tmp_path):
    """没跑过 traffic_sync:断货、高退货、过季照下,流量不好整类不判,第一行就说出来;重看以前的那天,补跑也没用。"""
    world[0].update(views={}, seen_to={}, seen_days={})
    text = _run(tmp_path)
    assert text.startswith("⚠ 本周下架 5 款") and "过季 1;浏览量没过" in text.splitlines()[0]
    assert "没有近 60 天的浏览量,一款没判。那时候的没有留着" in text and "没有近 60 天浏览量的店:A001" in text
    assert "先跑 traffic_sync" in wf._traffic_lines([], world[0], set(), 0, True)[0]
    row, = _read(tmp_path / "店铺诊断.csv")
    assert row["每款近30天浏览量"] == "" and row[sr.UNSEEN] == row[sr.WAIT] == "0" and row["周目标补货量"] == "505"


@pytest.mark.parametrize("week, said", [(None, "一周都没收过"), (WEEK - dt.timedelta(days=14), "只收到 11-23 那一周")])
def test_without_fresh_amazon_ranks_only_that_class_is_skipped(world, tmp_path, week, said):
    """没跑 season_sync(或者落下了两周以上):过季整类不判,第一行就说出来,其余四类照下。"""
    world[0]["tide"] = _tide(["B000000010"], week=week) if week else season.Tide(marks=CAL)
    text = _run(tmp_path)
    assert text.startswith("⚠ 本周下架 1,912 款") and "流量不好 1,908;亚马逊排名没过" in text.splitlines()[0] and "过季 1" not in text.replace(CAL_WAIT, "")
    assert f"▍过季:本周不判(亚马逊排名{said},先跑 season_sync)\n{CAL_WAIT}▍" in text      # 上架闸不用排名:日历那几行照写
    assert "全部店本周不判过季,先跑 season_sync" in text
    assert {r["SKU"]: r for r in _read(tmp_path / "在架逐款.csv")}["B000000010"]["过季"] == ""


CODED = "AK7QM2X9RT4W"                   # 店里的码不等于 ASIN 的那一款,货架上的 SKU


def _recode(raw, asin, sku):
    """把在架的一款换成码不等于 ASIN 的样子:货架上的 SKU 换成 `sku`,ASIN 只在登记簿的源头键里(`sku_asin.pick_asin` 先认它);
    按 (店, SKU) 记的订单、浏览量、库存跟着换。"""
    swap = lambda rows: [(s, sku if k == asin else k, *x) for s, k, *x in rows]      # noqa: E731
    raw["items"], raw["orders"] = swap(raw["items"]), swap(raw["orders"])
    for name in ("views", "qty"):
        raw[name] = {(s, sku if k == asin else k): v for (s, k), v in raw[name].items()}


def _ranked(world):
    """给那家店的排名加几样:过季的那一款两周前就掉下去了;一款不带退潮词的五周前掉下去、一直没回来,它在店里的码不等于 ASIN
    (`CODED`);一款不带退潮词的上周掉了快五倍、可是还在前一成里;一款不带退潮词的四周前掉下去,三天前这家店还卖出过一单。
    再给七款写上第一次有排名的那一周(过季的那一款 = 排名周表最早的一周)。交出 (第一次有排名的那一周, 那一句摘要)。"""
    raw, ago = world[0], lambda n: WEEK - dt.timedelta(weeks=n)      # noqa: E731
    fell = lambda n, rank=9000, peak=1000: (rank, peak, None, "Home & Kitchen", WEEK, ago(n))      # noqa: E731
    raw["tide"].own.update(B000000010=fell(2), B000000013=fell(5), B000000014=fell(1, 480, 100), B000000017=fell(4))
    _recode(raw, "B000000013", CODED)
    raw["orders"].append(("A001", "B000000017", "B000000017", _at(3), 20.0, "PO-RANKED"))
    first = {"B000000010": ago(15), "B000000011": ago(3), "B000000013": ago(9), "B000000014": ago(12), "B000000015": ago(15),
             "B000000017": ago(7), "B0NOTLISTED": ago(15)}
    return first, f"  排名周表最早的一周是 {ago(15)}:在架逐款「第一次有排名的那一周」写着这一周的款,是至少从那时起就有排名,不一定是那时才第一次有"


def test_the_listing_file_says_what_each_goods_own_rank_did(world, tmp_path):
    """在架逐款「过季」后面三列只给人看:第一次有排名的那一周、自己的排名跌没跌、从哪一周起大跌。带不带退潮词的款都写:不带词的
    款,别处看不出它自己掉没掉、哪一周掉的。排名周表最早的一周写在摘要里(等于它的款只是至少从那时起就有排名)。
    三格都按这一款的 ASIN 查(店里的码不等于 ASIN 的款也查得到),跌没跌那一句拿的是判过季用的同一个「最近一次有店卖出」。
    **有没有这几个数,别的一个字都不变**:处置、下架计划、摘要里的每一个数。"""
    tide, ago = world[0]["tide"], lambda n: str(WEEK - dt.timedelta(weeks=n))      # noqa: E731
    first, clause = _ranked(world)
    files = ("在架逐款.csv", "retire_plan.csv", "店铺诊断.csv", "货位产出表.csv", "高产候选.csv", "找回清单.csv", "数据确认.csv")
    read = lambda: {f: [{k: v for k, v in r.items() if k not in ("更新时间", wf.RANKED[0])} for r in _read(tmp_path / f)] for f in files}      # noqa: E731
    base, before = _run(tmp_path), read()                                       # 先不给:第一次有排名的那一周一格都没有,摘要里也没有那一句
    assert clause not in base and not any(r[wf.RANKED[0]] for r in _read(tmp_path / "在架逐款.csv"))
    tide.first, tide.start = first, WEEK - dt.timedelta(weeks=15)
    text = _run(tmp_path)
    assert [line for line in text.splitlines() if line != clause] == base.splitlines() and read() == before
    assert text.splitlines()[0] == "✅ 本周下架 1,913 款(1 家店,截止 2026-12-20):周初已排队 2、持续断货 1、高退货 1、过季 1、流量不好 1,908"
    # 不带退潮词的 8,997 款里自己三条都满足的 1 款,就是五周前掉下去的那一款(三天前还卖出过的那一款不算);那一句跟在过季那一段的最后
    assert ("款里,1 款(0.0%)自己的排名也大跌、掉出了前一成、掉下来以后没卖出过;带退潮词的常年货被错判的机会拿这个比例估\n" + clause + "\n▍流量不好") in text
    rows = _read(tmp_path / "在架逐款.csv")
    head, act = list(rows[0]), {r["SKU"]: r for r in rows}
    assert wf.RANKED == ("第一次有排名的那一周", "自己的排名跌没跌", "从哪一周起大跌")
    assert head[head.index("过季"):][:5] == ["过季", *wf.RANKED, wf.EST]
    told = lambda k: tuple(act[k][c] for c in wf.RANKED)      # noqa: E731
    assert told("B000008999") == ("", season.NO_RANK, "")                                       # 一行排名都没有
    assert told("B000000011") == (ago(3), season.NOT_FALLEN, "")                                # 带退潮词,自己没大跌
    assert told("B000000010") == (ago(15), season.FALLEN, ago(2)) and act["B000000010"]["过季"] == FELL      # 过季的那一款:两周前掉下去的
    assert told(CODED) == (ago(9), season.FALLEN, ago(5))                                       # 不带退潮词:不算过季,可是看得出它五周前就掉下去了
    assert (act[CODED]["过季"], act[CODED]["处置"] in sr.REMOVE) == ("", False)
    assert act[CODED]["ASIN"] == "B000000013" and "B000000013" not in act                       # 它在店里的码不是 ASIN:三格是拿 ASIN 查出来的
    # 四周前掉下去、三天前这家店还卖出过一单:写「还卖得动」那一句,不写成三条都满足(那样就比摘要对照里数的多出一款)
    assert told("B000000017") == (ago(7), season.STILL_SOLD, ago(4)) and act["B000000017"]["本店近60天单数"] == "1"
    assert told("B000000014") == (ago(12), season.STILL_TOP, ago(1))                            # 大跌了、还在前一成:从哪一周起照写
    assert told("B000000015") == (ago(15), season.NOT_FALLEN, "") and told("B000000016") == ("", season.NOT_FALLEN, "")
    assert Counter(r[wf.RANKED[1]] for r in rows) == {season.NOT_FALLEN: 7996, season.NO_RANK: 1000, season.FALLEN: 2, season.STILL_TOP: 1,
                                                      season.STILL_SOLD: 1}
    assert sum(bool(r[wf.RANKED[0]]) for r in rows) == 6 and sum(bool(r[wf.RANKED[2]]) for r in rows) == 4
    assert [k for k, r in act.items() if r[wf.RANKED[1]] == season.FALLEN and not r["过季"]] == [CODED]      # 对照里数的那 1 款
    tide.tops = {}                                                               # 排名线算不出来的那一周:那一句照写
    assert wf._season_lines([], tide, AS_OF) == ["▍过季:本周判不了(排名收到 12-07 那一周,可是各大类前一成的排名线算不出来,见数据确认)",
                                                *CAL_WAIT.splitlines(), clause]


@pytest.mark.parametrize("rank, why, stray", [("#3,000 in Home & Kitchen", season.FALLEN, 1), ("#2,999 in Home & Kitchen", season.BACK_UP, 0),
                                              ("#499 in Home & Kitchen", season.STILL_TOP, 0), ("#2,999 in Office Products", season.FALLEN, 1)])
def test_the_control_and_the_column_look_at_the_latest_rank_too(world, tmp_path, rank, why, stray):
    """对照数的和在架逐款「自己的排名跌没跌」说的是同一句,都看最新一次采到的排名和它的大类:已经回来的两边都不算。最好水平是 #1,000。"""
    raw = world[0]
    _ranked(world)
    raw["snaps"] = [(*s[:5], rank) if s[0] == "B000000013" else s for s in raw["snaps"]]
    text = _run(tmp_path)
    got = {r["SKU"]: r for r in _read(tmp_path / "在架逐款.csv")}
    assert got[CODED]["自己的排名跌没跌"] == why and got[CODED]["从哪一周起大跌"] == str(WEEK - dt.timedelta(weeks=5))
    assert f"款里,{stray} 款(0.0%)自己的排名也大跌" in text
    assert stray == sum(r["自己的排名跌没跌"] == season.FALLEN and not r["过季"] for r in got.values())


@pytest.mark.parametrize("week, said", [(None, "一周都没收过"), (WEEK - dt.timedelta(days=14), "只收到 11-23 那一周")])
def test_stale_ranks_are_not_written_as_what_a_good_is_doing_now(world, tmp_path, week, said):
    """排名不够新(或者一周都没算过)的那一周:「自己的排名跌没跌」「从哪一周起大跌」两列都空着,旧数不当成现在的结论;
    「第一次有排名的那一周」照写(按 ASIN 查:店里的码不等于 ASIN 的那一款也有),摘要里排名周表最早的一周那一句也照写。"""
    first, clause = _ranked(world)
    stale = _tide(["B000000010"], week=week) if week else season.Tide(marks=CAL)
    stale.first, stale.start = first, WEEK - dt.timedelta(weeks=15)
    world[0]["tide"] = stale
    text = _run(tmp_path)
    assert f"▍过季:本周不判(亚马逊排名{said},先跑 season_sync)\n{CAL_WAIT}{clause}\n▍" in text
    rows = _read(tmp_path / "在架逐款.csv")
    assert {(r[wf.RANKED[1]], r[wf.RANKED[2]]) for r in rows} == {("", "")}
    assert {r["ASIN"]: r[wf.RANKED[0]] for r in rows if r[wf.RANKED[0]]} == {k: str(w) for k, w in first.items() if k != "B0NOTLISTED"}
    assert {r["SKU"]: r[wf.RANKED[0]] for r in rows if r["ASIN"] == "B000000013"} == {CODED: str(first["B000000013"])}


def test_without_any_category_bar_the_report_says_it_cannot_judge(world, tmp_path):
    """排名收到了、可是一个大类的排名线都算不出来(那一周采集停过):过季写「本周判不了」,不写「没有」。
    数据确认「亚马逊排名」没过,可是排名是够新的:在架逐款里每一款自己的排名那两列**照写**,不空着(空着的只有排名不够新的那一周,
    `test_stale_ranks_are_not_written_as_what_a_good_is_doing_now`);大跌了的那一款写「没有排名线」和从哪一周起。"""
    world[0]["tide"].tops = {}
    text = _run(tmp_path)
    assert f"▍过季:本周判不了(排名收到 12-07 那一周,可是各大类前一成的排名线算不出来,见数据确认)\n{CAL_WAIT}▍" in text
    assert "亚马逊排名没过" in text.splitlines()[0] and "过季 1" not in text.replace(CAL_WAIT, "") and "过季:没有" not in text
    assert [c["状态"] for c in _read(tmp_path / "数据确认.csv") if c["检查"] == "亚马逊排名"] == ["不通过"]
    told = Counter((r["ASIN"] == "B000000010", *(r[c] for c in wf.RANKED[1:])) for r in _read(tmp_path / "在架逐款.csv"))
    assert told == {(True, season.NO_LINE, str(WEEK)): 1, (False, season.NOT_FALLEN, ""): 7999, (False, season.NO_RANK, ""): 1000}


def test_a_week_with_nothing_out_of_season_says_so_and_names_the_words_that_are_close(world, tmp_path):
    """一款都没判出来的那一周,看得出是「还没到」还是「没有」:快到线的词连同占比列出来(节后头两周排名还在往下掉)。"""
    world[0]["goods"] = {}
    text = _run(tmp_path)
    # 标题读不到了,南瓜那一款认不出词:它自己三条都满足,落进对照里(常年货里碰巧满足的就是这样数出来的)
    control = CAL_SAID + "  对照:不带退潮词也不带季节词的在架款 9,000 款里,1 款(0.0%)自己的排名也大跌、掉出了前一成、掉下来以后没卖出过;带退潮词的常年货被错判的机会拿这个比例估\n"
    assert ("▍过季:没有(排名收到 12-07 那一周,全部货里 4.0% 的排名比近一个季度掉了 3 倍以上)\n" + control + "▍") in text and "快到线的词" not in text
    world[0]["tide"].near = {"xmas": (400, 150), "node:77": (90, 40), "gift": (600, 180), "few": (40, 25)}
    # 40 款里 25 款大跌,实际占比过了半,可是款数少:没过线的是保守估计(47%),两个数都要写,不然读的人以为 62% 还「没过半」
    assert ("▍过季:没有(排名收到 12-07 那一周,全部货里 4.0% 的排名比近一个季度掉了 3 倍以上)\n" + control
            + "  快到线的词(算不算退潮看保守估计,就是 95% 把握的下限,要到 50%;款数少的词,实际占比过了半也可能是碰巧,不算):"
            "「few」40 款里 62%(保守估计 47%)、「亚马逊类目 77」90 款里 44%(保守估计 35%)、「xmas」400 款里 38%(保守估计 33%)、"
            "「gift」600 款里 30%(保守估计 26%)\n▍") in _run(tmp_path)
    world[0]["tide"].terms = {}
    assert control in _run(tmp_path)                                            # 一个退潮词都没有的那几个月也照数:平时的底数就是这么来的
    world[0]["orders"] = [*world[0]["orders"], ("A001", "B000000010", "B000000010", _at(3), 20.0, "PO-JUST-SOLD")]
    assert control.replace("1 款(0.0%)", "0 款(0.0%)") in _run(tmp_path)        # 三天前还卖出过的不算:和判过季问的是同一句


def test_the_rank_check_fails_only_when_nothing_can_be_judged():
    """数据确认里「亚马逊排名」那一行:没收到上一周或上上周、或者一条排名线都算不出来,是不通过(本周谁也判不了过季);
    只是有排名的在架款不到一半,是提示。"""
    check = lambda tide, weekly=0.9: sr._ranks_check(tide, weekly, AS_OF)[1:]      # noqa: E731
    line = "收到上一周或上上周,50% 以上的在架款有排名"
    assert check(_tide()) == ("收到 12-07 那一周,90% 的在架款那一周或前一周有排名", line, "通过",
                               "没有排名的在架款本周判不了排名大跌那一条,按季节日历的照判")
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
    said = "\n".join(wf._traffic_lines(rows + gone, {"views": {**views, ("A001", "S5"): (0, 0)}, "seen_to": {"A001": AS_OF}, "seen_days": {}},
                                       {"STALE"}, 0, True))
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
        {"silent": True}, {"online": 0, "gmv30": 0.0, "slots": 0.0})}
    assert said == set(wf.FIRST)


def test_a_store_without_a_target_is_still_reviewed(world, tmp_path, monkeypatch):
    _limits(monkeypatch, gmv=None, orders=None)
    text = _run(tmp_path)
    assert "没有一家店填了目标销售额" in text and "没填目标" in text and "流量不好 1,908" in text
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
    monkeypatch.setattr(wf.sr, "load", lambda c, stores, selling, win, now, stopped: seen.append((now, selling)) or raw)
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
    assert [p.name for p in tmp_path.iterdir()] == ["数据确认.csv"] and len(_read(tmp_path / "数据确认.csv")) == 14


def test_stale_orders_stop_the_two_classes_that_look_at_sales(world, tmp_path):
    """订单没同步 = 看不出最近卖没卖过:流量不好、过季本周都不判(刚卖出过的会被当成没人买),断货和高退货照下,摘要说得出为什么。"""
    world[0]["order_sync"] = sr.MAX_STALE_H + 1
    world[0]["tide"].first["B000000000"] = WEEK
    text = _run(tmp_path)
    assert text.startswith("⚠") and "订单同步" in text.splitlines()[0] and "流量不好" not in text.splitlines()[0] and "过季" not in text.splitlines()[0]
    assert {r["原因"] for r in _read(tmp_path / "retire_plan.csv")} == {"周初已排队", "持续断货", "高退货"}
    assert "▍过季:本周不判(订单没同步,看不出最近和季后卖没卖过,先跑 order_sync)" in text and "在架的本周不判" in text
    row, = (r for r in _read(tmp_path / "数据确认.csv") if r["检查"] == "订单同步")
    assert "也不判过季,先跑 order_sync" in str(row)
    goods = _read(tmp_path / "在架逐款.csv")                                     # 掉下来以后卖没卖过看不出来:那两列也空着
    assert {r[c] for r in goods for c in wf.RANKED[1:]} == {""} and [r["ASIN"] for r in goods if r[wf.RANKED[0]]] == ["B000000000"]
    world[0]["order_sync"] = sr.MAX_STALE_H
    assert "▍过季:本周不判" not in _run(tmp_path) and "过季" in {r["原因"] for r in _read(tmp_path / "retire_plan.csv")}
    assert season.FALLEN in {r[wf.RANKED[1]] for r in _read(tmp_path / "在架逐款.csv")}


def _rate(money, orders, n=1000):
    r = lv.Rate()
    for i in range(n):
        r.add(money / orders if i < orders else 0.0, 30, int(i < orders))
    return r


def test_a_restock_direction_that_fails_the_replay_is_not_used(world, tmp_path, monkeypatch):
    """高产格子的新款没有明显卖得更好:本周谁也不算高产格子,下架照旧。"""
    monkeypatch.setattr(wf.sr, "backtest", lambda *a: (lv.Check([lv.Month(good=_rate(800.0, 40), rest=_rate(780.0, 39))]), [AS_OF]))
    text = _run(tmp_path)
    assert "补货方向回测没过" in text.splitlines()[0] and "流量不好 1,908" in text.splitlines()[0] and "没过回测,本周不用" in text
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

    def item(self, sku, listed, status="PUBLISHED", missing=None, events=(), replaces=None, asin=None, why=None, qty=None):
        self.cur.execute("INSERT INTO catalog.walmart_items(store,sku,product_name,price,published_status,last_seen_at,"
                         "missing_since,created_at,unpublished_reasons,avail_qty) VALUES (%s,%s,'t',20,%s,now(),%s,%s,%s,%s)",
                         (self.st, sku, None if missing is not None else status, None if missing is None else _at(missing), _at(listed), why, qty))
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

    def load(self, now=False, stopped=None):
        win = {"as_of": "2026-12-20 00:00:00+00", "days": 90, "day": "2026-12-20"}
        return sr.load(self.cur.connection, [self.st], {self.st}, win, now, stopped)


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


def test_high_yield_goods_in_hand_on_a_real_database(shop, monkeypatch, tmp_path):
    """手里的高产货:卖过的、落在高产格子里的;过审、两周内采到过、过得了硬闸的才算,过季款、季末的都不算,卖过也一样。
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

    calendar = tmp_path / "soon.csv"                                           # 往年的结束日推到今年,是下一周:正在季末
    calendar.write_text(f"搜索词,别的写法,单独出现不算、要再配一个词,只拦候选、不拿它下架,往年旺季结束的那个周六,旺季一般几周\nvorpal,,,,"
                        f"{today - dt.timedelta(weeks=103)} / {today - dt.timedelta(weeks=51)},6\n", encoding="utf-8")
    monkeypatch.setattr(season.paths, "season_calendar_file", lambda: calendar)

    def goods(asin, rank="#9 in Office Products", brand="", ago=1, status="approved", title="mug", lead=3, sold=0, sold_ago=40, stock=50, pt=pt):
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
    goods("B0STOCKSOO", title="Vorpal Mug")                                    # 季末:还排在前一成也先不上
    goods("B0STOCKSLD", title="Vorpal Bowl", sold=1)                           # 季末:卖过也先不上
    goods("B0STOCKLAT", brand="Mine", lead=9)                                  # 归属店货期不收
    goods("B0STOCKOTH", brand="Theirs")                                        # 归一家不参与的店
    goods("B0STOCKHAS")                                                        # 已在架
    goods("B0STOCKPIN")                                                        # 品牌没主,这一款占在本店
    goods("B0STOCKUNP", brand="Mine")                                          # 归属店目录里已经有、不可售:派不了工
    goods("B0STOCKNPT", pt="unknown")                                          # 沃尔玛类目没对上:进不了候选池
    monkeypatch.setattr(sr.claims, "load_active", lambda conn, kind: (
        {sr.brand_key.brand_key("Mine", None): shop.st, sr.brand_key.brand_key("Theirs", None): "GONE"} if kind == sr.claims.BRAND
        else {"B0STOCKPIN": shop.st}))
    row = lambda c, w: {"亚马逊类目": c, "采购价(美元)": "整个类目", "每货位月销售额(美元)": 1.2, "补货方向": w}      # noqa: E731
    look = sr.refill([row("Office Products", "多补"), row("Home & Kitchen", "不再补")])
    cfg = {shop.st: {"categories": [], "channel": "FBA", "lead_limit": 5.0}}
    mine = {(shop.st, "B0STOCKUNP"), ("OTHER", "B0STOCKNEW")}                  # 别家店目录里有不碍事
    dropped = {}
    got = {x["asin"]: x for x in sr.stock(cur.connection, cfg, {"B0STOCKHAS"}, mine, look, today, dropped=dropped) if x["asin"].startswith("B0STOCK")}
    # 没进手里的各卡在哪一步(找回清单照写);没过审的、两周内没采到的、已经在架的不在里面,调用方自己知道
    assert {a: why for a, why in dropped.items() if a.startswith("B0STOCK")} == {
        "B0STOCKLOW": sr.NOT_GOOD, "B0STOCKXMS": "过季,先不上", "B0STOCKSOO": "季末,先不上", "B0STOCKSLD": "季末,先不上", "B0STOCKOUT": "候选池硬闸:库存不足", "B0STOCKNPT": sr.NO_TYPE}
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
    pool = sr.product_pool.load(cur.connection, sr.alloc_survey.sales_window(), asins=["B0STOCKXMS", "B0STOCKSTL", "B0STOCKNEW", "B0STOCKTOP", "B0STOCKSOO"])
    assert pool["season"] == {"B0STOCKXMS": "过季(带「pumpkin」的 40 款里 75% 的排名比近一个季度掉了 3 倍以上;这一类刚过季,先不上)",
                              "B0STOCKSOO": "季末(带季节词「vorpal」,按往年这一季快结束了、或者刚结束,现在上已经晚了,先不上)"}      # 分配用的是同一条
    assert len(pool["pool"]) == 5 and pool["season_err"] is None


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


def test_the_recover_list_and_stock_counts_on_a_real_database(shop):
    """真库一轮:「结束日期已过」看全文认、下架日期从事件账本来;停了的店里卖过的款不管还在不在架都取;在架的款有没有库存按店数;
    日报里有库存的款数带得出来。"""
    st, item, order, day = shop.st, shop.item, shop.order, lambda n: AS_OF - dt.timedelta(days=n)      # noqa: E731
    down = [(90, "item_appeared", UP), (4, "status_changed", DOWN)]
    item("B0ENDED001", 90, "UNPUBLISHED", events=down, why=ENDED)
    item("B0ENDED002", 90, "UNPUBLISHED", events=down, why=ENDED + "; This item is prohibited and not eligible for appeal.")
    item("B0ENDED003", 90, "UNPUBLISHED", why=ENDED)                                              # 账本里没有它哪天下来的
    item("B0INSTOCK1", 90, qty=5), item("B0INSTOCK2", 90, qty=1), item("B0NOSTOCK2", 90, qty=0), item("B0UNKNOWN1", 90)
    for sku in ("B0ENDED001", "B0ENDED002", "B0ENDED003", "B0INSTOCK1"):
        order(sku, 6, sku)
    off = _Shop(shop.cur)
    off.st, off.n = "SR_SANDBOX_OFF", 1000
    off.item("B0OFFLIVE1", 90, qty=3), off.item("B0OFFGONE1", 90, missing=20), off.item("B0OFFIDLE1", 90)
    off.order("B0OFFLIVE1", 10, "B0OFFLIVE1"), off.order("B0OFFGONE1", 30, "B0OFFGONE1"), off.order("B0OFFOLD01", 95, "B0OFFOLD01")
    for ago, stock in ((3, 45), (2, None), (1, 12)):
        shop.day(ago, "ACTIVE", 50, stock)
    raw = shop.load(stopped={off.st: "店铺状态 SUSPENDED"})
    assert raw["stocked"] == {st: (2, 1, 1)}                                                      # 不可售的、别的店的不数;没读到库存的单列
    assert raw["qty"] == {(st, "B0INSTOCK1"): 5, (st, "B0INSTOCK2"): 1, (st, "B0NOSTOCK2"): 0, (st, "B0UNKNOWN1"): None}      # 逐款的同一份:没读到是 None
    assert {(AS_OF - d).days: n for (_s, d), n in raw["in_stock"].items()} == {3: 45, 2: None, 1: 12}
    assert {r[1]: r[5] for r in raw["lost"]}["B0ENDED001"] == ENDED and len(ENDED) > 200            # 不可售原因取全文
    lost = {x["sku"]: x for x in sr.lost_items(raw, AS_OF)}
    assert {k: (x["who"], x["at"]) for k, x in lost.items()} == {
        "B0ENDED001": ("结束日期已过", day(4)), "B0ENDED002": ("沃尔玛下架", day(4)), "B0ENDED003": ("结束日期已过", None),
        "B0OFFLIVE1": ("店铺停了", None), "B0OFFGONE1": ("店铺停了", day(20))}                      # 停了的店:还在架的也列,90 天以前卖的不列
    assert lost["B0OFFLIVE1"]["why"] == "店铺状态 SUSPENDED;这一款在店里还挂着,没被下架" and lost["B0ENDED001"]["why"] == ENDED[:200]
    assert (lost["B0OFFLIVE1"]["on"], lost["B0OFFGONE1"]["on"], lost["B0OFFGONE1"]["why"]) == (True, False, "店铺状态 SUSPENDED")      # 库里读出来的那一行认得出还挂着
    said = {c[0]: c for c in sr.confirm(raw, sr.build(raw, AS_OF), [st], AS_OF)[0]}
    assert said["卖过的款还在不在架"][1] == f"近 30 天卖过的 4 款里,3 款(75%)现在不在架,其中 2 款是结束日期已过;占比最高的店:{st} 75%(4 款里 3 款)"
    assert said["有库存的在架款"][1] == "全公司 67% 的在架款有库存(1 款没读到库存,没算)" and said["有库存的在架款"][3] == "通过"
    assert shop.load()["stopped"] == {} and "B0OFFLIVE1" not in {r[1] for r in shop.load()["lost"]}      # 没说哪家店停了:只看参与的店


def test_days_without_stock_come_from_the_stock_changes_we_made(shop):
    """真库一轮:近 60 天里库存是 0 的天数、此刻的零是不是维护链清的,都从维护链改库存的记录里来。没判生效的只信它改之前是多少;
    只是建议的、改价的、别的店的都不算。"""
    st = shop.st

    def change(sku, ago, old, new, status="confirmed", code="", action="inventory", store=st, **more):
        shop.cur.execute("INSERT INTO ops.dispositions(store,sku,source,action,category,status,executed_at,detail) VALUES (%s,%s,'maint',%s,%s,%s,%s,%s)",
                         (store, sku, action, code, status, None if ago is None else _at(ago, 0), json.dumps({"old": old, "new": new, **more})))

    def days(**kw):
        return {r["sku"]: r["empty"] for r in sr.build(shop.load(**kw), AS_OF, bool(kw)) if r["empty"]}
    for sku in ("B0EMPTYNOW", "B0REOPENED", "B0EMPTYGAP", "B0EMPTYTWO", "B0NOEFFECT", "B0PRICED01", "B0SUGGEST1", "B0LONGAGO1", "B0QTYDOWN1",
                "B0LATELOOK", "B0RETRIED1", "B0NODEOLD1", "B0NODENEW1"):
        shop.item(sku, 90, qty=5)
    change("B0EMPTYNOW", 20, 8, 0)                                            # 20 天前改成 0,一直没改回来
    change("B0REOPENED", 7, 0, 9)                                             # 7 天前才放开:前面 53 天都是 0
    change("B0EMPTYGAP", 30, 8, 0), change("B0EMPTYGAP", 26, 0, 8)            # 中间断了 4 天
    change("B0EMPTYTWO", 50, 0, 8), change("B0EMPTYTWO", 40, 8, 0), change("B0EMPTYTWO", 35, 0, 3), change("B0EMPTYTWO", 2, 3, 0, "executing")
    change("B0NOEFFECT", 20, 8, 0, "ineffective"), change("B0SUGGEST1", None, 8, 0, "suggested")      # 没清成的不算零
    change("B0PRICED01", 20, 8, 0, action="price"), change("B0PRICED01", 20, 8, 0, store="SR_SANDBOX_OFF")
    change("B0LONGAGO1", 70, 0, 8), change("B0QTYDOWN1", 20, 9, 4)
    change("B0LATELOOK", 9, 0, 8, "ineffective")                              # 放开卖的那一条扫得太早、判了没生效:改之前是 0 这件事照信
    change("B0RETRIED1", 12, 0, 8, "ineffective"), change("B0RETRIED1", 5, 0, 8)      # 头一次真没改成,又发了一次
    change("B0NODEOLD1", 9, 0, 8, "ineffective", ship_node="N1")              # 配了维护仓库的:那个 0 只是那个仓的,没生效的整条不看
    change("B0NODENEW1", 9, 0, 8, ship_node="N1")
    want = {"B0EMPTYNOW": 20, "B0REOPENED": 53, "B0EMPTYGAP": 4, "B0EMPTYTWO": 10 + 5 + 2, "B0LATELOOK": 51, "B0RETRIED1": 55, "B0NODENEW1": 51}
    assert days() == want
    assert {r["sku"]: r["d60"] for r in sr.build(shop.load(), AS_OF)}["B0REOPENED"] == 60      # 可卖天数不扣它
    change("B0EMPTYNOW", -0.5, 0, 6), change("B0QTYDOWN1", -0.5, 0, 6)         # 截止日以后才放开的也要认得出,钉住截止日的跑也一样
    want["B0QTYDOWN1"] = 20                                                   # 从 9 改成 4 以后什么时候成了 0 没留下记录:从改成 4 那天数起
    assert days() == days(now=True) == want


def test_days_the_whole_store_was_shut_are_not_counted_twice(shop):
    """整店停售、这一款中途下架的那几天已经不在近 60 天可卖天数里了:那几天库存是 0 不再扣第二遍。改过码的接着旧码的记录。"""
    def change(sku, ago, old, new):
        shop.cur.execute("INSERT INTO ops.dispositions(store,sku,source,action,status,executed_at,detail) VALUES (%s,%s,'maint','inventory','confirmed',%s,%s)",
                         (shop.st, sku, _at(ago, 0), json.dumps({"old": old, "new": new})))
    for ago in range(1, 60):
        shop.day(ago, "ACTIVE", 50, 0 if 31 <= ago <= 40 else 45, 1)
    shop.item("B0SHUTALL1", 90, qty=5), change("B0SHUTALL1", 40, 8, 0), change("B0SHUTALL1", 28, 0, 8)
    shop.item("B0RECODED2", 20, qty=5, replaces="B0RECODED1", asin="B0RECODED1")
    change("B0RECODED1", 15, 0, 8)
    raw = shop.load()
    rows = {r["sku"]: r for r in sr.build(raw, AS_OF)}
    assert (rows["B0SHUTALL1"]["d60"], rows["B0SHUTALL1"]["empty"]) == (50, 2)      # 库存是 0 的 12 天里有 10 天整店都停着
    assert {k for _s, k, *_ in raw["empty"]} == {"B0SHUTALL1", "B0RECODED2"}


def test_whether_the_system_zeroed_the_stock_comes_from_the_last_change(shop):
    """真库一轮:此刻库存是 0 的款,最近一次改库存的记录是维护链改成 0 的,才算系统清的,多久以前清的都算,判了没生效的也算(此刻就是 0)。
    整店清零是所有者自己定的、后来又要改回有货的(没提交成也算)、没有记录的都不算。此刻有库存的不取。"""
    def change(sku, ago, old, new, code="", status="confirmed", now=None, sent=True):
        shop.cur.execute("INSERT INTO ops.dispositions(store,sku,source,action,category,status,suggested_at,executed_at,detail,sources)"
                         " VALUES (%s,%s,'maint','inventory',%s,%s,%s,%s,%s,%s)",
                         (shop.st, sku, code, status, _at(ago, 0), _at(ago, 0) if sent else None, json.dumps({"old": old, "new": new}),
                          json.dumps({"maint": {"code": now}} if now else {})))
    for sku in ("B0ZEROLEAD", "B0ZEROBARE", "B0ZEROALL1", "B0ZEROHAND", "B0ZEROFAIL", "B0ZERONONE", "B0ZEROBACK", "B0ZEROGONE", "B0ZEROTURN", "B0ZEROTURS"):
        shop.item(sku, 200, qty=0)
    shop.item("B0HASSTOCK", 200, qty=3), shop.item("B0UNKNOWN1", 200)
    change("B0ZEROLEAD", 150, 8, 0, "lead_days"), change("B0ZEROBARE", 30, 8, 0)
    change("B0ZEROALL1", 30, 8, 0, "stockzero")
    change("B0ZEROHAND", 30, 8, 0, "lead_days"), change("B0ZEROHAND", 20, 0, 8)
    change("B0ZEROFAIL", 30, 8, 0, "lead_days", "ineffective")                # 目录三天没扫到、扫得太早都会判没生效,可是此刻就是 0
    change("B0ZEROBACK", 30, 8, 0, "lead_days"), change("B0ZEROBACK", 2, 0, 8, status="suggested", sent=False)      # 正要改回有货,还没提交成
    change("B0ZEROGONE", 30, 8, 0, "lead_days"), change("B0ZEROGONE", 2, 0, 8, status="withdrawn", sent=False)      # 那条建议撤了
    change("B0ZEROTURN", 30, 8, 0, "lead_days", now="stockzero"), change("B0ZEROTURS", 30, 8, 0, "stockzero", now="below_min")      # 换过原因的看现在这个
    shop.item("B0ZERONEW1", 10, qty=0, replaces="B0ZEROOLD1", asin="B0ZEROOLD1"), change("B0ZEROOLD1", 30, 8, 0, "lead_days")      # 改过码的接着旧码
    change("B0HASSTOCK", 30, 8, 0, "lead_days"), change("B0UNKNOWN1", 30, 8, 0, "lead_days")
    raw = shop.load()
    want = {**dict.fromkeys(("B0ZEROLEAD", "B0ZEROFAIL", "B0ZEROGONE", "B0ZERONEW1"), "lead_days"), "B0ZEROBARE": "?", "B0ZEROTURS": "below_min"}
    assert raw["zeroed"] == {(shop.st, k): code for k, code in want.items()}
    assert {r["sku"]: r["zeroed"] for r in sr.build(raw, AS_OF) if r["zeroed"]} == want


def test_titles_ranks_and_page_views_come_from_the_database(shop):
    """真库一轮:过季按亚马逊标题和每周收的排名认(沃尔玛的商品名里看不出来),没人看的按两张浏览量表认,都进处置;卖过的不下。"""
    from services import item_traffic
    for sku in ("B0SRXMASS1", "B0SRNOVIEW", "B0SRSEEN01", "B0SRSOLD01"):
        shop.item(sku, 90, events=[(90, "item_appeared", UP)], qty=9)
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
    half, before = shop.load(), last - dt.timedelta(days=30)
    assert half["seen_to"] == {} and half["seen_days"] == {shop.st: (last, None)}                # 只有近 30 天那张:不够判,
    assert half["views"][shop.st, "B0SRSEEN01"] == (1, None)                                     # 可是有的那一格照样带出来
    rows = sr.build(half, AS_OF)
    lv.judge(rows, lv.fit(rows))
    sr.arrange([r for r in rows if r["online"]], {}, {}, {}, half["views"], {shop.st: {"retire": 300}},
               {shop.st: {"most": 5, "limit": 5, "waiting": 0}}, AS_OF)
    assert {r["sku"]: r["act"] for r in rows if r["sku"] == "B0SRNOVIEW"} == {"B0SRNOVIEW": lv.KEEP}      # 缺一份:没人看的也不判
    item_traffic.save(shop.cur.connection, shop.st, before, dict(seen, B0SRSEEN01=0), [last, before])
    raw = shop.load()
    assert raw["seen_to"] == {shop.st: last} and raw["views"][shop.st, "B0SRSEEN01"] == (1, 0) and raw["seen_days"] == {shop.st: (last, before)}
    rows = {r["sku"]: r for r in sr.build(raw, AS_OF)}
    assert (rows["B0SRXMASS1"]["title"], rows["B0SRXMASS1"]["node"], rows["B0SRNOVIEW"]["title"]) == ("Pumpkin Mug", "1055398,284507", "t")
    tide = raw["tide"]
    assert (tide.week, tide.tops, tide.terms) == (WEEK, {"Home & Kitchen": 400}, {"pumpkin": (40, 30, WEEK, WEEK)})
    assert tide.own == {**{a: (9000, 1000, None, "Home & Kitchen", WEEK, WEEK) for a in ("B0SRXMASS1", "B0SRSEEN01")},     # 两款都掉了,带退潮词的只有一款
                        "B0SRLOST01": (700, 700, None, "Home & Kitchen", WEEK, WEEK)}
    assert tide.past == {"B0SRLOST01": {"Home & Kitchen": (700, None)}}                             # 不在架的那一款:近半年的水平读进来了
    began = WEEK - dt.timedelta(weeks=4)                                                            # 各款最早哪一周有排名、排名周表最早的一周:同一次一起读回来
    assert tide.start == began and set(tide.first) == set(tide.own) and tide.first["B0SRLOST01"] == WEEK - dt.timedelta(weeks=3)
    assert (tide.lack(), [m.term for m in tide.marks]) == (None, ["zzyx qwib"])
    assert tide.facts("B0SRSEEN01", AS_OF) == (began, season.FALLEN, WEEK)                          # 不带退潮词的那一款:它自己上周掉下去了,在架逐款里看得出来
    assert [c[3] for c in sr.confirm(raw, list(rows.values()), [shop.st], AS_OF)[0] if c[0] == "亚马逊排名"] == ["通过"]
    lv.judge(rows.values(), lv.fit(list(rows.values())))
    sold, seen = rows["B0SRSOLD01"], rows["B0SRSEEN01"]                                             # 同一格、同样可卖 90 天:本店卖过一单的估得高
    assert (sold["own"], sold["quiet"], seen["own"], seen["quiet"]) == (1, 90, 0, 90) and sold["est"] > seen["est"] > 0
    fill = sr.arrange(list(rows.values()), {}, {}, {}, raw["views"], {shop.st: {"retire": 300}},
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
