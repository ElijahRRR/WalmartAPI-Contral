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
from registry.resources import Bitable, Spreadsheet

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
# 批量改价改库存一次最多几条。官方规范(bulkUpdatePriceQuantity)自己两处说法不一:
# 接口说明写「一次只能改一个 SKU、它名下最多 25 个报价」,请求字段说明写「最多 25 个
# 商品」。先按 25 个商品切;真账号上若整批被拒,用 `ebay_sync -p batch=1` 退到一次一个
# 商品,结果抄回设计 §十一 第 10 项。
BULK_MAX = 25
# 官方规范同一处:"Each listing can be revised up to 250 times in one calendar day"。
REVISE_PER_DAY = 250
# 本仓实际执行的值:官方的 80%(与主力接口配额同一个比例)。「自然日」按哪个时区算
# 规范没写,所以按**最近 24 小时**滚动计数 —— 任何时区的一个自然日都装在某个 24 小时
# 窗口里,滚动窗口不超,自然日就不会超。
REVISE_PER_DAY_CAP = 200
REVISE_WINDOW_HOURS = 24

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
# 发出去了、没拿到这一条的明确结果,**且不需要对账** —— 只用于改价改库存
# (STEP_PRICE_QTY):那个接口设的是绝对值,重发无害,所以不占着「在途」等人查,
# 而是落定成「未确认」;下一轮同步对这条不比差异、照目标值再发一次(设计 §7.4)。
# 上架三步的结果不明**不许**用它:那三步重发有害,要保持未落定、等对账。
CALL_UNCONFIRMED = "unconfirmed"
CALL_STATUSES = (CALL_PENDING, CALL_SUCCESS, CALL_FAILED, CALL_NO_VERDICT, CALL_UNCONFIRMED)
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



# ── 类目映射(设计 §一 D7、§八;2026-12-10 加)────────────────────────
#
# 亚马逊类目(browse_node_id)→ eBay 叶子类目。LLM 只写建议表;放行表有两个入口:
# 人工逐条点名的 ebay_catmap_promote,与把所有者认可的全量映射文件整份装进来的
# ebay_catmap_promote_file(见下面「所有者认可的全量类目映射文件」)。
# 上架链只认「已放行 + 高 + 目标仍是当前树叶子」。

CATEGORY_MAP_SUGGESTIONS_TABLE = "audit.ebay_category_map_suggestions"
CATEGORY_MAP_TABLE = "audit.ebay_category_map"
TABLES = TABLES + (CATEGORY_MAP_SUGGESTIONS_TABLE, CATEGORY_MAP_TABLE)

# 置信度三档(与沃尔玛侧映射表同一组词,但是 eBay 自己的常量,不引用那边)。
CONF_HIGH, CONF_MID, CONF_LOW = "高", "中", "低"
CONFIDENCES = (CONF_HIGH, CONF_MID, CONF_LOW)

# 放行表的状态。行不物理删除:重新放行时旧行置 retired。
MAP_APPROVED = "approved"
MAP_RETIRED = "retired"
# 放行的类目从哪来:按建议放行 / 人工指定了与建议不同的类目 / 所有者认可的全量映射文件。
MAP_SRC_SUGGESTION = "suggestion"
MAP_SRC_MANUAL = "manual"
MAP_SRC_OWNER_FILE = "owner_file"

# 建议表的状态(一行 = 一个亚马逊节点最近一次建议)。
SUGGEST_PICKED = "picked"              # LLM 选了一个,且过了两道机器闸
SUGGEST_NO_PICK = "no_pick"            # LLM 说候选里没有合适的
SUGGEST_GATED = "gated"                # LLM 选了,但被机器闸拦下(不在候选集 / 不是叶子 / 置信度不认识)
SUGGEST_NO_CANDIDATE = "no_candidate"  # 一个候选都没检索到,没调 LLM
SUGGEST_STATUSES = (SUGGEST_PICKED, SUGGEST_NO_PICK, SUGGEST_GATED, SUGGEST_NO_CANDIDATE)

