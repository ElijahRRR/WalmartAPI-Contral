"""沃尔玛 API 公共客户端(自旧仓库 walmart_client.py 移植,行为保持一致)。

提供:
  get_token()      获取 access_token(线程安全 + 进程内 900s 缓存)
  make_headers()   构造标准请求头
  base_url()       API base(registry 取值,env WALMART_BASE_URL 覆盖用于沙箱)
  safe_get_ex()    带状态码/headers 的 GET,返回 (status:int|None, headers:dict, data:dict|None)
  safe_post_ex()   带状态码/headers 的 POST
  safe_put_ex()    带状态码/headers 的 PUT

安全铁律:所有沃尔玛调用必须走本文件。出口怎么走由**凭证表**决定,
本层只执行,不自己判(所有者定稿 2026-10-21):
  · `proxy` 是 URL  → 必须经这个代理发出,**不许因为连不上就改直连**
                      (换条链路重试 = 用裸连替代理,风险翻面);
  · `proxy is None` → 直连(凭证表那家店没填代理)。
`None` 的来源**只有** `services/stores.proxy_of` 一处;代理填了一半的店在那里
就被整店拦下,不会走到本层。api 层对 proxy 不做任何补默认值、不做任何回退。

为什么这件事要写在这儿:每个店铺凭证原本绑定固定出口 IP,共享出口会被沃尔玛
用来做店铺关联。2026-10-21 之前本层的规则是"严禁直连",现在改成"凭证表没填
代理才直连、填了就必须走",**多店共用一个代理也被明确允许** —— 承担关联风险
的人是所有者,代码的责任是**忠实执行 + 每轮点名**(点名在 services/stores._log_egress)。

店铺凭证的读取不在本层(见 services/stores.py):本层不碰飞书、不碰 xlsx。

可选 opt-in:
    safe_get_ex(..., max_retries=3)  # 自动 429/5xx 退避重试

环境变量:
    WALMART_BASE_URL          自定义 API base(默认 production),用于沙箱测试
    WALMART_HTTP2             "0" 关闭 HTTP/2(默认开启)
"""

import atexit
import base64
import logging
import os
import socket
import threading
import time
import uuid
from datetime import datetime, timezone

import httpx

from registry import resources

# ⭐ 防御 SSL/SOCKS hang(旧仓库 2026-05-12 事故):httpx 的 timeout 在走 socks5 代理时
# 不可靠,实测一次 daily noon reconcile 卡在 _ssl__SSLSocket_read.poll() 2.5h 不返回。
# 这里设全局 socket 默认超时(90s)兜底——任何忘记传 timeout 或代理层 bug 都受这个保护。
# 注意这是进程级全局副作用,import 本模块即影响进程内所有 socket(含飞书调用)。
socket.setdefaulttimeout(90)

logger = logging.getLogger("api.walmart")


class StoreDeadError(Exception):
    """店铺凭证失效(401/403 经 401 自愈后仍失败)。

    调用方语义:跳过该店铺的全部剩余调用,而不是逐页重试
    (蓝图 §6.4;旧 sync_status_track 的正确做法标准化)。
    """

    def __init__(self, store_name: str, status: int):
        self.store_name = store_name
        self.status = status
        super().__init__(f"店铺 {store_name} 凭证失效(HTTP {status}),跳过全店")


# SOCKS 代理栈自己的异常树。socksio 的 ProtocolError **直接继承 Exception**,
# httpx 不映射它(httpcore 只在自判失败时抛 ProxyError;socksio 在解包阶段抛的
# 原样穿透)—— 2026-08-26 13:00 生产实证:两家店 "Malformed reply" 落进
# catalog_sync 的泛化异常桶,整链停摆。装不出 socksio 时给空元组,优雅退化。
try:
    from socksio.exceptions import SOCKSError as _SOCKSError
    SOCKS_ERRORS: tuple = (_SOCKSError,)
except ImportError:                                 # pragma: no cover
    SOCKS_ERRORS = ()

# 网络层桶:连接池该剔除、可退避重试的一整类。httpx.ProxyError ⊂ TransportError,
# 不必单列;socksio 不在 httpx 树上,必须并列进来。
_NET_ERRORS: tuple = (httpx.TransportError,) + SOCKS_ERRORS


class StoreProxyError(httpx.ProxyError):
    """店铺出口代理故障(SOCKS 握手/隧道层报错,或换 token 阶段传输层失败)。

    **子类化 httpx.ProxyError 是刻意的**:全仓各处
    `except (StoreDeadError, httpx.ProxyError)` 分类分支因此天然接住它,
    一处都不用改。与 StoreDeadError 的语义分工:凭证死是**确定性**的
    (重试只会再死一次),代理故障是**可重试**的(隧道抖动/代理商瞬断)——
    店级重试标准(所有者定稿 2026-08-26)只补试后者。

    `direct=True` = 这家店**没配代理、走的是直连**(2026-10-21 起允许),故障与
    代理商无关。仍然子类化 `ProxyError` 是刻意的:全仓那些
    `except (StoreDeadError, httpx.ProxyError)` 分支必须照样接住它 —— 不接住就
    重演 2026-08-26 事故(传输层异常穿到 workflow 的泛化桶 → 整链停摆)。
    只有**报给人看的归类词**按 `direct` 分流(`store_retry.diagnose`):直连店归
    「网络未达」(看本机出口),不许报成「代理无效」把人指去改一个不存在的代理。
    """

    def __init__(self, store_hint: str, cause: Exception, direct: bool = False):
        self.cause = cause
        self.direct = direct
        super().__init__(f"{'直连出口故障' if direct else '店铺代理故障'}"
                         f"({store_hint}):{cause.__class__.__name__}: {cause}")


