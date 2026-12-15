"""亚马逊类目 → eBay 叶子类目的映射(设计 docs/ebay_design.md §一 D7、§八)。

三件事,各只有一个出处:

  · **候选检索**(纯函数):对一个亚马逊节点(名字 + 完整路径 + 几条样本标题),
    在本地类目树的**叶子**里按词面相似度取前 K 个。另一个来源是 eBay 的类目
    建议接口,只在生产环境且有可用应用时并进来(沙箱返回的是样板数据)。
  · **建议**:一个节点调一次 LLM,让它从候选里选一个并给置信度与理由。
    两道机器闸 —— 选中的 id 必须在本次候选集里、必须是当前树的叶子 ——
    不过就记「没选出来」,**不许硬塞**。LLM 只写建议,永不写「已放行」。
  · **放行与读方**:把映射提到「已放行」有两个入口、**一条写路径**(`promote`):
    人工逐条点名的 `ebay_catmap_promote`(计划 `plan_promotion`),和把所有者认可的
    全量映射文件整份装进来的 `ebay_catmap_promote_file`(计划 `plan_file_promotion`)。
    批量置「高」只对那份钉住了内容哈希的认可文件开放。上架链只经 `category_for` /
    `category_verdicts` 读,只认「已放行 + 高 + 目标类目在当前树里仍是叶子」。

对沃尔玛侧的表(`catalog.products`、`audit.amazon_taxonomy`、
`audit.amazon_node_paths`)**只读**;写入只碰 `registry.ebay.TABLES` 里的两张映射表。
"""

import csv
import hashlib
import json
import logging
import math
import re
import unicodedata
from collections import Counter
from pathlib import Path

from api import llm
from api.ebay import taxonomy
from registry import db, ebay
from services import ebay_taxonomy, llm_cache

logger = logging.getLogger("services.ebay_catmap")

PATH_SEP = ebay_taxonomy.PATH_SEP

# ── 官方类目结构文件(refdata/ebay_categories/)────────────────────────


def parse_structure_csv(path: Path) -> list[dict]:
    """输入:eBay 类目变更页下载的「新类目结构」CSV → 输出:节点行(形状同 ebay_taxonomy.flatten,不含根)。

    文件格式(eBay 官方原件,2026-06 版实测):前两行是标题与空行,第三行表头
    `L1..L6, Cat ID`;之后每行恰有一个层级列有名字,按先序(父在子前)排列。
    文件**不标叶子**:叶子是推出来的 —— 下一行不比它深,它就没有孩子。
    层级跳级(下一行比它深两层以上)说明文件坏了,直接抛错,不猜。

    **只给测试与离线查看用**:`audit.ebay_categories` 的唯一写入方是
    `services/ebay_taxonomy`(经类目接口),本函数不落库。
    """
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    head_at = next((i for i, r in enumerate(rows) if r and r[0].strip() == "L1"), None)
    if head_at is None:
        raise ValueError(f"{path.name} 里找不到「L1 … Cat ID」表头")
    header = [h.strip() for h in rows[head_at]]
    if header[-1] != "Cat ID" or header[:-1] != [f"L{i}" for i in range(1, len(header))]:
        raise ValueError(f"{path.name} 的表头不认识:{header}")
    depth_cols = len(header) - 1
    nodes, trail = [], []
    for line_no, r in enumerate(rows[head_at + 1:], start=head_at + 2):
        if not any(c.strip() for c in r):
            continue
        named = [(i, c.strip()) for i, c in enumerate(r[:depth_cols]) if c.strip()]
        cid = r[depth_cols].strip() if len(r) > depth_cols else ""
        if len(named) != 1 or not cid:
            raise ValueError(f"{path.name} 第 {line_no} 行不是「一个层级名 + 类目 id」:{r}")
        level, name = named[0][0] + 1, named[0][1]
        if level > len(trail) + 1:
            raise ValueError(f"{path.name} 第 {line_no} 行跳级(L{len(trail)} 之后直接 L{level})")
        trail = trail[:level - 1] + [(cid, name)]
        nodes.append({"category_id": cid, "name": name,
                      "parent_id": trail[-2][0] if level > 1 else None,
                      "level": level, "path": PATH_SEP.join(n for _, n in trail)})
    for i, node in enumerate(nodes):
        nxt = nodes[i + 1]["level"] if i + 1 < len(nodes) else 0
        node["is_leaf"] = nxt <= node["level"]
    ids = Counter(n["category_id"] for n in nodes)
    dup = [cid for cid, k in ids.items() if k > 1]
    if dup:
        raise ValueError(f"{path.name} 里类目 id 重复:{dup[:5]}")
    return nodes


# ── 候选检索(纯函数,不连库、不联网)────────────────────────────────

_TOKEN = re.compile(r"[a-z0-9]+")
# 只滤掉没有区分度的虚词;「other」也滤掉:eBay 每个父类下都有一个
# 「Other …」叶子,它们只靠这个词匹配不上任何东西。
_STOP = frozenset("""
a an and or the for with of in on to by from at as is are be
other others more misc miscellaneous new
""".split())


def _stem(word: str) -> str:
    """极简的复数归一:frames→frame、accessories→accessory、boxes→box。只为对齐单复数,不求语言学正确。"""
    if len(word) <= 3 or word.endswith(("ss", "us", "is")):
        return word
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith(("ches", "shes", "xes", "zes", "sses")):
        return word[:-2]
    if word.endswith("s"):
        return word[:-1]
    return word


def tokens(text: str) -> list[str]:
    """输入:任意文本 → 输出:归一后的词(去重音、小写、去虚词、单复数对齐),保序可重复。"""
    plain = unicodedata.normalize("NFKD", text or "")
    plain = "".join(c for c in plain if not unicodedata.combining(c)).lower()
    return [_stem(w) for w in _TOKEN.findall(plain) if w not in _STOP and not w.isdigit()]


def compounds(text: str) -> set[str]:
    """输入:类目名 → 输出:相邻两词拼起来的合成词(Shower Heads → showerhead)。

    亚马逊与 eBay 对同一个东西常常一边写合成词、一边拆开写(Showerheads /
    Shower Heads、Doormats / Door Mats、Flagpole / Flag Poles),纯按词比对就对不上
    (2026-12-10 首批人工判定实见)。只给 eBay 叶子名加,查询侧不变。
    """
    words = tokens(text)
    return {_stem(a + b) for a, b in zip(words, words[1:])}


