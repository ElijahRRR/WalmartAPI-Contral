"""ebay_catmap_suggest — 按亚马逊类目让 LLM 出 eBay 叶子类目建议(设计 §一 D7、§八)。

用法:
  python cli.py ebay_catmap_suggest --dry-run            # 先看:将处理哪些节点、本地候选前几名
  python cli.py ebay_catmap_suggest                      # 缺省一轮 50 个节点
  python cli.py ebay_catmap_suggest -p limit=200         # 本轮最多处理几个节点(硬上限)
  python cli.py ebay_catmap_suggest -p nodes=3736081,553220   # 点名节点(不与 limit 混用)
  python cli.py ebay_catmap_suggest -p refresh=1         # 当前树版本下已出过建议的也重出
  python cli.py ebay_catmap_suggest -p api=0             # 不用 eBay 类目建议接口,只用本地检索

缺省范围:**我们有货**(catalog.products 里有产品挂在这个 browse_node_id 上)、
**还没有已放行映射**、当前树版本下还没出过建议的亚马逊节点,按产品数从多到少。

每个节点:
  1. 候选 = 本地类目树叶子的词面检索前 K 个;生产环境且有可用应用时,再并进
     eBay 类目建议接口的结果(一个节点调一次;沙箱返回的是样板数据,不用);
  2. **一个节点调一次 LLM**(禁止逐商品调),从候选里选一个并给置信度与理由;
  3. 两道机器闸(在候选集里、是当前树的叶子),不过就记「没选出来」;
  4. 结果覆盖写进 audit.ebay_category_map_suggestions(候选与来源一并留存)。

**只写建议,永不写「已放行」**:放行是人的决定 —— 逐条点名用 `ebay_catmap_promote`;
所有者认可过的全量映射文件用 `ebay_catmap_promote_file` 整份装进去。
LLM 调用失败的节点不覆盖它原有的建议(失败不是「没选出来」),摘要首行点名。

输出按「该节点下可上架的候选商品数」从多到少排,方便人先放行覆盖面大的。
`--dry-run`:不调 LLM、不调 eBay、不写库,报出将处理哪些节点、本地候选前几名、
将调 LLM 几次、将写几行建议。
"""

import logging

from api import llm
from api.ebay import _client
from registry import db, ebay
from services import ebay_accounts, ebay_catmap, ebay_taxonomy, notify_fmt
from services.params import flag

DANGEROUS = False

logger = logging.getLogger("workflows.ebay_catmap_suggest")

NAME = "eBay 类目映射建议"
SHOW = 30          # 摘要里最多列几个节点


def _named(params: dict, key: str) -> str | None:
    """点名参数:没给回 None;给了空值直接报错(不许空就当没给)。"""
    if key not in params:
        return None
    value = str(params[key]).strip()
    if not value:
        raise RuntimeError(f"参数 {key} 是空的(命令行里的变量没展开?)。拒绝继续。")
    return value


def _node_list(raw: str) -> list[str]:
    items = [x.strip() for x in raw.split(",")]
    if not all(items):
        raise RuntimeError(f"nodes 里有空项:{raw!r}")
    return list(dict.fromkeys(items))


def _api_app(env: str, wanted: bool, dry: bool) -> tuple[dict | None, str]:
    """输入:环境 + 要不要用建议接口 + 是否空跑 → 输出:(用来调接口的应用或 None, 说明)。"""
    if not wanted:
        return None, "建议接口:不用(-p api=0)"
    if env != ebay.PRODUCTION:
        return None, "建议接口:不用(沙箱返回的是样板数据)"
    apps, skipped, _note = ebay_accounts.configured_apps()
    if not apps:
        why = ";".join(f"{n}:{v}" for n, v in sorted(skipped.items())) or "应用表里没有生产环境的应用"
        return None, f"⚠ 建议接口:没有可用应用({why}),本轮只用本地检索"
    if dry:
        return None, f"建议接口:真跑时用应用 {apps[0]['app']},每个节点调一次"
    return apps[0], f"建议接口:用应用 {apps[0]['app']}"


def _line(stats: dict, node: dict, verdict: dict | None, cands: list[dict]) -> str:
    head = f"{stats['listable']} 件可上 / {stats['products']} 件|{node['browse_node_id']} {node['name'][:40]}"
    if verdict is None:                         # 空跑
        top = ";".join(f"{c['category_id']} {c['path']}" for c in cands[:3]) or "无候选"
        return f"{head} → 候选 {len(cands)} 个,前几名:{top}"
    if verdict["status"] == ebay.SUGGEST_PICKED:
        path = next((c["path"] for c in cands if c["category_id"] == verdict["category_id"]), "")
        return f"{head} → {verdict['category_id']} {path}({verdict['confidence']})"
    label = {ebay.SUGGEST_NO_PICK: "LLM 说没有合适的", ebay.SUGGEST_NO_CANDIDATE: "没有候选",
             ebay.SUGGEST_GATED: f"机器闸拦下:{verdict['gate_note']}"}[verdict["status"]]
    return f"{head} → {label}"