# 候选来源(写进建议表的 candidates,留证据)。
CATMAP_SRC_LOCAL = "local"             # 本地类目树叶子的词面检索
CATMAP_SRC_API = "api"                 # eBay 类目建议接口(只在生产环境)
CATMAP_SRC_BOTH = "local+api"

# 读方给上架链的结论(category_verdicts):每个节点恰好一种。
CATMAP_OK = "可用"
CATMAP_NONE = "没有映射"
CATMAP_NOT_HIGH = "映射不是高"
CATMAP_NOT_LEAF = "目标类目已不是叶子"
CATMAP_EXCLUDED = "所在的亚马逊根类目不上 eBay"

# 不上 eBay 的亚马逊根类目(所有者 2026-12-11:前五个是类目映射调研时排除、所有者同意的;
# 「Books、Software、Movies & TV、CDs & Vinyl 也排除」)。挂在这些根下的类目:不出映射
# 建议、不许放行、上架时拦下。名字按亚马逊类目主档的根类目名写
# (audit.amazon_taxonomy.root_name);tests/test_ebay_catmap.py 拿它与所有者给的亚马逊
# 类目文件的抽样对表,写错一个字会变红(写错的后果是那个根静默地没被排除)。
CATMAP_EXCLUDED_ROOTS = frozenset({
    "Kindle Store", "Audible Books & Originals", "Apps & Games", "Gift Cards", "Amazon Renewed",
    "Books", "Software", "Movies & TV", "CDs & Vinyl",
})

CATMAP_LOCAL_TOP_K = 15        # 本地检索取前几个
CATMAP_PARENT_EXTRA = 3        # 另用父段单独查,补几个兜底候选
CATMAP_ROOT_EXTRA = 2          # 另用根段单独查,补几个兜底候选
# 本地检索里打折的 eBay 顶级类目:收藏、古董、纪念品、服务类等,很少是全新零售货
# 的落点,但同名叶子极多(「Collectibles > … > Books」上百个),不打折会挤掉候选位。
# 只打折不排除:亚马逊确有收藏类节点(Collectible Coins 等)时它们照样能上来。
# 「Catedor Test」是官方结构文件里原样出现的顶级类目,看名字像 eBay 的测试类目(未核实)。
#
# 键是路径前缀,值是「查询里出现这些词就不打折」的豁免词(空 = 用前缀末段自己的词)。
# 「Home & Garden > Kids & Teens at Home」是 eBay 给儿童家居单开的一整棵镜像子树
# (Flatware、Night Lights、Pillows & Covers 都有一份),不打折时成人家居商品常被
# 挑进去(2026-12-10 首批人工判定实见);它的豁免词写明,因为末段的 home 太泛。
CATMAP_DEMOTED_PREFIXES = {
    "Collectibles": (), "Antiques": (), "Entertainment Memorabilia": (),
    "Sports Mem, Cards & Fan Shop": (), "Specialty Services": (), "Real Estate": (),
    "Tickets & Experiences": (), "Travel": (), "Stamps": (), "Coins & Paper Money": (),
    "Catedor Test": (),
    "Home & Garden > Kids & Teens at Home": ("kid", "teen", "child", "children", "boy", "girl",
                                             "toddler", "baby", "nursery"),
}
CATMAP_DEMOTED_FACTOR = 0.6
CATMAP_MAX_CANDIDATES = 25     # 两路合并后最多给 LLM 看几个
CATMAP_SAMPLE_TITLES = 5       # 每个节点取几条样本标题
CATMAP_MAX_PATHS = 3           # 一个节点(DAG)最多带几条完整路径
CATMAP_SUGGEST_LIMIT = 50      # ebay_catmap_suggest 缺省一轮处理几个节点
# LLM 用途:沿用全仓 "default"。要单独的模型或单独记账,得先在
# registry/resources.LLM_PURPOSE_ENV 登记新用途(那是沃尔玛侧文件,本扩展不改)。
CATMAP_LLM_PURPOSE = "default"
CATMAP_LLM_TEMPERATURE = 0.2
CATMAP_LLM_MAX_TOKENS = 1024

