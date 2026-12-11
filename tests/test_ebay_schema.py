"""eBay 建表语句(refdata/schema.sql 的「eBay 扩展」段;设计 docs/ebay_design.md §五)。

两层:
  · 读 SQL 文本的断言 —— 没有数据库也跑:表清单与 registry 一致、本段不动任何
    已有对象、令牌表躲在只读角色授权之外;
  · 沙箱 PG 上的断言(127.0.0.1:55432 没起就跳过)—— 把这段真跑两遍,再验
    「一个产品同时只有一行」「沙箱不占生产的位置」这些靠索引保证的规则。
"""

import os
import pathlib
import re
import socket

import pytest

from registry import ebay

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCHEMA = (_ROOT / "refdata" / "schema.sql").read_text(encoding="utf-8")
_BEGIN, _END = "-- ══ eBay 扩展 开始", "-- ══ eBay 扩展 结束"


def _section() -> str:
    assert _SCHEMA.count(_BEGIN) == 1 and _SCHEMA.count(_END) == 1
    return _SCHEMA[_SCHEMA.index(_BEGIN):_SCHEMA.index(_END)]


def _statements(sql: str) -> list[str]:
    """去掉注释后按分号切开(本段没有 DO 块,简单切分足够)。"""
    body = "\n".join(line.split("--")[0] for line in sql.splitlines())
    return [" ".join(s.split()) for s in body.split(";") if s.strip()]


def test_the_section_creates_exactly_the_registered_tables():
    """表清单唯一出处是 registry.ebay.TABLES;两边对不上 = 有表没登记或登记了没建。"""
    created = set(re.findall(r"CREATE TABLE IF NOT EXISTS ([\w.]+)", _section()))
    assert created == set(ebay.TABLES)


def test_every_ebay_table_name_carries_the_ebay_prefix():
    """隔离守门认的就是这个前缀。"""
    for table in ebay.TABLES:
        assert table.split(".")[1].startswith("ebay_"), table


def test_the_section_touches_nothing_that_already_existed():
    """本段只许建 eBay 自己的东西:每条语句的对象都得带 ebay_。"""
    for stmt in _statements(_section()):
        head = stmt.split(" (")[0]
        assert re.match(r"CREATE (SCHEMA|TABLE|UNIQUE INDEX|INDEX) IF NOT EXISTS ", head), stmt
        assert "ebay_" in head, stmt
        if "INDEX" in head:
            assert re.search(r" ON (catalog|ops|audit|ebay_auth)\.ebay_\w+$", head), stmt


def test_no_ebay_object_is_defined_outside_the_section():
    outside = _SCHEMA.replace(_section(), "")
    assert "ebay_" not in outside


def test_every_statement_is_idempotent_and_lock_light():
    """整份 schema.sql 单事务、可重跑;CONCURRENTLY 在事务里跑不了。"""
    section = _section()
    assert "CONCURRENTLY" not in section
    assert "DROP " not in section and "ALTER " not in section


def test_tokens_live_outside_the_readonly_grants():
    """db_init 给只读角色的授权写死了 schema 列表;令牌表的 schema 不在其中。"""
    readonly_sql = (_ROOT / "workflows" / "db_init.py").read_text(encoding="utf-8")
    granted = set(re.search(r"GRANT USAGE ON SCHEMA ([\w, ]+) TO readonly", readonly_sql)
                  .group(1).replace(" ", "").split(","))
    token_schema = ebay.TOKENS_TABLE.split(".")[0]
    assert token_schema not in granted
    # 其余 eBay 表不含机密,留在只读角色看得到的 schema 里供排查。
    for table in set(ebay.TABLES) - {ebay.TOKENS_TABLE}:
        assert table.split(".")[0] in granted, table


def test_product_occupancy_is_one_live_row_per_env_and_asin():
    section = " ".join(_section().split())
    assert ("CREATE UNIQUE INDEX IF NOT EXISTS ebay_listings_asin_live_uidx "
            "ON catalog.ebay_listings (env, asin) WHERE status <> 'released'") in section
    assert ("CREATE UNIQUE INDEX IF NOT EXISTS ebay_brand_claims_active_uidx "
            "ON catalog.ebay_brand_claims (env, brand_key) WHERE status = 'active'") in section


def test_status_literals_in_sql_match_the_registry():
    """SQL 里写死的状态字面量与 registry 常量是同一组词。"""
    section = _section()
    assert f"WHERE status <> '{ebay.LISTING_RELEASED}'" in section
    assert f"DEFAULT '{ebay.LISTING_RESERVED}'" in section
    assert f"DEFAULT '{ebay.CALL_PENDING}'" in section
    open_sql = ", ".join(f"'{s}'" for s in ebay.CALL_OPEN_STATUSES)
    assert f"WHERE status IN ({open_sql})" in section
    # 类目映射:放行表的状态与置信度三档。
    assert f"DEFAULT '{ebay.MAP_APPROVED}'" in section
    assert f"CHECK (status IN ('{ebay.MAP_APPROVED}', '{ebay.MAP_RETIRED}'))" in section
    conf_sql = ", ".join(f"'{c}'" for c in ebay.CONFIDENCES)
    assert section.count(f"CHECK (confidence IN ({conf_sql}))") == 2


