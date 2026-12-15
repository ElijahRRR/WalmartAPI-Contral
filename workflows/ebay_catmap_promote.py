"""ebay_catmap_promote — 人工逐条点名放行 eBay 类目映射(设计 §一 D7、§八)。

用法:
  python cli.py ebay_catmap_promote -p nodes=3736081,553220 --dry-run   # 先看将写什么
  python cli.py ebay_catmap_promote -p nodes=3736081,553220             # 按建议放行,置信「中」
  python cli.py ebay_catmap_promote -p nodes=3736081 -p as=高           # 逐条看过的才置「高」
  python cli.py ebay_catmap_promote -p nodes=3736081 -p category=79654 -p as=高
                                     # 放行一个与建议不同的类目(只许配恰好一个节点)

**这是逐条点名的放行入口。**(另一个入口 `ebay_catmap_promote_file` 把所有者认可的
全量映射文件整份装进去;批量置「高」只对那份钉住了内容的认可文件开放,本工作流没有
「全量放行」。)上架链只认「已放行 + 高 + 目标类目在当前树里仍是叶子」
(services/ebay_catmap.category_for),所以:

  · `-p nodes=` **必填**,逐条点名;空值即报错,不存在「不给就全量」;
  · `-p as=高|中|低` 缺省「中」—— 中、低放行了也不会被上架,只是先记下来;
    置「高」等于让这个类目下的产品可以上架,只给逐条看过的节点用;
  · `-p category=` 只在点名恰好一个节点时允许,同样要过叶子闸;
  · 清单只定范围、**不免任何闸**:节点要认识、要有类目(建议选出的或人工指定的)、
    类目要在当前类目树里且是叶子。任何一个节点过不了闸,**整批不写**并逐条说明。

重复放行同一节点:旧的已放行行置 retired、新行 approved,同一事务;与现有的类目
和置信度完全相同的不动。`--dry-run` 不写库,报出每个节点将从什么改成什么。
"""

import logging

from registry import ebay
from services import ebay_catmap, ebay_params, notify_fmt

DANGEROUS = True

logger = logging.getLogger("workflows.ebay_catmap_promote")

NAME = "eBay 类目映射放行"
WORKFLOW = "ebay_catmap_promote"


def _named(params: dict, key: str) -> str | None:
    """点名参数:没给回 None;给了空值直接报错(不许空就当没给)。"""
    if key not in params:
        return None
    value = str(params[key]).strip()
    if not value:
        raise RuntimeError(f"参数 {key} 是空的(命令行里的变量没展开?)。拒绝继续。")
    return value


def run(params: dict) -> str:
    """输入:nodes(必填)/ as / category → 输出:每个节点放行成了什么。"""
    # `-p catgory=79654`(敲错)若被当成没给,就会改按建议里的类目放行:先拦键名。
    ebay_params.reject_unknown(params, ("nodes", "as", "category"), WORKFLOW)
    raw = _named(params, "nodes")
    if raw is None:
        raise RuntimeError("必须用 -p nodes=节点1,节点2 逐条点名;本工作流没有「全量放行」")
    nodes = [x.strip() for x in raw.split(",")]
    if not all(nodes):
        raise RuntimeError(f"nodes 里有空项:{raw!r}")
    nodes = list(dict.fromkeys(nodes))
    conf = _named(params, "as") or ebay.CONF_MID
    if conf not in ebay.CONFIDENCES:
        raise RuntimeError(f"as 只能是 {'/'.join(ebay.CONFIDENCES)},给的是 {conf!r}")
    category = _named(params, "category")
    if category is not None and len(nodes) != 1:
        raise RuntimeError(f"category 只能配恰好一个节点,这次点了 {len(nodes)} 个")
    execute = bool(params.get("execute")) and not params.get("dry_run")
    env, mkt = ebay.env(), ebay.DEFAULT_MARKETPLACE

    plan, refused, tree_version = ebay_catmap.plan_promotion(env, mkt, nodes, conf, category)
    prefix = "" if execute else "[空跑] "
    if refused:
        raise RuntimeError(notify_fmt.summary(
            notify_fmt.head(NAME, f"{prefix}{len(refused)} 个节点过不了闸,整批不写"),
            sections=[("过不了闸", [f"{n}:{why}" for n, why in refused.items()]),
                      ("其余可放行", [f"{p['node']} → {p['category_id']}" for p in plan])]))

    lines = []
    for p in plan:
        old = p["old"]
        was = f"原 {old['category_id']}({old['confidence']})" if old else "原无"
        tag = "不变" if p["unchanged"] else ("人工指定" if p["source"] == ebay.MAP_SRC_MANUAL
                                             else f"按建议,LLM 置信 {p['suggested_confidence']}")
        lines.append(f"{p['node']}:{was} → {p['category_id']} {p['category_path']}"
                     f"({p['confidence']};{tag})")
    changing = sum(1 for p in plan if not p["unchanged"])
    if not execute:
        gist = f"{prefix}{env} {mkt}:将放行 {changing} 个节点为「{conf}」,{len(plan) - changing} 个不变"
        return notify_fmt.summary(notify_fmt.head(NAME, gist), metrics=[("树版本", tree_version)],
                                  sections=[("将写", lines)], tail="去掉 --dry-run 才落库")

    out = ebay_catmap.promote(env, mkt, plan, tree_version, WORKFLOW)
    gist = (f"{env} {mkt}:放行 {out['approved']} 个节点为「{conf}」"
            f"(其中替换旧映射 {out['retired']} 个),不变 {out['unchanged']} 个")
    return notify_fmt.summary(
        notify_fmt.head(NAME, gist), metrics=[("树版本", tree_version)],
        sections=[("已写", lines)],
        warns=["" if conf == ebay.CONF_HIGH else
               f"⚠ 置信「{conf}」的映射不会被上架;确认无误的节点再用 -p as=高 放行"])