#: workflow 分类分支的唯一判据元组(「这是店级代理/网络故障」)。
#: StoreProxyError ⊂ httpx.ProxyError,不必单列。
PROXY_ERRORS: tuple = (httpx.ProxyError,) + SOCKS_ERRORS


# ── 官方退避阶梯 + 抖动(#91 引入于 api/feeds,2026-08-26 上提到此作全项目
# 唯一出处 —— 店级重试与 feed 补交共用一套,双轨禁止)。官方原文逐条:
#   INVALID_SYSTEM_STATE/SYSTEM_ERROR (500) —— "retry with jitter"
#   DOWNSTREAM_SYSTEM_TIME_OUT (504)        —— "retry with exponential backoff"
#   平台可用性节                             —— "backoff and jitter";阶梯示例 2,4,8,16,32
BACKOFF_LADDER = (2, 4, 8, 16, 32)


def backoff(attempt: int) -> float:
    """输入:第几次退避(0 起)→ 输出:**带抖动**的秒数(官方阶梯 × [0.5,1.0])。

    抖动取"满阶梯的一半到满值"(AWS full-jitter 变体):既保证退避在长,
    又保证同时失败的 N 家店**不会同时醒来** —— 没有它,退避只是把洪峰
    整体平移,不是把它摊平。
    """
    import random
    base = BACKOFF_LADDER[min(attempt, len(BACKOFF_LADDER) - 1)]
    return base * (0.5 + random.random() * 0.5)

# client_id → {"token": str, "expires_at": float, "secret": str, "proxy": str}
# secret + proxy 保留是为了 401 时能就地刷新 token,不需要调用方再传一次。
_token_cache: dict = {}
_token_lock = threading.Lock()

# proxy URL → 长连接 httpx.Client(按代理维度池化,复用 TCP/TLS/SOCKS 握手)。
# key `""` = 直连那一桶(没配代理的店共用它,见 _norm_proxy)。
_client_pool: dict = {}
_pool_lock = threading.Lock()

# HTTP/2: 默认开启,依赖 h2 包。装了就用,没装自动回落 H1.1。
try:
    import h2  # noqa: F401

    _HAS_H2 = True
except ImportError:
    _HAS_H2 = False

_HTTP2 = _HAS_H2 and (os.environ.get("WALMART_HTTP2", "1") != "0")
if not _HAS_H2 and os.environ.get("WALMART_HTTP2", "1") != "0":
    logger.warning("h2 未安装,HTTP/2 已禁用;启用:pip install 'httpx[http2]'")



def base_url() -> str:
    """输入:无 → 输出:沃尔玛 API base URL(从 registry 取)。"""
    return resources.walmart_base_url()


# ══════════════════════════════════════════════════════════════════════════════
#  连接池
# ══════════════════════════════════════════════════════════════════════════════


def _norm_proxy(proxy: str | None) -> str | None:
    """代理值归一:空串/纯空白 → `None`(= 直连)。

    ⚠ 为什么必须有这一步:`httpx.HTTPTransport(proxy="")` 直接抛
    `ValueError: Unknown scheme for proxy URL URL('')`,而 `proxy=None` 是**合法
    的直连**。两者只差一个空串,后果却是 transport 构造期崩掉 —— 而且崩在
    _get_client 里,错误信息跟"哪家店的凭证填错了"一点关系都没有。
    `services/stores` 产出的只会是 URL 或 None,这道归一是给手搓 store dict 的
    调用方(测试、一次性脚本)兜底的。
    """
    return (proxy or "").strip() or None


def _build_transport(proxy: str | None) -> httpx.BaseTransport:
    """transport 构造单独成函数,测试用 httpx.MockTransport 替换此处。"""
    return httpx.HTTPTransport(
        proxy=proxy,
        retries=2,
        http2=_HTTP2,
        limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
    )


def _get_client(proxy: str | None) -> httpx.Client:
    """按代理 URL 维度复用 httpx.Client,避免每次请求重新握手。

    ⚠ 池化维度是**代理**,不是店:多店共用一个代理(2026-10-21 起允许)就共用
    这一条 client —— 握手复用是好事,代价是 `_invalidate_client` 会把同代理的
    兄弟店连接一起剔掉(下次请求重建,`代理波动` → 串行补试能自愈)。**别改成
    按店池化**:那样每家店各做一次 SOCKS 握手,旧仓就是这么慢的。

    transport 层启用:
      - HTTP/2(多路复用;协商失败自动回落 H1.1)
      - retries=2(连接级失败:DNS / TCP / TLS 握手自动重试,便宜)
      - limits 写在 transport 上(httpx.Client 收到自定义 transport 后会忽略顶层 limits)
    """
    proxy = _norm_proxy(proxy)
    key = proxy or ""
    client = _client_pool.get(key)
    if client is not None and not client.is_closed:
        return client
    with _pool_lock:
        client = _client_pool.get(key)
        if client is None or client.is_closed:
            client = httpx.Client(
                transport=_build_transport(proxy),
                timeout=httpx.Timeout(30.0, connect=15.0),
            )
            _client_pool[key] = client
        return client


