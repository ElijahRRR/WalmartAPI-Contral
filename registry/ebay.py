"""registry/ebay — eBay 扩展的接线盒(设计:docs/ebay_design.md)。

eBay 的地址、授权范围、配额、常量、表名只在这里出生。沃尔玛侧的登记在
resources.py;两边互不引用对方的业务常量(设计 §三:eBay 全部新建,沃尔玛侧
代码只调用不修改)。

依赖规则同 registry 其它模块:不 import 项目内任何其他层。
"""

import os
import re
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from registry import paths
from registry.resources import Bitable

# ── 环境 ─────────────────────────────────────────────────────────────

SANDBOX = "sandbox"
PRODUCTION = "production"
ENVS = (SANDBOX, PRODUCTION)


def env() -> str:
    """输入:无(读 EBAY_ENV)→ 输出:sandbox / production。

    缺省 production(全仓「缺省即真跑」);写了别的值直接抛错 —— 拼错的环境名
    若静默落回 production,就是拿生产账号跑了一次本想在沙箱做的实验。
    """
    v = os.environ.get("EBAY_ENV", "").strip().lower() or PRODUCTION
    if v not in ENVS:
        raise RuntimeError(
            f"EBAY_ENV={v!r} 不认识:只能是 {SANDBOX} 或 {PRODUCTION}(留空 = {PRODUCTION})")
    return v


# 地址按「接口族 × 环境」登记,不拼字符串。
#   api  = REST 接口与令牌端点;auth = 人在浏览器里同意授权的页面。
_BASE_URLS = {
    ("api", PRODUCTION): "https://api.ebay.com",
    ("api", SANDBOX): "https://api.sandbox.ebay.com",
    ("auth", PRODUCTION): "https://auth.ebay.com",
    ("auth", SANDBOX): "https://auth.sandbox.ebay.com",
}

TOKEN_PATH = "/identity/v1/oauth2/token"
AUTHORIZE_PATH = "/oauth2/authorize"


def base_url(family: str, env_name: str) -> str:
    """输入:接口族(api/auth)+ 环境 → 输出:该族在该环境的根地址;没登记的组合抛错。"""
    try:
        return _BASE_URLS[(family, env_name)]
    except KeyError:
        raise RuntimeError(f"eBay 地址未登记:接口族={family!r} 环境={env_name!r}") from None


# ── 接口族(= 配额桶)────────────────────────────────────────────────
#
# 一个接口族 = eBay 官方计配额的一个单位。键同时是 ops.ebay_api_usage.bucket。
# 路径前缀只登记设计 §二 用到的族;没登记的族 api/ebay/_client 一律拒绝调用。

INVENTORY = "sell.inventory"
ACCOUNT = "sell.account"
TAXONOMY = "commerce.taxonomy"
ANALYTICS = "developer.analytics"
OAUTH_APP = "oauth.client_credentials"
OAUTH_CODE = "oauth.authorization_code"
OAUTH_REFRESH = "oauth.refresh_token"

API_PREFIX = {
    INVENTORY: "/sell/inventory/v1",
    ACCOUNT: "/sell/account/v1",
    TAXONOMY: "/commerce/taxonomy/v1",
    ANALYTICS: "/developer/analytics/v1_beta",
}

# 每日调用上限。官方值出处 refdata/ebay_rate_limits.tsv;这里是本仓实际执行的值:
# 主力接口取官方的 80%,ANALYTICS 只用来对表所以压得很低(蓝图 §3 定稿)。
QUOTAS = {
    INVENTORY: 1_600_000,      # 官方 2,000,000
    ACCOUNT: 20_000,           # 官方 25,000
    TAXONOMY: 4_000,           # 官方 5,000
    ANALYTICS: 200,            # 官方 5,000
    OAUTH_APP: 800,            # 官方 1,000
    OAUTH_CODE: 8_000,         # 官方 10,000
    OAUTH_REFRESH: 40_000,     # 官方 50,000
}

# 配额按哪个时区的自然日归零,官方页面没写;先按太平洋时间算。
# ⚠ 待实测:上生产前读一次配额接口返回的 reset 实值来校(设计 §十一)。
_QUOTA_TZ = ZoneInfo("America/Los_Angeles")


def quota_day(now: datetime | None = None) -> date:
    """输入:时刻(缺省现在)→ 输出:该时刻所属的配额日。"""
    return (now or datetime.now(_QUOTA_TZ)).astimezone(_QUOTA_TZ).date()


