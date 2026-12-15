"""services/ebay_params:敲错的参数名不许被当成「没给」。

cli 把每个 `-p k=v` 原样交给 run(),工作流只读自己认识的键;危险工作流缺省真跑。
`-p acount=店A` 被当成没给,「只跑一个账号」就悄悄变成「所有账号」。
"""

import pytest

from services import ebay_params
from workflows import (ebay_catmap_promote, ebay_catmap_promote_file, ebay_list_new,
                       ebay_reconcile, ebay_sync)


def test_known_keys_and_the_two_the_cli_injects_pass():
    ebay_params.reject_unknown({"account": "a", "limit": "3", "execute": True, "dry_run": False},
                               ("account", "limit"), "wf")
    ebay_params.reject_unknown({}, (), "wf")
    assert ebay_params.CLI_INJECTED == {"execute", "dry_run"}


def test_an_unknown_key_is_named_together_with_the_ones_that_exist():
    with pytest.raises(RuntimeError) as e:
        ebay_params.reject_unknown({"acount": "a", "limit": "3"}, ("account", "limit"), "ebay_sync")
    assert "ebay_sync 不认识这些参数:acount" in str(e.value)
    assert "认识的:account、limit" in str(e.value)


@pytest.mark.parametrize("module,typo,early", [
    (ebay_sync, {"acount": "acct_a"}, ("ebay_accounts", "load_accounts")),                 # 会变成所有账号
    (ebay_list_new, {"acount": "acct_a", "limit": "10"}, ("ebay_sheet", "read_rows")),
    (ebay_reconcile, {"acount": "acct_a"}, ("ebay_accounts", "load_accounts")),
    (ebay_catmap_promote_file, {"node": "3736081"}, ("ebay_catmap", "read_approved_file")),  # 会变成整份文件
    (ebay_catmap_promote_file, {"nodes": "3736081", "as": "中"}, ("ebay_catmap", "read_approved_file")),
    (ebay_catmap_promote, {"nodes": "3736081", "catgory": "79654"}, ("ebay_catmap", "plan_promotion")),
])
def test_a_misspelled_parameter_stops_the_workflow_before_it_reads_anything(monkeypatch, module,
                                                                            typo, early):
    """敲错的键会让范围悄悄变大(或改按建议里的类目放行):在读任何东西之前就报错。"""
    holder, name = early
    monkeypatch.setattr(getattr(module, holder), name,
                        lambda *a, **k: pytest.fail("参数名不认识,不该走到这里"))
    with pytest.raises(RuntimeError, match="不认识这些参数"):
        module.run({**typo, "execute": True, "dry_run": False})
