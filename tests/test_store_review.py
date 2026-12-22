"""每周店铺诊断与下架计划(services/store_review + workflows/store_review)。

守的是口径:窗口左右端、停售日怎么扣、离开货架的款怎么算、回测时不许偷看后来的事、处置的先后次序、
下架的都补得上,以及产出的 retire_plan.csv 能直接交给 retire_push。
"""

import contextlib
import csv
import datetime as dt
import json
import os
import random
import socket

import pytest

from services import listing_value as lv
from services import store_review as sr
from workflows import retire_push, store_review as wf

AS_OF = dt.date(2026, 12, 20)
UTC = dt.timezone.utc


def _at(days_ago, hour=12, tz=UTC):
    return dt.datetime(2026, 12, 20, hour, tzinfo=tz) - dt.timedelta(days=days_ago)


def _raw(**kw):
    raw = {"items": [], "gaps": [], "orders": [], "kpi": [], "returns": [], "queued": [], "seen": {"A001": (1.0, 1)},
           "stale": set(), "order_sync": 1.0, "upc_free": 100, "snaps": [], "oos": [], "lost": []}
    raw.update(kw)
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
    assert (r["o30"], r["o60"], r["o_prev"], r["sold"]) == (2, 4, 4, 6)          # 截止日当天、181 天前的都不算
    assert (r["gmv30"], r["gmv60"]) == (20.0, 40.0)
    assert (r["d30"], r["d60"], r["quiet"], r["sell_days"]) == (30, 60, 180, 200)


def test_days_are_cut_in_utc_whatever_the_session_time_zone():
    east = dt.timezone(dt.timedelta(hours=8))
    late = dt.datetime(2026, 11, 20, 7, 30, tzinfo=east)                # UTC 还是 11-19
    assert _one(items=[_item()], orders=[("A001", "B0AAAAAAAA", None, late, 10.0)])["o_prev"] == 1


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
    """截止日零点以后刚卖出的:不进任何窗口,但算「卖过」,不会被判低产。钉住截止日的跑看不见它。"""
    raw = _raw(items=[_item()], orders=[("A001", "B0AAAAAAAA", None, _at(-0.1), 9.0), ("Z999", "X", "B0AAAAAAAA", _at(-0.1), 9.0)])
    r = sr.build(raw, AS_OF, now=True)[0]
    assert (r["sold"], r["o30"], r["o60"]) == (2, 0, 0) and sr.build(raw, AS_OF)[0]["sold"] == 0


def test_listings_that_left_the_shelf_keep_their_exposure():
    r = _one(items=[_item(online=False, off=20)], orders=[("A001", "B0AAAAAAAA", "B0AAAAAAAA", _at(25), 9.0)])
    assert not r["online"] and (r["d30"], r["d60"], r["o30"]) == (10, 40, 1)


def test_an_order_in_another_store_still_marks_the_product_as_sold():
    r = _one(items=[_item()], orders=[("Z999", "X", "B0AAAAAAAA", _at(3), 9.0)])
    assert r["sold"] == 1 and r["o60"] == 0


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


@pytest.mark.parametrize("text, want", [
    ("#16,324 in Kitchen & Dining (See Top 100 in Kitchen & Dining) #341 in Food Container Sets", (16324, "Kitchen & Dining")),
    ("#5 in Patio, Lawn & Garden | #1 in Hoses", (5, "Patio, Lawn & Garden")), ("N/A", (None, None)), (None, (None, None))])
def test_parse_rank_takes_the_top_level_category(text, want):
    assert sr.parse_rank(text) == want


def test_no_stock_needs_evidence():
    assert sr.no_stock("out_of_stock", None) and sr.no_stock(None, 0)
    assert not sr.no_stock("in_stock", 0) and not sr.no_stock(None, None)


def test_fixed_rules_keep_the_owner_thresholds():
    oos, bad = sr.fixed_rules(_raw(oos=[("A", 3, 7), ("B", 2, 9), ("C", 5, 6)], returns=[("D", 10, 4), ("E", 9, 9), ("F", 10, 3)]))
    assert set(oos) == {"A"} and set(bad) == {"D"}
    assert [sr.return_verdict(*x) for x in ((10, 4), (10, 3), (9, 9), (0, 0))] == ["高退货", "正常", "观察", "观察"]


