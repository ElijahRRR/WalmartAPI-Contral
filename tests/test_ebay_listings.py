"""services/ebay_listings:登记簿、品牌归属、写操作流水(设计 §五、§6.4)。

落库行为在沙箱 PG 上验(没起就跳过):占位用例整场在一个事务里、最后回滚;
流水用例因为要验「立即提交」,用一个只属于本用例的环境名隔离、用完删掉。
"""

import os
import socket
import uuid

import pytest

from registry import ebay
from services import ebay_listings as el

_PG_HOST, _PG_PORT = "127.0.0.1", 55432
_DSN = os.environ.get(
    "WALMART_TEST_PG_DSN",
    f"host={_PG_HOST} port={_PG_PORT} user=postgres dbname=walmart_data")


def _pg_up() -> bool:
    try:
        with socket.create_connection((_PG_HOST, _PG_PORT), timeout=1):
            return True
    except OSError:
        return False


needs_pg = pytest.mark.skipif(not _pg_up(), reason=f"沙箱 PG {_PG_HOST}:{_PG_PORT} 未启动")


def acct(name="acct_a", env="sandbox"):
    return {"name": name, "app": "app1", "env": env, "marketplace": "EBAY_US"}


def cand(asin="B0TEST0001", brand="acme", category="63861"):
    return {"asin": asin, "brand_key": brand, "category_id": category}


# ── 发码 ─────────────────────────────────────────────────────────────

def test_minted_skus_have_the_registered_shape_and_do_not_repeat():
    skus = {el.mint_sku() for _ in range(500)}
    assert len(skus) == 500
    assert all(ebay.SKU_RE.match(s) for s in skus)


def test_the_in_flight_predicate_names_exactly_the_open_statuses():
    for status in ebay.CALL_OPEN_STATUSES:
        assert f"'{status}'" in el.IN_FLIGHT
    for status in (ebay.CALL_SUCCESS, ebay.CALL_FAILED):
        assert f"'{status}'" not in el.IN_FLIGHT


# ── 占位(一个事务,整场回滚)────────────────────────────────────────

@pytest.fixture
def conn():
    """一条连接、一个事务;预先往 UPC 池里放 3 个只属于本用例的号,结束整体回滚。"""
    import psycopg
    with psycopg.connect(_DSN) as c:
        with c.cursor() as cur:
            cur.execute("UPDATE catalog.upc_pool SET status = 'bad_prefix' WHERE status = ''")
            cur.executemany("INSERT INTO catalog.upc_pool (upc, status) VALUES (%s, '')",
                            [(f"0999{uuid.uuid4().int % 10**8:08d}",) for _ in range(3)])
        yield c
        c.rollback()


def _pool(c):
    with c.cursor() as cur:
        cur.execute("SELECT upc, status, store, asin, sku FROM catalog.upc_pool "
                    "WHERE upc LIKE '0999%%' ORDER BY upc")
        return cur.fetchall()


@needs_pg
def test_pg_reserve_mints_registers_claims_brand_and_takes_a_upc(conn):
    row, why = el.reserve(conn, acct(), cand(), "ebay_list_new")
    assert why == "" and ebay.SKU_RE.match(row["sku"])
    assert row["status"] == ebay.LISTING_RESERVED and row["upc"].startswith("0999")
    stored = el.get(conn, row["sku"])
    assert (stored["asin"], stored["upc"], stored["brand_key"]) == ("B0TEST0001", row["upc"], "acme")
    assert el.brand_owners(conn, "sandbox", ["acme"]) == {"acme": "acct_a"}
    # 池里那个号记在 (eBay 账号名, ASIN) 名下 —— 与沃尔玛按 (店名, ASIN) 找号互不相干。
    claimed = [p for p in _pool(conn) if p[1] == "claimed"]
    assert [(p[2], p[3]) for p in claimed] == [("acct_a", "B0TEST0001")]


@needs_pg
def test_pg_a_product_held_by_another_account_is_refused_and_nothing_leaks(conn):
    el.reserve(conn, acct("acct_a"), cand(brand="acme"), "wf")
    row, why = el.reserve(conn, acct("acct_b"), cand(brand="other"), "wf")
    assert row is None and "产品已被账号 acct_a 占着" in why
    assert el.brand_owners(conn, "sandbox", ["other"]) == {}        # 品牌没被顺手占掉
    assert sum(1 for p in _pool(conn) if p[1] == "claimed") == 1    # 也没多领号