class LeafIndex:
    """本地类目树叶子的词面索引。一轮建一次,每个亚马逊节点查一次。

    文档 = 叶子名(主字段)+ 祖先路径(次字段);idf 按叶子数算。
    """

    #: 命中叶子名 vs 只命中祖先路径的权重
    NAME_HIT, PATH_HIT = 1.0, 0.35

    def __init__(self, leaves: list[dict]):
        self.leaves = [l for l in leaves if l.get("is_leaf")]
        self.by_id = {str(l["category_id"]): l for l in self.leaves}
        self._base = [set(tokens(l["name"])) for l in self.leaves]     # 覆盖度只按原词算
        self._name = [b | compounds(l["name"]) for b, l in zip(self._base, self.leaves)]
        self._path = [set(tokens(l["path"])) | compounds(l["name"]) for l in self.leaves]
        df = Counter(t for p in self._path for t in p)
        n = max(len(self.leaves), 1)
        self.idf = {t: math.log(1 + n / k) for t, k in df.items()}
        self._posting: dict[str, list[int]] = {}
        for i, p in enumerate(self._path):
            for t in p:
                self._posting.setdefault(t, []).append(i)

    def __len__(self) -> int:
        return len(self.leaves)

    @staticmethod
    def _demote(path: str, query: dict[str, float]) -> float:
        """输入:叶子路径 + 查询 → 输出:打折系数。

        落在 registry 登记的前缀下就打折;查询里出现该前缀的豁免词(没登记就用前缀
        末段的词,如亚马逊「Collectible Coins」对 eBay「Coins & Paper Money」)就不打折。
        """
        for prefix, exempt in ebay.CATMAP_DEMOTED_PREFIXES.items():
            if path == prefix or path.startswith(prefix + PATH_SEP):
                words = exempt or tokens(prefix.split(PATH_SEP)[-1])
                if not any(t in query for t in words):
                    return ebay.CATMAP_DEMOTED_FACTOR
        return 1.0

    def search(self, query: dict[str, float], k: int) -> list[tuple[dict, float]]:
        """输入:{词: 权重} + 取几个 → 输出:[(叶子行, 分数)],分数从高到低;没有共同词的叶子不出现。"""
        scores: dict[int, float] = {}
        for t, w in query.items():
            idf = self.idf.get(t)
            if not idf:
                continue
            for i in self._posting[t]:
                hit = self.NAME_HIT if t in self._name[i] else self.PATH_HIT
                scores[i] = scores.get(i, 0.0) + w * idf * hit
        out = []
        for i, s in scores.items():
            name, path = self._base[i], self._path[i]
            # 叶子名被查询覆盖得越全越像:「Frames」被「…Picture Frames」全覆盖,
            # 「Speaker Frames」只覆盖一半。叶子名没有实词(全是虚词)时不罚。
            cover = (sum(1 for t in name if t in query) / len(name)) if name else 1.0
            # 路径里查询没提到的词越多越不像:「Collectibles > Animals > Cats > Picture
            # Frames」多出三个查询里没有的词,「Home & Garden > Home Décor > Frames」只多一个。
            mass = sum(self.idf[t] for t in path) or 1.0
            precision = sum(self.idf[t] for t in path if t in query) / mass
            out.append((i, s * (0.4 + 0.6 * cover) * (0.3 + 0.7 * precision)
                        * self._demote(self.leaves[i]["path"], query)))
        out.sort(key=lambda x: (-x[1], self.leaves[x[0]]["path"]))
        return [(self.leaves[i], round(s, 4)) for i, s in out[:k]]


def node_query(name: str, paths: list[str], titles: list[str]) -> dict[str, float]:
    """输入:亚马逊节点名 + 它的完整路径(可多条,DAG)+ 样本标题 → 输出:{词: 权重}。

    节点名最重;路径越靠近叶子越重,根最轻(「Home & Kitchen」这种根对选 eBay 叶子
    几乎没信息);标题里的词按「在几条标题里出现」给权重,只出现一次的品牌词、
    型号词自然被压低。多个来源命中同一个词取最大值,不累加。
    """
    q: dict[str, float] = {}

    def put(words, w):
        for t in words:
            q[t] = max(q.get(t, 0.0), w)

    put(tokens(name), 3.0)
    for path in paths:
        segs = [s for s in path.split(PATH_SEP.strip()) if s.strip()]
        for depth, seg in enumerate(reversed(segs[:-1] if segs and segs[-1].strip() == name.strip()
                                              else segs)):
            put(tokens(seg), max(2.0 - 0.5 * depth, 0.5))
    if titles:
        seen = Counter(t for title in titles for t in set(tokens(title)))
        for t, n in seen.items():
            put([t], 1.5 * n / len(titles))
    return q


def local_candidates(index: LeafIndex, name: str, paths: list[str], titles: list[str],
                     k: int = ebay.CATMAP_LOCAL_TOP_K) -> list[dict]:
    """输入:索引 + 亚马逊节点 → 输出:候选 [{category_id, name, path, score, source:'local', rank}]。

    主检索取前 k 个;另用路径上的**父段**与**根段**各单独查一次,补几个「大类级」
    兜底候选(排在后面)。理由:很多亚马逊叶子名在 eBay 没有对应词,真正的落点
    只能从上层看出来 —— 亚马逊「Books > … > Respiratory」在 eBay 就是
    「Books & Magazines > Books」,而叶子名里一个 book 都没有(2026-12-10 用所有者
    给的亚马逊全量类目抽样实测)。
    """
    hits = index.search(node_query(name, paths, titles), k)
    seen = {str(l["category_id"]) for l, _ in hits}
    extra = []
    for path in paths[:1]:
        segs = [s.strip() for s in path.split(PATH_SEP.strip()) if s.strip()]
        for seg, n in ((segs[-2] if len(segs) > 2 else None, ebay.CATMAP_PARENT_EXTRA),
                       (segs[0] if len(segs) > 1 else None, ebay.CATMAP_ROOT_EXTRA)):
            if not seg:
                continue
            for leaf, s in index.search(dict.fromkeys(tokens(seg), 1.0), n):
                if str(leaf["category_id"]) not in seen:
                    seen.add(str(leaf["category_id"]))
                    extra.append((leaf, None))
    return [{"category_id": str(l["category_id"]), "name": l["name"], "path": l["path"],
             "score": s, "source": ebay.CATMAP_SRC_LOCAL, "rank": r}
            for r, (l, s) in enumerate(hits + extra, start=1)]


def api_candidates(resp: dict, leaf_ids: set[str], tree_version: str) -> tuple[list[dict], str]:
    """输入:类目建议接口的响应 + 本地叶子 id 集 + 本地树版本 → 输出:(候选, 备注)。

    接口返回的顺序就是 eBay 的相关度(官方规范:第一个最相关),`relevancy` 字段
    官方写明「内部或将来使用」,不用。响应自报的树版本与本地不同就整份不用
    (id 可能已经挪过),不在本地叶子里的建议也丢掉 —— 都写进备注,不静默。
    """
    got = str(resp.get("categoryTreeVersion") or "")
    if got and got != tree_version:
        return [], f"建议接口的树版本 {got} 与本地 {tree_version} 不同,整份不用"
    out, dropped = [], []
    for rank, s in enumerate(resp.get("categorySuggestions") or [], start=1):
        cat = (s or {}).get("category") or {}
        cid = str(cat.get("categoryId") or "").strip()
        if not cid:
            continue
        if cid not in leaf_ids:
            dropped.append(cid)
            continue
        ancestors = [a.get("categoryName", "") for a in reversed(s.get("categoryTreeNodeAncestors") or [])
                     if a.get("categoryTreeNodeLevel", 1) != 0]
        out.append({"category_id": cid, "name": str(cat.get("categoryName") or ""),
                    "path": PATH_SEP.join([*ancestors, str(cat.get("categoryName") or "")]),
                    "score": None, "source": ebay.CATMAP_SRC_API, "rank": rank})
    note = f"建议接口给的 {len(dropped)} 个类目不在本地叶子里,已丢:{'、'.join(dropped[:5])}" \
        if dropped else ""
    return out, note