def test_one_approved_mapping_per_env_marketplace_and_node():
    section = " ".join(_section().split())
    assert ("CREATE UNIQUE INDEX IF NOT EXISTS ebay_category_map_approved_uidx "
            "ON audit.ebay_category_map (env, marketplace_id, browse_node_id) "
            f"WHERE status = '{ebay.MAP_APPROVED}'") in section


# ── 沙箱 PG ──────────────────────────────────────────────────────────
#
# 地址是测试夹具(与 tests/test_store_watch.py 同一约定);非标准端口 55432
# 正是为了不可能连到生产库。每个用例整场回滚。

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


needs_pg = pytest.mark.skipif(not _pg_up(),
                              reason=f"沙箱 PG {_PG_HOST}:{_PG_PORT} 未启动")


@pytest.fixture
def cur():
    import psycopg
    with psycopg.connect(_DSN) as conn:
        with conn.cursor() as c:
            c.execute(_section())      # 第一遍
            c.execute(_section())      # 第二遍:幂等
            yield c
        conn.rollback()


def _listing(c, sku, asin, *, env="production", account="acct_a", status="reserved"):
    c.execute(f"INSERT INTO {ebay.LISTINGS_TABLE} (sku, env, account, asin, status) "
              "VALUES (%s, %s, %s, %s, %s)", (sku, env, account, asin, status))


@needs_pg
def test_pg_the_section_runs_twice_and_builds_every_table(cur):
    for table in ebay.TABLES:
        cur.execute("SELECT to_regclass(%s)", (table,))
        assert cur.fetchone()[0] is not None, table


@needs_pg
def test_pg_a_product_cannot_be_held_by_two_accounts(cur):
    import psycopg
    _listing(cur, "AAAAAAAAAAA2", "B0TEST0001", account="acct_a")
    cur.execute("SAVEPOINT s")
    with pytest.raises(psycopg.errors.UniqueViolation):
        _listing(cur, "AAAAAAAAAAA3", "B0TEST0001", account="acct_b")
    cur.execute("ROLLBACK TO SAVEPOINT s")


@needs_pg
def test_pg_a_rejected_product_still_blocks_other_accounts(cur):
    """设计 E7:被 eBay 拒绝的产品全平台不再自动重试,换账号也撞。"""
    import psycopg
    _listing(cur, "AAAAAAAAAAA2", "B0TEST0002", status=ebay.LISTING_REJECTED)
    cur.execute("SAVEPOINT s")
    with pytest.raises(psycopg.errors.UniqueViolation):
        _listing(cur, "AAAAAAAAAAA3", "B0TEST0002", account="acct_b")
    cur.execute("ROLLBACK TO SAVEPOINT s")


@needs_pg
def test_pg_releasing_frees_the_product(cur):
    _listing(cur, "AAAAAAAAAAA2", "B0TEST0003", status=ebay.LISTING_RELEASED)
    _listing(cur, "AAAAAAAAAAA3", "B0TEST0003", account="acct_b")
    cur.execute(f"SELECT count(*) FROM {ebay.LISTINGS_TABLE} WHERE asin = 'B0TEST0003'")
    assert cur.fetchone()[0] == 2


@needs_pg
def test_pg_sandbox_rows_do_not_occupy_production(cur):
    _listing(cur, "AAAAAAAAAAA2", "B0TEST0004", env="sandbox")
    _listing(cur, "AAAAAAAAAAA3", "B0TEST0004", env="production")


@needs_pg
def test_pg_a_brand_has_one_active_owner_per_env(cur):
    import psycopg
    ins = (f"INSERT INTO {ebay.BRAND_CLAIMS_TABLE} (env, brand_key, account, status) "
           "VALUES (%s, %s, %s, %s)")
    cur.execute(ins, ("production", "acme", "acct_a", "active"))
    cur.execute(ins, ("production", "acme", "acct_b", "released"))   # 历史行不撞
    cur.execute(ins, ("sandbox", "acme", "acct_b", "active"))        # 沙箱不撞生产
    cur.execute("SAVEPOINT s")
    with pytest.raises(psycopg.errors.UniqueViolation):
        cur.execute(ins, ("production", "acme", "acct_b", "active"))
    cur.execute("ROLLBACK TO SAVEPOINT s")


@needs_pg
def test_pg_readonly_grants_do_not_reach_the_tokens(cur):
    """拿 db_init 真实的授权语句授给一个临时角色,它仍读不到令牌表。"""
    import psycopg
    source = (_ROOT / "workflows" / "db_init.py").read_text(encoding="utf-8")
    grants = re.search(r'_READONLY_SQL = """(.*?)"""', source, re.S).group(1)
    grants = grants.split("END $do$;")[1].replace("readonly", "ebay_guard_ro")
    cur.execute("CREATE ROLE ebay_guard_ro")
    cur.execute(grants)
    cur.execute("SET LOCAL ROLE ebay_guard_ro")
    cur.execute(f"SELECT count(*) FROM {ebay.LISTINGS_TABLE}")          # 看得到业务表
    cur.execute("SAVEPOINT s")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        cur.execute(f"SELECT count(*) FROM {ebay.TOKENS_TABLE}")
    cur.execute("ROLLBACK TO SAVEPOINT s")
    cur.execute("RESET ROLE")