@needs_pg
def test_pg_a_brand_owned_by_another_account_is_refused_and_the_row_is_rolled_back(conn):
    el.reserve(conn, acct("acct_a"), cand("B0TEST0001", "acme"), "wf")
    row, why = el.reserve(conn, acct("acct_b"), cand("B0TEST0002", "acme"), "wf")
    assert row is None and why == "品牌已归账号 acct_a"
    assert el.holders(conn, "sandbox", ["B0TEST0002"]) == {}        # 登记行回滚了
    row, _ = el.reserve(conn, acct("acct_a"), cand("B0TEST0002", "acme"), "wf")
    assert row is not None                                          # 品牌的主人自己能上


@needs_pg
def test_pg_an_empty_upc_pool_refuses_the_reservation_entirely(conn):
    for i in range(3):
        assert el.reserve(conn, acct(), cand(f"B0TEST000{i}", f"b{i}"), "wf")[0]
    row, why = el.reserve(conn, acct(), cand("B0TEST0009", "b9"), "wf")
    assert row is None and why == "UPC 池余量不足"
    assert el.holders(conn, "sandbox", ["B0TEST0009"]) == {}
    assert el.brand_owners(conn, "sandbox", ["b9"]) == {}
    assert el.used_capacity(conn, "sandbox", "acct_a") == 3


@needs_pg
def test_pg_sandbox_and_production_do_not_block_each_other(conn):
    assert el.reserve(conn, acct(env="sandbox"), cand(), "wf")[0]
    assert el.reserve(conn, acct("acct_p", env="production"), cand(), "wf")[0]


@needs_pg
def test_pg_a_product_without_a_brand_is_reserved_without_a_brand_claim(conn):
    row, _ = el.reserve(conn, acct(), cand(brand=None), "wf")
    assert row is not None and row["brand_key"] is None


# ── 推进、拒绝、UPC 的去向 ───────────────────────────────────────────

@needs_pg
def test_pg_advance_only_moves_from_the_expected_status(conn):
    sku = el.reserve(conn, acct(), cand(), "wf")[0]["sku"]
    assert el.advance(conn, sku, ebay.LISTING_RESERVED, ebay.LISTING_ITEM_OK, payload_sig="s1")
    # 旧状态对不上:一行不动,返回 False(被别的路径改过就不覆盖)。
    assert not el.advance(conn, sku, ebay.LISTING_RESERVED, ebay.LISTING_ITEM_OK)
    assert el.advance(conn, sku, ebay.LISTING_ITEM_OK, ebay.LISTING_OFFER_OK, offer_id="364")
    row = el.get(conn, sku)
    assert (row["status"], row["offer_id"], row["payload_sig"]) == ("offer_ok", "364", "s1")


@needs_pg
def test_pg_publishing_marks_the_upc_used_and_records_what_was_sent(conn):
    row = el.reserve(conn, acct(), cand(), "wf")[0]
    sku = row["sku"]
    el.advance(conn, sku, ebay.LISTING_RESERVED, ebay.LISTING_ITEM_OK)
    el.advance(conn, sku, ebay.LISTING_ITEM_OK, ebay.LISTING_OFFER_OK, offer_id="364")
    assert el.advance(conn, sku, ebay.LISTING_OFFER_OK, ebay.LISTING_PUBLISHED,
                      listing_id="110", sent_price="19.99", sent_qty=5)
    stored = el.get(conn, sku)
    assert (stored["listing_id"], float(stored["sent_price"]), stored["sent_qty"]) == ("110", 19.99, 5)
    used = [p for p in _pool(conn) if p[0] == row["upc"]][0]
    assert (used[1], used[4]) == ("used", sku)


@needs_pg
def test_pg_a_rejection_before_anything_was_sent_returns_the_upc(conn):
    row = el.reserve(conn, acct(), cand(), "wf")[0]
    assert el.reject(conn, row["sku"], ebay.LISTING_RESERVED, {"error_ids": ["25707"]})
    assert el.get(conn, row["sku"])["status"] == ebay.LISTING_REJECTED
    freed = [p for p in _pool(conn) if p[0] == row["upc"]][0]
    assert (freed[1], freed[2]) == ("", None)
    # 被拒的行照样占着产品:换账号也不能自动再试(设计 E7)。
    assert el.reserve(conn, acct("acct_b"), cand(brand="x"), "wf")[0] is None
    # 但不占容量。
    assert el.used_capacity(conn, "sandbox", "acct_a") == 0