def _invalidate_client(proxy: str | None) -> None:
    """半死连接自愈:把对应代理的 client 从池里移除并关闭。

    场景:keep-alive 连接被代理静默 RST、SOCKS 隧道挂掉但 socket 仍存活、
    HTTP/2 共享连接进入 GOAWAY 后所有 stream 都失败。下一次 _get_client 会
    建一个全新连接,把 dead state 抛掉。
    """
    key = _norm_proxy(proxy) or ""
    with _pool_lock:
        client = _client_pool.pop(key, None)
    if client is not None:
        try:
            client.close()
        except Exception:
            pass


@atexit.register
def _close_all_clients() -> None:
    """脚本退出时关闭所有长连接,避免 ResourceWarning。"""
    for c in list(_client_pool.values()):
        try:
            c.close()
        except Exception:
            pass
    _client_pool.clear()


# ══════════════════════════════════════════════════════════════════════════════
#  per-store 令牌桶(设计定稿:docs/api_blueprint.md §3/§6)
# ══════════════════════════════════════════════════════════════════════════════

# bucket 登记表:{bucket 名: (次数上限, 窗口秒)}。取值为蓝图第 3 节"定稿"列(留官方余量)。
# 共享桶用同一个 bucket 名(如 catalog/search 与 associations 同桶)。
# 随工作流迁移逐个补充;⚠ 未登记的 bucket 一律拒绝——旧系统对未知键放行,
# RETIRE_ITEM 实际零限速跑了数月,此处反其道设计。
_RATE_BUCKETS: dict[str, tuple[int, float]] = {
    "items.walmart_search": (180, 60.0),        # GET /v3/items/walmart/search(官方 200/min,独立桶)
    "items.walmart_search_spec": (950, 86400.0),  # 同端点 SPEC 格式的每日附加额度(官方 1000/day)
    "items.catalog_search": (180, 60.0),        # POST catalog/search 与 associations 共享(官方 200/min)
    "items.list": (55, 60.0),                   # GET /v3/items 带 query 参数(官方 60/min,页间≈1.1s)
    "items.list_nofilter": (250, 60.0),         # GET /v3/items 无参数(官方 300/min)
    "items.get": (800, 60.0),                   # GET /v3/items/{sku}(官方 900/min;补漏单查 ≤8 并发)
    "inventory.list": (180, 60.0),              # GET /v3/inventories(官方 200/min,单店 cursor 强制串行)
    "inventory.get": (180, 60.0),               # GET /v3/inventory?sku=(官方未单列,按 bulk 同档保守)
    "returns.list": (46, 60.0),                 # GET /v3/returns(官方 50/min,沿用旧 1.3s 节奏)
    # On-request Reports 三桶(2026-09-07 按官方 Rate limiting 页登记、同日按生产实见改配;
    # 此前 status/download 共用一个 55/min 的桶 —— 官方各 20/hour,20 秒轮询一次
    # 必然 429,这就是 08-05「报表配额极低」实证的真相;创建报表的限额官方
    # 美国站未列,墨西哥站/1P 页写「每种报表每小时一次」,08-05 测试期 429 实证)。
    # 多留 1 分钟:记账在发请求以前,整一小时就再发,到沃尔玛那边可能还差几秒。
    # ⚠ 「每小时一次」是照墨西哥站文档估的,**美国站没有证实**:2026-W53 traffic_sync 第一次真跑,同一家店隔了
    # 这么久去建第二份 LISTING_QUALITY,沃尔玛还是回了 429。真实的间隔看 429 回复里的 X-Next-Replenishment-Time
    # (`replenish_at`;api/reports 把它带在 ReportQuotaError 上,摘要里写给人看),拿到实证再改这个数
    "reports.create": (1, 3660.0),              # POST /v3/reports/reportRequests(每类型每小时一次)
    # ⚠ 列表 GET /v3/reports/reportRequests 官方表写 200/min,生产不是(2026-09-07 21:48
    # C021:连打 4 次第 4 次 429,X-Next-Replenishment-Time 在 142 秒后 —— 官方 Rate
    # limiting 页说桶按固定速率连续补令牌,200/min 的桶下枚 0.3 秒就到,142 秒只能是
    # 小时级桶,与同路径前缀的单查 20/hour 一致)。列表与单查共用一桶按 20/hour 留余量;
    # 真实桶大小看 api/reports._quota_log 记的响应头,拿到实证再改这里
    "reports.query": (18, 3600.0),              # GET /v3/reports/reportRequests(列表,轮询走它)+ /{id}(单查兜底)
    "reports.download": (18, 3600.0),           # GET /v3/reports/downloadReport(官方 20/hour)
    "reports.payment_statement": (12, 60.0),    # GET /v3/report/payment/statement(官方 15/min)
    "reports.recon": (80, 60.0),                # reconreport 两端点共用(官方 reconFile 100/min)
    "orders.list": (3000, 60.0),                # GET /v3/orders(官方 5000/min)
    "orders.get": (3000, 60.0),                 # GET /v3/orders/{po}(官方 5000/min;下单时间定稿的第二来源)
    # feeds 域(蓝图 §3/§6 定稿):GET 全家共享桶;POST 各 feedType 独立桶,
    # 未登记的 feedType 默认拒绝——旧系统 RETIRE_ITEM 零限速就是未知键放行漏的
    "feeds.get": (3000, 60.0),                  # GET /v3/feeds 与 /{feedId}(官方 5000/min 共享)
    "feeds.post.DELETE_ITEM": (6, 3600.0),      # 官方 10/hour,最高危留余量
    "feeds.post.RETIRE_ITEM": (6, 3600.0),      # 官方无现值(guide 已消失),按 DELETE 同档保守
    "feeds.post.MP_MAINTENANCE": (8, 3600.0),   # 官方 10/hour
    "feeds.post.MP_ITEM_MATCH": (15, 3600.0),   # 官方 20/hour(蓝图定稿 15)
    "feeds.post.MP_ITEM": (8, 3600.0),          # 官方 10/hour;同店打包单 feed
    "feeds.post.price": (8, 3600.0),            # 价格三件套共享桶官方 10/hour(2026-08-26
                                                # 三处官方一致复核;6/day 只属 feedType=promo,
                                                # 本仓不用。此前保守 6/天,维护链吞吐被它卡死)
    "feeds.post.inventory": (8, 3600.0),        # 官方 10/hour(旧 50/hr 登记值是错的)
    "feeds.post.MP_INVENTORY": (40, 3600.0),    # 官方 50/hour(多仓批次 2 启用;与 v1.4 各自独立桶)
    "settings.partnerprofile": (40, 60.0),      # 官方 50/min(tsv:166),lru 缓存后每店仅首次调
    "settings.shipnodes": (40, 60.0),           # 官方 50/min(tsv:152),同样 lru 缓存
    # 建仓两件(2026-10-24 所有者定稿:建仓由 node_create 按人给的信息手动执行):
    # 都是官方 10/min ⇒ 上限 ≤10 自动落稀缺桶跨进程共享;一次建仓每店各调一次
    "settings.carriers": (8, 60.0),             # GET /v3/settings/shipping/carriers 官方 10/min(tsv:165)
    "settings.shipnodes.create": (8, 60.0),     # POST /v3/settings/shipping/shipnodes 官方 10/min(tsv:155)
    "prices.put": (80, 3600.0),                 # PUT /v3/price 官方 100/hour(旧 README 200/min 是错的)
    "inventory.put": (160, 60.0),               # PUT /v3/inventory 官方 200/min
    # ⚠ 分节点写与 legacy 写**共用官方那 200/min 吗?官方未明**。分桶登记是
    # 保守解:两条路各 160/min,同店同时用两条路时总量可能超 —— 但本仓一店
    # 只走其中一条(配置了「维护仓库」走分节点,没配走 legacy),不会叠加
    "inventory.put_node": (160, 60.0),          # PUT /v3/inventories/{sku} 官方 200/min
}
# insights performance 类:官方 1/min/端点,summary 与 report 各自独立端点 → 逐个登记
for _m in ("otd", "cancellations", "vtr", "srr", "refunds",
           "negativeFeedback", "returns", "itemNotReceived"):
    _RATE_BUCKETS[f"insights.summary.{_m}"] = (1, 60.0)
    _RATE_BUCKETS[f"insights.report.{_m}"] = (1, 60.0)