# ── 数据确认 ────────────────────────────────────────────────────────────────

def test_confirm_blocks_only_stale_catalog_and_stale_orders():
    kpi = [(s, AS_OF - dt.timedelta(days=d), False) for s in ("A001", "A002") for d in range(1, 31)]
    raw = _raw(items=[_item(), _item(store="A002")], kpi=kpi, seen={"A001": (5.0, 1), "A002": (15.0, 1)}, stale={"A002", "Z999"})
    rows = sr.build(raw, AS_OF)
    checks, stale, ok = sr.confirm(raw, rows, ["A001", "A002"], AS_OF)
    state = {c[0]: c[3] for c in checks}
    assert stale == {"A002"} and ok and state["目录同步"] == "不通过" and state["订单同步"] == "通过"      # 没跟上这一轮的店
    assert state["采集新鲜"] == state["字段齐全"] == "提示"                    # 没采到只提示,不挡
    assert state["整店停售"] == state["离开货架的日子"] == "通过"
    assert not sr.confirm(dict(raw, order_sync=None), rows, ["A001"], AS_OF)[2]
    assert not sr.confirm(dict(raw, order_sync=40.0), rows, ["A001"], AS_OF)[2]
    old = dict(raw, seen={"A001": (50.0, 1), "A002": (50.0, 1)}, stale=set())
    assert sr.confirm(old, rows, ["A001", "A002"], AS_OF)[1] == {"A001", "A002"}                  # 所有店都太久没同步


def test_confirm_does_not_blame_a_new_store_for_its_age():
    """12 天前才上第一款的店:目录不算过期,日报只有 12 天也不算缺。"""
    kpi = _kpi("A001", back=40) + _kpi("NEW", back=12)
    raw = _raw(items=[_item(), _item(store="NEW", listed=12)], kpi=kpi, seen={"A001": (5.0, 1), "NEW": (5.0, 1)})
    checks, stale, _ok = sr.confirm(raw, sr.build(raw, AS_OF), ["A001", "NEW", "EMPTY"], AS_OF)
    said = {c[0]: c for c in checks}
    assert not stale and said["日报覆盖"][3] == "通过"
    raw["kpi"] = _kpi("A001", back=40) + _kpi("NEW", back=5)
    assert "NEW" in {c[0]: c for c in sr.confirm(raw, [], ["A001", "NEW"], AS_OF)[0]}["日报覆盖"][1]


def test_confirm_reports_what_the_model_cannot_see():
    """按停售推断的天数、查不到哪天离开的款,都要说出来。"""
    orders = [("A001", f"K{i}", None, _at(5), 9.0) for i in range(4)] + [("A001", "OLD", None, _at(70), 9.0)]
    gaps = [("A001", "K0", _at(40), _at(30)), ("A001", "K1", _at(40), _at(30))]                    # K1 后来又走了
    raw = _raw(items=[_item("K0"), _item("K1", online=False, off=3)], gaps=gaps,
               orders=orders, kpi=_kpi("A001", 11, 12, 13) + _kpi("A002"))
    said = {c[0]: c for c in sr.confirm(raw, sr.build(raw, AS_OF), ["A001"], AS_OF)[0]}
    assert "A001 3 天" in said["整店停售"][1] and "其中 3 天没有日报也没有订单" in said["整店停售"][1]
    assert "不在架的 3 款里,2 款查不到" in said["离开货架的日子"][1] and "又回来的 1 款" in said["离开货架的日子"][1]
    assert said["离开货架的日子"][3] == "提示"