def run(params: dict) -> str:
    """输入:可选 limit / nodes / refresh / api → 输出:各节点的建议(按可上架商品数从多到少)。"""
    raw_nodes, raw_limit = _named(params, "nodes"), _named(params, "limit")
    if raw_nodes is not None and raw_limit is not None:
        raise RuntimeError("nodes 与 limit 不混用:点名就是范围,不再截断")
    nodes = _node_list(raw_nodes) if raw_nodes is not None else None
    limit = len(nodes) if nodes else int(raw_limit or ebay.CATMAP_SUGGEST_LIMIT)
    if limit <= 0:
        raise RuntimeError(f"limit 必须是正整数,给的是 {raw_limit!r}")
    dry = bool(params.get("dry_run"))
    env, mkt = ebay.env(), ebay.DEFAULT_MARKETPLACE

    tree = ebay_taxonomy.current_tree(env, mkt)
    if tree is None:
        raise RuntimeError(f"库里还没有 {env} {mkt} 的 eBay 类目树,先跑 ebay_taxonomy_sync")
    index = ebay_catmap.LeafIndex(ebay_catmap.load_leaves(env, mkt))
    if not len(index):
        raise RuntimeError(f"{env} {mkt} 的类目树里没有叶子,先重跑 ebay_taxonomy_sync")
    leaf_ids = set(index.by_id)

    barred: dict[str, str] = {}                 # 根类目不上 eBay 的节点:不出建议
    todo = ebay_catmap.pending_nodes(env, mkt, tree["tree_version"], limit=limit, nodes=nodes,
                                     refresh=flag(params, "refresh"), excluded=barred)
    stats = {t["browse_node_id"]: t for t in todo}
    if nodes:
        barred.update(ebay_catmap.excluded_roots(nodes))    # 点名了但我们没货的也要查
    for n in nodes or ():                       # 点名了但我们没货的节点也照出建议
        if n not in barred:
            stats.setdefault(n, {"browse_node_id": n, "products": 0, "listable": 0})
    info = ebay_catmap.describe_nodes(list(stats))
    unknown = [n for n in stats if n not in info]
    order = sorted((n for n in stats if n in info),
                   key=lambda n: (-stats[n]["listable"], -stats[n]["products"], n))

    app, api_note = _api_app(env, flag(params, "api", default=True), dry)
    rows, failed, api_failed, counts = [], {}, {}, dict.fromkeys(ebay.SUGGEST_STATUSES, 0)
    model, will_llm = None, 0
    with db.pg_conn() as conn:
        for n in order:
            node = info[n]
            local = ebay_catmap.local_candidates(index, node["name"], node["paths"], node["titles"])
            api = []
            if app is not None:
                try:
                    api, note = ebay_catmap.suggestions_from_api(app, tree, node["name"], leaf_ids)
                    if note:
                        api_failed[n] = note
                except _client.EbayQuotaError as e:
                    app, api_note = None, f"⚠ 建议接口:本地配额用尽,之后的节点只用本地检索({e})"
                except Exception as e:                  # noqa: BLE001 —— 只读的附加候选源,单节点隔离、点名
                    api_failed[n] = f"建议接口失败:{e}"
            cands = ebay_catmap.merge_candidates(local, api, index)
            if dry:
                will_llm += bool(cands)
                rows.append((stats[n], _line(stats[n], node, None, cands)))
                continue
            try:
                verdict, used = ebay_catmap.suggest_one(conn, node, cands, leaf_ids)
            except Exception as e:                      # noqa: BLE001 —— 单节点隔离,首行点名
                failed[n] = str(e)[:200]
                logger.warning("节点 %s 出建议失败:%s", n, e)
                continue
            model = used or model
            ebay_catmap.save_suggestion(conn, env, mkt, tree["tree_version"], node, stats[n],
                                        verdict, cands, used)
            conn.commit()                               # 一个节点一提交:中途崩了前面的不丢
            counts[verdict["status"]] += 1
            rows.append((stats[n], _line(stats[n], node, verdict, cands)))

    prefix = "[空跑] " if dry else ""
    if dry:
        gist = (f"{prefix}{env} {mkt}(树 {tree['tree_version']}):将处理 {len(order)} 个节点,"
                f"将调 LLM {will_llm} 次、将写 {len(order)} 行建议")
    else:
        gist = (f"{env} {mkt}(树 {tree['tree_version']}):{len(order)} 个节点 → "
                f"选出 {counts[ebay.SUGGEST_PICKED]} / 没有合适的 {counts[ebay.SUGGEST_NO_PICK]} / "
                f"机器闸拦下 {counts[ebay.SUGGEST_GATED]} / 无候选 {counts[ebay.SUGGEST_NO_CANDIDATE]}")
        if failed:
            gist = f"⚠ {len(failed)} 个节点 LLM 失败(旧建议未动);" + gist
    if unknown:
        gist += f";⚠ {len(unknown)} 个点名节点不认识"
    if barred:
        gist += f";跳过 {len(barred)} 个根类目不上 eBay 的节点"
    lines = [line for _s, line in rows[:SHOW]]
    if len(rows) > SHOW:
        lines.append(f"…另有 {len(rows) - SHOW} 个,见建议表")
    text = notify_fmt.summary(
        notify_fmt.head(NAME, gist),
        metrics=[("本地叶子", len(index)),
                 ("模型", model or llm.model_for(ebay.CATMAP_LLM_PURPOSE)),
                 ("候选来源", "本地检索;" + api_note.lstrip("⚠ "))],
        sections=[("按可上架商品数排序", lines),
                  ("根类目不上 eBay,没出建议", [f"{n}:{root}" for n, root in
                                             sorted(barred.items())[:SHOW]]
                   + ([f"…另有 {len(barred) - SHOW} 个"] if len(barred) > SHOW else [])),
                  ("失败", [f"{n}:{why}" for n, why in failed.items()]),
                  ("建议接口", [f"{n}:{why}" for n, why in api_failed.items()])],
        warns=[api_note if api_note.startswith("⚠") else "",
               f"⚠ 不认识的节点(类目主档与产品里都没有):{'、'.join(unknown)}" if unknown else ""],
        tail="" if dry else ("下一步:人工看建议后 "
                             "`python cli.py ebay_catmap_promote -p nodes=<节点> [-p as=高]`"))
    if failed and len(failed) == len(order):
        raise RuntimeError(text)
    return text