def merge_candidates(local: list[dict], api: list[dict], index: LeafIndex,
                     cap: int = ebay.CATMAP_MAX_CANDIDATES) -> list[dict]:
    """输入:两路候选 → 输出:合并去重后的候选(路径一律取本地树的,两路都有的标 source='local+api')。

    顺序:两路都命中的在前,然后按本地排名与接口排名交错,截到 cap 个。
    """
    by_id: dict[str, dict] = {}
    for c in local + api:
        cid = c["category_id"]
        if cid in by_id:
            by_id[cid]["source"] = ebay.CATMAP_SRC_BOTH
            by_id[cid]["api_rank"] = c["rank"] if c["source"] == ebay.CATMAP_SRC_API \
                else by_id[cid].get("api_rank")
            continue
        leaf = index.by_id.get(cid, c)
        row = {"category_id": cid, "name": leaf["name"], "path": leaf["path"],
               "source": c["source"], "score": c["score"]}
        row["local_rank" if c["source"] == ebay.CATMAP_SRC_LOCAL else "api_rank"] = c["rank"]
        by_id[cid] = row

    def order(c):
        ranks = [r for r in (c.get("local_rank"), c.get("api_rank")) if r]
        return (c["source"] != ebay.CATMAP_SRC_BOTH, min(ranks) if ranks else 999, c["category_id"])

    return sorted(by_id.values(), key=order)[:cap]


# ── LLM 建议 ─────────────────────────────────────────────────────────

_SYSTEM = (
    "You map an Amazon.com browse category to exactly one eBay US leaf category. "
    "You will get the Amazon category (name, full paths, sample product titles) and a list of "
    "candidate eBay leaf categories. Pick the single candidate that fits the products best, "
    "using ONLY a category_id from the list. If none of them fits, return null. "
    "Never invent an id. Confidence: 高 = clearly the right place for these products; "
    "中 = plausible but a closer category may exist or products are mixed; 低 = weak fit. "
    'Reply with a JSON object: {"category_id": "<id or null>", "confidence": "高|中|低", '
    '"reason": "<one short sentence in Chinese>"}'
)


def build_messages(node: dict, candidates: list[dict]) -> list[dict]:
    """输入:亚马逊节点 + 候选 → 输出:发给 LLM 的 messages(内容确定、可缓存)。"""
    payload = {
        "amazon_category": {"browse_node_id": node["browse_node_id"], "name": node["name"],
                            "paths": node["paths"], "sample_titles": node["titles"]},
        "candidates": [{"category_id": c["category_id"], "path": c["path"]} for c in candidates],
    }
    return [{"role": "system", "content": _SYSTEM},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False, sort_keys=True)}]


def judge(answer: dict, candidates: list[dict], leaf_ids: set[str]) -> dict:
    """输入:LLM 的原始回答 + 本次候选 + 当前树叶子 id 集 → 输出:{status, category_id, confidence, reason, gate_note}。

    机器闸(纯函数):
      · 回答说都不合适(category_id 为空)→ no_pick;
      · id 不在本次候选集 / 不是当前树的叶子 / 置信度不是高中低 → gated,
        category_id 落空,把 LLM 原话写进 gate_note,**不硬塞**。
    """
    raw_id = answer.get("category_id") if isinstance(answer, dict) else None
    cid = "" if raw_id in (None, "", "null") else str(raw_id).strip()
    conf = str(answer.get("confidence") or "").strip() if isinstance(answer, dict) else ""
    reason = str(answer.get("reason") or "").strip()[:500] if isinstance(answer, dict) else ""
    out = {"status": ebay.SUGGEST_NO_PICK, "category_id": None, "confidence": None,
           "reason": reason, "gate_note": None}
    if not cid:
        return out
    if cid not in {c["category_id"] for c in candidates}:
        out.update(status=ebay.SUGGEST_GATED, gate_note=f"LLM 选了候选集以外的 {cid}")
    elif cid not in leaf_ids:
        out.update(status=ebay.SUGGEST_GATED, gate_note=f"LLM 选的 {cid} 不是当前树的叶子")
    elif conf not in ebay.CONFIDENCES:
        out.update(status=ebay.SUGGEST_GATED, gate_note=f"LLM 给的置信度 {conf!r} 不认识(选的是 {cid})")
    else:
        out.update(status=ebay.SUGGEST_PICKED, category_id=cid, confidence=conf)
    return out


def ask_llm(conn, node: dict, candidates: list[dict]) -> tuple[dict, str]:
    """输入:连接(缓存用)+ 节点 + 候选 → 输出:(LLM 原始回答, 模型名)。失败原样抛。

    同一份输入(节点、候选完全相同)命中 `catalog.llm_cache` 就不再付费。
    """
    messages = build_messages(node, candidates)
    purpose = ebay.CATMAP_LLM_PURPOSE
    key = llm_cache.cache_key(messages, ebay.CATMAP_LLM_TEMPERATURE, ebay.CATMAP_LLM_MAX_TOKENS,
                              purpose=purpose)
    model = llm.model_for(purpose)
    hit = llm_cache.get(conn, key)
    if hit is not None:
        return hit, model
    answer = llm.chat_json(messages, temperature=ebay.CATMAP_LLM_TEMPERATURE,
                           max_tokens=ebay.CATMAP_LLM_MAX_TOKENS, purpose=purpose)
    llm_cache.put(conn, key, answer, purpose=purpose)
    return answer, model


# ── 读库:亚马逊侧(只读)与本地类目树 ──────────────────────────────

# 「我们有货的节点」:catalog.products 按 browse_node_id 聚合。
# listable = 排序用的**近似**口径(审核通过、有标题、eBay 没占着),不是准入判据;
# 准入由上架链判(设计 §6.1)。
_SQL_NODES = f"""
SELECT p.browse_node_id, count(*) AS products,
       count(*) FILTER (
           WHERE p.audit_status = 'approved' AND btrim(coalesce(p.title, '')) <> ''
             AND NOT EXISTS (SELECT 1 FROM {ebay.LISTINGS_TABLE} l
                             WHERE l.env = %(env)s AND l.asin = p.asin
                               AND l.status <> '{ebay.LISTING_RELEASED}')) AS listable
FROM catalog.products p
WHERE p.marketplace = 'US' AND btrim(coalesce(p.browse_node_id, '')) <> ''
  AND {{scope}}
GROUP BY p.browse_node_id
ORDER BY products DESC, p.browse_node_id
LIMIT %(limit)s OFFSET %(offset)s
"""
# 缺省范围:没有已放行映射;且(不带 refresh 时)当前树版本下还没出过建议。
_SCOPE_DEFAULT = f"""NOT EXISTS (SELECT 1 FROM {ebay.CATEGORY_MAP_TABLE} m
                  WHERE m.env = %(env)s AND m.marketplace_id = %(mkt)s
                    AND m.browse_node_id = p.browse_node_id AND m.status = '{ebay.MAP_APPROVED}')"""
_SCOPE_FRESH = f"""NOT EXISTS (SELECT 1 FROM {ebay.CATEGORY_MAP_SUGGESTIONS_TABLE} s
                  WHERE s.env = %(env)s AND s.marketplace_id = %(mkt)s
                    AND s.browse_node_id = p.browse_node_id AND s.tree_version = %(ver)s)"""
_SCOPE_NAMED = "p.browse_node_id = ANY(%(nodes)s)"