@needs_pg
def test_pg_a_rejection_after_the_item_reached_ebay_keeps_the_upc(conn):
    """商品已经建到 eBay 上了,那个号出现在 eBay 的商品里;不回收。"""
    row = el.reserve(conn, acct(), cand(), "wf")[0]
    el.advance(conn, row["sku"], ebay.LISTING_RESERVED, ebay.LISTING_ITEM_OK)
    assert el.reject(conn, row["sku"], ebay.LISTING_ITEM_OK, {"error_ids": ["25005"]})
    kept = [p for p in _pool(conn) if p[0] == row["upc"]][0]
    assert kept[1] == "claimed"


@needs_pg
def test_pg_reject_with_a_stale_status_changes_nothing(conn):
    row = el.reserve(conn, acct(), cand(), "wf")[0]
    el.advance(conn, row["sku"], ebay.LISTING_RESERVED, ebay.LISTING_ITEM_OK)
    assert not el.reject(conn, row["sku"], ebay.LISTING_RESERVED, {"x": 1})
    assert el.get(conn, row["sku"])["status"] == ebay.LISTING_ITEM_OK


@needs_pg
def test_pg_retryable_failures_are_counted_without_moving_the_status(conn):
    sku = el.reserve(conn, acct(), cand(), "wf")[0]["sku"]
    assert [el.note_failure(conn, sku, {"error_ids": ["25001"]}) for _ in range(3)] == [1, 2, 3]
    assert el.get(conn, sku)["status"] == ebay.LISTING_RESERVED


@needs_pg
def test_pg_confirm_sent_only_touches_published_rows(conn):
    sku = el.reserve(conn, acct(), cand(), "wf")[0]["sku"]
    assert not el.confirm_sent(conn, sku, "9.99", 0)
    el.advance(conn, sku, ebay.LISTING_RESERVED, ebay.LISTING_ITEM_OK)
    el.advance(conn, sku, ebay.LISTING_ITEM_OK, ebay.LISTING_OFFER_OK, offer_id="1")
    el.advance(conn, sku, ebay.LISTING_OFFER_OK, ebay.LISTING_PUBLISHED, listing_id="2",
               sent_price="19.99", sent_qty=5)
    assert el.confirm_sent(conn, sku, "9.99", 0)
    assert el.get(conn, sku)["sent_qty"] == 0


@needs_pg
def test_pg_same_payload_signature_is_found_within_the_account_only(conn):
    a = el.reserve(conn, acct("acct_a"), cand("B0TEST0001", "b1"), "wf")[0]["sku"]
    b = el.reserve(conn, acct("acct_b"), cand("B0TEST0002", "b2"), "wf")[0]["sku"]
    el.advance(conn, a, ebay.LISTING_RESERVED, ebay.LISTING_ITEM_OK, payload_sig="same")
    el.advance(conn, b, ebay.LISTING_RESERVED, ebay.LISTING_ITEM_OK, payload_sig="same")
    assert el.signature_holders(conn, "sandbox", "acct_a", ["same", "other"]) == {"same": a}


# ── 流水(要验立即提交,用独立环境名隔离)────────────────────────────

@pytest.fixture
def env(monkeypatch):
    import psycopg
    monkeypatch.setenv("WALMART_PG_DSN", _DSN)
    name = f"t_{uuid.uuid4().hex[:10]}"
    yield name
    with psycopg.connect(_DSN) as c:
        c.execute(f"DELETE FROM {ebay.CALLS_TABLE} WHERE env = %s", (name,))
        c.execute(f"DELETE FROM {ebay.LISTINGS_TABLE} WHERE env = %s", (name,))


def _call(call_id):
    import psycopg
    with psycopg.connect(_DSN) as c:
        return c.execute(f"SELECT status, post_started_at, settled_by, close_basis, error_ids, "
                         f"http_status, target FROM {ebay.CALLS_TABLE} WHERE id = %s",
                         (call_id,)).fetchone()


@needs_pg
def test_pg_a_call_is_on_record_before_the_request_and_marks_when_it_left(env):
    import psycopg
    cid = el.call_begin(acct(env=env), "EAAAAAAAAAAA", ebay.STEP_OFFER_PUBLISH,
                        target={"offer_id": "364"}, workflow="ebay_list_new")
    status, started, *_rest, target = _call(cid)       # 另一条连接看得见 = 已提交
    assert status == ebay.CALL_PENDING and started is None and target == {"offer_id": "364"}
    el.call_started([cid])
    assert _call(cid)[1] is not None

    with psycopg.connect(_DSN) as c:
        assert [r["id"] for r in el.open_calls(c, env)] == [cid]
        assert el.open_calls(c, env, "someone_else") == []