# eBay 官方的美站完整类目结构(类目变更页下载的原件,出处见同目录 SOURCES.tsv)。
# 只给测试与离线查看用;audit.ebay_categories 只由类目接口写。
OFFICIAL_CATEGORIES_DIR = Path(__file__).resolve().parent.parent / "refdata" / "ebay_categories"


def official_categories_csv() -> Path:
    """输入:无 → 输出:当前收录的 eBay 美站类目结构 CSV 原件路径。"""
    return OFFICIAL_CATEGORIES_DIR / "US_New_Structure_Jun2026.csv"


# ── 所有者认可的全量类目映射文件(2026-12-15)────────────────────────────
#
# `docs/ebay_catmap_full.tsv`:排除九个根类目后的 15,776 个亚马逊叶子各一行。所有者逐表
# 人工核对后认可(原话见下),并定了「中和低也算数」—— 文件里标高 / 中 / 低的行都算认可过。
# `ebay_catmap_promote_file` 把它装进放行表,这是「批量置高」唯一被允许的情形。
#
# **认可的是内容,所以钉住内容**:哈希只算数据段(列名那一行 + 全部数据行,不含 `#` 开头
# 的说明),说明文字以后可以改,数据动一个字节哈希就对不上、整轮拒跑。要换一版映射,
# 得所有者重新认可,再改这里的哈希、行数与日期。工作流不提供「换个文件」「换个哈希」
# 的参数。
APPROVED_CATMAP_SHA256 = "64adbb4dad6a67271fb1e390e292389a03b49206e46d4f8488ecf6ed319ca493"
APPROVED_CATMAP_ROWS = 15_776            # 数据行数
APPROVED_CATMAP_MAPPED = 15_765          # 其中有 eBay 类目的(其余 11 行是「无合适候选」)
APPROVED_CATMAP_DATE = "2026-12-15"
APPROVED_CATMAP_WORDS = ("我已查看你给我的类目映射,我认可这份映射", "中和低也算数")
CATMAP_FILE_COLUMNS = ("browse_node_id", "亚马逊完整路径", "亚马逊页面全称", "亚马逊全称中文",
                       "产品样本数", "eBay类目id", "eBay类目完整路径", "eBay类目中文", "置信度",
                       "提示", "理由")
CATMAP_FILE_NO_PICK = "无合适候选"       # 文件里「没选出类目」那一档的写法
# 文件是按 2026-06 的官方类目结构做的,接口同步下来的现行树可能略有出入。但如果文件里
# 这么大比例的目标类目在库里的树上找不到或不是叶子,多半是树本身不对(同步残缺、连错了
# 环境):整轮不写,先把树弄对。本仓自己的运行参数。
CATMAP_FILE_MAX_MISS_SHARE = 0.2


def approved_catmap_file() -> Path:
    """输入:无 → 输出:所有者认可的全量类目映射文件路径。"""
    return Path(__file__).resolve().parent.parent / "docs" / "ebay_catmap_full.tsv"


def catmap_file_report(env_name: str) -> Path:
    """输入:环境 → 输出:批量放行的明细清单路径(没放行的、冲突的逐条列出;每次跑覆盖)。"""
    return paths.reports_dir() / f"ebay_catmap_promote_file_{env_name}.csv"


# ── 上架载荷(设计 §6.4、§6.6;2026-12-10 加)──────────────────────────
#
# 每个值后面注明出处。规范原件在 refdata/specs/ebay/;tests/test_ebay_conform.py
# 直接读原件核对这些数字和取值,换版对不上会变红。

# 长度与数量上限(sell_inventory 规范的字段说明原文)。
TITLE_MAX = 80                  # Product.title:"Max Length: 80"
DESCRIPTION_MAX = 4000          # Product.description:"Max Length: 4000"
IMAGES_MAX = 24                 # Product.imageUrls:"up to 24 pictures in one listing"
# commerce_taxonomy 规范 itemToAspectCardinality:"Up to 30 values can be supplied"
ASPECT_VALUES_MAX = 30

