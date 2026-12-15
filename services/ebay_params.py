"""eBay 工作流的参数守门(设计 docs/ebay_design.md §八「点名类参数的通则」)。

cli 把每个 `-p k=v` 原样交给 `run(params)`,工作流只读自己认识的键。于是敲错一个字
(`-p acount=店A`、`-p node=123`)等于**没给**这个参数:「只跑一个账号」「只放行这几个
节点」悄悄变成「全部」,而危险工作流缺省就是真跑。空值已经有各工作流的 `_named` 拦着,
这里拦的是键名本身。
"""

#: cli 自己放进 params 的键(cli.py:危险工作流的 execute、透传的 dry_run)。
CLI_INJECTED = frozenset({"execute", "dry_run"})


def reject_unknown(params: dict, known, workflow: str) -> None:
    """输入:run() 收到的 params + 这条工作流认识的参数名 + 工作流名 → 输出:无;有不认识的
    参数就抛 RuntimeError(宁可报错,不许把敲错的参数当成没给)。"""
    unknown = sorted(set(params) - set(known) - CLI_INJECTED)
    if unknown:
        raise RuntimeError(
            f"{workflow} 不认识这些参数:{'、'.join(unknown)}(认识的:{'、'.join(sorted(known))})。"
            "多半是敲错了。拒绝继续:敲错的参数会被当成没给,范围就悄悄变大了。")