def test_measure_counts_slots_by_days_on_the_shelf():
    """刚补满的店不算「店弱」:货位数按近 30 天真正在架的天数算,离开的款也算它在架的那几天。"""
    items = [_item(f"B0OLD{i:05d}") for i in range(100)] + [_item(f"B0NEW{i:05d}", listed=3) for i in range(100)]
    items += [_item(f"B0OFF{i:05d}", online=False, off=15) for i in range(60)]
    items += [_item(f"B0OTH{i:05d}", store="A002") for i in range(140)]
    orders = [("A001", f"B0OLD{i:05d}", None, _at(5), 20.0) for i in range(7)] + [("A001", "B0OFF00000", None, _at(20), 20.0)]
    orders += [("A002", f"B0OTH{i:05d}", None, _at(5), 20.0) for i in range(7)] + [("A002", "B0OTH00001", None, _at(0), 99.0)]
    raw = _raw(items=items, orders=orders)
    rows = sr.build(raw, AS_OF)
    m, avg = sr.measure(raw, rows, lv.fit(rows), {s: {"gmv": 10.0, "cap": 250, "by_dir": False} for s in ("A001", "A002")}, AS_OF)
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
    m, avg = sr.measure(raw, rows, lv.fit(rows), {s: {"gmv": 10.0, "cap": 200, "by_dir": False} for s in ("A001", "A002")}, AS_OF)
    assert m["A002"]["gmv30"] == 0 and m["A002"]["spread"] == pytest.approx((20 / (avg * 150)) ** 0.5)      # 本该出两三单
    d = lv.diagnose(m["A002"], avg)
    assert d["店铺系数"] == 0 and "店铺自身偏弱" not in d["主要短板"] + d["其余短板"] and "还不能确定" in d["其余短板"]


def test_openings_follow_the_directory_when_the_item_cap_binds():
    """有效目标来自商品上限的店,不可售的款也占名额:按目录总数算,在线再少也没有空位。"""
    live, cfg = [{"store": "A001"}] * 60, {"cap": 100, "gmv": 10.0}
    raw = _raw(seen={"A001": (1.0, 95)})
    assert sr.openings(raw, live, {"A001": dict(cfg, by_dir=False), "NEW": dict(cfg, by_dir=True)}) == {"A001": 40, "NEW": 100}
    assert sr.openings(raw, live, {"A001": dict(cfg, by_dir=True)}) == {"A001": 5}
    raw["items"] = [_item(f"B0ONE{i:05d}") for i in range(60)]
    raw["orders"] = [("A001", "B0ONE00001", None, _at(5), 20.0)]
    rows = sr.build(raw, AS_OF)
    m = [sr.measure(raw, rows, lv.fit(rows), {"A001": dict(cfg, by_dir=x)}, AS_OF)[0]["A001"]["blocked"] for x in (True, False)]
    assert m == [True, False]


# ── 处置 ────────────────────────────────────────────────────────────────────

def _low(i, store="A001", ratio=0.1, verdict=lv.LOW):
    return {"store": store, "sku": f"S{i}", "asin": f"B{i}", "verdict": verdict, "why": "低", "ratio": ratio}


LIMIT, OPEN = {"A001": {"retire": 300, "list": 999}}, {"A001": 60}


@pytest.fixture
def no_control(monkeypatch):
    monkeypatch.setattr(sr.lv, "held_out", lambda r: False)


def test_first_matching_rule_wins(no_control):
    rows = [_low(i) for i in range(5)] + [_low(5, verdict=lv.SOLD)]
    sr.arrange(rows, {("A001", "S0"): ("q", "停用")}, {"B0": "o", "B1": "o"}, {"B1": "r", "B2": "r"}, LIMIT, OPEN, share=1)
    assert [r["act"] for r in rows] == [sr.QUEUED, sr.OOS, sr.RETURNS, lv.LOW, lv.LOW, lv.SOLD]
    assert [r["why"] for r in rows] == ["q", "o", "r", "低", "低", "低"]
    assert [r["do"] for r in rows] == ["停用"] + ["删除"] * 5                      # 已排队的照原来的动作写,不改成删除


def test_held_out_listings_stay_as_control_and_take_no_quota(monkeypatch):
    monkeypatch.setattr(sr.lv, "held_out", lambda r: r["sku"] == "S0")
    rows = [_low(0, ratio=0.01)] + [_low(i) for i in range(1, 40)]
    sr.arrange(rows, {}, {}, {}, LIMIT, OPEN)
    assert rows[0]["act"] == sr.CONTROL and sum(r["act"] == lv.LOW for r in rows) == 2      # 40 款的 5%


