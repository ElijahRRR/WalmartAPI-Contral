"""Commerce Taxonomy 接口(官方规范 refdata/specs/ebay/commerce_taxonomy_v1_oas3.json)。

全族用**应用令牌**(不属于任何卖家)。一端点一函数,原样返回,不做业务判断。
⚠ 这个接口族的日配额很小(官方 5,000,本仓 4,000):结果必须落库缓存,
**禁止逐商品调**。
"""

from api.ebay import _client
from registry import ebay


def _get(app: dict, path: str, **kw) -> object:
    return _client.call(app, "GET", ebay.TAXONOMY, path, token_kind=ebay.TOKEN_APP, **kw).data


def get_default_tree(app: dict, marketplace_id: str) -> dict:
    """输入:应用 dict + 站点 → 输出:{categoryTreeId, categoryTreeVersion}。

    这是「树换版没有」的哨兵:只回树 id 与版本,很轻。204(该站点没有树)与
    响应里缺这两个键都按读不懂处理 —— 不许返回空让调用方当成「没有树」。
    """
    data = _get(app, "/get_default_category_tree_id", params={"marketplace_id": marketplace_id})
    if not isinstance(data, dict) or not data.get("categoryTreeId") \
            or not data.get("categoryTreeVersion"):
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}的类目树哨兵读不懂(站点 {marketplace_id}):{str(data)[:200]}")
    return data


def get_category_tree(app: dict, tree_id: str) -> dict:
    """输入:应用 dict + 树 id → 输出:整棵树原样 {categoryTreeId, categoryTreeVersion, rootCategoryNode}。

    响应很大(几万个节点);传输层自带 gzip。
    """
    data = _get(app, f"/category_tree/{tree_id}")
    if not isinstance(data, dict) or not isinstance(data.get("rootCategoryNode"), dict):
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}的类目树读不懂(树 {tree_id}):键 "
            f"{sorted(data) if isinstance(data, dict) else type(data).__name__}")
    return data


def get_item_aspects(app: dict, tree_id: str, category_id: str) -> list[dict]:
    """输入:应用 dict + 树 id + 叶子类目 id → 输出:该类目的属性数组原样。

    204 = eBay 明确说这个类目没有属性,返回空列表(这是 eBay 给的结论,不是没读到)。
    200 但没有 aspects 数组则按读不懂处理。
    """
    data = _get(app, f"/category_tree/{tree_id}/get_item_aspects_for_category",
                params={"category_id": category_id})
    if data is None:
        return []
    if not isinstance(data, dict) or not isinstance(data.get("aspects"), list):
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}的类目属性读不懂(类目 {category_id}):{str(data)[:200]}")
    return data["aspects"]


def get_category_suggestions(app: dict, tree_id: str, q: str) -> dict:
    """输入:应用 dict + 树 id + 查询词 → 输出:{categorySuggestions, categoryTreeId, categoryTreeVersion}。

    建议按 eBay 认为的相关度排序,**顺序才是信号**;每条里的 `relevancy` 字段官方
    写着「内部或将来使用」,不许当置信度。204 = 没有建议,返回空的建议列表。
    ⚠ 沙箱返回的是样板数据,只有生产环境的结果可用(由调用方把关)。
    """
    data = _get(app, f"/category_tree/{tree_id}/get_category_suggestions", params={"q": q})
    if data is None:
        return {"categorySuggestions": [], "categoryTreeId": tree_id, "categoryTreeVersion": None}
    if not isinstance(data, dict) or not isinstance(data.get("categorySuggestions"), list):
        raise _client.EbayUnreadableError(
            f"{_client.VENDOR}的类目建议读不懂(查询 {q[:40]!r}):{str(data)[:200]}")
    return data
