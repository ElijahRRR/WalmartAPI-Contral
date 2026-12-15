"""api/ebay — eBay 接口适配层(设计:docs/ebay_design.md §四)。

只做「把接口调对」:认证、出口、配额、重试、报错形状。一个端点一个函数,
不写业务判断。所有 HTTP 请求都从 `_client.send` 出去,别处不许自己发请求。

与沃尔玛侧的关系:本包不经 api/_client.py,也不改它;只调用它的 `backoff`
(全仓退避的唯一出处)。沃尔玛侧代码不 import 本包。
"""