_rate_state: dict = {}   # (client_id, bucket) → deque[单调时间戳]
_rate_lock = threading.Lock()


def _is_persistent(bucket: str) -> bool:
    """输入:bucket 名 → 输出:是否"稀缺桶"(限速状态落 PG 跨进程共享)。

    判据(2026-08-12 定稿):窗口 ≥ 600s 或上限 ≤ 10。命中的是全部
    feeds.post.*、prices.put、reports.create/status/download、insights 全家、SPEC 日额度
    ——它们是小时/天级窗口或个位数配额,进程内计数在"多 workflow 并发 +
    进程退出即失忆"下形同虚设(cli 的 flock 只锁同名 workflow,不同
    workflow 是不同进程;DELETE_ITEM 就有三个提交来源)。高频大配额桶
    (orders/feeds.get 3000/min 等)留在进程内:每次调用打一趟 PG 既慢
    又没必要,分钟级窗口自然重置,429 退避兜得住。
    """
    limit, window = _RATE_BUCKETS[bucket]
    return window >= 600.0 or limit <= 10


_PG_COUNT_SQL = """
SELECT count(*), min(called_at), now()
FROM ops.rate_events
WHERE client_id = %s AND bucket = %s
  AND called_at > now() - make_interval(secs => %s)
"""


def _acquire_pg(bucket: str, client_id: str, limit: int, window: float) -> float:
    """稀缺桶的跨进程滑动窗口:事件表 ops.rate_events + advisory 事务锁。

    时间一律用 PG 的 now()(单一时钟源;monotonic 跨进程无意义)。
    锁在事务结束(with 退出)即释放,睡眠在事务外,不会拿着锁睡。
    ⚠ PG 不可达时**直接抛错停手,不降级进程内**(所有者拍板 2026-08-12):
    稀缺桶全是写操作/低配额端点,限速器坏了就不该继续提交——静默降级
    等于旧 RETIRE_ITEM 零限速事故换个马甲(写操作永不自动兜底)。
    """
    from registry import db

    waited = 0.0
    while True:
        with db.pg_conn() as conn, conn.cursor() as cur:
            # 同 (店铺,桶) 跨进程互斥:计数与占位在同一事务里原子完成
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"{client_id}|{bucket}",))
            cur.execute(_PG_COUNT_SQL, (client_id, bucket, window))
            n, oldest, db_now = cur.fetchone()
            if n < limit:
                cur.execute("INSERT INTO ops.rate_events (client_id, bucket) "
                            "VALUES (%s, %s)", (client_id, bucket))
                # 顺手清两天前的旧事件:稀缺桶一天几千行,不需要独立清理器
                cur.execute("DELETE FROM ops.rate_events "
                            "WHERE called_at < now() - interval '2 days'")
                return waited
            sleep_for = max(window - (db_now - oldest).total_seconds() + 0.05,
                            0.05)
        logger.log(logging.INFO if sleep_for >= 1.0 else logging.DEBUG,
                   "限速桶 %s(店铺 %s)已满(跨进程计数),等待 %.1fs",
                   bucket, client_id[:8], sleep_for)
        time.sleep(sleep_for)
        waited += sleep_for