_SQL_NODE_NAMES = """
SELECT node_id, name, path FROM audit.amazon_taxonomy WHERE node_id = ANY(%s)
"""
_SQL_NODE_PATHS = """
SELECT node_id, full_path FROM audit.amazon_node_paths
WHERE node_id = ANY(%s) ORDER BY node_id, full_path
"""
# 没有类目主档的节点(C 桶),退到产品自带的面包屑。
_SQL_BREADCRUMB = """
SELECT DISTINCT ON (browse_node_id) browse_node_id, amazon_category
FROM catalog.products
WHERE marketplace = 'US' AND browse_node_id = ANY(%s)
  AND btrim(coalesce(amazon_category, '')) <> ''
GROUP BY browse_node_id, amazon_category
ORDER BY browse_node_id, count(*) DESC, amazon_category
"""
_SQL_TITLES = """
SELECT title FROM catalog.products
WHERE marketplace = 'US' AND browse_node_id = %s AND btrim(coalesce(title, '')) <> ''
ORDER BY (audit_status = 'approved') DESC, asin
LIMIT %s
"""
_SQL_LEAVES = f"""
SELECT category_id, name, path, is_leaf FROM {ebay.CATEGORIES_TABLE}
WHERE env = %s AND marketplace_id = %s AND is_leaf
"""


# ── 不上 eBay 的亚马逊根类目 ─────────────────────────────────────────

# 一个节点的根类目名:类目主档与多路径表里登记的都算(亚马逊类目是 DAG,一个节点可以
# 挂在多个根下)。
_SQL_ROOTS = """
SELECT node_id, root_name FROM audit.amazon_taxonomy
WHERE node_id = ANY(%(ids)s) AND btrim(coalesce(root_name, '')) <> ''
UNION
SELECT node_id, root_name FROM audit.amazon_node_paths
WHERE node_id = ANY(%(ids)s) AND btrim(coalesce(root_name, '')) <> ''
"""


def _root_key(name) -> str:
    return " ".join(str(name or "").split()).casefold()


_EXCLUDED_KEYS = {_root_key(r): r for r in ebay.CATMAP_EXCLUDED_ROOTS}


def excluded_roots(node_ids, fallback: dict[str, str] | None = None) -> dict[str, str]:
    """输入:亚马逊节点 id(+ 可选的 {节点: 调用方知道的根类目名})→ 输出:{节点: 把它排除掉的
    根类目名}(只含被排除的节点)。

    所有者 2026-12-11 定的不上 eBay 的根类目(`registry.ebay.CATMAP_EXCLUDED_ROOTS`)。
    **「这个节点不上 eBay」的唯一判据**:出建议、两个放行入口、上架都问它。

    一个节点可以挂在多个根下(DAG):**它的每一个根都在名单里才算排除**。同一个节点
    还挂在别的根下,说明这类商品不只属于被排除的那个大类,不一刀切;它能不能上仍要过
    人工放行那一关。
    根取类目主档与多路径表里登记的;两处都没有的节点退到产品自带面包屑的第一段;
    连面包屑都没有的,用 `fallback` 里调用方给的根(批量放行给的是认可文件里那一行的
    路径第一段 —— 库里的亚马逊类目主档不全时,这道闸不至于形同虚设);仍然没有 =
    不知道它的根,不排除(同样过不了「有没有映射」那一关)。
    """
    ids = list(dict.fromkeys(str(n).strip() for n in node_ids if str(n or "").strip()))
    if not ids:
        return {}
    roots: dict[str, set[str]] = {}
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_ROOTS, {"ids": ids})
        for nid, root in cur.fetchall():
            roots.setdefault(nid, set()).add(root)
        missing = [n for n in ids if n not in roots]
        if missing:
            cur.execute(_SQL_BREADCRUMB, (missing,))
            for nid, crumb in cur.fetchall():
                first = crumb.split(">")[0].strip()
                if first:
                    roots.setdefault(nid, set()).add(first)
    for nid, root in (fallback or {}).items():
        if nid in ids and nid not in roots and str(root or "").strip():
            roots[nid] = {str(root).strip()}
    out = {}
    for nid, names in roots.items():
        keys = {_root_key(n) for n in names}
        if keys and keys <= set(_EXCLUDED_KEYS):
            out[nid] = "、".join(sorted(_EXCLUDED_KEYS[k] for k in keys))
    return out


def load_leaves(env: str, marketplace: str) -> list[dict]:
    """输入:环境 + 站点 → 输出:当前树的全部叶子 [{category_id, name, path, is_leaf}]。"""
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_LEAVES, (env, marketplace))
        return [dict(zip(("category_id", "name", "path", "is_leaf"), r)) for r in cur.fetchall()]


def pending_nodes(env: str, marketplace: str, tree_version: str, *, limit: int,
                  nodes: list[str] | None = None, refresh: bool = False,
                  excluded: dict | None = None) -> list[dict]:
    """输入:环境/站点/树版本 + 范围 → 输出:要出建议的亚马逊节点 [{browse_node_id, products, listable}]。

    缺省 = 我们有货、还没有已放行映射、当前树版本下还没出过建议的节点,按产品数
    从多到少取 limit 个;`refresh` 去掉「出过建议」那一条;`nodes` 点名时只看这些
    节点(有没有已放行映射都出,清单不免闸 —— 出建议本身不改任何映射)。

    **根类目不上 eBay 的节点不出**(`excluded_roots`):缺省范围里它们被跳过且**不占
    limit** —— 它们永远不会有映射,占了名额就会每一轮都排在最前面。被跳过的节点
    填进 `excluded`({节点: 根类目名})供摘要点名;点名的节点也一样跳过。
    """
    if nodes is not None:
        scope = _SCOPE_NAMED
    else:
        scope = _SCOPE_DEFAULT + ("" if refresh else "\n  AND " + _SCOPE_FRESH)
    args = {"env": env, "mkt": marketplace, "ver": tree_version, "nodes": nodes or []}
    page = max(limit, 200)
    out: list[dict] = []
    offset = 0
    while len(out) < limit:
        with db.pg_conn() as conn, conn.cursor() as cur:
            cur.execute(_SQL_NODES.format(scope=scope), {**args, "limit": page, "offset": offset})
            rows = cur.fetchall()
        skip = excluded_roots([n for n, _p, _l in rows])
        if excluded is not None:
            excluded.update(skip)
        out += [{"browse_node_id": n, "products": p, "listable": l}
                for n, p, l in rows if n not in skip]
        if len(rows) < page:
            break
        offset += page
    return out[:limit]


def describe_nodes(node_ids: list[str], titles: int = ebay.CATMAP_SAMPLE_TITLES) -> dict[str, dict]:
    """输入:亚马逊节点 id → 输出:{id: {browse_node_id, name, paths, titles}}(只读沃尔玛侧的表)。

    名字与路径先取类目主档(多路径全取,DAG);主档里没有的退到产品自带的面包屑;
    两处都没有的节点不出现在结果里(调用方点名「不认识」)。
    """
    out: dict[str, dict] = {}
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_NODE_NAMES, (node_ids,))
        for nid, name, path in cur.fetchall():
            out[nid] = {"browse_node_id": nid, "name": name, "paths": [path] if path else [],
                        "titles": []}
        cur.execute(_SQL_NODE_PATHS, (node_ids,))
        multi: dict[str, list[str]] = {}
        for nid, full in cur.fetchall():
            multi.setdefault(nid, []).append(full)
        for nid, paths in multi.items():
            if nid in out:
                out[nid]["paths"] = paths[:ebay.CATMAP_MAX_PATHS]
        missing = [n for n in node_ids if n not in out]
        if missing:
            cur.execute(_SQL_BREADCRUMB, (missing,))
            for nid, crumb in cur.fetchall():
                segs = [s.strip() for s in crumb.split(">") if s.strip()]
                if segs:
                    out[nid] = {"browse_node_id": nid, "name": segs[-1],
                                "paths": [PATH_SEP.join(segs)], "titles": []}
        for nid, node in out.items():
            cur.execute(_SQL_TITLES, (nid, titles))
            node["titles"] = [t[:200] for (t,) in cur.fetchall()]
    return out


