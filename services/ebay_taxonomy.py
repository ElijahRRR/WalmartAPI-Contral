"""eBay 类目树与类目属性的本地缓存(设计 docs/ebay_design.md §八)。

eBay 的类目接口日配额很小,所以整棵树与用到的类目属性都落库,上架时只读库。
两条纪律:

  · **换版才重拉**:先调一个很轻的哨兵接口比版本,没变就什么都不做。
  · **读不全不是零**:拉回来的树若对不上自己报的身份、是空的、或比库里的
    小了一大截,就**拒绝替换**并报错 —— 宁可继续用旧树,也不拿残缺的树
    把全部类目映射变成「类目不存在」。
"""

import json
import logging

from api.ebay import _client, taxonomy
from registry import db, ebay

logger = logging.getLogger("services.ebay_taxonomy")

#: 新树的节点数不到库里旧树的这个比例,就当它没读全(换版一次变化不会这么大)。
SHRINK_FLOOR = 0.5
PATH_SEP = " > "


def flatten(tree: dict) -> list[dict]:
    """输入:eBay 的整棵类目树 → 输出:节点行 [{category_id, name, parent_id, level, is_leaf, path}]。

    含根节点(parent_id 为 None)。`path` 从根的下一层算起(根的名字对人没有信息量)。
    同一个类目 id 出现两次说明响应坏了(eBay 的树每个节点只有一个父),直接抛错。
    """
    root = tree.get("rootCategoryNode")
    if not isinstance(root, dict):
        raise ValueError("类目树没有根节点")
    rows, seen = [], set()
    stack = [(root, None, [])]
    while stack:
        node, parent_id, trail = stack.pop()
        cat = node.get("category") or {}
        cid, name = str(cat.get("categoryId") or ""), str(cat.get("categoryName") or "")
        if not cid or not name:
            raise ValueError(f"类目树里有节点缺 id 或名字(父 {parent_id})")
        if cid in seen:
            raise ValueError(f"类目 {cid} 在树里出现了两次")
        seen.add(cid)
        children = node.get("childCategoryTreeNodes") or []
        here = trail + [name] if parent_id is not None else []
        leaf = node.get("leafCategoryTreeNode")
        rows.append({
            "category_id": cid, "name": name, "parent_id": parent_id,
            "level": int(node.get("categoryTreeNodeLevel") or len(here)),
            "is_leaf": bool(leaf) if leaf is not None else not children,
            "path": PATH_SEP.join(here) if here else name,
        })
        for child in reversed(children):
            stack.append((child, cid, here))
    return rows


_SQL_TREE = f"""
SELECT tree_id, tree_version, node_count, leaf_count, fetched_at
FROM {ebay.CATEGORY_TREES_TABLE} WHERE env = %s AND marketplace_id = %s
"""
_SQL_DROP_NODES = f"DELETE FROM {ebay.CATEGORIES_TABLE} WHERE env = %s AND marketplace_id = %s"
_SQL_ADD_NODE = f"""
INSERT INTO {ebay.CATEGORIES_TABLE}
    (env, marketplace_id, category_id, name, parent_id, level, is_leaf, path, tree_version)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
"""
_SQL_SET_TREE = f"""
INSERT INTO {ebay.CATEGORY_TREES_TABLE} AS t
    (env, marketplace_id, tree_id, tree_version, node_count, leaf_count)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (env, marketplace_id) DO UPDATE SET
    tree_id = EXCLUDED.tree_id, tree_version = EXCLUDED.tree_version,
    node_count = EXCLUDED.node_count, leaf_count = EXCLUDED.leaf_count, fetched_at = now()
"""


def current_tree(env: str, marketplace: str) -> dict | None:
    """输入:环境 + 站点 → 输出:库里那棵树的 {tree_id, tree_version, node_count, leaf_count, fetched_at};没有为 None。"""
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_TREE, (env, marketplace))
        row = cur.fetchone()
    if row is None:
        return None
    return dict(zip(("tree_id", "tree_version", "node_count", "leaf_count", "fetched_at"), row))


