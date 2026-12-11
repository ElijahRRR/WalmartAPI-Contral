"""eBay 隔离守门(docs/ebay_design.md §三)。

所有者 2026-12-10 定的做法:eBay 的表和代码全部新建,沃尔玛侧代码**只调用、
不修改**。这句话靠自觉守不住,这里把它钉成三条能变红的断言:

  1. eBay 代码自己的写入 SQL 只碰 registry.ebay.TABLES 里的表;
  2. eBay 代码从沃尔玛侧 import 的名字全在「允许调用清单」里(设计 §3.2);
  3. 非 eBay 代码不 import 任何 eBay 模块(依赖单向,删掉 eBay 沃尔玛照常跑)。

每条都有一组「喂一段违规代码必须被抓到」的自测 —— 扫不到东西的守门是假绿。
"""

import ast
import pathlib
import re

import pytest

from registry import ebay

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_PACKAGES = ("api", "services", "workflows", "registry")


def _is_ebay(path: pathlib.Path) -> bool:
    rel = path.relative_to(_ROOT).as_posix()
    return (rel.startswith("api/ebay/") or rel == "registry/ebay.py"
            or re.fullmatch(r"(services|workflows)/ebay_\w+\.py", rel) is not None)


def _project_files() -> list[pathlib.Path]:
    out = [_ROOT / "cli.py"]
    for pkg in _PACKAGES:
        out += sorted(p for p in (_ROOT / pkg).rglob("*.py") if "__pycache__" not in p.parts)
    return out


def _ebay_files() -> list[pathlib.Path]:
    return [p for p in _project_files() if _is_ebay(p)]


def _other_files() -> list[pathlib.Path]:
    return [p for p in _project_files() if not _is_ebay(p)]


def _rel(path: pathlib.Path) -> str:
    return path.relative_to(_ROOT).as_posix()


# ── 1. 写入 SQL 只碰 eBay 的表 ───────────────────────────────────────

# 只认大写关键字:本仓 SQL 关键字一律大写,而日志与注释里的英文 update/delete 是小写。
_WRITE_RE = re.compile(
    r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM|TRUNCATE(?:\s+TABLE)?|ALTER\s+TABLE"
    r"|DROP\s+TABLE(?:\s+IF\s+EXISTS)?|CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?)"
    r"\s+(?:ONLY\s+)?(\{[^}]*\}|[A-Za-z_][\w.]*)")
# `ON CONFLICT … DO UPDATE SET`、`FOR UPDATE SKIP LOCKED / OF / NOWAIT` 里 UPDATE
# 后面跟的不是表名。
_NOT_A_TABLE = {"SET", "SKIP", "OF", "NOWAIT", "NO"}