def test_removals_never_outrun_what_can_be_relisted_in_a_week(no_control):
    """上架额度一天 1 款 = 一周 7 款;已有 4 个空位;断货占 1 → 低产只能再下 2 款,从最差的下起。"""
    rows = [_low(i, ratio=0.5 - i / 100) for i in range(6)]
    sr.arrange(rows, {}, {"B0": "o"}, {}, {"A001": {"retire": 300, "list": 1}}, {"A001": 4}, share=1)
    assert [r["act"] for r in rows] == [sr.OOS, sr.WAIT, sr.WAIT, sr.WAIT, lv.LOW, lv.LOW]
    sr.arrange(rows, {}, {"B0": "o"}, {}, {"A001": {"retire": 0, "list": 999}}, {"A001": 0}, share=1)
    assert sum(r["act"] == lv.LOW for r in rows) == 0


def test_a_store_with_a_stale_catalog_gets_no_yield_removals(no_control):
    rows = [_low(0), _low(1)]
    sr.arrange(rows, {}, {"B1": "o"}, {}, LIMIT, OPEN, stale={"A001"})
    assert [r["act"] for r in rows] == [lv.WATCH, sr.OOS]


def test_lost_items_say_who_took_them_down():
    keys = [("A001", f"K{i}") for i in range(5)]
    raw = _raw(orders=[(s, k, f"B0{k}", _at(5), 10.0 + i) for i, (s, k) in enumerate(keys)]
               + [("A001", "K0", "B0K0", _at(120), 99.0)],                                  # 90 天以前的成交不算
               lost=[("A001", "K0", _at(2), None, None, _at(3), "断货", None, None),
                     ("A001", "K1", _at(2), None, None, None, "持续断货", _at(3), "product_clear"),
                     ("A001", "K2", None, "UNPUBLISHED", "Price rule", None, None, None, None),
                     ("A001", "K3", _at(2), None, None, None, None, None, None),
                     ("A001", "K4", _at(2), None, None, None, None, None, None)],
               snaps=[("B0K3", 9.0, "in_stock", 5, _at(1), ""), ("B0K4", 9.0, "in_stock", 5, _at(40), "")])
    live = [{"online": True, "asin": "B0K2", "store": "A009"}]
    got = {x["sku"]: x for x in sr.lost_items(raw, live, AS_OF)}
    assert [got[k]["who"] for k in ("K0", "K1", "K2", "K3")] == ["系统删除链", "删除表", "沃尔玛下架", "没有删除记录"]
    assert got["K2"]["elsewhere"] == "A009" and got["K3"]["stock_ok"] and not got["K0"]["stock_ok"]
    assert (got["K0"]["orders"], got["K0"]["money"]) == (1, 10.0) and got["K1"]["why"] == "持续断货"
    assert not got["K4"]["stock_ok"]                                                    # 40 天前采到的「有货」说明不了现在


@pytest.mark.parametrize("title, day, want", [
    ("Christmas Tree Skirt", (12, 22), "圣诞"), ("Christmas Tree Skirt", (11, 1), None), ("Kitchen towel", (12, 22), None),
    ("Valentine's Day Decor", (12, 26), None), ("Valentine's Day Decor", (2, 13), "情人节"),
    ("Halloween & Christmas Lights", (11, 1), None), ("Feaster bowl", (7, 1), None)])
def test_off_season_uses_the_selling_window(title, day, want):
    assert sr.off_season(title, dt.date(2026, *day)) == want


# ── 工作流 ──────────────────────────────────────────────────────────────────

def test_scope_says_why_a_store_is_left_out(monkeypatch):
    monkeypatch.setattr(wf.sv, "is_excluded", lambda s: s == "X")
    full = {"gmv": 500.0, "max_online": 5000.0, "setup_limit": 4000.0}
    take, skip = wf.scope({"A": full, "B": dict(full, setup_limit=0.0), "C": dict(full, setup_limit=None),
                           "D": dict(full, gmv=None, setup_limit=9000.0), "E": full, "X": full},
                          set("ABCDEXY"), {"D": "", "E": "SUSPENDED"})
    assert set(take) == {"A", "D"} and take["A"]["cap"] == 4000.0
    assert take["A"]["list"] == wf.LIST_PER_DAY and take["A"]["retire"] == 300
    assert take["A"]["by_dir"] and not take["D"]["by_dir"]                  # 商品上限更小的,空位按目录总数算
    assert take["D"]["gmv"] is None                                         # 没填目标、状态没拿到的店照样算
    assert skip["B"] == skip["C"] == skip["Y"] == "有效目标为 0 或没填"      # 没填和填 0 都不参与
    assert "SUSPENDED" in skip["E"] and skip["X"] == "规划外"