# ── 写建议 ───────────────────────────────────────────────────────────

_SQL_SAVE_SUGGESTION = f"""
INSERT INTO {ebay.CATEGORY_MAP_SUGGESTIONS_TABLE} AS s
    (env, marketplace_id, browse_node_id, status, category_id, category_path, confidence,
     reason, gate_note, candidates, amazon_name, amazon_path, sample_titles,
     product_count, listable_count, model, tree_version)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s::jsonb, %s, %s, %s, %s)
ON CONFLICT (env, marketplace_id, browse_node_id) DO UPDATE SET
    status = EXCLUDED.status, category_id = EXCLUDED.category_id,
    category_path = EXCLUDED.category_path, confidence = EXCLUDED.confidence,
    reason = EXCLUDED.reason, gate_note = EXCLUDED.gate_note, candidates = EXCLUDED.candidates,
    amazon_name = EXCLUDED.amazon_name, amazon_path = EXCLUDED.amazon_path,
    sample_titles = EXCLUDED.sample_titles, product_count = EXCLUDED.product_count,
    listable_count = EXCLUDED.listable_count, model = EXCLUDED.model,
    tree_version = EXCLUDED.tree_version, created_at = now()
"""


def save_suggestion(conn, env: str, marketplace: str, tree_version: str, node: dict,
                    stats: dict, verdict: dict, candidates: list[dict], model: str | None) -> None:
    """输入:连接 + 节点 + 统计 + 机器闸结论 + 候选 → 输出:无(该节点的建议行被覆盖为这一次)。"""
    path = next((c["path"] for c in candidates if c["category_id"] == verdict["category_id"]), None)
    with conn.cursor() as cur:
        cur.execute(_SQL_SAVE_SUGGESTION, (
            env, marketplace, node["browse_node_id"], verdict["status"], verdict["category_id"],
            path, verdict["confidence"], verdict["reason"] or None, verdict["gate_note"],
            json.dumps(candidates, ensure_ascii=False), node["name"],
            " | ".join(node["paths"]) or None, json.dumps(node["titles"], ensure_ascii=False),
            stats.get("products"), stats.get("listable"), model, tree_version))


def suggest_one(conn, node: dict, candidates: list[dict], leaf_ids: set[str]) -> tuple[dict, str | None]:
    """输入:连接 + 节点 + 候选 + 叶子集 → 输出:(机器闸结论, 模型名)。

    没有候选不调 LLM(status=no_candidate)。LLM 调用失败原样上抛,由调用方
    决定不覆盖旧建议 —— 失败不是「没选出来」。
    """
    if not candidates:
        return {"status": ebay.SUGGEST_NO_CANDIDATE, "category_id": None, "confidence": None,
                "reason": "", "gate_note": None}, None
    answer, model = ask_llm(conn, node, candidates)
    return judge(answer, candidates, leaf_ids), model


def suggestions_from_api(app: dict, tree: dict, query: str, leaf_ids: set[str]) -> tuple[list[dict], str]:
    """输入:应用 + 本地树 + 查询词 + 叶子集 → 输出:(接口候选, 备注)。只在生产环境由调用方调用。"""
    resp = taxonomy.get_category_suggestions(app, tree["tree_id"], query)
    return api_candidates(resp, leaf_ids, tree["tree_version"])


# ── 读方(上架链用)─────────────────────────────────────────────────

_SQL_VERDICTS = f"""
SELECT m.browse_node_id, m.category_id, m.confidence, c.is_leaf
FROM {ebay.CATEGORY_MAP_TABLE} m
LEFT JOIN {ebay.CATEGORIES_TABLE} c
       ON c.env = m.env AND c.marketplace_id = m.marketplace_id AND c.category_id = m.category_id
WHERE m.env = %s AND m.marketplace_id = %s AND m.status = '{ebay.MAP_APPROVED}'
  AND m.browse_node_id = ANY(%s)
"""
_SQL_HAS_TREE = f"""
SELECT tree_version FROM {ebay.CATEGORY_TREES_TABLE} WHERE env = %s AND marketplace_id = %s
"""


def category_verdicts(env: str, marketplace: str, browse_node_ids) -> dict[str, tuple[str, str | None]]:
    """输入:环境 + 站点 + 亚马逊节点 id → 输出:{节点: (结论, 类目 id 或 None)},每个节点都有一行。

    结论只有五种(registry.ebay.CATMAP_*):可用 / 没有映射 / 映射不是高 /
    目标类目已不是叶子(含已不在当前树里)/ 所在的亚马逊根类目不上 eBay。最后一种
    压过其余四种:根类目被排除的节点,哪怕库里留着一条已放行的映射也不可用。
    库读不到时异常**原样上抛**:读不到不等于没有映射。库里没有这个站点的类目树也抛 ——
    那是没同步,不是全部失效。
    """
    ids = list(dict.fromkeys(str(n).strip() for n in browse_node_ids if str(n or "").strip()))
    out = {n: (ebay.CATMAP_NONE, None) for n in ids}
    if not ids:
        return out
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_HAS_TREE, (env, marketplace))
        if cur.fetchone() is None:
            raise RuntimeError(f"库里没有 {env} {marketplace} 的 eBay 类目树,先跑 ebay_taxonomy_sync")
        cur.execute(_SQL_VERDICTS, (env, marketplace, ids))
        rows = cur.fetchall()
    for nid, cid, conf, is_leaf in rows:
        if not is_leaf:
            out[nid] = (ebay.CATMAP_NOT_LEAF, cid)
        elif conf != ebay.CONF_HIGH:
            out[nid] = (ebay.CATMAP_NOT_HIGH, cid)
        else:
            out[nid] = (ebay.CATMAP_OK, cid)
    for nid in excluded_roots(ids):
        out[nid] = (ebay.CATMAP_EXCLUDED, None)
    return out


def category_for(env: str, marketplace: str, browse_node_ids) -> dict[str, str]:
    """输入:环境 + 站点 + 亚马逊节点 id → 输出:{节点: eBay 类目 id}。

    只返回「已放行 + 高 + 目标类目在当前树里仍是叶子」的;没有映射的节点不出现。
    库读不到时异常原样上抛(读不到 ≠ 没有映射)。要分原因计数用 `category_verdicts`。
    """
    return {n: cid for n, (v, cid) in category_verdicts(env, marketplace, browse_node_ids).items()
            if v == ebay.CATMAP_OK}


# ── 放行(两个入口、一条写路径)─────────────────────────────────────
#
# `promote` 是放行表唯一的写入函数。喂给它的计划有两个出处:`plan_promotion`
# (ebay_catmap_promote:人工逐条点名)与 `plan_file_promotion`
# (ebay_catmap_promote_file:所有者认可的全量映射文件)。

