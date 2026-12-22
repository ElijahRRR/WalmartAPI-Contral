"""alloc_plan 限定池预览(-p pool_csv= / -p quota_csv=,2026-11-19 标准选品流程)。"""

import contextlib

import pytest

from services import alloc_sheet
from tests.test_alloc_plan import _Conn, _c
from workflows import alloc_plan as wf


def _wire(monkeypatch, tmp_path, pool, seen):
    monkeypatch.setattr(wf.report_csv.paths, "reports_dir", lambda: tmp_path)
    monkeypatch.setattr(wf.store_targets, "load_targets", lambda: {
        s: {"categories": ["Home"], "channel": "FBA", "max_online": 5000,
            "gmv": 400.0, "orders": 5.0} for s in ("A", "B")} | {
        "Z": {"categories": ["Home"], "channel": "FBA", "max_online": 0,
              "gmv": 400.0, "orders": 5.0}})
    monkeypatch.setattr(wf.stores_svc, "enabled_names", lambda: {"A", "B", "Z"})

    def _load(conn, win, asins=None):
        seen["asins"] = asins
        rows = [c for c in pool if asins is None or c["asin"] in asins]
        seen["scored"] = rows
        return {"pool": [(c["asin"],) for c in rows], "sales": {}, "refund": {},
                "risk": {}, "risk_err": None}
    monkeypatch.setattr(wf.product_pool, "load", _load)
    monkeypatch.setattr(wf.product_pool, "score_all",
                        lambda data, gated_by_asin=None: (seen["scored"], {}))
    monkeypatch.setattr(wf.store_perf, "load", lambda conn, win: {
        s: dict(rec_days=90, active_days=90, avg_online=100, orders=90,
                gross=9000.0, refund=0.0, hist_rows=0, net=9000.0) for s in ("A", "B")})
    monkeypatch.setattr(wf.claims, "load_active", lambda conn, kind: {})
    monkeypatch.setattr(wf, "_pending_delist", lambda *a, **k: {})
    monkeypatch.setattr(wf, "_why_absent", lambda conn, asins: {
        a: (seen.get("why", "审核未过(rejected)"), None) for a in asins})
    monkeypatch.setattr(wf.claims, "claim_many",
                        lambda conn, rows: seen.setdefault("claimed", []).extend(rows))
    monkeypatch.setattr(wf.db, "pg_conn",
                        lambda *a, **k: contextlib.nullcontext(_Conn({"A": 100, "B": 100})))


