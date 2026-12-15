"""ebay_catmap_promote_file — 把所有者认可的全量类目映射文件装进放行表(设计 §一 D7 / D20、§八)。

用法:
  python cli.py ebay_catmap_promote_file --dry-run            # 先看:将放行多少条、哪些放不了、为什么
  python cli.py ebay_catmap_promote_file                      # 整份文件装进去
  python cli.py ebay_catmap_promote_file -p path_changed=1    # 连「类目改了名或挪了位置」的也放(先看过对照)
  python cli.py ebay_catmap_promote_file -p nodes=3736081 -p overwrite=1
                                                              # 点名:按文件覆盖库里原有的那一条

**它是干什么的。** 所有者 2026-12-15 查看后认可了 `docs/ebay_catmap_full.tsv`(15,776 个
亚马逊类目各对一个 eBay 类目)。但上架不读这个文件,它只查数据库里「已放行」的映射;
那张表不装进去,每个产品上架时都会被拦在「类目没有映射」。逐条点名的
`ebay_catmap_promote` 一次只能放几个,15,765 条点不过来 —— 这条工作流一次把整份文件装进去。

**装什么。** 文件里有 eBay 类目的每一行,不论原来标的是高、中、低,都按「已放行 + 高」
(= 可上架)写入。所有者 2026-12-15:「中和低也算数」。文件里原来标的档留在放行行的
`suggested_confidence` 与备注里,以后查得到。11 行「无合适候选」不装。

**只认那一版内容。** 文件数据段的哈希钉在 `registry/ebay.py`;文件的数据被改过一个字节,
整轮拒跑(说明文字可以改)。本工作流没有「换个文件」「换个哈希」的参数:要换一版映射,
得所有者重新认可、再更新钉住的哈希。

**逐条过闸**,过不了的不装、点名,不影响别的行:
  · 亚马逊根类目在「不上 eBay」名单里 → 不装;
  · 目标类目必须在**当前**类目树里、是叶子 → 否则不装(文件按 2026-06 的官方结构做,
    现行树可能有出入;树要先用密钥同步下来:`ebay_taxonomy_sync`);
  · 目标类目还在、还是叶子,但名字或位置与认可时不同 → 缺省不装,明细里列出新旧路径
    对照;看过认可的话加 `-p path_changed=1` 再跑;
  · 库里已经有人逐条点名放行过这个节点、且与文件不同(另一个类目,或同一个类目但标的
    是中 / 低)→ **保留库里的**,点名。整份文件重跑不会把人工的结果翻回去;要按文件
    覆盖某一条,点名并明说:`-p nodes=<节点> -p overwrite=1`。

库里没有这个环境的类目树 → 整轮报错(读不到不是没有);文件里这么多目标类目在树上
找不到或不是叶子、超过两成 → 整轮不写(多半是树不对:同步残缺,或连错了环境)。这个比例
按文件里每一行算,与库里已经装了多少无关;点名(`nodes`)的小批量不受它管。

参数(都是可选):
  · `-p nodes=a,b`:只处理点名的节点。空值报错;有节点不在文件里、或文件里没给它类目,
    整批不写。
  · `-p overwrite=1`:只许与 `nodes` 一起用,只认字面的 `1`。
  · `-p path_changed=1`:只认字面的 `1`。

`--dry-run` 不写库,只多写一个本地明细文件(没放行的、有冲突的逐条列出,路径见摘要)。
本工作流不调 eBay、不调 LLM、不同步也不伪造类目树、不碰建议表;只管美站(EBAY_US)。
**装进哪个环境看 `EBAY_ENV`**(缺省 production):沙箱里装了,对生产没有任何作用;空跑
要在准备真跑的那个环境里跑才算数。再跑一遍是安全的:已经在位的行不动。
"""

import csv
import logging
from collections import Counter

from registry import ebay
from services import ebay_catmap, ebay_params, notify_fmt

DANGEROUS = True

logger = logging.getLogger("workflows.ebay_catmap_promote_file")

NAME = "eBay 类目映射批量放行(认可文件)"
WORKFLOW = "ebay_catmap_promote_file"     # = 文件名;放行行的 approved_run / approved_by 靠它查
_SHOW = 5                                 # 摘要里每类最多列几条

#: 各种去向在摘要与明细里的叫法。
_TEXT = {
    ebay_catmap.FILE_APPROVE: "放行",
    ebay_catmap.FILE_REPLACE: "按文件覆盖库里原有的",
    ebay_catmap.FILE_IN_PLACE: "已在位,不动",
    ebay_catmap.FILE_IN_PLACE_DEAD: "已放行过,但目标类目现在不能用(上架会拦)",
    ebay_catmap.FILE_KEPT_LOWER: "库里已放行同一个类目但标的是中 / 低,保留库里的",
    ebay_catmap.FILE_KEPT_OTHER: "库里已放行的是另一个类目,保留库里的",
    ebay_catmap.FILE_EXCLUDED: "亚马逊根类目不上 eBay",
    ebay_catmap.FILE_NOT_IN_TREE: "目标类目不在当前类目树里",
    ebay_catmap.FILE_NOT_LEAF: "目标类目不是叶子",
    ebay_catmap.FILE_MOVED: "目标类目改了名或挪了位置",
    ebay_catmap.FILE_NO_PICK: "文件里没给类目(无合适候选)",
}
#: 「该装却没装」的几种(进首行的 ⚠ 计数)。
_SKIPPED = (ebay_catmap.FILE_MOVED, ebay_catmap.FILE_NOT_IN_TREE, ebay_catmap.FILE_NOT_LEAF,
            ebay_catmap.FILE_EXCLUDED, ebay_catmap.FILE_KEPT_OTHER, ebay_catmap.FILE_KEPT_LOWER)