# 取值(sell_inventory 规范的字段说明里出现的原样写法)。
CONDITION_NEW = "NEW"                     # InventoryItem.condition
FORMAT_FIXED_PRICE = "FIXED_PRICE"        # EbayOfferDetailsWithKeys.format
DURATION_GTC = "GTC"                      # listingDuration:一口价必须是 GTC
OFFER_PUBLISHED = "PUBLISHED"             # EbayOfferDetailsWithAll.status
OFFER_UNPUBLISHED = "UNPUBLISHED"

# 类目属性约束的两组取值。⚠ **官方规范 JSON 没有列出这两组枚举**(字段说明只写
# 「见 API 文档」),取值抄自 2026-08 调研时的官方类型页(记录在
# docs/ebay_phase1_reference.md §4.4),那些页面现已改版。所以:代码遇到不认识的
# 取值一律按最保守处理(当成「只能从给定值里选」「只能填一个」),并在摘要里计数;
# 真账号第一次拉类目属性时要核对实际取值(设计 §十一)。
ASPECT_MODE_FREE_TEXT = "FREE_TEXT"
ASPECT_MODE_SELECTION_ONLY = "SELECTION_ONLY"
ASPECT_CARDINALITY_MULTI = "MULTI"
ASPECT_CARDINALITY_SINGLE = "SINGLE"

# 商品标识「不适用」时要填的文本。官方规范(InventoryItem.product):该文本因站点
# 而异,正式取法是 Trading API GeteBayDetails 的 ProductIdentifierUnavailableText。
# ⚠ 美站这个取值是调研时记录的,没有用真账号取过;列入实测清单。
IDENTIFIER_UNAVAILABLE_TEXT = {MARKETPLACE_US: "Does not apply"}

# 错误码(sell_inventory 规范里 publishOffer 等操作的错误表)。
ERR_SYSTEM = "25001"                 # A system error has occurred.(500,APPLICATION)
ERR_CONCURRENT = "25025"             # Concurrent access ... Please try again later.(500)
ERR_INCOMPLETE_ACCOUNT = "25018"     # Incomplete account information
ERR_SELLING_LIMIT = "25026"          # Selling limit exceeded.
# 可重试:eBay 自己的系统类错误(规范标为 APPLICATION 类)。
RETRYABLE_ERRORS = frozenset({ERR_SYSTEM, ERR_CONCURRENT})
# 账号级:再试别的商品也没用,本轮停掉这个账号。
ACCOUNT_STOP_ERRORS = frozenset({ERR_INCOMPLETE_ACCOUNT, ERR_SELLING_LIMIT})

# 类目属性映射调 LLM 的参数。用途沿用 default(单独记账要在沃尔玛侧登记新用途)。
ASPECTS_LLM_PURPOSE = "default"
ASPECTS_LLM_TEMPERATURE = 0.0
ASPECTS_LLM_MAX_TOKENS = 1500
ASPECTS_PROMPT_MAX = 30              # 一次给 LLM 看的属性数上限(必填的优先)
ASPECT_OPTIONS_PROMPT_MAX = 60       # 每个属性给 LLM 看的可选值上限

# ── 选品与提交(设计 §6.1、§6.5)──────────────────────────────────────