def sync_tree(app: dict, marketplace: str = ebay.DEFAULT_MARKETPLACE, *,
              write: bool = True, force: bool = False) -> dict:
    """输入:应用 dict + 站点 → 输出:{tree_id, old_version, new_version, changed, written, nodes, leaves}。

    先比版本;没变(且没 force)就不拉。`write=False`(空跑)只比版本、不拉树、不写库。
    """
    env = app["env"]
    sentinel = taxonomy.get_default_tree(app, marketplace)
    tree_id, version = str(sentinel["categoryTreeId"]), str(sentinel["categoryTreeVersion"])
    stored = current_tree(env, marketplace)
    out = {"tree_id": tree_id, "old_version": stored and stored["tree_version"],
           "new_version": version, "written": False, "nodes": None, "leaves": None,
           "changed": not stored or (stored["tree_id"], stored["tree_version"]) != (tree_id, version)}
    if not (out["changed"] or force) or not write:
        return out

    tree = taxonomy.get_category_tree(app, tree_id)
    # 写之前核对响应自己报的身份:不同站点、不同版本的树长得一样,写错了不会报错。
    got_id, got_version = str(tree.get("categoryTreeId") or ""), str(tree.get("categoryTreeVersion") or "")
    if got_id != tree_id or not got_version:
        raise RuntimeError(f"拒绝写入类目树:请求的是树 {tree_id},响应自报是树 {got_id!r} 版本 {got_version!r}")
    markets = tree.get("applicableMarketplaceIds")
    if isinstance(markets, list) and markets and marketplace not in markets:
        raise RuntimeError(f"拒绝写入类目树:响应说这棵树用于 {markets},不含 {marketplace}")
    rows = flatten(tree)
    leaves = sum(1 for r in rows if r["is_leaf"])
    if leaves == 0:
        raise RuntimeError(f"拒绝写入类目树:{len(rows)} 个节点里没有一个叶子,响应不完整")
    if stored and not force and len(rows) < stored["node_count"] * SHRINK_FLOOR:
        raise RuntimeError(
            f"拒绝写入类目树:新树只有 {len(rows)} 个节点,库里旧树有 {stored['node_count']} 个。"
            "多半是没读全;确认无误后带 -p force=1 重跑。")

    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_DROP_NODES, (env, marketplace))
        cur.executemany(_SQL_ADD_NODE, [
            (env, marketplace, r["category_id"], r["name"], r["parent_id"], r["level"],
             r["is_leaf"], r["path"], got_version) for r in rows])
        cur.execute(_SQL_SET_TREE, (env, marketplace, tree_id, got_version, len(rows), leaves))
    out.update(written=True, nodes=len(rows), leaves=leaves, new_version=got_version)
    logger.info("eBay 类目树已更新:%s %s 版本 %s → %s,%d 个节点 / %d 个叶子",
                env, marketplace, out["old_version"], got_version, len(rows), leaves)
    return out


_SQL_NODES = f"""
SELECT c.category_id, c.is_leaf, a.tree_version
FROM {ebay.CATEGORIES_TABLE} c
LEFT JOIN {ebay.CATEGORY_ASPECTS_TABLE} a
       ON a.env = c.env AND a.marketplace_id = c.marketplace_id AND a.category_id = c.category_id
WHERE c.env = %s AND c.marketplace_id = %s AND c.category_id = ANY(%s)
"""
_SQL_SET_ASPECTS = f"""
INSERT INTO {ebay.CATEGORY_ASPECTS_TABLE} AS a
    (env, marketplace_id, category_id, tree_version, aspects)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (env, marketplace_id, category_id) DO UPDATE SET
    tree_version = EXCLUDED.tree_version, aspects = EXCLUDED.aspects, fetched_at = now()
"""
_SQL_ASPECTS = f"""
SELECT a.aspects FROM {ebay.CATEGORY_ASPECTS_TABLE} a
JOIN {ebay.CATEGORY_TREES_TABLE} t
  ON t.env = a.env AND t.marketplace_id = a.marketplace_id AND t.tree_version = a.tree_version
WHERE a.env = %s AND a.marketplace_id = %s AND a.category_id = %s
"""


def sync_aspects(app: dict, category_ids: list[str],
                 marketplace: str = ebay.DEFAULT_MARKETPLACE, *, write: bool = True) -> dict:
    """输入:应用 dict + 类目 id 列表 → 输出:{fetched, fresh, refused: {id: 原因}, failed: {id: 原因}}。

    只拉「是叶子、且库里没有当前树版本的属性」的类目。不在树里或不是叶子的
    **不调 eBay**,直接点名(eBay 只允许把 listing 挂在叶子上)。单个类目失败不
    影响其它;本地配额用尽则立刻停,剩下的都记失败。`write=False` 只算不拉。
    """
    env = app["env"]
    want = list(dict.fromkeys(str(c).strip() for c in category_ids if str(c).strip()))
    out = {"fetched": [], "fresh": [], "refused": {}, "failed": {}}
    tree = current_tree(env, marketplace)
    if tree is None:
        raise RuntimeError(f"库里还没有 {env} {marketplace} 的类目树,先同步类目树")
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_NODES, (env, marketplace, want))
        known = {cid: (is_leaf, cached) for cid, is_leaf, cached in cur.fetchall()}
    todo = []
    for cid in want:
        if cid not in known:
            out["refused"][cid] = "不在当前类目树里"
        elif not known[cid][0]:
            out["refused"][cid] = "不是叶子类目"
        elif known[cid][1] == tree["tree_version"]:
            out["fresh"].append(cid)
        else:
            todo.append(cid)
    if not write:
        out["fetched"] = todo
        return out
    stopped = None
    for cid in todo:
        if stopped:
            out["failed"][cid] = stopped
            continue
        try:
            aspects = taxonomy.get_item_aspects(app, tree["tree_id"], cid)
        except _client.EbayQuotaError as e:
            stopped = out["failed"][cid] = f"本地配额用尽:{e}"
            continue
        except Exception as e:                          # noqa: BLE001
            out["failed"][cid] = str(e)
            continue
        with db.pg_conn() as conn, conn.cursor() as cur:
            cur.execute(_SQL_SET_ASPECTS, (env, marketplace, cid, tree["tree_version"],
                                           json.dumps(aspects, ensure_ascii=False)))
        out["fetched"].append(cid)
    return out


def aspects_of(env: str, marketplace: str, category_id: str) -> list[dict] | None:
    """输入:环境 + 站点 + 类目 id → 输出:该类目的属性数组;**没有当前树版本的缓存回 None**。

    None 与空列表是两回事:None = 没拉过或已过期(调用方应当拦下并点名「类目属性
    没同步」),空列表 = eBay 明确说这个类目没有属性。
    """
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_ASPECTS, (env, marketplace, str(category_id)))
        row = cur.fetchone()
    return None if row is None else row[0]