@needs_pg
def test_pg_settling_is_final_the_first_time(env):
    import psycopg
    cid = el.call_begin(acct(env=env), "EAAAAAAAAAAA", ebay.STEP_ITEM_PUT)
    with psycopg.connect(_DSN) as c:
        assert el.call_settle(c, cid, ebay.CALL_FAILED, settled_by="response",
                              close_basis="eBay返回 400", http_status=400,
                              error_ids=["25707"], raw={"errors": [{"errorId": 25707}]})
        # 已经落定:不许被第二次改判。
        assert not el.call_settle(c, cid, ebay.CALL_SUCCESS, settled_by="reconcile",
                                  close_basis="x")
    status, _started, settled_by, basis, error_ids, http_status, _target = _call(cid)
    assert (status, settled_by, basis, error_ids, http_status) == \
        (ebay.CALL_FAILED, "response", "eBay返回 400", ["25707"], 400)


@needs_pg
def test_pg_no_verdict_can_be_upgraded_by_later_evidence_but_stays_open_meanwhile(env):
    import psycopg
    cid = el.call_begin(acct(env=env), "EAAAAAAAAAAA", ebay.STEP_OFFER_PUBLISH)
    with psycopg.connect(_DSN) as c:
        assert el.call_settle(c, cid, ebay.CALL_NO_VERDICT, settled_by="reconcile",
                              close_basis="反查读不到")
        assert [r["id"] for r in el.open_calls(c, env)] == [cid]      # 仍算在途
        assert el.call_settle(c, cid, ebay.CALL_SUCCESS, settled_by="reconcile",
                              close_basis="后来查到已发布", from_status=ebay.CALL_NO_VERDICT)
        assert el.open_calls(c, env) == []


@needs_pg
def test_pg_rows_with_an_open_call_are_in_flight_and_not_resumed(env):
    import psycopg
    with psycopg.connect(_DSN) as c:
        c.execute("UPDATE catalog.upc_pool SET status = 'bad_prefix' WHERE status = ''")
        for _ in range(2):
            c.execute("INSERT INTO catalog.upc_pool (upc, status) VALUES (%s, '')",
                      (f"0999{uuid.uuid4().int % 10**8:08d}",))
        quiet = el.reserve(c, acct(env=env), cand("B0TEST0001", None), "wf")[0]["sku"]
        busy = el.reserve(c, acct(env=env), cand("B0TEST0002", None), "wf")[0]["sku"]
        c.execute(f"INSERT INTO {ebay.CALLS_TABLE} (env, account, sku, step, status) "
                  "VALUES (%s, 'acct_a', %s, %s, %s)",
                  (env, busy, ebay.STEP_OFFER_CREATE, ebay.CALL_PENDING))
        assert [r["sku"] for r in el.unfinished(c, env, "acct_a")] == [quiet]
        assert el.in_flight_skus(c, env, "acct_a") == [busy]
        c.rollback()


@needs_pg
def test_pg_unsent_calls_are_closed_in_the_database_and_then_cannot_be_started(env):
    """没有「请求发出」时刻的流水确定没发出:库内直接收口;收口之后那一行不许再标成已发出。"""
    import psycopg
    never_sent = el.call_begin(acct(env=env), "ESKU00000001", ebay.STEP_ITEM_PUT)
    sent = el.call_begin(acct(env=env), "ESKU00000002", ebay.STEP_OFFER_PUBLISH)
    other = el.call_begin(acct("acct_b", env=env), "ESKU00000003", ebay.STEP_ITEM_PUT)
    assert el.call_started([sent]) == 1

    with psycopg.connect(_DSN) as c:
        assert el.close_unsent(c, env, "acct_a") == [("ESKU00000001", ebay.STEP_ITEM_PUT)]
    with psycopg.connect(_DSN) as c:
        rows = dict(c.execute(
            f"SELECT id, status || '/' || coalesce(settled_by, '') FROM {ebay.CALLS_TABLE} "
            "WHERE env = %s", (env,)).fetchall())
        assert rows == {never_sent: "failed/not_sent", sent: "pending/", other: "pending/"}
        assert el.close_unsent(c, env, "acct_a") == []

    assert el.call_started([never_sent]) == 0       # 已落定:拿不到行,调用方不许发
    assert el.call_started([sent]) == 0             # 已经标过的不重复标