# 亚马逊最近一次观测超过这么久,就当「这次没读到」:上架不选它,同步不动它。
# 这是本仓自己的运行参数,不是 eBay 的规定。
OBSERVATION_MAX_AGE_HOURS = 48
# 采集结局(catalog.snapshots.outcome)里算「这次读到了」的两个取值:采到了页面、
# 亚马逊明确说这个商品已下架。其余结局(被拦截、解析失败、超时……)也会落一行快照,
# 但字段基本是空的 —— 那是**没读到**,不是无货(设计 §7.2)。补列之前的历史行
# outcome 是空,都是成功采集,按 ok 算(沃尔玛侧 SQL 里的 COALESCE(outcome, 'ok') 同口径)。
# 沃尔玛侧的写法:services/product_ingest.OUTCOME_OK 与 maintenance_intents.classify 里的
# 字面量;不在允许调用清单里,这里另登记一份,tests/test_ebay_admission.py 对表。
SCRAPE_OK = "ok"
SCRAPE_GONE = "not_found"
# 一轮最多看上架表里多少行(相对本轮要上的条数的倍数)。过不了闸的行不占名额,所以要
# 多看一些才凑得够;但也不能为了凑够 `-p limit=10` 把整张表都推去采集一遍。
# 被看的这些行就是本轮推采集刷新的范围,窗口之外的行本轮不碰(没轮到)。
ADMISSION_OVERSAMPLE = 5
# 对账时「eBay 那边没有」要隔这么多秒确认两次才算数。
RECONCILE_CONFIRM_SECONDS = 5
# 一个账号连续这么多条提交结果不明,本轮就停掉它:结果不明的提交占着位、占着 UPC 且
# 不许回收,出口或 eBay 有问题时接着发只会越积越多。本仓自己的运行参数。
# 同步也用它:连续这么多**批**改价改库存整批没成(结果不明或 eBay 报系统错),停掉该账号。
UNKNOWN_STREAK_STOP = 3

# ── 账号开通(设计 §二 ebay_bootstrap_account;2026-12-10 加)─────────────
#
# 每个取值后面注明出处;tests/test_ebay_bootstrap.py 直接读原件核对。
# 接口规范 JSON 对其中几个枚举只写了「refer to eBay API documentation」而没列值,
# 这几个以存档的官方指南页为准(refdata/specs/ebay/guide_*.html)。

# 官方指南 business-policies:"you must opt-in to the SELLING_POLICY_MANAGEMENT
# seller program using the optInToProgram call"。
PROGRAM_SELLING_POLICY = "SELLING_POLICY_MANAGEMENT"
# sell_account 规范 ReturnPolicyRequest.categoryTypes:"must be set to
# ALL_EXCLUDING_MOTORS_VEHICLES for return business policies";三份政策统一用它。
CATEGORY_TYPE_ALL = "ALL_EXCLUDING_MOTORS_VEHICLES"
TIME_UNIT_DAY = "DAY"                 # 规范 ReturnPolicyRequest.returnPeriod:"set unit to DAY"
SHIP_COST_FLAT = "FLAT_RATE"          # 规范 ShippingOption.costType:"FLAT_RATE ... or CALCULATED"
SHIP_OPTION_DOMESTIC = "DOMESTIC"     # 官方指南 ht_shipping-worldwide 的请求示例
RETURN_PAYERS = ("BUYER", "SELLER")   # 规范 returnShippingCostPayer:"either BUYER or SELLER"
POLICY_NAME_MAX = 64                  # 规范各 *PolicyRequest.name:"Max length: 64"
LOCATION_KEY_MAX = 36                 # sell_inventory 规范 merchantLocationKey:"Max length: 36"

# 错误码(各操作的 x-response-codes)。
ERR_ACCOUNT_NOT_FOUND = "20404"       # get*PolicyByName 400:"{fieldName} not found."
ERR_ALREADY_EXISTS = "25803"          # optInToProgram 409 / createInventoryLocation 400:"{fieldName} already exists."
ERR_LOCATION_NOT_FOUND = "25805"      # getInventoryLocation 400:"{fieldName} Not Found."

# 本仓自己起的名字(不是 eBay 的规定)。**政策名就是可重入的凭据**:规范写明同一站点内
# 政策名唯一,开通时先按名字查、查不到才建,所以这三个名字定了就别改 —— 改了会给
# 已开通的账号再建一套。名字只有卖家自己在后台看得到。
POLICY_NAMES = {"payment": "Standard payment", "return": "Standard returns",
                "fulfillment": "Free standard shipping"}
POLICY_KINDS = ("payment", "return", "fulfillment")
LOCATION_KEY = "main"