@pytest.mark.parametrize("bad", [{"days": "30"}, {"control": "x"}, {"below": "0"}, {"below": "1.2"}, {"share": "0"}, {"as_of": "昨天"}])
def test_bad_params_are_rejected(bad):
    with pytest.raises(ValueError):
        wf.run(bad)


class _Conn:
    read_only = False


@pytest.fixture
def world(monkeypatch):
    """一家店 9,000 款,一半上架 130 天、一半 45 天:家居几乎不出单,办公出单多;
    外加一款断货、一款高退货、两款已经在删除链里。"""
    rng, items, snaps, orders = random.Random(1), [], [], []
    for i in range(9000):
        sku, office, age = f"B{i:09d}", i % 3 == 0, 45 if i % 2 else 130
        items.append(_item(sku, listed=age, title="Halloween mug" if i == 10 else "mug"))
        snaps.append((sku, 8.0, "out_of_stock" if i == 20 else "in_stock", 0 if i == 20 else 9, _at(1),
                      f"#30,000 in {'Office Products' if office else 'Home & Kitchen'}"))
        orders += [("A001", sku, sku, _at(d), 20.0) for d in range(1, age) if rng.random() < (0.12 if office else 0.004) / 30]
    kpi = [("A001", AS_OF - dt.timedelta(days=d), False) for d in range(1, 91)]
    raw = _raw(items=items, snaps=snaps, orders=orders, kpi=kpi, seen={"A001": (2.0, 9100)}, oos=[("B000000020", 5, 9)],
               returns=[("B000000022", 10, 4), ("B000000023", 5, 5)], queued=[("A001", "B000000041", "缺货", "停用")])
    conn = _Conn()
    monkeypatch.setattr(wf.db, "pg_conn", lambda **k: contextlib.nullcontext(conn))
    monkeypatch.setattr(wf.kpi, "latest_store_status", lambda c: {"A001": "ACTIVE"})
    monkeypatch.setattr(wf.sr, "load", lambda c, stores, win, now: raw)
    monkeypatch.setattr(wf.store_targets, "load_targets",
                        lambda: {"A001": {"gmv": 500.0, "max_online": 9500.0, "setup_limit": 9500.0}})
    monkeypatch.setattr(wf.stores_svc, "enabled_names", lambda: {"A001"})
    monkeypatch.setattr(wf.clear_sheet, "read_rows", lambda: [
        {"rownum": 2, "store": "A001", "sku": "B000000040", "action": "", "reason": "人工", "result": ""},
        {"rownum": 3, "store": "A001", "sku": "B000000046", "action": "删除", "reason": "人工", "result": "成功"}])
    return raw, conn


def _read(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def test_run_writes_a_plan_that_retire_push_accepts(world, tmp_path):
    raw, conn = world
    text = wf.run({"as_of": "2026-12-20", "out": str(tmp_path), "execute": True})
    head = text.splitlines()[0]
    assert conn.read_only is True and head.startswith("✅") and "▍低产规则:判低产的" in text
    assert "照下 4 款(周初已排队 2、持续断货 1、高退货 1)" in head and "低产备选 450 款,有高产款补得上才换" in head
    assert "Office Products > Home & Kitchen" in text and "$-" not in text and "inf" not in text
    assert "大约要 504 个,低产备选每换一款再加一个(最多 450 个) ⚠ 不够" in text                 # 500 个空位 + 照下 4 款
    checks = _read(tmp_path / "数据确认.csv")
    assert checks[0]["检查"] == "参与的店" and [c["检查"] for c in checks[-3:]] == ["基准样本", "补货方向回测", "低产规则回测"]
    assert all(c["状态"] == "通过" for c in checks)
    plan = _read(tmp_path / "retire_plan.csv")
    act = {r["SKU"]: r for r in _read(tmp_path / "在架逐款.csv")}
    assert len(act) == 9000 and act["B000000010"]["过季"] == "万圣节" and act["B000000010"]["处置"] != sr.OOS
    by = {r["SKU"]: r for r in plan}
    assert by["B000000020"]["原因"] == "持续断货" and by["B000000020"]["状态"] == "计划"
    assert by["B000000040"]["来源"] == "周初已排队" and by["B000000040"]["状态"] == "已写入"
    assert (by["B000000040"]["动作"], by["B000000041"]["动作"], by["B000000020"]["动作"]) == ("删除", "停用", "删除")
    assert by["B000000022"]["原因"] == "高退货"
    assert [act[k]["退货判定"] for k in ("B000000022", "B000000023", "B000000024")] == ["高退货", "观察", ""]
    assert act["B000000046"]["处置"] != sr.QUEUED                          # 已经执行过的行不算排队
    low = [r["SKU"] for r in plan if r["原因"] == "货位产出低"]
    est = {k: float(r["预计月销售额(美元)"]) for k, r in act.items() if r["处置"] in (lv.LOW, sr.WAIT)}
    assert len(low) == 450 and all(act[k]["亚马逊类目"] == "Home & Kitchen" for k in low)      # 9,000 款的 5%
    assert max(est[k] for k in low) <= min(est[k] for k in est if k not in set(low))            # 从最低的下起
    assert sum(r["处置"] == sr.CONTROL for r in act.values()) > 200
    todo = [r for r in plan if r["状态"] == "计划"]
    p = tmp_path / "todo.csv"
    with p.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, plan[0].keys())
        w.writeheader()
        w.writerows(todo)
    assert len(retire_push.read_plan(p)) == len(todo)