def rate_acquire(bucket: str, client_id: str) -> float:
    """输入:bucket 名 + 店铺 client_id → 输出:本次实际等待秒数(限流按店铺维度)。

    滑动窗口计数;窗口满时阻塞睡到最早一次调用滑出窗口。
    bucket 未登记直接抛 KeyError(默认拒绝,不放行)。
    稀缺桶(_is_persistent)状态落 PG 跨进程共享,其余进程内。
    """
    if bucket not in _RATE_BUCKETS:
        raise KeyError(f"限速桶未登记: {bucket}(先在 api/_client._RATE_BUCKETS 按蓝图定稿登记)")
    limit, window = _RATE_BUCKETS[bucket]
    if _is_persistent(bucket):
        return _acquire_pg(bucket, client_id, limit, window)
    return _acquire_mem(bucket, client_id, limit, window)


def rate_try_acquire(bucket: str, client_id: str) -> bool:
    """输入:bucket 名 + 店铺 client_id → 输出:此刻有令牌就占一枚返回 True,没有立刻返回 False(**不睡**)。

    给「每小时一次」这类持久桶的调用方用:rate_acquire 的语义是"睡到有令牌为止",
    对创建报表这种一小时一枚的桶,补试进来会睡上整整一小时(2026-09-07 生产实见
    「等待 3595.1s」)。拿不到令牌应当是本轮的一个结局(放弃、明天再来),不是等待。
    """
    if bucket not in _RATE_BUCKETS:
        raise KeyError(f"限速桶未登记: {bucket}(先在 api/_client._RATE_BUCKETS 按蓝图定稿登记)")
    limit, window = _RATE_BUCKETS[bucket]
    if _is_persistent(bucket):
        return _try_pg(bucket, client_id, limit, window)
    return _try_mem(bucket, client_id, limit, window)


def _try_mem(bucket: str, client_id: str, limit: int, window: float) -> bool:
    from collections import deque

    with _rate_lock:
        q = _rate_state.setdefault((client_id, bucket), deque())
        now = time.monotonic()
        while q and now - q[0] >= window:
            q.popleft()
        if len(q) < limit:
            q.append(now)
            return True
        return False


def _try_pg(bucket: str, client_id: str, limit: int, window: float) -> bool:
    """稀缺桶的"有就占、没有就走":与 _acquire_pg 同一张事件表、同一把 advisory 锁,只是不睡。"""
    from registry import db

    with db.pg_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (f"{client_id}|{bucket}",))
        cur.execute(_PG_COUNT_SQL, (client_id, bucket, window))
        n, _oldest, _db_now = cur.fetchone()
        if n >= limit:
            return False
        cur.execute("INSERT INTO ops.rate_events (client_id, bucket) VALUES (%s, %s)",
                    (client_id, bucket))
        return True


def _acquire_mem(bucket: str, client_id: str, limit: int, window: float) -> float:
    from collections import deque

    waited = 0.0
    while True:
        with _rate_lock:
            q = _rate_state.setdefault((client_id, bucket), deque())
            now = time.monotonic()
            while q and now - q[0] >= window:
                q.popleft()
            if len(q) < limit:
                q.append(now)
                return waited
            sleep_for = window - (now - q[0]) + 0.01
        # 微等待(<1s)是贴着限速上限跑的正常状态,降为 DEBUG 防日志刷屏
        logger.log(logging.INFO if sleep_for >= 1.0 else logging.DEBUG,
                   "限速桶 %s(店铺 %s)已满,等待 %.1fs", bucket, client_id[:8], sleep_for)
        time.sleep(sleep_for)
        waited += sleep_for


def safe_get_raw(url, token, client_id, proxy, params=None, timeout=90,
                 max_retries=3, accept: str | None = None) -> tuple[int | None, dict, bytes | None]:
    """输入:同 safe_get_ex(可选 accept 覆盖)→ 输出:(status, headers, 原始字节)。

    与 safe_get_ex 的区别只有一个:不解析 JSON(xlsx/zip/CSV 会被强解析破坏,
    旧系统因此养出裸 httpx 直连点,蓝图 §6.2 定稿收归此处)。
    accept:部分二进制端点强制要求特定 Accept(reconFile 需
    application/octet-stream,text/csv 会 406——订单中心v1 实证)。
    429 按 Retry-After/X-Next-Replenishment-Time 退避,5xx/网络异常指数退避。
    """
    attempt = 0
    while True:
        headers_out = make_headers(token, client_id)
        if accept:
            headers_out["Accept"] = accept
        try:
            resp = _get_client(proxy).get(
                url, headers=headers_out, params=params, timeout=timeout)
        except _NET_ERRORS as e:        # 含 socksio(不在 httpx 树上,单列进桶)
            _invalidate_client(proxy)
            if attempt < max_retries:
                wait = min(2 ** attempt, 10)
                logger.warning("⚠ GET(raw) 网络异常 %s,%ds 后重试: %s", url, wait, e)
                time.sleep(wait)
                attempt += 1
                continue
            logger.warning("✗ GET(raw) 请求异常 %s: %s", url, e)
            return None, {}, None
        status = resp.status_code
        headers = {k.lower(): v for k, v in resp.headers.items()}
        if attempt < max_retries and (status == 429 or status >= 500):
            wait = _parse_retry_after(headers) if status == 429 else min(2 ** attempt, 10)
            logger.warning("⚠ GET(raw) %d %s,%.1fs 后重试(第 %d/%d 次)",
                           status, url, wait, attempt + 1, max_retries)
            time.sleep(wait)
            attempt += 1
            continue
        return status, headers, resp.content