# ── eBay 上架表(所有者 2026-12-10:上架像沃尔玛那样用飞书表格当入口)──────────
#
# 一张飞书**电子表格**,一行 = 让某个 eBay 账号上某个 ASIN。「店铺」「ASIN」两列由人填,
# 其余列由程序回写。**列按表头名定位**(services/sheet_layout,与沃尔玛上架表同一套):
# 所有者调列顺序、加自己的列都不影响;表头缺了或重复则整轮拒绝读写。
#
# 表只定「上什么」;**上没上、上到哪一步一律以库里的登记簿为准**(catalog.ebay_listings)。
# 程序回写的几列是登记簿的投影,被人改了或清了,下一轮会按库里的写回去。
LISTING_SHEET = Spreadsheet(
    name="eBay 上架表",
    token=os.environ.get("FEISHU_EBAY_SHEET_TOKEN", ""),
    sheet_id=os.environ.get("FEISHU_EBAY_LISTING_SHEET_ID", ""),
    columns=("store", "asin", "sku", "category", "price", "qty", "listed", "listing_id",
             "list_date", "synced_at", "not_listed_reason"),
    headers={
        "store": "店铺",                    # 人填:eBay 账号表里的「账号」
        "asin": "ASIN",                     # 人填
        "sku": "SKU",                       # 以下程序回写
        "category": "eBay类目",
        "price": "eBay价格",                # eBay 最近一次确认收下的价格
        "qty": "eBay数量",                  # eBay 最近一次确认收下的数量(5 = 在售,0 = 缺货)
        "listed": "是否上架",
        "listing_id": "eBay编号",
        "list_date": "上架日期",
        "synced_at": "最近同步时间",        # 上面两个值最近一次被 eBay 确认的时刻(北京时间)
        "not_listed_reason": "未上架理由",
    },
)
# 「是否上架」的取值,与沃尔玛上架表同义:Yes = 已发布;Unknown = 有提交结果不明、
# 等对账(也算已提交,不重复提交);空 = 还没上。
LISTED_YES = "Yes"
LISTED_UNKNOWN = "Unknown"
CN_TZ = ZoneInfo("Asia/Shanghai")          # 北京时间:「上架日期」、采集批次名都按它写

# ── 上架前推采集(所有者 2026-12-11:「需要推采集,像沃尔玛上架那样」)──────────
#
# 做法照沃尔玛上架链:本轮要看的产品里,凡是 12 小时内没采过的(判据与常量都用
# 沃尔玛侧那一份 `amz_source.latest_seen` / `SNAPSHOT_FRESH_HOURS`),先推一个采集
# 批次、插队、等它采完(默认等 20 分钟)、按批摄取,然后才过闸。
# 批次名的前缀与沃尔玛的 `listing_gap_` 分开:采集台账是全项目共用的,各链按前缀
# 圈自己的批次,前缀撞了会互相把对方的批次落定。
SCRAPE_BATCH_PREFIX = "ebay_listing_gap_"
SCRAPE_WAIT_MINUTES = 20           # 与沃尔玛上架 `gap_wait` 的缺省相同
SCRAPE_TIMEOUT_HOURS = 24          # 台账里超过这么久没采完的批次标超时(与审核补采同一档)

# 产品审核通过在库里的写法(catalog.products.audit_status)。沃尔玛侧没有可引用的常量
# (各处 SQL 里直接写的字面量),这里登记一份,tests/test_ebay_admission.py 拿它与
# 候选池 SQL 对表,那边改了写法会变红。
AUDIT_APPROVED = "approved"
# 审核**否决**的写法。同步只在这个值上把在架品清零(设计 E6)。⚠ `pending` 不是否决:
# 沃尔玛侧的摄取在产品慢变字段变了时会把 approved 自动翻回 pending(等重审,见
# services/product_ingest 的 upsert),而眼下的审核调度不覆盖只在 eBay 上架的产品 ——
# 把 pending 也当撤销,亚马逊页面一改字,eBay 上的刊登就会被清零且没人重审。
AUDIT_REJECTED = "rejected"