# ── 授权范围 ─────────────────────────────────────────────────────────
#
# 范围串的主机名恒为 api.ebay.com,沙箱也一样。
# 卖家同意时要把以后用得到的范围一次要齐:换出来的令牌只能小于等于同意的那组,
# 以后要加范围就得让每个账号重新授权一遍。fulfillment(订单)本 PR 不用,
# 先要上是为了将来做订单时不必重走几十个账号的授权。
_SCOPE = "https://api.ebay.com/oauth/api_scope"
SCOPES_USER = (
    _SCOPE,
    f"{_SCOPE}/sell.inventory",
    f"{_SCOPE}/sell.account",
    f"{_SCOPE}/sell.fulfillment",
)
SCOPES_APP = (_SCOPE,)

TOKEN_USER = "user"
TOKEN_APP = "application"


def scope_string(scopes) -> str:
    """输入:范围序列 → 输出:排序去重后用空格连接的串(令牌表里存的就是它)。"""
    return " ".join(sorted(set(scopes)))


# ── 站点 ─────────────────────────────────────────────────────────────

MARKETPLACE_US = "EBAY_US"
DEFAULT_MARKETPLACE = MARKETPLACE_US
CONTENT_LANGUAGE = {MARKETPLACE_US: "en-US"}     # 请求头;body 里的 locale 是 en_US
CURRENCY = {MARKETPLACE_US: "USD"}

# ── 业务常量(设计 §一 所有者决定)────────────────────────────────────

LISTING_QTY = 5                   # D9:有货时每条刊登放 5 件
ACCOUNT_CAPACITY_DEFAULT = 1000   # D8:每账号刊登容量(飞书账号表可逐账号改)
MAX_ATTEMPTS = 3                  # 同一条刊登可重试的失败最多试几次
PRICE_MIN_DELTA = 0.01            # 同步:价格差不足 1 分不发
BULK_MAX = 25                     # 批量改价改库存一次最多几条(官方上限)
REVISE_PER_DAY = 250              # 官方:每条 listing 每自然日最多修订次数

# ── SKU ──────────────────────────────────────────────────────────────
#
# eBay 自己的码制,与沃尔玛的 12 位码**无关**(那套的字母表只准长在
# services/sku_codec.py,有守门;eBay 不抄它、也不依赖它):
#   `E` + 11 位随机,共 12 位。首位固定 E —— 沃尔玛码的首位是货源字母
#   (A/B/C/H),所以看一眼就知道一个码是哪个平台的,串错地方能认出来。
#   随机段字母表去掉了易混的 0/O、1/I/L。官方只接受字母数字、最长 50。
# 发码唯一出口 services/ebay_listings.mint。
SKU_LEAD = "E"
SKU_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
SKU_RANDOM_LEN = 11
SKU_LEN = len(SKU_LEAD) + SKU_RANDOM_LEN
SKU_RE = re.compile(rf"^{SKU_LEAD}[{SKU_ALPHABET}]{{{SKU_RANDOM_LEN}}}$")

# ── 刊登登记簿的状态(catalog.ebay_listings.status)────────────────────
#
# 只有确认过的阶段;「结果不明」记在流水里,不是登记簿的状态(设计 §5.2)。
LISTING_RESERVED = "reserved"      # 已占位,还没建商品
LISTING_ITEM_OK = "item_ok"        # 商品已建
LISTING_OFFER_OK = "offer_ok"      # 报价已建(有 offer_id)
LISTING_PUBLISHED = "published"    # 已发布(有 listing_id)
LISTING_REJECTED = "rejected"      # eBay 明确拒绝,终态
LISTING_RELEASED = "released"      # 人工释放,该产品可重新占位

LISTING_STATUSES = (LISTING_RESERVED, LISTING_ITEM_OK, LISTING_OFFER_OK,
                    LISTING_PUBLISHED, LISTING_REJECTED, LISTING_RELEASED)
# 占着账号容量的状态(设计 §5.3)。
LISTING_CAPACITY_STATUSES = (LISTING_RESERVED, LISTING_ITEM_OK,
                             LISTING_OFFER_OK, LISTING_PUBLISHED)

# ── 写操作流水(ops.ebay_calls)───────────────────────────────────────

STEP_ITEM_PUT = "item_put"
STEP_OFFER_CREATE = "offer_create"
STEP_OFFER_PUBLISH = "offer_publish"
STEP_PRICE_QTY = "price_qty"
STEPS = (STEP_ITEM_PUT, STEP_OFFER_CREATE, STEP_OFFER_PUBLISH, STEP_PRICE_QTY)

CALL_PENDING = "pending"           # 已落账;post_started_at 为空 = 确定没发出
CALL_SUCCESS = "success"
CALL_FAILED = "failed"             # eBay 明确拒绝
CALL_NO_VERDICT = "no_verdict"     # 对账也读不到,等人看
CALL_STATUSES = (CALL_PENDING, CALL_SUCCESS, CALL_FAILED, CALL_NO_VERDICT)
# 未落定 = 「还在途」;判据的唯一出处(设计 §6.4),SQL 与代码都引用它。
CALL_OPEN_STATUSES = (CALL_PENDING, CALL_NO_VERDICT)