def test_run_says_where_to_restock(world, tmp_path):
    wf.run({"as_of": "2026-12-20", "out": str(tmp_path)})
    got = _read(tmp_path / "货位产出表.csv")
    assert [(r["亚马逊类目"], r["采购价(美元)"], r["补货方向"]) for r in got] == [
        ("Office Products", "整个类目", "多补"), ("Office Products", "$5-10", "多补"),
        ("Home & Kitchen", "整个类目", "不再补"), ("Home & Kitchen", "$5-10", "不再补")]
    assert int(got[0]["近两个月新上"]) == 1500 and int(got[2]["近两个月新上"]) == 3000
    look = sr.refill(got)                                                    # 写出去的表读得回来
    assert look("#9 in Office Products", 8.0)[0] == "多补" and look("#9 in Home & Kitchen", 8.0)[0] == "不再补"
    diag = _read(tmp_path / "店铺诊断.csv")
    assert len(diag) == 1 and diag[0]["先做什么"] == wf.FIRST[diag[0]["主要短板"]] and diag[0]["空位"] == "500"


def test_refill_finds_the_cell_of_a_candidate():
    row = lambda c, p, v, w: {"亚马逊类目": c, "采购价(美元)": p, "每货位月销售额(美元)": v, "补货方向": w}      # noqa: E731
    look = sr.refill([row("Pet Supplies", "整个类目", "2.0", "多补"), row("Pet Supplies", "$5-10", "0.4", "不再补"),
                      row("Pet Supplies", "$10-15", "3.1", "数据太少"),
                      row("其他类目", "整个类目", "0.9", "少补"), row("其他类目", "$5-10", "1.1", "照常")])
    assert look("#812 in Pet Supplies #3 in Dog Bowls", 7.5) == ("不再补", 0.4)
    assert look("#812 in Pet Supplies", 12)[0] == "数据太少"                  # 这一格有数据、但太少:不拿整个类目的方向顶替
    assert look("#812 in Pet Supplies", 33) == ("多补", 2.0)                 # 没有这个价带
    assert look("#5 in Musical Instruments", 7.5) == ("照常", 1.1)           # 没有单独成行的类目
    assert look("#5 in Musical Instruments", 33) == ("少补", 0.9)
    assert look(None, 7.5) == look("#5 in Pet Supplies", None) == ("数据太少", 0.0)
    assert sr.refill([])("#5 in Pet Supplies", 7.5) == ("数据太少", 0.0)


def test_every_weak_point_has_a_first_step():
    """`diagnose` 能说出的每一种短板,都要有「先做什么」。"""
    s = {"target": 100.0, "cap": 1000, "slots": 950.0, "gmv30": 1500.0, "sell30": 30, "mix": 1.0, "spread": 0.05,
         "young": 0.0, "blocked": False}
    said = {lv.diagnose(dict(s, **kw), 1.6)["主要短板"] for kw in (
        {}, {"sell30": 18}, {"slots": 500.0}, {"slots": 500.0, "blocked": True}, {"mix": 0.5, "gmv30": 750.0},
        {"gmv30": 500.0}, {"gmv30": 500.0, "young": 0.9}, {"target": 9000.0}, {"target": None})}
    assert said == set(wf.FIRST)