def _csv(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def test_pool_csv_limits_pool_drops_cutoff_and_reports_absent(monkeypatch, tmp_path):
    pool = [_c(f"B0AAAA{i:04d}", f"brand{i}", 20.0) for i in range(6)]
    seen = {}
    _wire(monkeypatch, tmp_path, pool, seen)
    p = _csv(tmp_path, "pool.csv", "ASIN\nB0AAAA0001\nb0aaaa0002\nB0AAAA0001\nB0MISS0001\n")
    out = wf.run({"pool_csv": p, "execute": False})
    assert seen["asins"] == ["B0AAAA0001", "B0AAAA0002", "B0MISS0001"]
    # 分数 20 < 全库淘汰线 40,限定池缺省不设线 ⇒ 照样进牌堆
    assert "≥ 淘汰线 0" in out and "限定池清单" in out
    assert "限定池里不在候选池:审核未过(rejected) 1" in out
    assert "dry-run:未落任何占用" in out and "claimed" not in seen


@pytest.mark.parametrize("why", ["未审核", "不在库(产品库没有这个 ASIN)"])
def test_pool_csv_refuses_when_pool_not_scraped_or_audited(monkeypatch, tmp_path, why):
    """没采 / 没审的品不是淘汰品:照出预览 = 跳过审核把它们静默丢掉。"""
    pool = [_c(f"B0AAAA{i:04d}", f"brand{i}", 90.0) for i in range(3)]
    seen = {"why": why}
    _wire(monkeypatch, tmp_path, pool, seen)
    p = _csv(tmp_path, "pool.csv", "ASIN\nB0AAAA0001\nB0MISS0002\nB0MISS0001\n")
    out = wf.run({"pool_csv": p, "execute": False})
    assert out.startswith("⛔") and "2 个 ASIN 还没走完采集/审核" in out
    assert f"{why} 2" in out and "B0MISS0001,B0MISS0002" in out
    assert not (tmp_path / "alloc_分配方案.csv").exists() and "claimed" not in seen


def test_quota_csv_overrides_quota_and_room(monkeypatch, tmp_path):
    pool = [_c(f"B0AAAA{i:04d}", f"brand{i}", 90.0 - i) for i in range(30)]
    seen = {}
    _wire(monkeypatch, tmp_path, pool, seen)
    q = _csv(tmp_path, "quota.csv", "店铺,配额\nA,3\nB,0\nZ,0\n")
    out = wf.run({"quota_csv": q, "execute": False})
    assert "本轮可分 3 个货位" in out and "quota_csv 给定配额" in out
    rows = (tmp_path / "alloc_分配方案.csv").read_text(encoding="utf-8-sig")
    assert ",B," not in rows


def test_quota_stores_hand_built_stores(monkeypatch):
    stores = {"A": {"quota": 9, "room": 9}, "B": {"quota": 9, "room": 9}}
    out, basis, total = wf._override_quota(stores, {"A": 4, "B": 0})
    assert out == {"A": {"quota": 4, "room": 4}} and total == 4 and set(basis) == {"A"}
    with pytest.raises(ValueError, match="不在分配范围"):
        wf._override_quota(stores, {"Z": 5})


@pytest.mark.parametrize("extra", [{"execute": True}, {"batch": "10", "execute": False},
                                   {"from_sheet": "1", "execute": False}])
def test_preview_params_refuse_execute_batch_and_sheet(monkeypatch, tmp_path, extra):
    seen = {}
    _wire(monkeypatch, tmp_path, [], seen)
    p = _csv(tmp_path, "pool.csv", "ASIN\nB0AAAA0001\n")
    with pytest.raises(ValueError):
        wf.run({"pool_csv": p, **extra})
    assert "claimed" not in seen and "asins" not in seen


def test_preview_params_rejected_alongside_from_csv(monkeypatch, tmp_path):
    p = _csv(tmp_path, "plan.csv", "店铺,ASIN\nA,B0AAAA0001\n")
    with pytest.raises(ValueError, match="不与"):
        wf.run({"from_csv": p, "pool_csv": p, "execute": False})


def test_empty_preview_value_refuses(monkeypatch, tmp_path):
    seen = {}
    _wire(monkeypatch, tmp_path, [], seen)
    with pytest.raises(ValueError, match="空值"):
        wf.run({"pool_csv": " ", "execute": False})


def test_cutoff_still_refused_on_full_pool(monkeypatch, tmp_path):
    seen = {}
    _wire(monkeypatch, tmp_path, [], seen)
    with pytest.raises(ValueError, match="cutoff"):
        wf.run({"cutoff": "30", "execute": False})


def test_read_csv_helpers_validate(tmp_path):
    p = tmp_path / "x.csv"
    p.write_text("ASIN\nnot-asin\n", encoding="utf-8")
    with pytest.raises(ValueError, match="第 2 行"):
        alloc_sheet.read_asin_list(p)
    p.write_text("店铺,配额\nA,1.5\n", encoding="utf-8")
    with pytest.raises(ValueError, match="配额无效"):
        alloc_sheet.read_store_quota(p)
    p.write_text("店铺,配额\nA,1\nA,2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="重复店铺"):
        alloc_sheet.read_store_quota(p)
    p.write_text("店铺 , 配额\nA,12\n,\n", encoding="utf-8")
    assert alloc_sheet.read_store_quota(p) == {"A": 12}


# ── 限定池逐款表(2026-12-01:几万款的清单要能逐款核对卡在哪)──────────────

def _pool_table(tmp_path):
    import csv
    with open(tmp_path / "alloc_限定池逐款.csv", encoding="utf-8-sig", newline="") as fh:
        return {r["ASIN"]: r for r in csv.DictReader(fh)}


def test_pool_csv_writes_one_row_per_asin_with_reason_category(monkeypatch, tmp_path):
    """清单里每个 ASIN 恰好一行;归属店的四种卡法必须分得开(处置完全不同)。"""
    pool = [_c("B0AAAA0005", "helda", 95.0, cat="Fashion"),   # 品牌归 A,A 不收 Fashion
            _c("B0AAAA0001", "free1", 90.0),                  # 自由流 → A
            _c("B0AAAA0008", "helda", 85.0),                  # 品牌归 A,A 的配额已被填满
            _c("B0AAAA0002", "free2", 80.0),                  # 自由流,能收它的店配额满
            _c("B0AAAA0003", "heldb", 70.0),                  # 品牌归 B:在范围、本轮配额 0
            _c("B0AAAA0004", "heldz", 70.0),                  # 品牌归 Z:不在分配范围
            _c("B0AAAA0006", "helda", 60.0),                  # 品牌归 A,ASIN 却被 B 占位
            _c("B0AAAA0009", "fz", 50.0, cat="Fashion"),      # 自由流 → C
            _c("B0AAAA0007", "onl", 50.0)]                    # 已在架
    seen = {}
    _wire(monkeypatch, tmp_path, pool, seen)
    monkeypatch.setattr(wf.store_targets, "load_targets", lambda: {
        "A": {"categories": ["Home"], "channel": "FBA", "max_online": 5000,
              "gmv": 400.0, "orders": 5.0},
        "B": {"categories": ["Home"], "channel": "FBA", "max_online": 5000,
              "gmv": 400.0, "orders": 5.0},
        "C": {"categories": ["Fashion"], "channel": "FBA", "max_online": 5000,
              "gmv": 400.0, "orders": 5.0},
        "Z": {"categories": ["Home"], "channel": "FBA", "max_online": 0,
              "gmv": 400.0, "orders": 5.0}})
    monkeypatch.setattr(wf.stores_svc, "enabled_names", lambda: {"A", "B", "C", "Z"})
    monkeypatch.setattr(wf.store_perf, "load", lambda conn, win: {
        s: dict(rec_days=90, active_days=90, avg_online=100, orders=90,
                gross=9000.0, refund=0.0, hist_rows=0, net=9000.0)
        for s in ("A", "B", "C")})
    monkeypatch.setattr(wf.claims, "load_active", lambda conn, kind: (
        {"helda": "A", "heldb": "B", "heldz": "Z"} if kind == wf.claims.BRAND
        else {"B0AAAA0006": "B"}))
    monkeypatch.setattr(wf, "_listed_where",
                        lambda conn, registered: {"B0AAAA0007": ["A"]})
    p = _csv(tmp_path, "pool.csv", "ASIN\n" + "\n".join(
        [c["asin"] for c in pool] + ["B0MISS0001"]) + "\n")
    q = _csv(tmp_path, "quota.csv", "店铺,配额\nA,1\nB,0\nC,5\n")
    out = wf.run({"pool_csv": p, "quota_csv": q, "execute": False})

    t = _pool_table(tmp_path)
    assert len(t) == 10 and "限定池逐款结局 10 款" in out      # 每个 ASIN 一行,不抽样
    assert "对不上" not in out
    assert (t["B0AAAA0001"]["结局"], t["B0AAAA0001"]["去向店"]) == ("已分配", "A")
    assert (t["B0AAAA0009"]["结局"], t["B0AAAA0009"]["去向店"]) == ("已分配", "C")
    cat = {a: r["原因类别"] for a, r in t.items()}
    assert cat["B0AAAA0005"] == wf.CAT_CATEGORY and "占用店 A" in t["B0AAAA0005"]["原因"]
    assert cat["B0AAAA0008"] == wf.CAT_OWNER_FULL and "占用店 A" in t["B0AAAA0008"]["原因"]
    assert cat["B0AAAA0002"] == wf.CAT_QUOTA
    assert cat["B0AAAA0003"] == wf.CAT_OWNER_NO_GAP and "配额为 0" in t["B0AAAA0003"]["原因"]
    assert cat["B0AAAA0004"] == wf.CAT_OWNER_OUT
    assert cat["B0AAAA0006"] == wf.CAT_CLAIM_CLASH and "已被 B 占位" in t["B0AAAA0006"]["原因"]
    assert cat["B0AAAA0007"] == wf.CAT_LISTED and t["B0AAAA0007"]["去向店"] == "A"
    assert cat["B0MISS0001"] == wf.CAT_ABSENT
    # 入场时的占用原样带出,核对"为什么只能去那家店"
    assert t["B0AAAA0003"]["品牌归属店"] == "B" and t["B0AAAA0006"]["产品占用店"] == "B"
    assert all(r["原因"] for r in t.values() if r["结局"] != "已分配")


def test_held_csv_removes_pending_pairs_before_deal_and_refills(monkeypatch, tmp_path):
    """已待上架 / 在途的款在发牌**前**剔:它不占配额,配额由同一池里后面的款补上。"""
    pool = [_c("B0AAAA0001", "pend", 95.0),      # 已在 A 的上架表里待上架,又被 A 占位
            _c("B0AAAA0002", "next", 60.0),      # 同池里排在后面的款
            _c("B0AAAA0003", "tran", 50.0)]      # 在 B 上架在途
    seen = {}
    _wire(monkeypatch, tmp_path, pool, seen)
    monkeypatch.setattr(wf.claims, "load_active", lambda conn, kind: (
        {"pend": "A"} if kind == wf.claims.BRAND else {"B0AAAA0001": "A"}))
    p = _csv(tmp_path, "pool.csv", "ASIN\n" + "\n".join(c["asin"] for c in pool) + "\n")
    q = _csv(tmp_path, "quota.csv", "店铺,配额\nA,1\n")
    h = _csv(tmp_path, "held.csv", "店铺,ASIN,状态\nA,B0AAAA0001,待上架\n"
             "B,B0AAAA0003,在途\nB,B0OTHER001,\n")        # 不在池里的行不碍事

    out = wf.run({"pool_csv": p, "quota_csv": q, "execute": False})   # 对照:不给 held
    t = _pool_table(tmp_path)
    assert t["B0AAAA0001"]["结局"] == "已分配" and t["B0AAAA0002"]["结局"] != "已分配"

    out = wf.run({"pool_csv": p, "quota_csv": q, "held_csv": h, "execute": False})
    t = _pool_table(tmp_path)
    assert "去掉已待上架 / 在途 ASIN" in out and "对不上" not in out
    assert t["B0AAAA0001"]["原因类别"] == wf.CAT_HELD and "A 待上架" in t["B0AAAA0001"]["原因"]
    assert t["B0AAAA0003"]["原因类别"] == wf.CAT_HELD and "B 在途" in t["B0AAAA0003"]["原因"]
    assert (t["B0AAAA0002"]["结局"], t["B0AAAA0002"]["去向店"]) == ("已分配", "A")


def test_held_csv_needs_pool_and_validates(monkeypatch, tmp_path):
    seen = {}
    _wire(monkeypatch, tmp_path, [], seen)
    h = _csv(tmp_path, "held.csv", "店铺,ASIN\n")
    assert alloc_sheet.read_held_pairs(h) == {}                 # 只有表头 = 此刻没有待上架的
    with pytest.raises(ValueError, match="pool_csv"):
        wf.run({"held_csv": h, "execute": False})
    h = _csv(tmp_path, "held.csv", "店铺,ASIN,状态\nA,B0AAAA0001,已上架\n")
    with pytest.raises(ValueError, match="状态无效"):
        alloc_sheet.read_held_pairs(h)
    h = _csv(tmp_path, "held.csv", "店铺,ASIN\nA,B0AAAA0001\nB,B0AAAA0001\nA,B0AAAA0001\n")
    assert alloc_sheet.read_held_pairs(h) == {"B0AAAA0001": [("A", "待上架"), ("B", "待上架")]}


def test_pool_only_keeps_room_and_quota_apart(monkeypatch, tmp_path):
    """没给 quota_csv 时容量是真容量:「容量已满」不许被改记成「配额已满」。"""
    outcome: dict = {}
    g = {"key": "x", "brand": "x", "size": 1, "items": [_c("B0AAAA0001", "x", 9.0)]}
    res = {"assign": [], "dir_out": [], "queued": [],
           "unplaced": [{"group": g, "reason": wf.ae.NO_ROOM}]}
    wf._post_deal(outcome, [], res, {}, {})
    assert outcome["B0AAAA0001"]["cat"] == wf.CAT_ROOM
    wf._post_deal(outcome, [], res, {}, {}, room_is_quota=True)
    assert outcome["B0AAAA0001"]["cat"] == wf.CAT_QUOTA


# ── 沿用上一版(keep_csv,2026-12-05:只剩一家店差几十款时不许全池重排)──────

def _prev_csv(tmp_path, t):
    """把一张逐款表里「已分配」的行写成下一版的 keep_csv。"""
    return _csv(tmp_path, "keep.csv", "店铺,ASIN\n" + "".join(
        f"{r['去向店']},{a}\n" for a, r in t.items() if r["结局"] == "已分配"))


def test_keep_csv_keeps_previous_assignments_and_only_fills_the_gap(monkeypatch, tmp_path):
    """池子长大后,上一版分到的货留在原店,新候选只补差额;不给 keep 时会整池重排。"""
    old = [_c(f"B0AAAA{i:04d}", f"old{i}", 60.0 - i) for i in range(4)]
    seen = {}
    _wire(monkeypatch, tmp_path, old, seen)
    q = _csv(tmp_path, "quota.csv", "店铺,配额\nA,3\nB,2\n")
    p1 = _csv(tmp_path, "pool1.csv", "ASIN\n" + "\n".join(c["asin"] for c in old) + "\n")
    wf.run({"pool_csv": p1, "quota_csv": q, "execute": False})
    v1 = _pool_table(tmp_path)
    assert sum(r["结局"] == "已分配" for r in v1.values()) == 4      # 上一版:4 款,A 还差 1
    keep = _prev_csv(tmp_path, v1)

    new = [_c(f"B0BBBB{i:04d}", f"new{i}", 95.0 - i) for i in range(4)]   # 分数都更高
    seen.clear()
    _wire(monkeypatch, tmp_path, old + new, seen)
    p2 = _csv(tmp_path, "pool2.csv", "ASIN\n" + "\n".join(
        c["asin"] for c in old + new) + "\n")

    wf.run({"pool_csv": p2, "quota_csv": q, "execute": False})        # 对照:全池重排
    redeal = _pool_table(tmp_path)
    assert sum(redeal[c["asin"]]["结局"] == "已分配" for c in old) < 4   # 老款被挤掉

    out = wf.run({"pool_csv": p2, "quota_csv": q, "keep_csv": keep, "execute": False})
    t = _pool_table(tmp_path)
    assert "对不上" not in out and "上版 4 行 · 沿用 4 · 失效 0" in out
    for c in old:                                   # 老款原店原样留下
        r = t[c["asin"]]
        assert (r["结局"], r["去向店"], r["流别"]) == (
            "已分配", v1[c["asin"]]["去向店"], wf.FLOW_KEPT)
        assert (r["上版去向店"], r["沿用情况"]) == (r["去向店"], "沿用")
    placed_new = [c["asin"] for c in new if t[c["asin"]]["结局"] == "已分配"]
    assert placed_new == ["B0BBBB0000"]             # 只补差的那 1 个,给分数最高的
    gap_store = next(s for s in "AB" if sum(
        r["去向店"] == s for r in v1.values()) < {"A": 3, "B": 2}[s])
    assert t["B0BBBB0000"]["去向店"] == gap_store
    assert all(t[c["asin"]]["原因类别"] == wf.CAT_QUOTA for c in new[1:])
    assert sum(r["结局"] == "已分配" for r in t.values()) == 5       # 3 + 2,缺口清零


def test_keep_csv_drops_rows_that_no_longer_hold_and_says_why(monkeypatch, tmp_path):
    """沿用只认今天的事实:品牌换了主、已在架、去向店没配额了、配额缩了,都要失效并写明原因。"""
    pool = [_c("B0AAAA0001", "stay", 90.0),      # 仍成立 → 沿用 A
            _c("B0AAAA0002", "moved", 85.0),     # 品牌现在归 B → 失效,改配 B
            _c("B0AAAA0003", "onl", 80.0),       # 现在已在架 → 失效
            _c("B0AAAA0004", "gone", 75.0),      # 上版在 Z(本轮不接货)→ 失效,改配别店
            _c("B0AAAA0005", "tail", 40.0),      # A 的配额缩到 1,排在后面 → 失效
            _c("B0AAAA0006", "stay", 30.0)]      # 新款,品牌跟着沿用款归 A,A 已满
    seen = {}
    _wire(monkeypatch, tmp_path, pool, seen)
    monkeypatch.setattr(wf.claims, "load_active", lambda conn, kind: (
        {"moved": "B"} if kind == wf.claims.BRAND else {}))
    monkeypatch.setattr(wf, "_listed_where",
                        lambda conn, registered: {"B0AAAA0003": ["B"]})
    p = _csv(tmp_path, "pool.csv", "ASIN\n" + "\n".join(c["asin"] for c in pool) + "\n")
    q = _csv(tmp_path, "quota.csv", "店铺,配额\nA,1\nB,5\n")
    k = _csv(tmp_path, "keep.csv", "店铺,ASIN\nA,B0AAAA0001\nA,B0AAAA0002\n"
             "A,B0AAAA0003\nZ,B0AAAA0004\nA,B0AAAA0005\nA,B0GONE0001\n")
    out = wf.run({"pool_csv": p, "quota_csv": q, "keep_csv": k, "execute": False})
    t = _pool_table(tmp_path)
    assert "上版 6 行 · 沿用 1 · 失效 5" in out and "对不上" not in out
    assert "1 个 ASIN **不在这次的限定池清单里**" in out
    assert (t["B0AAAA0001"]["流别"], t["B0AAAA0001"]["去向店"]) == (wf.FLOW_KEPT, "A")
    assert t["B0AAAA0002"]["沿用情况"] == f"失效:{wf.ae.KEEP_BRAND}"
    assert (t["B0AAAA0002"]["结局"], t["B0AAAA0002"]["去向店"]) == ("已分配", "B")
    assert t["B0AAAA0003"]["沿用情况"] == f"失效:{wf.CAT_LISTED}"
    assert t["B0AAAA0004"]["沿用情况"] == f"失效:{wf.ae.KEEP_NO_STORE}"
    assert (t["B0AAAA0004"]["上版去向店"], t["B0AAAA0004"]["去向店"]) == ("Z", "B")
    assert t["B0AAAA0005"]["沿用情况"] == f"失效:{wf.ae.KEEP_FULL}"
    assert t["B0AAAA0005"]["去向店"] == "B"             # 回牌堆照常发,B 还有配额
    # 沿用款把品牌定在 A:同品牌的新款只能去 A,A 被沿用款填满 → 归属店配额已满
    assert t["B0AAAA0006"]["原因类别"] == wf.CAT_OWNER_FULL
    assert "沿用" in t["B0AAAA0006"]["原因"] and t["B0AAAA0006"]["沿用情况"] == ""


def test_keep_csv_needs_pool_and_is_preview_only(monkeypatch, tmp_path):
    seen = {}
    _wire(monkeypatch, tmp_path, [], seen)
    k = _csv(tmp_path, "keep.csv", "店铺,ASIN\nA,B0AAAA0001\n")
    with pytest.raises(ValueError, match="pool_csv"):
        wf.run({"keep_csv": k, "execute": False})
    p = _csv(tmp_path, "pool.csv", "ASIN\nB0AAAA0001\n")
    with pytest.raises(ValueError, match="只出预览"):
        wf.run({"pool_csv": p, "keep_csv": k, "execute": True})
    bad = _csv(tmp_path, "bad.csv", "店铺,ASIN\nA,B0AAAA0001\nB,B0AAAA0001\n")
    with pytest.raises(ValueError, match="keep_csv.*重复 ASIN"):
        wf.run({"pool_csv": p, "keep_csv": bad, "execute": False})


def test_keep_previous_is_pure_and_checks_every_gate():
    """引擎侧:沿用与发牌同一套闸,逐件判;沿用也占配额,品牌归属喂回。"""
    ae = wf.ae
    stores = {"A": {"quota": 2, "room": 2, "categories": ["Home"], "channel": "FBA",
                    "lead_limit": 5},
              "B": {"quota": 9, "room": 9, "categories": ["Home"], "channel": "FBA",
                    "lead_limit": None}}
    slow = {**_c("B0AAAA0003", "slow", 70.0), "lead": 9}
    prods = [_c("B0AAAA0001", "x", 90.0), _c("B0AAAA0002", "fash", 80.0, cat="Fashion"),
             slow, _c("B0AAAA0004", "fbm", 60.0, ch="FBM"),
             _c("B0AAAA0005", "bound", 50.0), _c("B0AAAA0006", "x", 40.0),
             _c("B0AAAA0007", "late", 30.0), _c("B0AAAA0008", "free", 20.0)]
    want = {c["asin"]: "A" for c in prods[:7]}
    r = ae.keep_previous(prods, stores, want, held_brand={},
                         bound={"B0AAAA0005": "B"})
    assert r["kept"] == {"B0AAAA0001": "A", "B0AAAA0006": "A"}
    why = {a: w for a, (_s, w) in r["lost"].items()}
    assert why == {"B0AAAA0002": ae._KEEP_GATE["category"],
                   "B0AAAA0003": ae._KEEP_GATE["lead"],
                   "B0AAAA0004": ae._KEEP_GATE["channel"],
                   "B0AAAA0005": ae.KEEP_BOUND, "B0AAAA0007": ae.KEEP_FULL}
    assert (r["stores"]["A"]["quota"], r["stores"]["A"]["room"]) == (0, 0)
    assert r["stores"]["B"]["quota"] == 9 and stores["A"]["quota"] == 2   # 入参不被改
    assert r["owner"] == {"x": "A"} and r["by_store"] == {"A": 2}


# ── yield_csv:高产货先占位置(2026-12-22)──────────────────────────────────

_YIELD = "亚马逊类目,采购价(美元),每货位月销售额(美元),补货方向\nOffice Products,整个类目,1.3,多补\nHome & Kitchen,整个类目,0.4,不再补\n"


def _early(first, **kw):
    return {"first": first, "way": "多补" if first else "不再补", "value": 1.3 if first else 0.4, "sold": 0, "season": "", **kw}


def test_yield_csv_puts_high_yield_goods_first(monkeypatch, tmp_path):
    """高产货整体排在前面,前后两截里仍按产品分;逐款表写明为什么先排。不给 yield_csv 时一切照旧。"""
    pool = [_c(f"B0AAAA{i:04d}", f"brand{i}", 90.0 - i) for i in range(20)]
    seen, asked = {}, []
    _wire(monkeypatch, tmp_path, pool, seen)

    def ahead(conn, asins, look, today):
        asked.append((list(asins), look("#9 in Office Products", 8.0), today))
        return {a: _early(int(a[-4:]) >= 15, sold=2 if a.endswith("0019") else 0, season="圣诞" if a.endswith("0003") else "")
                for a in asins}
    monkeypatch.setattr(wf.store_review, "ahead", ahead)
    p = _csv(tmp_path, "pool.csv", "ASIN\n" + "\n".join(c["asin"] for c in pool) + "\n")
    q = _csv(tmp_path, "quota.csv", "店铺,配额\nA,4\nB,4\n")
    y = _csv(tmp_path, "yield.csv", _YIELD)

    def placed():
        rows = _pool_table(tmp_path)
        return {int(a[-4:]) for a, r in rows.items() if r["结局"] == "已分配"}, {a[-4:]: r for a, r in rows.items()}
    wf.run({"pool_csv": p, "quota_csv": q, "execute": False})
    got, by = placed()
    assert got == set(range(8)) and not asked and by["0000"]["先排"] == by["0000"]["补货方向"] == ""
    out = wf.run({"pool_csv": p, "quota_csv": q, "yield_csv": y, "as_of": "2026-12-20", "execute": False})
    got, by = placed()
    assert got == {15, 16, 17, 18, 19, 0, 1, 2}
    assert asked[0][1] == ("多补", 1.3) and str(asked[0][2]) == "2026-12-20" and len(asked[0][0]) == 20
    assert "高产货先排(yield_csv):池里 5 款(其中近 180 天卖过的 1),分到 5;没分到的:无" in out and "圣诞 1" in out
    assert [by["0019"][k] for k in ("先排", "补货方向", "每货位月销售额(美元)", "近180天单数", "过季")] == ["是", "多补", "1.3", "2", ""]
    assert by["0003"]["过季"] == "圣诞" and by["0003"]["先排"] == ""


def test_kept_rows_also_give_way_to_high_yield_goods(monkeypatch):
    """沿用上版时按同一个次序占配额:配额减少了,留下的是高产货。"""
    st = {"A": {"quota": 1, "room": 1, "categories": ["Home"], "channel": "FBA", "lead_limit": None}}
    prods = [_c("B0AAAA0001", "x", 90.0), {**_c("B0AAAA0002", "y", 20.0), "first": True}]
    assert wf.ae.keep_previous(prods, st, {c["asin"]: "A" for c in prods})["kept"] == {"B0AAAA0002": "A"}


def test_yield_csv_needs_pool_and_a_table_it_recognises(monkeypatch, tmp_path):
    seen = {}
    _wire(monkeypatch, tmp_path, [], seen)
    p = _csv(tmp_path, "pool.csv", "ASIN\nB0AAAA0001\n")
    y = _csv(tmp_path, "yield.csv", _YIELD)
    for params, want in (({"yield_csv": y}, "只能与 -p pool_csv"), ({"pool_csv": p, "yield_csv": ""}, "空值"),
                         ({"pool_csv": p, "yield_csv": p}, "货位产出表必须有")):
        with pytest.raises(ValueError, match=want):
            wf.run({**params, "execute": False})
    for bad, want in ((_YIELD.replace("0.4", "很低"), "第 3 行.*不是数字"), (_YIELD.replace("多补", "加补"), "第 2 行补货方向不认识")):
        with pytest.raises(ValueError, match=want):
            alloc_sheet.read_yield_table(_csv(tmp_path, "bad.csv", bad))
    assert "asins" not in seen


def test_a_limited_pool_is_searched_to_the_bottom_for_the_last_few_places(monkeypatch, tmp_path):
    """只剩一家店差 1 款、合适的那款排在最后:每轮只翻 1 件,缺省 20 轮翻不到它。"""
    pool = [_c(f"B0AAAA{i:04d}", f"brand{i}", 90.0 - i, ch="FBM") for i in range(40)] + [_c("B0ZZZZ0001", "last", 1.0)]
    seen = {}
    _wire(monkeypatch, tmp_path, pool, seen)
    monkeypatch.setattr(wf, "_in_reach", lambda cands, reach: (cands, []))          # 让不合适的也进牌堆
    p = _csv(tmp_path, "pool.csv", "ASIN\n" + "\n".join(c["asin"] for c in pool) + "\n")
    q = _csv(tmp_path, "quota.csv", "店铺,配额\nA,1\nB,0\n")
    out = wf.run({"pool_csv": p, "quota_csv": q, "execute": False})
    assert "实发 1 个货位" in out and "撞到轮次护栏" not in out