def download_bytes(url: str, proxy: str | None, timeout: int = 180) -> bytes:
    """输入:URL(如报表预签名下载地址)+ 代理 → 输出:响应字节。

    走店铺固定出口代理(与所有沃尔玛流量同链路,铁律),非 2xx 抛异常。
    传输/SOCKS 层失败同样抛(调用方自己兜),但先剔掉池里的坏连接 ——
    收口清单别漏这一处(2026-08-26 对抗校验)。
    """
    try:
        resp = _get_client(proxy).get(url, timeout=timeout, follow_redirects=True)
    except _NET_ERRORS:
        _invalidate_client(proxy)
        raise
    resp.raise_for_status()
    return resp.content


# ══════════════════════════════════════════════════════════════════════════════
#  认证
# ══════════════════════════════════════════════════════════════════════════════


def get_token(client_id, client_secret, proxy):
    """
    获取 access_token,有效期内自动复用缓存,无需重复请求。
    token 提前 60 秒过期,避免边界请求失败。
    线程安全:并发调用同一 client_id 时只换一次 token。
    失败时抛出异常,由调用方决定如何处理。
    """
    cached = _token_cache.get(client_id)
    if cached and time.time() < cached["expires_at"]:
        return cached["token"]

    with _token_lock:
        # 双检:避免并发场景下重复换 token
        cached = _token_cache.get(client_id)
        if cached and time.time() < cached["expires_at"]:
            return cached["token"]

        cred = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        client = _get_client(proxy)
        try:
            resp = client.post(
                f"{base_url()}/v3/token",
                headers={
                    "Authorization": f"Basic {cred}",
                    "WM_SVC.NAME": "Walmart Marketplace",
                    "WM_QOS.CORRELATION_ID": str(uuid.uuid4()),
                    "WM_CONSUMER.ID": client_id,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Accept": "application/json",
                },
                data={"grant_type": "client_credentials"},
                timeout=30,
            )
        except _NET_ERRORS as e:
            # 换 token 是每家店的第一跳,此前对传输层零保护 —— 27 个调用点裸奔,
            # SOCKS 报错原样穿到各 workflow 的泛化异常桶(2026-08-26 13:00 事故:
            # "Malformed reply" 判成普通失败 → catalog_sync raise → 整链停摆)。
            # 收口成 StoreProxyError(⊂ httpx.ProxyError),分类分支按"该店代理坏"
            # 处理;连接池同步剔除,坏连接不留给下一家店
            _invalidate_client(proxy)
            raise StoreProxyError(f"client_id={client_id[:6]}…", e,
                                  direct=_norm_proxy(proxy) is None) from e
        # 换 token 阶段的 400/401/403 = 这套凭证被拒,与业务端点的 401/403 同类,
        # 一律转 StoreDeadError 交给调用方"跳过全店"。
        # ⚠ 沃尔玛在 client_credentials 授权失败时回的是 **400**(不是 401),
        #   2026-08-17 生产实见(catalog_sync 谭总10)。此前它以 httpx 原生
        #   HTTPStatusError 冒出去,落进各 workflow 的 `except Exception` 泛化
        #   分支 ⇒ **一家店凭证坏掉判整轮失败**,而同样坏掉、只是回 401 的店
        #   走的却是"凭证失效跳过、整轮照常成功"。同一个现实原因两种相反结果,
        #   差别只在沃尔玛回哪个状态码。
        # 请求形状(header/body/grant_type)全项目写死且各店一致,唯一随店变的
        # 只有 Basic 里的凭证 —— 所以这三个码在这里只可能是"凭证问题"。若哪天
        # 请求形状被改坏,表现是**全部店**一起 dead,由 workflow 侧"零店完成即
        # 判失败"那道闸兜住(catalog_sync 已加),不会静默报成功。
        if resp.status_code in (400, 401, 403):
            raise StoreDeadError(f"client_id={client_id[:6]}…", resp.status_code)
        resp.raise_for_status()
        data = resp.json()
        token = data["access_token"]
        expires_in = int(data.get("expires_in", 900))
        _token_cache[client_id] = {
            "token": token,
            "expires_at": time.time() + expires_in - 60,  # 提前 60s 过期
            "secret": client_secret,  # 401 自愈:就地刷新无需调用方再传
            "proxy": proxy,
        }
        return token


# ══════════════════════════════════════════════════════════════════════════════
#  请求工具
# ══════════════════════════════════════════════════════════════════════════════