_REPORT_COLUMNS = ("去向", "亚马逊节点", "亚马逊路径", "文件原标", "eBay类目id",
                   "文件里的eBay类目路径", "当前类目树里的路径", "库里已放行的类目",
                   "库里已放行的置信度", "库里已放行的来源", "说明")


def _named(params: dict, key: str) -> str | None:
    """点名参数:没给回 None;给了空值直接报错(不许空就当没给)。"""
    if key not in params:
        return None
    value = str(params[key]).strip()
    if not value:
        raise RuntimeError(f"参数 {key} 是空的(命令行里的变量没展开?)。拒绝继续。")
    return value


def _switch(params: dict, key: str) -> bool:
    """开关参数:没给 = 关;给了必须是字面的 1。别的值(含空、0、yes)一律报错 ——
    这两个开关都会多写东西,不许靠猜。"""
    raw = _named(params, key)
    if raw is None:
        return False
    if raw != "1":
        raise RuntimeError(f"{key} 只认 {key}=1(不想开就别写这个参数),给的是 {raw!r}")
    return True


def _sample(row: dict) -> str:
    text = f"{row['node']}({row['amazon_path']})→ 类目 {row['category_id']}"
    if row.get("current_path") and row["current_path"] != row["category_path"]:
        return f"{text}:认可时「{row['category_path']}」→ 现在「{row['current_path']}」"
    return f"{text} {row['category_path']}" + (f":{row['why']}" if row.get("why") else "")


