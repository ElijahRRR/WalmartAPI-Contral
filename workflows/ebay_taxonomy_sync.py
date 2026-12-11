"""ebay_taxonomy_sync — 同步 eBay 类目树与类目属性要求到本地库(设计 §八)。

用法:
  python cli.py ebay_taxonomy_sync                          # 比树版本,变了才重拉整棵树
  python cli.py ebay_taxonomy_sync -p categories=11450,261186   # 另拉这几个类目的属性要求
  python cli.py ebay_taxonomy_sync -p force=1               # 版本没变也重拉(确认过残缺告警之后用)

类目接口用应用令牌,不需要哪个卖家账号授权,只要应用表里有一个密钥齐的应用。
可选 `-p app=<应用名>` 指定用哪个应用,不给就用名字排第一的那个。

只读 eBay;只写自己的三张缓存表。`--dry-run` 只调一次很轻的哨兵接口比版本,
不拉树、不拉属性、不写库,报出「将做什么」。

⚠ 类目接口每天只有几千次配额:属性要求按类目拉、落库,**不许逐商品调**。
"""

import logging

from registry import ebay
from services import ebay_accounts, ebay_taxonomy, notify_fmt
from services.params import flag

DANGEROUS = False

logger = logging.getLogger("workflows.ebay_taxonomy_sync")

NAME = "eBay 类目同步"


def _named(params: dict, key: str) -> str | None:
    """点名参数:没给回 None;给了空值直接报错(不许空就当没给)。"""
    if key not in params:
        return None
    value = str(params[key]).strip()
    if not value:
        raise RuntimeError(f"参数 {key} 是空的(命令行里的变量没展开?)。拒绝继续。")
    return value


def _pick_app(want: str | None) -> tuple[dict, str]:
    apps, skipped, note = ebay_accounts.configured_apps()
    if want is not None:
        for app in apps:
            if app["app"] == want:
                return app, note
        raise RuntimeError(f"应用 {want} 不能用:{skipped.get(want, f'应用表里没有({ebay.env()} 环境)')}")
    if not apps:
        why = ";".join(f"{n}:{v}" for n, v in sorted(skipped.items())) or "应用表里没有这个环境的应用"
        raise RuntimeError(f"{ebay.env()} 环境没有可用的 eBay 应用({why})")
    return apps[0], note


def run(params: dict) -> str:
    """输入:可选 app / categories / force → 输出:树版本变没变、拉了多少节点、哪些类目的属性拉了或被拒。"""
    want_app, raw_categories = _named(params, "app"), _named(params, "categories")
    categories = [c.strip() for c in raw_categories.split(",")] if raw_categories else []
    if raw_categories and not all(categories):
        raise RuntimeError(f"categories 里有空项:{raw_categories!r}")
    dry = bool(params.get("dry_run"))
    app, note = _pick_app(want_app)
    marketplace = ebay.DEFAULT_MARKETPLACE
    warns = [f"⚠ {note}"] if note else []

    tree = ebay_taxonomy.sync_tree(app, marketplace, write=not dry, force=flag(params, "force"))
    old, new = tree["old_version"] or "无", tree["new_version"]
    if tree["written"]:
        tree_line = f"类目树 {old} → {new},已重拉 {tree['nodes']} 个节点({tree['leaves']} 个叶子)"
    elif tree["changed"]:
        tree_line = f"类目树 {old} → {new},将重拉整棵树"
    else:
        tree_line = f"类目树版本 {new} 没变"

    sections, failed = [], {}
    if categories:
        if dry and tree["changed"]:
            sections.append(("类目属性", ["树要先重拉,属性等真跑时再算"]))
        else:
            a = ebay_taxonomy.sync_aspects(app, categories, marketplace, write=not dry)
            failed = a["failed"]
            verb = "将拉取" if dry else "已拉取"
            sections.append(("类目属性", [
                f"{verb} {len(a['fetched'])} 个:{'、'.join(a['fetched']) or '无'}",
                f"已是当前版本 {len(a['fresh'])} 个" if a["fresh"] else "",
                *[f"⚠ {cid}:{why}(没调 eBay)" for cid, why in a["refused"].items()],
                *[f"⚠ {cid} 失败:{why}" for cid, why in failed.items()]]))

    prefix = "[空跑] " if dry else ""
    gist = f"{prefix}{app['env']} {marketplace}:{tree_line}"
    if failed:
        gist += f";{len(failed)} 个类目的属性没拉到"
    text = notify_fmt.summary(notify_fmt.head(NAME, gist),
                              metrics=[("使用应用", app["app"])], sections=sections, warns=warns)
    if failed:
        raise RuntimeError(text)
    return text