def test_a_store_without_a_target_is_still_reviewed(world, tmp_path, monkeypatch):
    monkeypatch.setattr(wf.store_targets, "load_targets", lambda: {"A001": {"gmv": None, "max_online": 9500.0, "setup_limit": 9500.0}})
    text = wf.run({"as_of": "2026-12-20", "out": str(tmp_path)})
    assert "没有一家店填了目标销售额" in text and "没填目标" in text and "低产备选 450 款" in text
    row = _read(tmp_path / "店铺诊断.csv")[0]
    assert row["达成率"] == row["目标(美元/天)"] == row["公司产出÷所需"] == "" and float(row["上满率"]) > 0.8
    assert _read(tmp_path / "数据确认.csv")[0]["状态"] == "提示"
    one = dict(gmv30=900.0, cap=100, target=10.0)
    assert "达成 300%" in wf._company({"A": one, "B": dict(one, target=None)}, 0.5) and "(1 家没填目标" in wf._company({"A": one, "B": dict(one, target=None)}, 0.5)


def test_a_run_without_a_pinned_day_uses_the_present(world, tmp_path, monkeypatch):
    raw, _ = world
    seen = []
    monkeypatch.setattr(wf.sv, "sales_window", lambda *a: {"as_of": "2026-12-20 00:00:00+00", "days": 90, "day": "2026-12-20"})
    monkeypatch.setattr(wf.sr, "load", lambda c, stores, win, now: seen.append(now) or raw)
    wf.run({"out": str(tmp_path)})
    low = next(r["SKU"] for r in _read(tmp_path / "retire_plan.csv") if r["原因"] == "货位产出低")
    raw["orders"].append(("A001", low, low, _at(-0.1), 20.0))
    wf.run({"out": str(tmp_path)})
    assert seen == [True, True]
    assert {r["SKU"]: r["处置"] for r in _read(tmp_path / "在架逐款.csv")}[low] == lv.SOLD         # 今天刚卖出的不下


def test_no_orders_at_all_still_leaves_the_data_check(world, tmp_path):
    world[0]["orders"] = []
    text = wf.run({"as_of": "2026-12-20", "out": str(tmp_path)})
    assert text.startswith("⛔") and "没有任何订单" in text
    assert [p.name for p in tmp_path.iterdir()] == ["数据确认.csv"] and len(_read(tmp_path / "数据确认.csv")) == 8


def test_share_sets_how_much_is_swapped_in_one_week(world, tmp_path):
    n = []
    for share in ("0.01", "0.2"):
        wf.run({"as_of": "2026-12-20", "out": str(tmp_path), "share": share})
        n.append(sum(r["原因"] == "货位产出低" for r in _read(tmp_path / "retire_plan.csv")))
    assert n == [90, 1800]


def test_stale_orders_stop_every_yield_removal(world, tmp_path):
    world[0]["order_sync"] = None
    text = wf.run({"as_of": "2026-12-20", "out": str(tmp_path)})
    assert text.startswith("⚠") and "订单同步" in text.splitlines()[0] and "低产备选" not in text.splitlines()[0]
    assert {r["原因"] for r in _read(tmp_path / "retire_plan.csv")} == {"周初已排队", "持续断货", "高退货"}


def _rate(money, orders, n=1000):
    r = lv.Rate()
    for i in range(n):
        r.add(money / orders if i < orders else 0.0, 30, int(i < orders))
    return r