# ── 表 ───────────────────────────────────────────────────────────────
#
# eBay 的全部表。隔离守门测试按这份清单核对:eBay 代码的写入 SQL 只许碰它们。
# 令牌表单独放一个 schema:只读角色的授权只覆盖 catalog/listing/orders/ops/audit,
# 放在外面它就读不到,不用改 db_init。
TOKENS_TABLE = "ebay_auth.ebay_tokens"
API_USAGE_TABLE = "ops.ebay_api_usage"
CALLS_TABLE = "ops.ebay_calls"
ACCOUNTS_TABLE = "catalog.ebay_accounts"
LISTINGS_TABLE = "catalog.ebay_listings"
BRAND_CLAIMS_TABLE = "catalog.ebay_brand_claims"

CATEGORY_TREES_TABLE = "audit.ebay_category_trees"
CATEGORIES_TABLE = "audit.ebay_categories"
CATEGORY_ASPECTS_TABLE = "audit.ebay_category_aspects"

TABLES = (TOKENS_TABLE, API_USAGE_TABLE, CALLS_TABLE, ACCOUNTS_TABLE,
          LISTINGS_TABLE, BRAND_CLAIMS_TABLE,
          CATEGORY_TREES_TABLE, CATEGORIES_TABLE, CATEGORY_ASPECTS_TABLE)

# ── 令牌时效 ─────────────────────────────────────────────────────────

ACCESS_SKEW_SECONDS = 300        # 短期令牌离到期不足这么久就先刷新,不等它过期
REFRESH_WARN_DAYS = 30           # 长期令牌剩余不足这么多天:摘要首行预警
REFRESH_FAIL_DAYS = 7            # 不足这么多天:按失败处理,逼人去重新授权
HTTP_TIMEOUT_SECONDS = 30.0
READ_RETRIES = 2                 # 只读请求遇到网络故障或 5xx 时最多再试几次(写请求不重试)

# ── 飞书表(设计 §九)────────────────────────────────────────────────
#
# 三张配置表由所有者填。代码只引用这里的字段常量,不写表头字面量。
# 代理五个字段的名字与沃尔玛「店铺凭证表」一致,填法也一致。

_EBAY_APP_TOKEN = os.environ.get("FEISHU_EBAY_APP_TOKEN", "")

# 一行 = 一个开发者应用在一个环境下的密钥与出口。
APPS = Bitable(
    name="eBay 应用表",
    app_token=_EBAY_APP_TOKEN,
    table_id=os.environ.get("FEISHU_EBAY_APPS_TABLE_ID", ""),
    fields=SimpleNamespace(
        app="应用",
        env="环境",                    # sandbox / production
        client_id="AppID",
        client_secret="CertID",
        runame="RuName",
        proxy_type="代理类型",
        proxy_host="IP地址或域名",
        proxy_port="端口",
        proxy_user="IP登录账号",
        proxy_pass="IP登录密码",
    ),
)

# 一行 = 一个卖家账号。
ACCOUNTS = Bitable(
    name="eBay 账号表",
    app_token=_EBAY_APP_TOKEN,
    table_id=os.environ.get("FEISHU_EBAY_ACCOUNTS_TABLE_ID", ""),
    fields=SimpleNamespace(
        account="账号",
        app="应用",
        env="环境",                    # sandbox / production
        enabled="启用",
        marketplace="站点",            # 留空 = 美站
        capacity="刊登容量",           # 留空 = ACCOUNT_CAPACITY_DEFAULT
    ),
)


# 一行 = 一个账号的一个落地价区间及其倍率(一个账号有几个区间就有几行)。
# 区间由所有者在表里自己定:「落地价起」≤ 落地价 <「落地价止」;「落地价止」留空
# 表示以上不封顶。程序会核对每个账号的区间从 0 起、首尾相接、最后一行不封顶,
# 所以结构上没有缺口(所有者 2026-12-10:不存在出界的情况)。
PRICING = Bitable(
    name="eBay 定价表",
    app_token=_EBAY_APP_TOKEN,
    table_id=os.environ.get("FEISHU_EBAY_PRICING_TABLE_ID", ""),
    fields=SimpleNamespace(
        account="账号",
        low="落地价起",
        high="落地价止",               # 留空 = 不封顶
        multiplier="倍率",             # 2.5 / 250% 都认
    ),
)


def accounts_snapshot_file() -> Path:
    """输入:无 → 输出:eBay 应用与账号的本地快照路径(含密钥,写入后 chmod 600,不进 git)。"""
    return paths.cache_dir() / "ebay_accounts_snapshot.json"