def _write_report(env: str, buckets: dict) -> str:
    """把没放行的、有冲突的、路径变了的逐条写进本地明细文件(每次覆盖)。输出:文件路径。"""
    path = ebay.catmap_file_report(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(_REPORT_COLUMNS)
        for bucket in ebay_catmap.FILE_BUCKETS:
            for row in buckets[bucket]:
                plain = bucket == ebay_catmap.FILE_IN_PLACE or (
                    bucket == ebay_catmap.FILE_APPROVE and not row.get("moved"))
                if plain:
                    continue                    # 正常放行与已在位的不列,太多,也没什么要人看的
                old = row.get("old") or {}
                w.writerow([_TEXT[bucket], row["node"], row["amazon_path"], row["label"],
                            row["category_id"], row["category_path"], row.get("current_path", ""),
                            old.get("category_id", ""), old.get("confidence", ""),
                            old.get("source", ""), row.get("why", "")])
    return str(path)


def run(params: dict) -> str:
    """输入:可选 nodes / overwrite / path_changed → 输出:放行了多少条、哪些没放、各是为什么。"""
    # `-p node=123`(少个 s)若被当成没给,就是整份文件真跑:先拦键名。
    ebay_params.reject_unknown(params, ("nodes", "overwrite", "path_changed"), WORKFLOW)
    raw = _named(params, "nodes")
    nodes = None
    if raw is not None:
        nodes = [x.strip() for x in raw.split(",")]
        if not all(nodes):
            raise RuntimeError(f"nodes 里有空项:{raw!r}")
        nodes = list(dict.fromkeys(nodes))
    overwrite = _switch(params, "overwrite")
    accept_moved = _switch(params, "path_changed")
    if overwrite and nodes is None:
        raise RuntimeError("overwrite 只能和 -p nodes= 一起用(逐条点名才许覆盖;整份文件重跑永不覆盖)")
    execute = bool(params.get("execute")) and not params.get("dry_run")
    env, mkt = ebay.env(), ebay.DEFAULT_MARKETPLACE
    prefix = "" if execute else "[空跑] "

    approved = ebay_catmap.read_approved_file()
    p = ebay_catmap.plan_file_promotion(env, mkt, approved, nodes=nodes, overwrite=overwrite,
                                        accept_moved=accept_moved)
    buckets, tree = p["buckets"], p["tree"]
    n = {b: len(rows) for b, rows in buckets.items()}
    writing = buckets[ebay_catmap.FILE_APPROVE] + buckets[ebay_catmap.FILE_REPLACE]
    skipped = sum(n[b] for b in _SKIPPED)
    dead = n[ebay_catmap.FILE_IN_PLACE_DEAD]
    report = _write_report(env, buckets)

    labels = Counter(r["label"] for r in writing)
    makeup = ("文件原标「高」" + str(labels.get(ebay.CONF_HIGH, 0)) + " 条、「中」"
              + str(labels.get(ebay.CONF_MID, 0)) + " 条、「低」" + str(labels.get(ebay.CONF_LOW, 0))
              + " 条 —— **全部按可上架(高)写入**(所有者 " + ebay.APPROVED_CATMAP_DATE
              + ":「" + ebay.APPROVED_CATMAP_WORDS[1] + "」)")
    fetched = tree.get("fetched_at")
    metrics = [
        ("环境 / 站点", f"{env} {mkt}"),
        # 这个时间是「上次把整棵树重新拉下来」的时刻:类目同步发现版本没变就不重拉,时间不动。
        ("类目树", f"版本 {tree['tree_version']},{tree['leaf_count']} 个叶子"
                   + (f",上次整棵重拉于 {fetched.astimezone(ebay.CN_TZ):%Y-%m-%d %H:%M}(北京时间)"
                      if fetched else "")),
        ("映射文件", f"{ebay.approved_catmap_file().name},内容与所有者认可的那一版一致"
                     f"(sha256 前 16 位 {approved['sha256'][:16]},{len(approved['rows'])} 行)"),
        ("将放行" if not execute else "放行", len(writing)),
    ]
    notes = [("其中覆盖库里原有的", n[ebay_catmap.FILE_REPLACE]),
             ("已在位,不动", n[ebay_catmap.FILE_IN_PLACE])]
    notes += [(_TEXT[b], n[b]) for b in (*_SKIPPED, ebay_catmap.FILE_IN_PLACE_DEAD,
                                         ebay_catmap.FILE_NO_PICK)]
    sections = [("这次放行的构成", [makeup] if writing else [])]
    for b in (*_SKIPPED, ebay_catmap.FILE_IN_PLACE_DEAD):
        rows = buckets[b]
        lines = [_sample(r) for r in rows[:_SHOW]]
        if len(rows) > _SHOW:
            lines.append(f"…其余 {len(rows) - _SHOW} 条见明细文件")
        sections.append((f"{_TEXT[b]}({len(rows)} 条)", lines))
    sections.append(("明细文件(没放行的、有冲突的逐条列出;每次跑覆盖)", [report]))
    warns = []
    if n[ebay_catmap.FILE_MOVED]:
        warns.append(f"⚠ {n[ebay_catmap.FILE_MOVED]} 条的目标类目改了名或挪了位置,没放。看过明细里"
                     "的新旧路径对照、认可的话:加 -p path_changed=1 再跑")
    kept = n[ebay_catmap.FILE_KEPT_OTHER] + n[ebay_catmap.FILE_KEPT_LOWER]
    if kept:
        warns.append(f"⚠ {kept} 条库里已有人工点名放行的不同结果,保留了库里的。要按文件覆盖某一条:"
                     "-p nodes=<节点> -p overwrite=1")
    if dead:
        warns.append(f"⚠ {dead} 条以前放行过、现在目标类目不能用了(上架会拦)。文件是钉住的,这里"
                     "修不了:要么所有者认可一版新文件,要么逐条 ebay_catmap_promote -p category= 另放")

    def text(gist: str, tail: str = "") -> str:
        return notify_fmt.summary(notify_fmt.head(NAME, gist), metrics=metrics, notes=notes,
                                  sections=sections, warns=warns, tail=tail)

    def refuse(gist: str) -> RuntimeError:
        """整轮不写时的摘要:不许还挂着「放行 N」「全部按可上架写入」——那是没发生的事。"""
        metrics[-1] = ("过了闸、但这一轮没写的", len(writing))
        sections[0] = ("这次放行的构成", [])
        return RuntimeError(text(gist))

    trouble = "" if not (skipped or dead) else f";⚠ 没放 {skipped} 条" + (
        f"、已失效 {dead} 条" if dead else "")
    # 两种「不该报成功」的情形:类目树看着不对;什么都装不进去。
    if nodes is None and p["miss_share"] > ebay.CATMAP_FILE_MAX_MISS_SHARE:
        raise refuse(
            f"{prefix}{env} {mkt}:⛔ 整轮不写 —— 文件里 {p['miss_share']:.0%} 的目标类目在库里的"
            f"类目树上找不到或不是叶子(上限 {ebay.CATMAP_FILE_MAX_MISS_SHARE:.0%})。多半是树不对:"
            "同步残缺,或连错了环境(看下面的「环境 / 站点」与「类目树」),先 ebay_taxonomy_sync")
    if not writing and not n[ebay_catmap.FILE_IN_PLACE] and (skipped or dead):
        raise refuse(f"{prefix}{env} {mkt}:⛔ 一条都装不进去{trouble}")

    if not execute:
        return text(f"{prefix}{env} {mkt}:将放行 {len(writing)} 条为可上架{trouble}"
                    "(不写库,只写了一个本地明细文件)", tail="去掉 --dry-run 才落库")

    out = ebay_catmap.promote(env, mkt, p["plan"], tree["tree_version"], WORKFLOW)
    metrics[-1] = ("放行", out["approved"])
    return text(f"{env} {mkt}:放行 {out['approved']} 条为可上架"
                + (f"(其中覆盖库里原有的 {out['retired']} 条)" if out["retired"] else "") + trouble,
                tail="下一步:python cli.py ebay_list_new --dry-run(它会点名哪些类目要先同步属性)")