_SQL_SUGGESTIONS = f"""
SELECT browse_node_id, status, category_id, confidence, model, tree_version
FROM {ebay.CATEGORY_MAP_SUGGESTIONS_TABLE}
WHERE env = %s AND marketplace_id = %s AND browse_node_id = ANY(%s)
"""
_SQL_KNOWN_NODES = """
SELECT node_id FROM audit.amazon_taxonomy WHERE node_id = ANY(%(ids)s)
UNION
SELECT DISTINCT browse_node_id FROM catalog.products
WHERE marketplace = 'US' AND browse_node_id = ANY(%(ids)s)
"""
_SQL_LEAF_INFO = f"""
SELECT category_id, is_leaf, path FROM {ebay.CATEGORIES_TABLE}
WHERE env = %s AND marketplace_id = %s AND category_id = ANY(%s)
"""
_SQL_APPROVED = f"""
SELECT id, browse_node_id, category_id, confidence FROM {ebay.CATEGORY_MAP_TABLE}
WHERE env = %s AND marketplace_id = %s AND browse_node_id = ANY(%s) AND status = '{ebay.MAP_APPROVED}'
"""
_SQL_APPROVED_LOCKED = _SQL_APPROVED + "FOR UPDATE\n"
_SQL_RETIRE = f"""
UPDATE {ebay.CATEGORY_MAP_TABLE}
SET status = '{ebay.MAP_RETIRED}', retired_at = now(), retired_run = %s
WHERE id = %s AND status = '{ebay.MAP_APPROVED}'
"""
_SQL_APPROVE = f"""
INSERT INTO {ebay.CATEGORY_MAP_TABLE}
    (env, marketplace_id, browse_node_id, category_id, category_path, confidence, status,
     tree_version, source, suggested_category_id, suggested_confidence, approved_run,
     approved_by, notes)
VALUES (%s, %s, %s, %s, %s, %s, '{ebay.MAP_APPROVED}', %s, %s, %s, %s, %s, %s, %s)
"""
_SQL_THIS_RUN = """
SELECT id, operator FROM ops.runs
WHERE workflow = %s AND status = 'running' ORDER BY id DESC LIMIT 1
"""
# 写入事务里先把这棵树的那一行锁住(共享锁:类目同步要换树版本就得等本事务结束),
# 再核对版本与计划时看到的是不是同一个。
_SQL_TREE_LOCKED = f"""
SELECT tree_version FROM {ebay.CATEGORY_TREES_TABLE} WHERE env = %s AND marketplace_id = %s
FOR SHARE
"""


def plan_promotion(env: str, marketplace: str, nodes: list[str], confidence: str,
                   category: str | None = None) -> tuple[list[dict], dict[str, str], str]:
    """输入:环境/站点 + 点名的节点 + 目标置信度(+ 人工指定的类目)→ 输出:(计划, 拒绝 {节点: 原因}, 树版本)。

    只读,不写。每个节点:类目取人工指定的,否则取它最近一次「选出来了」的建议;
    闸:根类目没被排除(`excluded_roots`)、节点认识(类目主档、产品、建议、已放行映射
    里至少有一处见过它;防的是点名时敲错)、有类目可放、类目在当前树里且是叶子。已是同一类目同一置信度的已放行行 → 计划里标 unchanged,真跑不动它。
    """
    if confidence not in ebay.CONFIDENCES:
        raise ValueError(f"置信度只能是 {'/'.join(ebay.CONFIDENCES)},给的是 {confidence!r}")
    if category is not None and len(nodes) != 1:
        raise ValueError("指定类目(category)只能配恰好一个节点")
    tree = ebay_taxonomy.current_tree(env, marketplace)
    if tree is None:
        raise RuntimeError(f"库里没有 {env} {marketplace} 的 eBay 类目树,先跑 ebay_taxonomy_sync")
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_SUGGESTIONS, (env, marketplace, nodes))
        sugg = {r[0]: dict(zip(("node", "status", "category_id", "confidence", "model",
                                "tree_version"), r)) for r in cur.fetchall()}
        cur.execute(_SQL_KNOWN_NODES, {"ids": nodes})
        known = {r[0] for r in cur.fetchall()}
        want = {n: (category if category is not None
                    else (sugg.get(n) or {}).get("category_id")) for n in nodes}
        cur.execute(_SQL_LEAF_INFO, (env, marketplace, [c for c in want.values() if c]))
        leaf = {cid: (is_leaf, path) for cid, is_leaf, path in cur.fetchall()}
        cur.execute(_SQL_APPROVED, (env, marketplace, nodes))
        current = {r[1]: {"id": r[0], "category_id": r[2], "confidence": r[3]} for r in cur.fetchall()}
    plan, refused = [], {}
    barred = excluded_roots(nodes)
    for n in nodes:
        s, cid = sugg.get(n), want[n]
        if n in barred:
            # 清单只定范围,不免任何闸:点了名也不放行。要改就改 registry 里的名单。
            refused[n] = f"亚马逊根类目「{barred[n]}」不上 eBay(所有者 2026-12-11)"
        elif n not in known and s is None and n not in current:
            # 「认识」多一条:放行表里已有这个节点的已放行映射(认可文件装进来的节点,库里的
            # 亚马逊类目主档未必有它)。不然装进来之后想逐条改类目、降到「中」都点不动。
            refused[n] = "不认识的亚马逊节点(类目主档、产品、建议、已放行映射里都没有)"
        elif not cid:
            why = "还没有建议" if s is None else f"建议没选出类目(状态 {s['status']})"
            refused[n] = f"{why},也没用 category= 指定"
        elif cid not in leaf:
            refused[n] = f"类目 {cid} 不在当前类目树({tree['tree_version']})里"
        elif not leaf[cid][0]:
            refused[n] = f"类目 {cid} 不是叶子({leaf[cid][1]})"
        else:
            old = current.get(n)
            plan.append({
                "node": n, "category_id": cid, "category_path": leaf[cid][1],
                "confidence": confidence, "old": old,
                "source": ebay.MAP_SRC_MANUAL if category is not None else ebay.MAP_SRC_SUGGESTION,
                "suggested_category_id": s and s["category_id"],
                "suggested_confidence": s and s["confidence"], "model": s and s["model"],
                "unchanged": bool(old) and (old["category_id"], old["confidence"]) == (cid, confidence),
            })
    return plan, refused, tree["tree_version"]


def promote(env: str, marketplace: str, plan: list[dict], tree_version: str,
            workflow: str) -> dict:
    """输入:`plan_promotion` 或 `plan_file_promotion` 的计划 → 输出:{approved, retired, unchanged}。
    放行表**唯一的写入函数**;**同一事务**里置旧插新。

    事务里把计划时看到的东西再核一遍,任何一样变了就整批回滚并报错,不覆盖:
      · 类目树:先锁住树的那一行,版本必须还是计划时的那个;计划里每个目标类目必须
        仍在树里、仍是叶子、路径没变(计划之后类目同步换了树,就别按旧树的结论写);
      · 旧的已放行行:加锁再比,被别的运行改过(与计划时看到的不同)就不写;计划时
        没有、现在冒出来一条的,也算被改过(唯一索引会拦下,同样整批回滚)。
    """
    todo = [p for p in plan if not p["unchanged"]]
    out = {"approved": 0, "retired": 0, "unchanged": len(plan) - len(todo)}
    if not todo:
        return out
    changed = "在计划之后被改过,整批不写,重跑一次"
    try:
        with db.pg_conn() as conn, conn.cursor() as cur:
            cur.execute(_SQL_THIS_RUN, (workflow,))
            run = cur.fetchone()
            run_id, operator = (run[0], run[1]) if run else (None, None)
            cur.execute(_SQL_TREE_LOCKED, (env, marketplace))
            tree = cur.fetchone()
            if tree is None or tree[0] != tree_version:
                raise RuntimeError(f"{env} {marketplace} 的类目树{changed}"
                                   f"(计划时是 {tree_version},现在是 {tree[0] if tree else '没有'})")
            cur.execute(_SQL_LEAF_INFO, (env, marketplace,
                                         sorted({p["category_id"] for p in todo})))
            leaf = {cid: (is_leaf, path) for cid, is_leaf, path in cur.fetchall()}
            cur.execute(_SQL_APPROVED_LOCKED, (env, marketplace, [p["node"] for p in todo]))
            locked = {r[1]: {"id": r[0], "category_id": r[2], "confidence": r[3]}
                      for r in cur.fetchall()}
            for p in todo:
                if leaf.get(p["category_id"]) != (True, p["category_path"]):
                    raise RuntimeError(f"类目 {p['category_id']}(节点 {p['node']}){changed}")
                if locked.get(p["node"]) != p["old"]:
                    raise RuntimeError(f"节点 {p['node']} 的已放行映射{changed}")
                if p["old"]:
                    cur.execute(_SQL_RETIRE, (run_id, p["old"]["id"]))
                    out["retired"] += cur.rowcount
                cur.execute(_SQL_APPROVE, (
                    env, marketplace, p["node"], p["category_id"], p["category_path"],
                    p["confidence"], tree_version, p["source"], p["suggested_category_id"],
                    p["suggested_confidence"], run_id, operator, _approval_note(p)))
                out["approved"] += 1
    except Exception as e:
        if type(e).__name__ == "UniqueViolation":       # 计划时没有已放行行,写的时候冒出来一条
            raise RuntimeError(f"有节点的已放行映射{changed}({e})"[:400]) from e
        raise
    return out