def _render(node: ast.AST) -> str | None:
    """字符串常量原样返回;f-string 把 {表达式} 留成占位,交给下面解析。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                parts.append(str(v.value))
            else:
                parts.append("{" + ast.unparse(v.value) + "}")
        return "".join(parts)
    return None


def _resolve(target: str) -> str | None:
    """占位 `{ebay.X_TABLE}` / `{X_TABLE}` → registry.ebay 里的表名;解析不了回 None。"""
    if not target.startswith("{"):
        return target
    name = target.strip("{}").split(".")[-1]
    value = getattr(ebay, name, None)
    return value if isinstance(value, str) else None


def _bad_writes(source: str) -> list[str]:
    """输入:一份源码 → 输出:写到 eBay 表以外的 SQL 目标(空 = 干净)。"""
    bad = []
    for node in ast.walk(ast.parse(source)):
        text = _render(node)
        if not text:
            continue
        for kw, target in _WRITE_RE.findall(text):
            if target.upper() in _NOT_A_TABLE:
                continue
            table = _resolve(target)
            if table not in ebay.TABLES:
                bad.append(f"{' '.join(kw.split())} {target}")
    return bad


@pytest.mark.parametrize("path", _ebay_files(), ids=_rel)
def test_ebay_code_only_writes_ebay_tables(path):
    assert _bad_writes(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("snippet", [
    'cur.execute("INSERT INTO catalog.claims (kind) VALUES (%s)")',
    'cur.execute("UPDATE catalog.listing_sources SET sku = %s")',
    'cur.execute("DELETE FROM ops.feed_log WHERE id = 1")',
    'cur.execute("UPDATE catalog.upc_pool SET status = \'used\'")',   # 池只许经池自己的函数
    'cur.execute(f"INSERT INTO {some_table} (a) VALUES (1)")',          # 解析不了的目标也算
    'cur.execute(f"UPDATE {resources.UPC_SHEET} SET a = 1")',
])
def test_the_write_guard_catches_foreign_tables(snippet):
    assert _bad_writes(snippet), snippet


@pytest.mark.parametrize("snippet", [
    'cur.execute("INSERT INTO catalog.ebay_listings (sku) VALUES (%s)")',
    'cur.execute(f"UPDATE {ebay.CALLS_TABLE} SET status = %s WHERE id = %s")',
    'cur.execute(f"INSERT INTO {LISTINGS_TABLE} (sku) VALUES (%s) ON CONFLICT (sku) DO UPDATE SET asin = 1")',
    'cur.execute("SELECT 1 FROM ops.ebay_calls WHERE id = %s FOR UPDATE SKIP LOCKED")',
    'cur.execute("SELECT asin FROM catalog.products")',                  # 只读共享产品数据
    'logger.info("will update the listing and delete from cache")',      # 小写英文不是 SQL
])
def test_the_write_guard_lets_ebay_tables_and_reads_through(snippet):
    assert _bad_writes(snippet) == [], snippet


# ── 2. 从沃尔玛侧只调用清单里的东西 ─────────────────────────────────

# 全仓公共设施:整个模块可用。
_INFRA = {
    "registry.db", "registry.paths", "registry.resources",
    "api.feishu", "api.llm",
    "services.llm_cache", "services.sheet_layout", "services.params",
    "services.notify_fmt",
}
# 沃尔玛侧业务模块:只许用点名的这几个(设计 §3.2;加一个要先改设计)。
_ALLOWED = {
    "services.amz_source": {"fetch_products", "latest_seen", "Seen", "MARKETPLACE",
                            "MIN_INVENTORY", "IN_STOCK_QTY", "SNAPSHOT_FRESH_HOURS"},
    "services.maintenance_intents": {"classify", "used_offer"},
    "services.pricing": {"landed_price", "parse_multiplier"},
    "services.mp_mapper": {"scrub_brand", "sort_images", "clamp", "FORCE_BRAND"},
    "services.brand_key": {"brand_key"},
    "services.upc_pool": {"claim", "mark_used", "release"},
    "services.stores": {"registered_names"},
    # 上架前推采集(所有者 2026-12-11:像沃尔玛上架那样)。台账与摄取会写共享表,
    # 但都是经沃尔玛侧自己的函数写;`scraper` 模块本身还要原样传给 pump_batches。
    "api.scraper": {"submit_batch", "BatchExistsError"},
    "services.scrape_batches": {"record", "prioritize", "wait_settled", "check_open"},
    "services.product_ingest": {"pump_batches"},
    "api._client": {"backoff"},
}


def _is_ebay_module(mod: str) -> bool:
    return (mod == "registry.ebay" or mod == "api.ebay" or mod.startswith("api.ebay.")
            or re.fullmatch(r"(services|workflows)\.ebay_\w+", mod) is not None)


def _imports(tree: ast.AST):
    """产出 (完整模块名, 导入的名字或 None, 本地别名)。只看本项目的包。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] in _PACKAGES:
                    yield a.name, None, (a.asname or a.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.split(".")[0] not in _PACKAGES:
                continue
            for a in node.names:
                full = f"{node.module}.{a.name}"
                # `from services import pricing` 导入的是子模块 —— 从裸包导入的
                # 一律按子模块算,**不看文件在不在**(还没建的 eBay 模块也要认得出);
                # `from services.pricing import landed_price` 导入的是名字。
                as_path = _ROOT / pathlib.Path(*full.split("."))
                if node.module in _PACKAGES or as_path.with_suffix(".py").exists() \
                        or as_path.is_dir():
                    yield full, None, (a.asname or a.name)
                else:
                    yield node.module, a.name, (a.asname or a.name)


def _bad_imports(source: str, rel: str) -> list[str]:
    """输入:一份 eBay 源码 + 它的相对路径 → 输出:越界的引用(空 = 干净)。"""
    tree = ast.parse(source)
    bad, restricted_alias = [], {}
    in_api = rel.startswith("api/")
    for mod, name, alias in _imports(tree):
        if mod.startswith("workflows"):
            bad.append(f"任何层不准 import workflows:{mod}")
        elif in_api and mod.startswith("services"):
            bad.append(f"api 层不准 import services:{mod}")
        elif _is_ebay_module(mod) or mod in _INFRA:
            continue
        elif mod in _ALLOWED:
            if name is None:
                restricted_alias[alias] = mod
            elif name not in _ALLOWED[mod]:
                bad.append(f"{mod}.{name} 不在允许调用清单里")
        else:
            bad.append(f"{mod} 不在允许调用清单里")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id in restricted_alias:
            mod = restricted_alias[node.value.id]
            if node.attr not in _ALLOWED[mod]:
                bad.append(f"{mod}.{node.attr} 不在允许调用清单里")
    return bad


@pytest.mark.parametrize("path", _ebay_files(), ids=_rel)
def test_ebay_code_only_calls_the_allowed_walmart_side_names(path):
    assert _bad_imports(path.read_text(encoding="utf-8"), _rel(path)) == []


@pytest.mark.parametrize("snippet,rel", [
    ("from services import claims\nclaims.claim_many(conn, [])", "services/ebay_x.py"),
    ("from services import sku_codec", "services/ebay_x.py"),
    ("from services.pricing import walmart_price", "services/ebay_x.py"),
    ("from services import pricing\npricing.walmart_price('FBA', 1, {})", "services/ebay_x.py"),
    ("from services import upc_pool\nupc_pool.burn(conn, [], 'conflict')", "services/ebay_x.py"),
    ("import services.listing_sources as ls", "services/ebay_x.py"),
    ("from api import _client\n_client.safe_get_ex(u, t, c, p)", "services/ebay_x.py"),
    ("from workflows import list_new", "services/ebay_x.py"),
    ("from services import not_on_the_list", "services/ebay_x.py"),
    ("import services", "services/ebay_x.py"),
    ("from services import params", "api/ebay/x.py"),
])
def test_the_import_guard_catches_names_outside_the_list(snippet, rel):
    assert _bad_imports(snippet, rel), snippet


@pytest.mark.parametrize("snippet,rel", [
    ("from services import pricing\npricing.landed_price(1, 2)", "services/ebay_x.py"),
    ("from services.upc_pool import claim, mark_used, release", "services/ebay_x.py"),
    ("from api._client import backoff", "api/ebay/_client.py"),
    ("from registry import db, ebay", "api/ebay/_client.py"),
    ("from api.ebay import _client\nfrom services import ebay_accounts", "services/ebay_x.py"),
    ("from api import feishu\nfrom services import sheet_layout, notify_fmt", "services/ebay_x.py"),
    ("import json, httpx", "api/ebay/_client.py"),
])
def test_the_import_guard_lets_listed_names_through(snippet, rel):
    assert _bad_imports(snippet, rel) == [], snippet


# ── 3. 非 eBay 代码不 import eBay ───────────────────────────────────

def _imports_ebay(source: str) -> list[str]:
    return sorted({mod for mod, _name, _alias in _imports(ast.parse(source))
                   if _is_ebay_module(mod)})


@pytest.mark.parametrize("path", _other_files(), ids=_rel)
def test_walmart_side_code_never_imports_ebay(path):
    assert _imports_ebay(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("snippet", [
    "from registry import ebay",
    "from api.ebay import _client",
    "import services.ebay_accounts",
    "from services import ebay_listings",
    "from workflows import ebay_sync",
])
def test_the_reverse_guard_catches_an_ebay_import(snippet):
    assert _imports_ebay(snippet), snippet


def test_the_file_split_sees_both_sides():
    """分不出两边的守门等于没扫:eBay 侧至少有常量文件,沃尔玛侧有它的主力模块。"""
    ebay_side = {_rel(p) for p in _ebay_files()}
    other_side = {_rel(p) for p in _other_files()}
    assert "registry/ebay.py" in ebay_side
    assert {"api/_client.py", "services/upc_pool.py", "workflows/list_new.py",
            "cli.py"} <= other_side
    assert not ebay_side & other_side