def test_low_yield_needs_all_three_self_checks(world, tmp_path, monkeypatch):
    """低产规则自己过了还不够:补货方向没过、或本周的基准样本太少,一样不判。"""
    good, low = _rate(800.0, 40), _rate(100.0, 5)
    monkeypatch.setattr(wf.sr, "backtest", lambda *a: (lv.Check([lv.Month(low=low, good=good, rest=_rate(780.0, 39))]), [AS_OF]))
    text = wf.run({"as_of": "2026-12-20", "out": str(tmp_path)})
    assert "补货方向回测没过" in text.splitlines()[0] and "低产备选" not in text.splitlines()[0]
    monkeypatch.setattr(wf.sr, "backtest", lambda *a: (lv.Check([lv.Month(low=low, good=good, rest=low)]), [AS_OF]))
    assert "低产备选 450 款" in wf.run({"as_of": "2026-12-20", "out": str(tmp_path)}).splitlines()[0]
    monkeypatch.setattr(wf.lv, "BENCH_ORDERS", 10 ** 6)
    text = wf.run({"as_of": "2026-12-20", "out": str(tmp_path)})
    assert "基准样本没过" in text.splitlines()[0] and "低产备选" not in text.splitlines()[0]


def test_self_checks_never_print_an_infinite_gap():
    """低产款全在一家店、高产新款全在另一家:没有哪家店比得了,要说清楚,不许印出无穷大。"""
    c = lv.Check([lv.Month(low=_rate(100.0, 5)), lv.Month(good=_rate(800.0, 40), rest=_rate(100.0, 5))])
    said = {r[0]: r for r in wf._self_checks(_rate(800.0, 40), c, [AS_OF])}
    assert "没有哪家店在同一个月里两组都有" in said["低产规则回测"][1] and said["低产规则回测"][3] == "不通过"
    assert "前者多 $" in said["补货方向回测"][1] and "inf" not in str(said)
    assert "没判出低产的款" in wf._self_checks(lv.Rate(), lv.Check([lv.Month(good=_rate(800.0, 40))]), [AS_OF])[-1][1]
    assert wf._self_checks(lv.Rate(), lv.Check(), [])[-1][1] == "历史太短,一次都跑不起来"


def test_low_listings_that_sold_well_afterwards_stop_the_rule(world, tmp_path):
    """上个月判低产的家居款,之后 30 天其实卖得和办公一样好 → 回测不过,本周不判低产。"""
    raw, _ = world
    old = [i[1] for i in raw["items"] if i[5] == _at(130) and int(i[1][1:]) % 3]
    raw["orders"] += [("A001", k, k, _at(4), 20.0) for k in old[::8]]
    text = wf.run({"as_of": "2026-12-20", "out": str(tmp_path)})
    assert text.startswith("⚠") and "低产规则回测" in text.splitlines()[0]
    assert not [r for r in _read(tmp_path / "retire_plan.csv") if r["原因"] == "货位产出低"]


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

    def day(self, ago, status, online):
        self.cur.execute("INSERT INTO ops.store_kpi_daily(store,data_date,store_status,items_online) VALUES (%s,%s,%s,%s)",
                         (self.st, AS_OF - dt.timedelta(days=ago), status, online))

    def load(self, now=False):
        return sr.load(self.cur.connection, [self.st], {"as_of": "2026-12-20 00:00:00+00", "days": 90, "day": "2026-12-20"}, now)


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
    cur.execute("INSERT INTO ops.dispositions(store,sku,source,action,category,reason,status) VALUES (%s,'B0ONLINE01','maint','delete','x','缺货','suggested')", (st,))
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
    assert raw["queued"] == [(st, "B0ONLINE01", "缺货", "删除")] and raw["stale"] == set()
    lost = {x["sku"]: x for x in sr.lost_items(raw, list(rows.values()), AS_OF)}
    assert lost["B0GONE0001"]["who"] == "系统删除链" and lost["B0GONE0001"]["why"] == "价格规则"
    assert "B0ONLINE01" not in lost and wf.scope({st: {"max_online": 9.0, "setup_limit": 9.0}}, {st},
                                                 wf.kpi.latest_store_status(cur.connection))[0]      # 最新一天状态是空的:照算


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
    assert raw["seen"][shop.st][1] == 6 and raw["order_sync"] == pytest.approx(-1)               # 目录总数含不可售的
    assert {x["sku"]: x["why"] for x in sr.lost_items(raw, list(rows.values()), AS_OF)} == {"B0GONE0002": "持续断货"}

    pinned = shop.load()
    then = {r["sku"]: r["online"] for r in sr.build(pinned, AS_OF)}
    assert not then["B0BACKNOW1"] and then["B0GONENOW1"] and "B0NEWTODAY" not in then              # 钉在今天零点,今天的事都不知道
    assert len(pinned["orders"]) == len(raw["orders"]) - 1