def _approval_note(p: dict) -> str:
    """放行行的备注:这条映射是凭什么放行的。三个来源各写各的,不串。"""
    if p["source"] == ebay.MAP_SRC_OWNER_FILE:
        return p["note"]
    if p["source"] == ebay.MAP_SRC_MANUAL:
        return f"人工指定类目(建议是 {p['suggested_category_id'] or '无'})"
    return f"按建议放行(LLM 置信 {p['suggested_confidence']},模型 {p['model']})"


# ── 所有者认可的映射文件(只由 ebay_catmap_promote_file 调)──────────────
#
# 一行文件数据在这一轮的去向,恰好一种。前两种会写库,其余都不写、逐条点名。
FILE_APPROVE = "approve"                # 放行(原来没有已放行的映射)
FILE_REPLACE = "replace"                # 点名覆盖:旧的置 retired,按文件放行
FILE_IN_PLACE = "in_place"              # 已经是这个类目、已经是「高」:不动
FILE_IN_PLACE_DEAD = "in_place_dead"    # 同上,但目标类目现在不在树里或不是叶子(上架会拦)
FILE_KEPT_LOWER = "kept_lower"          # 库里已放行的是同一个类目,但标的是中 / 低:保留
FILE_KEPT_OTHER = "kept_other"          # 库里已放行的是另一个类目:保留
FILE_EXCLUDED = "excluded"              # 亚马逊根类目不上 eBay
FILE_NOT_IN_TREE = "not_in_tree"        # 目标类目不在当前类目树里
FILE_NOT_LEAF = "not_leaf"              # 目标类目在树里,但不是叶子
FILE_MOVED = "moved"                    # 目标类目还在、还是叶子,但路径与认可时不同
FILE_NO_PICK = "no_pick"                # 文件里就没给这一行选类目

FILE_BUCKETS = (FILE_APPROVE, FILE_REPLACE, FILE_IN_PLACE, FILE_IN_PLACE_DEAD, FILE_KEPT_LOWER,
                FILE_KEPT_OTHER, FILE_EXCLUDED, FILE_NOT_IN_TREE, FILE_NOT_LEAF, FILE_MOVED,
                FILE_NO_PICK)

_SQL_APPROVED_DETAIL = f"""
SELECT id, browse_node_id, category_id, confidence, source, approved_at
FROM {ebay.CATEGORY_MAP_TABLE}
WHERE env = %s AND marketplace_id = %s AND browse_node_id = ANY(%s) AND status = '{ebay.MAP_APPROVED}'
"""


def _data_lines(text: str) -> list[str]:
    """文件的数据段:列名那一行 + 全部数据行(不含空行与 `#` 开头的说明)。"""
    return [line for line in text.split("\n") if line and not line.startswith("#")]


def content_sha256(text: str) -> str:
    """输入:映射文件全文 → 输出:数据段的 sha256。说明文字(`#` 行)不参与:所有者认可的是数据。"""
    return hashlib.sha256(("\n".join(_data_lines(text)) + "\n").encode("utf-8")).hexdigest()


def read_approved_file(path: Path | None = None, sha256: str | None = None) -> dict:
    """输入:无(两个参数只给测试换夹具用;工作流不许透传)→ 输出:
    {sha256, rows: [{node, amazon_path, root, category_id, category_path, label}]}。

    读所有者认可的全量映射文件。**数据段的 sha256 必须等于 registry 里钉住的那个**,
    否则整个抛错:认可的是那一版内容,不是这个文件后来变成的样子。形状也逐行核
    (列数、节点不重复、标了高 / 中 / 低的必须有类目、「无合适候选」的必须没有)。
    """
    path = path or ebay.approved_catmap_file()
    want = sha256 or ebay.APPROVED_CATMAP_SHA256
    text = path.read_text(encoding="utf-8")
    got = content_sha256(text)
    if got != want:
        raise RuntimeError(
            f"映射文件 {path.name} 的内容与所有者认可的那一版对不上(数据段 sha256 前 16 位:现在 "
            f"{got[:16]},认可的是 {want[:16]})。拒绝继续 —— 要换一版映射,得所有者重新认可,"
            "再更新 registry/ebay.py 里的 APPROVED_CATMAP_SHA256。")
    header, *lines = [line.split("\t") for line in _data_lines(text)]
    if tuple(header) != ebay.CATMAP_FILE_COLUMNS:
        raise RuntimeError(f"映射文件 {path.name} 的列名与登记的对不上:{header}")
    col = {name: i for i, name in enumerate(header)}
    rows, seen = [], set()
    for n, cells in enumerate(lines, 1):
        if len(cells) != len(header):
            raise RuntimeError(f"映射文件 {path.name} 第 {n} 行数据是 {len(cells)} 列,应是 {len(header)} 列")
        node, label = cells[col["browse_node_id"]].strip(), cells[col["置信度"]].strip()
        cid = cells[col["eBay类目id"]].strip()
        if not node or node in seen:
            raise RuntimeError(f"映射文件 {path.name} 第 {n} 行数据的节点是空的或重复了:{node!r}")
        seen.add(node)
        if label == ebay.CATMAP_FILE_NO_PICK:
            if cid:
                raise RuntimeError(f"映射文件 {path.name} 节点 {node}:标了「{label}」却带着类目 {cid}")
        elif label not in ebay.CONFIDENCES or not cid:
            raise RuntimeError(f"映射文件 {path.name} 节点 {node}:置信度 {label!r} / 类目 {cid!r} 读不懂")
        amazon_path = cells[col["亚马逊完整路径"]].strip()
        rows.append({"node": node, "amazon_path": amazon_path,
                     "root": amazon_path.split(PATH_SEP)[0].strip(), "category_id": cid,
                     "category_path": cells[col["eBay类目完整路径"]].strip(), "label": label})
    return {"sha256": got, "rows": rows}


def _same_path(a: str, b: str) -> bool:
    return " ".join(str(a or "").split()) == " ".join(str(b or "").split())