def make_headers(token, client_id):
    """构造每次 API 调用所需的标准请求头。"""
    return {
        "Authorization": f"Bearer {token}",
        "WM_SVC.NAME": "Walmart Marketplace",
        "WM_QOS.CORRELATION_ID": str(uuid.uuid4()),
        "WM_CONSUMER.ID": client_id,
        "WM_SEC.ACCESS_TOKEN": token,
        "Accept": "application/json",
    }


def replenish_at(headers: dict) -> datetime | None:
    """输入:响应头(键小写)→ 输出:沃尔玛说的下一枚令牌什么时候到(UTC);头里没写、读不懂 = None。

    X-Next-Replenishment-Time 是沃尔玛独有的头,见过 epoch 毫秒和 ISO 8601 两种写法。这里只把头读对:
    拿它退避几秒(`_parse_retry_after`)、还是告诉人什么时候再跑(api/reports 的 ReportQuotaError),归调用方。
    """
    nrt = (headers or {}).get("x-next-replenishment-time")
    if not nrt:
        return None
    try:
        ts = float(nrt)
        ts = ts / 1000.0 if ts > 1e12 else ts          # 毫秒
    except (TypeError, ValueError):
        try:
            ts = datetime.fromisoformat(str(nrt).replace("Z", "+00:00")).timestamp()
        except Exception:                               # noqa: BLE001 —— 读不懂的写法当没写
            return None
    try:
        return datetime.fromtimestamp(ts, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _parse_retry_after(headers: dict) -> float:
    """从响应 headers 解析下次可重试的等待秒数。

    优先级:Retry-After(标准)> X-Next-Replenishment-Time(Walmart 特有)> 默认 60s
    返回值上限 300s,避免脚本卡太久。
    """
    # Retry-After: 整数秒,或 HTTP date
    ra = headers.get("retry-after")
    if ra:
        try:
            return min(float(ra), 300.0)
        except (TypeError, ValueError):
            pass

    # X-Next-Replenishment-Time: Walmart 独有,可能是 ISO8601 或 epoch ms(解析只有 replenish_at 一处)
    at = replenish_at(headers)
    if at is not None:
        wait = at.timestamp() - time.time()
        if 0 < wait < 300:
            return wait

    return 60.0  # 兜底


def _log(msg: str, level: int = logging.WARNING) -> None:
    """统一日志出口(替代旧版的 print + quiet 组合)。"""
    logger.log(level, msg)


def _request_ex(method, url, token, client_id, proxy, *,
                json_body=None, params=None, timeout=30, max_retries=0,
                error_body=False):
    """
    统一的请求实现。返回 (status, headers, data)。

    - status:      HTTP 状态码 int;网络/超时异常时为 None
    - headers:     dict(lower-case key → str);异常时为 {}
    - data:        解析后的 JSON dict;非 2xx 或解析失败时为 None
    - error_body:  **opt-in**(2026-10-24):非 2xx 时把响应体也当 data 返回
                   (JSON 解析得出就是 JSON;否则 {"text": 前 500 字})。缺省 False,
                   所有老调用方契约不变。给"被拒原因要进摘要/台账"的写接口用 ——
                   建仓首跑实见 400 原文只在日志里,摘要与台账记的都是 None,人要
                   翻日志才知道沃尔玛嫌弃的是哪个字段。

    不抛异常、不 raise_for_status,让调用方按 status 自行决定后续动作。

    自愈机制(永远生效,与 max_retries 无关):
      - 401:清空 token 缓存 → 重新换 token → 重试 1 次。处理服务端撤销 token
             或时钟漂移导致的偶发 401,避免一直拿坏 token 撞墙。
      - TransportError / ProxyError:主动 invalidate 连接池里这个代理的
             httpx.Client,下一次请求会建全新连接。处理 SOCKS 隧道半死、
             keep-alive 被静默 RST 等 dead-pool 问题。

    opt-in 重试(max_retries > 0):
      - 429:按 Retry-After / X-Next-Replenishment-Time 退避
      - 5xx:指数退避(1s → 2s → 4s)
      - 网络异常:指数退避(同时已自愈连接池)
      - 其他状态码不重试
    """
    method = method.upper()
    attempt = 0
    refreshed_401 = False
    while True:
        try:
            client = _get_client(proxy)
            resp = client.request(
                method,
                url,
                headers=make_headers(token, client_id),
                json=json_body if json_body is not None else None,
                params=params,
                timeout=timeout,
            )
        except _NET_ERRORS as e:
            # 连接级故障(含 socksio 的 SOCKS 层报错,它不在 httpx 异常树上):
            # 池里这条连接很可能已坏,主动剔除让下次建新的
            _invalidate_client(proxy)
            _log(f"✗ {method} 网络失败(已剔除连接) {url}: {e}")
            if attempt < max_retries:
                attempt += 1
                time.sleep(min(2 ** attempt, 10))
                continue
            return None, {}, None
        except Exception as e:
            # 非网络层的其他异常(程序错误、JSON 序列化失败等):不动连接池
            _log(f"✗ {method} 请求异常 {url}: {e}")
            return None, {}, None

        status = resp.status_code
        headers = {k.lower(): v for k, v in resp.headers.items()}

        # 401:token 失效,清缓存重新换一次(独立于 max_retries,最多刷新 1 次)
        if status == 401 and not refreshed_401:
            cached = _token_cache.get(client_id)
            secret = (cached or {}).get("secret")
            if secret:
                _token_cache.pop(client_id, None)
                try:
                    token = get_token(client_id, secret, (cached or {}).get("proxy") or proxy)
                    refreshed_401 = True
                    _log(f"⚠ {method} 401 → token 已刷新,重试 {url}")
                    continue
                except _NET_ERRORS:
                    # 刷新那一跳撞上代理/传输故障:**原样上抛**,不落回 401 流程
                    # —— 落回去会被各 api 模块的 401→StoreDeadError 统一动作
                    # 判成"凭证死"(不补试),而真正的病在代理(可补试)。
                    # 一次 SOCKS 抖动被记成凭证失效,人被指去查凭证表
                    # (2026-08-26 对抗校验:分诊口径的静默反例)
                    raise
                except Exception as e:
                    _log(f"✗ {method} 401 后换 token 失败 {url}: {e}")
                    # 落回原 401 返回流程

        # 自动重试逻辑(opt-in)
        if attempt < max_retries:
            if status == 429:
                wait = _parse_retry_after(headers)
                _log(f"⚠ {method} 429 限流 {url},{wait:.1f}s 后重试 (第 {attempt+1}/{max_retries} 次;"
                     f"令牌 {headers.get('x-current-token-count', '?')},"
                     f"下枚 {headers.get('x-next-replenishment-time', '?')})")
                time.sleep(wait)
                attempt += 1
                continue
            if 500 <= status < 600:
                wait = min(2 ** attempt, 10)
                _log(f"⚠ {method} {status} 服务端错误 {url},{wait}s 后重试 (第 {attempt+1}/{max_retries} 次)")
                time.sleep(wait)
                attempt += 1
                continue

        # 不重试,解析返回
        data = None
        if 200 <= status < 300:
            # 204 No Content / 空响应体:成功但无数据,不尝试解析 JSON
            if status == 204 or not resp.content:
                pass
            else:
                try:
                    data = resp.json()
                except Exception as e:
                    _log(f"✗ {method} {status} 但 JSON 解析失败 {url}: {e}")
        else:
            # 500 截取,不是 200(2026-08-19):Akamai 错误页的 Reference #
            # 在 HTML 后半段,200 字符正好截在它前面——持续 5xx 要开沃尔玛
            # 工单,工单要的就是这个号
            # GET 的 400 也截正文(2026-09-07 实见:reportRequests 列表带日期参数回 400,
            # 日志里只有一个状态码,沃尔玛嫌弃的是什么完全看不见);404 不截 ——
            # 单查补漏一轮几千个 404 是常态,截了就是日志灌水
            body_snip = resp.text[:500] if (method in ("POST", "PUT") or status == 400) else ""
            msg = f"✗ {method} {status} {url}"
            if body_snip:
                msg += f": {body_snip}"
            _log(msg, level=logging.INFO)
            if error_body:
                try:
                    data = resp.json()
                except Exception:                      # noqa: BLE001 —— 非 JSON 错误页照样带回
                    data = {"text": resp.text[:500]}

        return status, headers, data


def safe_get_ex(url, token, client_id, proxy, params=None, timeout=30, max_retries=0):
    """
    GET 请求,返回 (status, headers, data)。

    - status: HTTP 状态码 int;网络/超时等异常时为 None
    - headers: dict(lower-case key → str);异常时为 {}
    - data:   解析后的 JSON dict;非 2xx 或解析失败时为 None

    不抛异常,不 raise_for_status,让调用方根据 status 自行决定重试策略
    (比如 429 时可读 headers["x-next-replenishment-time"] 精准 sleep)。

    可选 max_retries:>0 时启用自动 429/5xx 退避重试(默认 0 关闭)。
    """
    return _request_ex("GET", url, token, client_id, proxy,
                       params=params, timeout=timeout, max_retries=max_retries)


def safe_post_ex(url, token, client_id, proxy, json_body=None, params=None, timeout=30,
                 max_retries=0, error_body=False):
    """POST 请求,返回 (status, headers, data)。语义同 safe_get_ex;`error_body=True`
    时非 2xx 的响应体随 data 带回(见 _request_ex)。

    ⚠ **默认 max_retries=0 是有意的** —— POST 非幂等,自动重试会造成重复提交
    (feed 重复 / refund 重复 / shipping 重复)。要重试就显式传,并自己保证
    幂等(典型如查询型 POST);写操作永不自动兜底,feed 提交必须走
    ops.feed_log 防重反查三态(见 CLAUDE.md 安全铁律)。
    这段纪律原写在已删除的 safe_get/safe_post 旧接口 docstring 里
    (2026-08-14 死代码清理),连函数一起删掉的话纪律就没地方落了。
    """
    return _request_ex("POST", url, token, client_id, proxy,
                       json_body=json_body, params=params, timeout=timeout,
                       max_retries=max_retries, error_body=error_body)


def safe_put_ex(url, token, client_id, proxy, json_body=None, params=None, timeout=30):
    """PUT 请求,返回 (status, headers, data)。用于 PUT /v3/price 和 PUT /v3/inventory。

    没有 max_retries:两个调用方(prices.put_price / inventory.put_inventory)
    从来没传过,2026-08-27 死件清理随 quiet 一并删(蓝图 §7 未收录 _client
    的参数面,删前已核)。将来要开 429/5xx 自动重试,先按 safe_post_ex 里
    那条幂等性判据想清楚再加。
    """
    return _request_ex("PUT", url, token, client_id, proxy,
                       json_body=json_body, params=params, timeout=timeout)