def plan_file_promotion(env: str, marketplace: str, approved: dict, *,
                        nodes: list[str] | None = None, overwrite: bool = False,
                        accept_moved: bool = False) -> dict:
    """输入:环境/站点 + `read_approved_file` 的产物(+ 点名的节点、是否覆盖、是否接受路径变了的)
    → 输出:{tree, plan: [给 `promote` 的计划行], buckets: {去向: [行]}, miss_share}。只读,不写。
    `miss_share` = 这次处理的行里,目标类目在当前树上找不到或不是叶子的比例(每一行都算,
    与库里已经装了什么无关),给调用方判断「这棵树是不是不对」。

    文件里每一行有类目的映射,逐条过闸、恰好落进一个去向(`FILE_*`):

      1. 亚马逊根类目不上 eBay(`excluded_roots`,库里没有这个节点的类目信息时看文件里
         那一行的根)→ 不放;
      2. 库里已经有这个节点的已放行映射:
           同一个类目、已是「高」 → 不动(目标类目现在不是叶子的单列,上架会拦);
           同一个类目、标的是中 / 低,或是另一个类目 → **保留库里的**,点名。那是有人
           逐条点名放行的结果(可能正是故意降到「中」好先不上架),整份文件重跑一遍
           不许把它翻回去。只有点了名(`nodes`)并明说 `overwrite` 才置旧插新;
      3. 目标类目必须在**当前**类目树里、是叶子 → 否则不放(文件是按 2026-06 的官方
         结构做的,现行树可能有出入);
      4. 目标类目还在、还是叶子,但路径与文件里写的不同(eBay 改了名或挪了位置)→
         缺省不放、列出「文件里的路径 → 现在的路径」:所有者认可的是当时看到的那个路径。
         看过对照后用 `accept_moved` 才放。

    **不查「节点认识不认识」**(逐条点名那边有这道闸,是防敲错):这里的节点来自钉住了
    哈希的认可文件,库里的亚马逊类目主档全不全不影响它是不是所有者认可过的。
    过了闸的一律按「高」写(所有者 2026-12-15:「中和低也算数」);文件里原来标的档
    留在 `suggested_confidence` 与备注里。

    `nodes` 给了就只处理点名的那几行:有不在文件里的、或文件里没给类目的,整个抛错
    (点了名却办不了,不许悄悄跳过)。库里没有这个站点的类目树也抛错:读不到不是没有。
    """
    if overwrite and nodes is None:
        raise ValueError("overwrite 只能配点名的节点(nodes),整份文件重跑永不覆盖")
    tree = ebay_taxonomy.current_tree(env, marketplace)
    if tree is None:
        raise RuntimeError(f"库里没有 {env} {marketplace} 的 eBay 类目树,先跑 ebay_taxonomy_sync")
    rows = approved["rows"]
    if nodes is not None:
        by_node = {r["node"]: r for r in rows}
        problems = [f"{n}:文件里没有这个节点" for n in nodes if n not in by_node]
        problems += [f"{n}:文件里这一行是「{ebay.CATMAP_FILE_NO_PICK}」,没有类目可放行"
                     for n in nodes if n in by_node and not by_node[n]["category_id"]]
        if problems:
            raise RuntimeError("点名的节点办不了,整批不写:" + ";".join(problems))
        rows = [by_node[n] for n in nodes]

    buckets: dict[str, list[dict]] = {b: [] for b in FILE_BUCKETS}
    mapped = [r for r in rows if r["category_id"]]
    buckets[FILE_NO_PICK] = [dict(r, why="文件里没给这一行选类目") for r in rows if not r["category_id"]]
    ids = [r["node"] for r in mapped]
    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute(_SQL_LEAF_INFO, (env, marketplace, sorted({r["category_id"] for r in mapped})))
        leaf = {cid: (is_leaf, path) for cid, is_leaf, path in cur.fetchall()}
        cur.execute(_SQL_APPROVED_DETAIL, (env, marketplace, ids))
        current = {r[1]: {"id": r[0], "category_id": r[2], "confidence": r[3], "source": r[4],
                          "approved_at": r[5]} for r in cur.fetchall()}
    barred = excluded_roots(ids, fallback={r["node"]: r["root"] for r in mapped})

    plan = []
    for r in mapped:
        node, cid = r["node"], r["category_id"]
        now = leaf.get(cid)                       # (是不是叶子, 现在的路径) 或 None
        old = current.get(node)
        row = dict(r, current_path=now[1] if now else "", old=old)
        if node in barred:
            buckets[FILE_EXCLUDED].append(dict(row, why=f"亚马逊根类目「{barred[node]}」不上 eBay"))
            continue
        replacing = False
        if old is not None:
            same = old["category_id"] == cid
            if same and old["confidence"] == ebay.CONF_HIGH:
                if now and now[0]:
                    buckets[FILE_IN_PLACE].append(dict(row, why="已经放行过"))
                else:
                    buckets[FILE_IN_PLACE_DEAD].append(dict(
                        row, why="已经放行过,但目标类目现在" + ("不是叶子" if now else "不在类目树里")
                                 + ",上架会拦下;要换类目得所有者重新认可,或逐条点名另放一个"))
                continue
            if not overwrite:
                if same:
                    buckets[FILE_KEPT_LOWER].append(dict(
                        row, why=f"库里已放行的是同一个类目,但标的是「{old['confidence']}」"
                                 "(不会被上架),没动"))
                else:
                    buckets[FILE_KEPT_OTHER].append(dict(
                        row, why=f"库里已放行的是另一个类目 {old['category_id']}"
                                 f"(「{old['confidence']}」),没动"))
                continue
            replacing = True
        if now is None:
            buckets[FILE_NOT_IN_TREE].append(dict(row, why=f"类目 {cid} 不在当前类目树里"))
        elif not now[0]:
            buckets[FILE_NOT_LEAF].append(dict(row, why=f"类目 {cid} 现在不是叶子"))
        elif not _same_path(now[1], r["category_path"]) and not accept_moved:
            buckets[FILE_MOVED].append(dict(row, why="类目还在、还是叶子,但路径与认可时不同"))
        else:
            moved = not _same_path(now[1], r["category_path"])
            note = (f"所有者认可的映射文件 {ebay.approved_catmap_file().name}(认可于 "
                    f"{ebay.APPROVED_CATMAP_DATE},数据内容 sha256 前 16 位 {approved['sha256'][:16]}),"
                    f"文件原标「{r['label']}」"
                    + (f";类目路径与认可时不同(认可时:{r['category_path']}),经确认后放行"
                       if moved else ""))
            plan.append({
                "node": node, "category_id": cid, "category_path": now[1],
                "confidence": ebay.CONF_HIGH,
                "old": {k: old[k] for k in ("id", "category_id", "confidence")} if old else None,
                "source": ebay.MAP_SRC_OWNER_FILE, "suggested_category_id": cid,
                "suggested_confidence": r["label"], "model": None, "unchanged": False,
                "note": note,
            })
            buckets[FILE_REPLACE if replacing else FILE_APPROVE].append(
                dict(row, moved=moved, why="覆盖库里原有的映射" if replacing else ""))
    # 「文件里多大比例的目标类目在这棵树上不能用」——**每一行都算**,不管它落进了哪个去向:
    # 只数走到叶子闸的那几行的话,文件装过一遍之后这个比例就永远是 0,树坏了也拦不住。
    missing = sum(1 for r in mapped if not (leaf.get(r["category_id"]) or (False, ""))[0])
    return {"tree": tree, "plan": plan, "buckets": buckets,
            "miss_share": missing / len(mapped) if mapped else 0.0}
