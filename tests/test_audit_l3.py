"""L3 语义审核测试(services/audit_l3.py;2026-09-02 B1:换喂官方全文 + 三段化)。

离线:不打网,chat_json 一律 monkeypatch;DB 走 FakeConn 假游标;S4 的断言打在
**真实转录件**(`refdata/policy_pages/en/*.md`)上,不编造夹具 —— 提示词是判定面,
拿假数据钉不出"喂进去的是不是官方原文"。

重点钉住四类东西:
  1. **喂的是什么** —— S4 = 44 篇官方英文全文、按 id 序、无 URL、同轮逐字节稳定;
     S2 = 库序类别 + 两条非政策类别 + none(没有 brand_misuse);
  2. **user 段的形状** —— 上游三层证据、本 PT 准入要求、描述 3000 字符;
     **没有**路由提示行、**没有**恒空的原产国行;
  3. **解析零猜测** —— 政策名对不上枚举 → pending(不降级猜 IP);pass 强制 none;
     品牌翻拒严格 `is True`;
  4. **失败四路 → pending 且不写 llm_cache**。
"""

import re

import pytest

from registry import paths, resources
from services import audit_l3
from services.audit_models import (L1Info, L2Result, Phase0Result, ProductInfo,
                                   RuleHit)
from workflows import policy_sync as _ps

# ---------------------------------------------------------------- 假件

POLICY_ROWS = [
    (1, "Alcohol", "Prohibited:\n- Distillation apparatus\n- Wine kits"),
    (2, "Animals", "Prohibited:\n- Live animals"),
    (3, "Intellectual Property", "Prohibited:\n- Counterfeit goods"),
    (4, "Offensive Content", "Prohibited:\n- Hate symbols"),
]
POLICY_COLS = ["id", "category_en", "full_policy"]
# 库序(ORDER BY category_en 由 PG 给出),故意不是 Python sorted 序
CATEGORY_ROWS = [("Alcohol",), ("Animals",), ("Pet Products",),
                 ("PFAS Chemicals",), ("Intellectual Property",),
                 ("Offensive Content",), ("Children's Products",)]
KNOWN = frozenset(c for (c,) in CATEGORY_ROWS)

# 真实转录件(44 篇官方英文)——S4 接线的断言打在它们上面
_EN_FILES = sorted(paths.policy_pages_dir("en").glob("*.md"))
_OFFICIAL = [_ps.parse_policy_file(f) for f in _EN_FILES]
_OFFICIAL_NAMES = [r["category_en"] for r in _OFFICIAL]


def _official_rows() -> list[dict]:
    """输入:无 → 输出:与 `load_policy_rows` 同形的 44 行(id 按文件序)。"""
    return [{"id": i + 1, "category_en": r["category_en"],
             "full_policy": r["full_policy"]} for i, r in enumerate(_OFFICIAL)]


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = None
        self._rows = []
        self._one = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.conn.sql_log.append(sql)
        if "ORDER BY id" in sql:
            assert "full_policy IS NOT NULL" in sql   # 空壳行不进 S4
            self.description = [(c,) for c in POLICY_COLS]
            self._rows = list(POLICY_ROWS)
        elif "ORDER BY category_en" in sql:
            self.description = [("category_en",)]
            self._rows = list(CATEGORY_ROWS)
        elif sql.startswith("UPDATE catalog.llm_cache"):
            self._one = (self.conn.cache.get(params[0]),) if params[0] in self.conn.cache else None
        elif sql.startswith("INSERT INTO catalog.llm_cache"):
            self.conn.put_log.append(params[0])
        else:                       # 未预期 SQL:测试要炸,不要静默
            raise AssertionError(f"未预期 SQL: {sql}")

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._one


class FakeConn:
    def __init__(self, cache=None):
        self.sql_log = []
        self.put_log = []
        self.cache = cache or {}

    def cursor(self):
        return FakeCursor(self)


def _ctx(**kw):
    from types import SimpleNamespace
    base = dict(known_policies=KNOWN, pt_meta={})
    base.update(kw)
    return SimpleNamespace(**base)


def _product(**kw):
    base = dict(asin="B0TEST0001", title="Nike Air Shoes", brand="Generic",
                bullet_points=["b1", "b2"], long_description="desc",
                amazon_category_path="Toys > Kids")
    base.update(kw)
    return ProductInfo(**base)


def _l1(**kw):
    base = dict(walmart_product_type="Sneakers", pt_confidence="高",
                pt_source="map_direct", walmart_category="Toys")
    base.update(kw)
    return L1Info(**base)


def _l2(hits=None):
    return L2Result(score_final=100, hits=hits or [])


@pytest.fixture(autouse=True)
def _reset_prompt_cache():
    audit_l3.reset_prompt_cache()
    audit_l3.reset_stats()
    yield
    audit_l3.reset_prompt_cache()
    audit_l3.reset_stats()


# ---------------------------------------------------------------- S4:官方全文


def test_S4_喂的是44篇官方英文全文而不是中文人工列():
    """⚠ B1 的核心换喂:S4 = 官方原文,不是六个中文人工列的二手转述。

    44 篇一篇不少(42 类禁售 + 内容族两页),每篇一个 `## 类别名` 标题;
    判据句子要真的在里面(抽三条互不相干的验)。
    """
    rows = _official_rows()
    parts, missing = audit_l3.policy_parts(rows)
    block = audit_l3.format_policy_block(rows)
    assert missing == []                          # 44 篇全有原文
    assert len(_OFFICIAL_NAMES) == 44
    for name in _OFFICIAL_NAMES:
        assert f"## {name}\n" in block, name
    assert len(parts) == 44                       # 篇数按渲染出的段数,不数 "## "
    # ⚠ 官方正文自己带 `## Overview` 之类小标题:数 "\n## " 会得到 251 而不是
    #   44 —— 提示词自称的篇数会瞬间变成一个假数(这条守门就为这个)
    assert block.count("\n## ") > 200
    assert "Distiller/distillation equipment and kits" in block   # 01 Alcohol
    assert "CPC" in block                                         # 08 儿童产品
    assert "## Content standards: Overview" in block              # 43 内容族
    assert "## Product details policy" in block                   # 44 内容族


def test_S4_两条SQL的形状是契约():
    """`ORDER BY id` / `ORDER BY category_en` 都不可省 —— 顺序即前缀缓存命中率;
    `full_policy IS NOT NULL` 是"空壳不进 S4"的第一道闸(第二道在渲染层)。"""
    assert audit_l3.POLICY_ROWS_SQL == (
        "SELECT id, category_en, full_policy "
        "FROM audit.walmart_prohibited_policy "
        "WHERE full_policy IS NOT NULL ORDER BY id")
    assert audit_l3.REASON_CATEGORIES_SQL.endswith("ORDER BY category_en")
    # 中文人工列一列都不读了(B1 换喂:判据以官方英文原文为准)
    for col in ("category_zh", "overall_status", "prohibited_items",
                "zh_seller_risk", "zh_seller_notes"):
        assert col not in audit_l3.POLICY_ROWS_SQL, col


def test_S4_剥掉URL并按id序拼接():
    """喂入版由 policy_feed 渲染:URL 一条不留(对判定零贡献、徒耗 token),
    顺序 = 入参顺序(SQL 是 ORDER BY id)—— 顺序即前缀缓存命中率。"""
    rows = _official_rows()
    parts, _ = audit_l3.policy_parts(rows)
    block = audit_l3.format_policy_block(rows)
    assert "https://" not in block and "http://" not in block
    # 每段的**首行**就是这一篇的类别名(篇内小标题不算)
    assert [p.split("\n", 1)[0] for p in parts] == \
        [f"## {r['category_en']}" for r in rows]
    # 打乱入参 ⇒ 输出跟着乱(证明这里不自作主张排序,顺序由 SQL 保证)
    shuffled = list(reversed(rows))
    assert [p.split("\n", 1)[0] for p in audit_l3.policy_parts(shuffled)[0]] == \
        [f"## {r['category_en']}" for r in shuffled]


def test_S4_同一轮内逐字节稳定():
    """前缀缓存的硬前提:同一批政策行渲染两次必须一模一样(含空行位置)。"""
    rows = _official_rows()
    assert audit_l3.format_policy_block(rows) == audit_l3.format_policy_block(rows)
    cats = [c for (c,) in CATEGORY_ROWS]
    assert audit_l3.build_system_prompt(cats, rows) == \
        audit_l3.build_system_prompt(cats, rows)


def test_S4_没有全文的行整条跳过并记进构建期状态(caplog):
    """空壳标题给 LLM 等于没给,却会让它以为"这一类我看过了"。

    ⚠ **这件事记在构建期状态里,不记在每轮清零的 STATS 里**(2026-09-02 复核):
    提示词一个进程只构造一次,而 `reset_stats()` 每轮开头调 —— 记在 STATS 里
    的净效果是"第一轮报了、后面每一轮都报 0",而缺失一直都在。
    """
    rows = [{"id": 1, "category_en": "Alcohol", "full_policy": "Prohibited: x"},
            {"id": 2, "category_en": "Animals", "full_policy": None},
            {"id": 3, "category_en": "Art", "full_policy": "   \n\n"}]
    with caplog.at_level("WARNING", logger="services.audit_l3"):
        block = audit_l3.format_policy_block(rows)
    assert "## Alcohol" in block
    assert "Animals" not in block and "Art" not in block
    assert len([r for r in caplog.records if "Animals" in r.getMessage()]) == 1
    # 构建才记账(纯渲染函数不写模块状态)
    audit_l3.build_system_prompt(["Alcohol"], rows)
    assert audit_l3.missing_full_text() == ("Animals", "Art")
    # 每轮清零的 STATS **不再**装这件事 —— 换个说法:清零抹不掉它
    audit_l3.reset_stats()
    assert audit_l3.missing_full_text() == ("Animals", "Art")
    assert "policy_no_full_text" not in audit_l3.STATS
    # 连续两次构建报同一份清单(不累加、不漂移)
    audit_l3.build_system_prompt(["Alcohol"], rows)
    assert audit_l3.missing_full_text() == ("Animals", "Art")
    audit_l3.reset_prompt_cache()
    assert audit_l3.missing_full_text() == ()      # 重置连它一起清


def test_system_prompt_并发只构建一次():
    """⚠ `product_audit` 并发 128 起跑,第一批线程会同时看到缓存为空 ——
    不加锁就是每个线程各渲染一遍 44 篇全文,还把缺全文清单反复覆写,
    而且没有任何东西会红。"""
    import threading
    conn = FakeConn()
    out, errs = [], []
    barrier = threading.Barrier(8)

    def _go():
        try:
            barrier.wait()
            out.append(audit_l3.system_prompt(conn))
        except Exception as e:                      # noqa: BLE001
            errs.append(e)

    threads = [threading.Thread(target=_go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errs and len(out) == 8
    assert all(x is out[0] for x in out)            # 同一个对象 = 只建了一次
    # 只查了一次库(类别 + 政策各一条 SQL)
    assert len([q for q in conn.sql_log
                if "walmart_prohibited_policy" in q]) == 2


# ---------------------------------------------------------------- S1/S2/S3


def test_S2_库序_两条非政策类别_none_且没有brand_misuse():
    """枚举 = 政策表库序 + `内部黑名单` / `类目准入` + `none`。

    ⚠ `brand_misuse` 删了(B1):它只在提示词里存在、政策表里没有,品牌误用
    归 `Intellectual Property`(解析层的翻拒规则落地)。多一个假类别 =
    多一处对不上的口径。
    """
    block = audit_l3.format_reason_categories([c for (c,) in CATEGORY_ROWS])
    lines = block.split("\n")
    assert lines == [f"  - {c}" for (c,) in CATEGORY_ROWS] + \
        ["  - 内部黑名单", "  - 类目准入", "  - none"]
    assert lines != sorted(lines)                  # 库序不被 Python sorted 覆盖
    assert "brand_misuse" not in block
    assert list(resources.AUDIT_NONPOLICY_CATEGORIES) == ["内部黑名单", "类目准入"]


def test_篇数占位符按实时渲染篇数填而不是政策表行数():
    """提示词自称的篇数 = **S4 真正渲染出来的**篇数。

    写死或按行数算都会撒谎:没有全文的行不进 S4,说 44 篇却只给 42 篇,
    LLM 会拿那个数当"我应该看到多少篇"的锚。
    """
    assert audit_l3._COUNT_SLOT == "{N}"
    cats = [c for (c,) in CATEGORY_ROWS]
    rows = [dict(zip(POLICY_COLS, r)) for r in POLICY_ROWS]
    p = audit_l3.build_system_prompt(cats, rows)
    assert "{N}" not in p
    assert p.count(f"{len(rows)} 篇沃尔玛政策全文"
                   "(Prohibited Products Policy 各类别 + 内容标准两页)") == 2
    # 少一篇全文 ⇒ 两处数字一起跟着走
    rows2 = rows + [{"id": 9, "category_en": "Art", "full_policy": None}]
    p2 = audit_l3.build_system_prompt(cats, rows2)
    assert f"{len(rows)} 篇沃尔玛政策全文" in p2       # 仍是 4,不是 5
    assert "  - Art" not in p2                        # S2 也没多一条(它读的是 cats)


def test_S1_把B1定稿的要点都写进去了():
    """⚠ 提示词是判定面:少一句话不会报错,只会让判定悄悄漂。

    这条钉的是 §3.1 逐条定稿的**指令要点**,不是措辞:判据只认末尾原文 /
    policy 逐字抄 / detail 引原文片段且 ≤120 字 / 提到 ≠ 卖的就是 /
    准入要求先判"这个产品要不要" / 严格 JSON。
    """
    s1 = audit_l3._S1
    for must in ("训练记忆里的沃尔玛政策**一律作废**",
                 "**逐字抄**下面「候选类别」清单里的一项",
                 "≤120 字",
                 "**引用触发判定的原文片段**",
                 "**提到 ≠ 卖的就是它**",
                 "先判**这个具体产品**要不要这张证",
                 "`类目准入`",
                 "只输出严格 JSON"):
        assert must in s1, must
    # 输出示例里是新五键,旧键一个都不许留
    for key in ('"verdict"', '"policy"', '"detail"', '"brand_verdicts"',
                '"confidence"'):
        assert key in s1, key
    for gone in ("reason_category", "reason_text", "blacklist_brand_verdict",
                 "llm_confidence", "signals", "brand_misuse"):
        assert gone not in s1, gone


def test_S1_人工验收回改的三件事都在():
    """⚠ 这三条是 2026-09-03 所有者**人工看 8 个产品**给出判断后回改的
    (验收集 `docs/audit_step3_spec.md` §八),掉一条就退回那天的错判:

    ① **本体**:带 USB 口的柜子被当成整机电器拒掉 → 政策只判"这件商品本身
       是什么",部件/兼容/场景都不算;反过来"面向儿童"是本体的一部分;
    ② **第三类命中(附条件允许)**:官方的「Allowed with restriction」那一列
       本卖家一概满足不了 —— 少了这一类,要证书/预审批的产品会被判 pass;
    ③ **evidence 与 is_real_brand 自洽**:evidence 写"暗示兼容性"却标 true,
       整件商品会被翻成知产侵权。
    同时钉住两条护栏,它们是 B1 定稿的底线,不许被 C 类吃掉。
    """
    s1 = audit_l3._S1
    for must in (
            # ① 本体
            "# 先定",
            "**带某个部件 ≠ 是那类设备;提到某个东西 ≠ 是那个东西",
            "面向谁做的,就是本体的一部分",
            # ② 第三类命中
            "# 判定的五类命中",             # 2026-12-22 加 D、E 后由三变五
            "## C. 附条件允许",
            "Allowed with restriction",
            "must be certified",
            # ③ 品牌自洽
            "`evidence` 与 `is_real_brand` 必须自洽",
            # 护栏:拿不准不拒 / 不连坐(B1 定稿的底线,C 类不许吃掉)
            "拿不准不拒",
            "按类目名连坐整类"):
        assert must in s1, must
    # 旧标题不许残留(留着就是自相矛盾的两套说法)
    assert "# 判定的两类命中" not in s1 and "# 判定的三类命中" not in s1


def test_S1_命中的是词不是品牌_这一问排在最前():
    """⚠ `c.2026-09-03.5` 修的是实测底线不达标(正例误伤 4.0% > 旧链 2.8%)。

    逐条看全是品牌翻拒,而且多数是**别人名字里碰巧含那个词**:
    `smith` 命中的其实是 `Bob Smith Industries`、`southern`/`serene`/`Essex`
    同款。所有者原话:「这样子的词在标题里应该可以看出来它到底是品牌还是不是
    品牌」—— 所以判据是"词 → 完整品牌名 → 是不是同一个牌子",而且必须排在
    原有两问**之前**(先认出品牌名,才谈得上它是用在别人身上还是自己身上)。
    """
    s1 = audit_l3._S1
    for must in ("上游给你的是一个「词」,不是一个「品牌」",
                 "属于哪个完整的品牌名",
                 "是不是同一个牌子",
                 "Bob Smith Industries",
                 "不是同一个牌子,就一个字都不要写进输出"):
        assert must in s1, must
    # 顺序:这一问在"用在别人身上/当成自己的名字"之前
    assert s1.index("属于哪个完整的品牌名") < s1.index("**用在别人身上**")
    # 本体那一节仍排在整个品牌段之前(`.4` 定的顺序不许被这次改动挤掉)
    assert s1.index("# 先定") < s1.index("# 品牌证据怎么判")


def test_证据行优先渲染上下文_老行退回matched_phrase():
    """证据行是 L3 唯一看得到原文的地方:只给命中的那个词等于没给判据。
    ⚠ 库里存量命中行没有 `context` 键 —— 退回 `matched_phrase`,不许炸。"""
    hit = RuleHit(stage="L0", rule_code="phase0_brand_mention", penalty=0,
                  detail={"matches": [
                      {"brand": "smith", "matched_phrase": "Smith",
                       "context": "Bob Smith Industries BSI-151H"}],
                      "count": 1})
    txt, brands = audit_l3.summarize_evidence(
        Phase0Result(blocked=False, hits=[hit]), None, _l2())
    assert "smith(原文:Bob Smith Industries BSI-151H)" in txt
    assert brands == ["smith"]          # 待判清单仍是裸词,输出契约不变
    old = RuleHit(stage="L0", rule_code="phase0_brand_mention", penalty=0,
                  detail={"matches": [{"brand": "dyson",
                                       "matched_phrase": "Dyson V6"}],
                          "count": 1})
    txt2, _ = audit_l3.summarize_evidence(
        Phase0Result(blocked=False, hits=[old]), None, _l2())
    assert "dyson(原文:Dyson V6)" in txt2


def test_S1_输出五段_本体与政策原句进输出_品牌只列真的():
    """⚠ 2026-09-03 所有者要求「输出有明细方便我们排查问题」:

    ① `product_is`(本体)—— **pass 也要填**:误放行是靠"它把本体认成了什么"
       才看得出来的,pass 不落 hit,不打出来就永远查不到;
    ② `policy_quote`(政策原句逐字)—— 类别对了不等于条款对了,抄不出原句就是
       手里没条款;
    ③ `brand_verdicts` **只列判成真品牌的那几个**(false 的一个都不写)——
       所有者原话:"其他假品牌无需输出"。
    """
    s1 = audit_l3._S1
    for must in ("# 输出的五段",
                 "`product_is`",
                 "**pass 也要填**",
                 "`policy_quote`",
                 "**触发判定的那一句政策原文逐字抄回来**",
                 "**只列你判定为真品牌的那几个**",
                 "一个真品牌都没有 → 给 `[]`"):
        assert must in s1, must


def test_S1_品牌位这一维_只输出真品牌不等于不逐个判():
    """⚠ 这条钉的是 `c.2026-09-03.2` 亲手做出来的一次回归(验收跑实测):

    所有者要的是「假品牌无需**输出**」,`.2` 顺手写成了「无需逐个**判**」
    (`逐个给判定` → `逐个在心里过一遍`),判定动作一松,模型整段跳过 ——
    `B0GYNRCZ9F` 的 `abba` 在 `.1` 还翻拒,到 `.2` 就 pass 了。
    而当时列的三条真品牌信号(型号 / 100% Authentic / 自称授权)**都不覆盖
    最常见的那一种**:品牌名直接当自己的商品名写在标题开头。

    所以这里钉三样:逐词判不许省、品牌位这一维在、两个方向的错都点名。
    """
    s1 = audit_l3._S1
    for must in ("**顺序是死的:先定本体,再判品牌。**",     # 所有者 2026-09-03 提的顺序
                 "它是不是「这件商品本身」的牌子",
                 "**一个都不许跳过**",
                 "**用在别人身上**",
                 "**当成自己的名字**",
                 "**品牌位**",
                 "**判 false 只有一种情形**",
                 "**两个方向都会错,别只防一边**"):
        assert must in s1, must
    # `.2` 那句只防一边的话不许回来(它是回归的助推)
    assert "而真正的问题反而没人看见" not in s1
    # ⚠ 顺序本身是判据的一部分:本体那一节必须排在品牌那一节**前面**
    #   (`iPad` 被判成收纳柜的真品牌,就是因为没先把本体定下来)
    assert s1.index("# 先定") < s1.index("# 品牌证据怎么判")
    # JSON 模板里五个键齐,且品牌例子已经是"只出真的"(不再有 true|false)
    for key in ('"product_is"', '"policy_quote"'):
        assert key in s1, key
    assert "true|false" not in s1
    assert "# 输出的三段" not in s1


def test_system_prompt_四段顺序与进程内只查一次库():
    conn = FakeConn()
    p = audit_l3.system_prompt(conn)
    i1 = p.index("你是沃尔玛 Marketplace 合规审核 AI")
    i2 = p.index("  - Alcohol\n")
    i3 = p.index("\n# 4 篇沃尔玛政策全文")          # S3 分隔段的标题行
    i4 = p.index("## Alcohol\n\nProhibited:")
    assert i1 < i2 < i3 < i4

    # 进程级缓存:第二次调用一条 SQL 都不再发(两条 = 类别 + 政策各一次)
    assert audit_l3.system_prompt(conn) is p
    assert len([s for s in conn.sql_log if "walmart_prohibited_policy" in s]) == 2


def test_路由提示整体删除():
    """§3.7:两张手工「类目 → 政策」映射表连同 hint 行一起退役 ——
    换全文后 LLM 面前有全部政策,提示只会把注意力锁在 ≤5 篇上。
    这条守门防的是"有人照着旧文档把它写回来"。"""
    for gone in ("route_policy_hints", "_CATEGORY_ROUTES", "_PT_KEYWORD_ROUTES",
                 "_ALWAYS_INCLUDE", "ROUTE_MAX_POLICIES",
                 "unresolved_route_names", "summarize_l2_for_l3",
                 "format_full_policy_block", "valid_reason_categories"):
        assert not hasattr(audit_l3, gone), gone
    assert "route_unresolved" not in audit_l3.STATS


# ---------------------------------------------------------------- 上游证据通道


def _r4_hit(n=12, code="title_desc_blacklist"):
    return RuleHit(stage="L2", rule_code=code, penalty=0,
                   detail={"matches": [{"brand": f"nike{i}",
                                        "matched_phrase": f"Nike{i}"}
                                       for i in range(n)], "count": n})


def test_证据通道_跨三层且按rule_code渲染():
    """⚠ B1 的通道泛化:读 L0/L1/L2 三层的软 hit,按 rule_code 查渲染表 ——
    与它出自哪一层无关(C 批把品牌扫描迁进 L0 时不用再改这里)。

    ⚠ **L0 的软证据在 `evidence` 槽里**(C 批双输出),不在 `hits`:通道每层
    读两个槽 —— 只读 `hits` 的话品牌命中一条都送不到 L3,而提示词照样漂亮。
    """
    p0 = Phase0Result(blocked=False, evidence=[
        _r4_hit(2, code="phase0_brand_mention")])
    l1 = L1Info(hits=[RuleHit(stage="L1", rule_code="some_new_soft_rule",
                              penalty=0, detail={"reason": "将来某条软规则"})])
    l2 = _l2([RuleHit(stage="L2", rule_code="walmart_strict_sensitive",
                      penalty=0,
                      detail={"subtypes": ["adult"], "matched_phrases": ["sexy"]})])
    txt, brands = audit_l3.summarize_evidence(p0, l1, l2)
    lines = txt.split("\n")
    assert lines[0].startswith("* 文案提到黑名单品牌(共2个, 前10): nike0")
    assert lines[1] == "* some_new_soft_rule: reason=将来某条软规则"   # 未登记也不丢
    assert lines[2] == "* 敏感/严格合规(R8, adult): sexy"
    assert brands == ["nike0", "nike1"]
    # 三层都空 ⇒ 明说没有证据(别让 LLM 以为这一段丢了)
    assert audit_l3.summarize_evidence() == ("(上游无证据)", [])


def test_证据通道_L0双输出端到端_软证据真的送到了():
    """⚠ 端到端接线钉子(2026-09-03 C 批):`audit_phase0.check` 产出的软证据
    要**真的**出现在 L3 的 user 段里。

    这条用真规则跑一遍(不手搓 hit):品牌文案扫描的命中落在
    `Phase0Result.evidence`,通道读它、渲染成一行、品牌词进「待评估的品牌/
    商标词」段。漏接的表现不是报错,是提示词里那两段变成"(上游无证据)"——
    R7/R8 曾经整整两个月一个字都没进提示词,就是这么发生的。
    """
    from types import SimpleNamespace

    import ahocorasick

    from services import audit_phase0
    from services.audit_models import ProductInfo

    ac = ahocorasick.Automaton()
    ac.add_word("ninja foodi", "ninja foodi")
    ac.make_automaton()
    ctx = SimpleNamespace(phase0_sellers=frozenset(), phase0_asins=frozenset(),
                          brand_blacklist={}, brand_mention_automaton=ac)
    p0 = audit_phase0.check(
        ProductInfo(asin="B0EV", title="Ninja Foodi 兼容配件"), ctx)
    assert p0.blocked is False and p0.hits == []          # 软证据不终止
    assert [h.rule_code for h in p0.evidence] == ["phase0_brand_mention"]

    txt, brands = audit_l3.summarize_evidence(p0, None, None)
    assert txt.startswith("* 文案提到黑名单品牌(共1个, 前10): ninja foodi")
    assert brands == ["ninja foodi"]
    out = audit_l3.build_user_prompt(_product(title="Ninja Foodi 兼容配件"),
                                     _l1(), _l2(), phase0=p0)
    assert "文案提到黑名单品牌" in out
    assert "ninja foodi" in out.split("# 待评估的品牌/商标词")[1]


def test_证据通道_过程留痕不当证据():
    """⚠ `pt_dict_fallback`(类目靠字典回落)与 `unmapped_amazon_path`
    (映射表曾标注无对应 PT)记的是**我们自己链路里发生了什么**,与产品违不
    违规无关。送进去只会诱导 LLM 拿"内部没把类目定准"当拒绝理由。

    判据唯一出处 = `audit_reason.NOT_A_REASON`(人话渲染那边用的是同一张表),
    别在证据通道里另列一份。
    """
    from services import audit_reason
    assert {"pt_dict_fallback", "unmapped_amazon_path"} <= audit_reason.NOT_A_REASON
    l1 = L1Info(hits=[
        RuleHit(stage="L1", rule_code="pt_dict_fallback", penalty=0,
                detail={"reason": "LLM 输出 PT 不在字典, 回落候选首条"}),
        RuleHit(stage="L1", rule_code="unmapped_amazon_path", penalty=0,
                detail={"reason": "映射表曾标注 '无对应Walmart PT'"})])
    assert audit_l3.summarize_evidence(None, l1, None) == ("(上游无证据)", [])
    # 还在的那条软证据照旧出行(不是把 L1 整层丢掉)
    l1.hits.append(RuleHit(stage="L1", rule_code="future_soft_rule", penalty=0,
                           detail={"note": "x"}))
    txt, _ = audit_l3.summarize_evidence(None, l1, None)
    assert txt == "* future_soft_rule: note=x"


def test_证据通道_cert四个键都没有时不打字面量None():
    """`{what}` 直接插 None 的话,提示词里会出现「类目需证书(…): None」——
    LLM 会拿它当"要求就是 None"这条事实读。"""
    hit = RuleHit(stage="L2", rule_code="cat_requires_cert_hard", penalty=0,
                  detail={"walmart_pt": "Widgets"})      # 四个键一个都没有
    txt, _ = audit_l3.summarize_evidence(None, None, _l2([hit]))
    assert txt == "* 类目需证书(cat_requires_cert_hard): (无要求文本)"
    assert "None" not in txt


def test_证据通道_只收软hit_硬拒不进():
    """扣了分的是硬拒 —— 那种产品根本进不了 L3,出现在证据里就是接线错了。"""
    l2 = _l2([RuleHit(stage="L2", rule_code="cat_access_blocked", penalty=-100,
                      detail={"category": "类目准入"}),
              RuleHit(stage="L2", rule_code="content_promotional", penalty=0,
                      detail={"strong_phrases": ["best seller"],
                              "allcaps_runs": [], "soft_only": False})])
    txt, _ = audit_l3.summarize_evidence(None, None, l2)
    assert txt == "* 促销宣称(R7, 含无据宣称/全大写滥用): best seller"


def test_证据通道_R4前10去重保序_R5小写():
    l2 = _l2([_r4_hit(),
              RuleHit(stage="L2", rule_code="trademark_live", penalty=0,
                      detail={"matched_marks": ["ACME", "acme", "ZETA"]})])
    txt, brands = audit_l3.summarize_evidence(None, None, l2)
    assert "共12个, 前10" in txt and "nike0(原文:Nike0)" in txt
    assert "nike10" not in txt                      # matches[:10]
    assert "* USPTO LIVE 商标(R5, 前10): ACME, acme, ZETA" in txt
    assert brands == [f"nike{i}" for i in range(10)]  # 品牌总数也截 10


def test_证据通道_cert分支取真实键名():
    """键名照**规则真实写进 detail 的那些**取(meta_requirements /
    hard_cert_fields / soft_cert_fields);取 `requirements` 那个键三种 cert
    hit 里一个都没有,前两档会永远退化成一句固定套话。"""
    small = RuleHit(stage="L2", rule_code="cat_requires_cert_small_part",
                    penalty=0, detail={"hard_cert_fields": ["UL"], "note": "n"})
    soft_meta = RuleHit(stage="L2", rule_code="cat_requires_cert_soft", penalty=0,
                        detail={"meta_requirements": "ASTM F963 测试报告",
                                "note": "软合规"})
    txt, _ = audit_l3.summarize_evidence(None, None, _l2([small, soft_meta]))
    lines = txt.split("\n")
    assert lines[0] == "* 类目需证书(cat_requires_cert_small_part): ['UL']"
    assert lines[1] == "* 类目需证书(cat_requires_cert_soft): ASTM F963 测试报告"


# ---------------------------------------------------------------- user prompt


def test_user_prompt_截断_bullets10_desc3000_notes200():
    p = _product(bullet_points=[f"b{i}" for i in range(14)],
                 long_description=" " + "x" * 3200)
    out = audit_l3.build_user_prompt(p, _l1(), _l2(), pt_notes="N" * 250)
    assert "  - b9\n" in out and "  - b10" not in out       # MAX_BULLETS=10
    assert "x" * 3000 + "...(已截断)" in out and "x" * 3001 not in out
    assert "飞书人工标注 (pt_meta.notes): " + "N" * 200 + "\n" in out
    assert "N" * 201 not in out
    assert (audit_l3.MAX_DESC_CHARS, audit_l3.MAX_BULLETS) == (3000, 10)


def test_user_prompt_删了原产国与路由提示_段名改上游证据():
    """恒空的原产国字段会诱导 LLM 把"原产国未知"当证据;路由行已退役。"""
    out = audit_l3.build_user_prompt(_product(), _l1(), _l2())
    assert out.startswith("# 产品信息\n")
    assert "原产国" not in out
    assert "政策路由提示" not in out
    assert "# L2 规则引擎命中" not in out
    assert "# 上游证据" in out
    assert "(上游无证据)" in out
    assert "  (上游无品牌命中, 跳过品牌真伪判定)" in out


def test_user_prompt_带本PT准入要求_截500_没有就整段不出():
    """R3 硬拒的替身(§3.2):类目要什么证是事实,这个产品要不要是判断。"""
    out = audit_l3.build_user_prompt(_product(), _l1(), _l2(),
                                     pt_requirements="CPC 证书 " + "R" * 600)
    assert "\n# 本 PT 的沃尔玛准入要求\n\nCPC 证书 " + "R" * 493 + "\n" in out
    assert "R" * 494 not in out
    assert audit_l3.MAX_REQ_CHARS == 500
    assert "本 PT 的沃尔玛准入要求" not in audit_l3.build_user_prompt(
        _product(), _l1(), _l2(), pt_requirements="")


def test_user_prompt_空态():
    out = audit_l3.build_user_prompt(
        _product(bullet_points=[], long_description="", brand=""),
        _l1(walmart_product_type=None, pt_confidence=None, pt_source=None,
            walmart_category=None), _l2())
    assert "五点描述:\n  (无)\n" in out
    assert "长描述:\n(空)\n" in out
    assert "品牌字段(商家填报): (空)" in out
    assert "沃尔玛 PT: (空) (置信 None, 源 None)" in out


# ---------------------------------------------------------------- 解析


ALLOWED = audit_l3.policy_enum(KNOWN)


def test_枚举是全集加两条非政策类别_none不在里面():
    assert "Children's Products" in ALLOWED and "Intellectual Property" in ALLOWED
    assert "内部黑名单" in ALLOWED and "类目准入" in ALLOWED
    assert "none" not in ALLOWED and "brand_misuse" not in ALLOWED


def test_解析_pass强制none且无hit():
    r = audit_l3.parse_l3_reply({"verdict": "PASS ", "policy": "Alcohol",
                                 "detail": "x", "confidence": "HIGH"}, ALLOWED)
    assert (r.verdict, r.policy, r.confidence) == ("pass", "none", "high")
    assert r.hits == []


def test_解析_reject产一条hit_七键定序_带提示词版本():
    r = audit_l3.parse_l3_reply(
        {"verdict": "reject", "policy": "children's products",
         "detail": "标题写 for kids 3+,儿童产品政策要求 CPC",
         "confidence": "bogus",
         "product_is": "面向儿童的户外野餐桌(儿童家具)",
         "policy_quote": "All children's products must have a CPC.",
         "brand_verdicts": [{"brand": "nike", "is_real_brand": False}]},
        ALLOWED)
    assert r.verdict == "reject"
    assert r.policy == "Children's Products"        # 回**表内原拼写**
    assert r.confidence == "medium"                 # 非法置信度归一
    assert r.product_is == "面向儿童的户外野餐桌(儿童家具)"
    assert r.policy_quote == "All children's products must have a CPC."
    (hit,) = r.hits
    assert (hit.stage, hit.rule_code, hit.penalty) == \
        ("L3", "llm_children_s_products", 0)
    # 排查面两键接在**末尾**:老行少两键,新行多两键,读的人一眼分得清
    assert list(hit.detail) == ["policy", "detail", "confidence",
                                "brand_verdicts", "prompt_version",
                                "product_is", "policy_quote"]
    assert hit.detail["prompt_version"] == resources.AUDIT_RULES_VERSION
    assert hit.detail["product_is"] == "面向儿童的户外野餐桌(儿童家具)"
    assert hit.detail["policy_quote"] == "All children's products must have a CPC."


def test_解析_排查面两键取不到就是None_绝不因此改判():
    """⚠ 老 `llm_cache` 里没有这两个键(2026-09-03 之前写的行):缺排查信息
    不是坏 JSON —— 命中老缓存时必须照旧解析出结论,不许降级 pending。"""
    r = audit_l3.parse_l3_reply(
        {"verdict": "reject", "policy": "children's products", "detail": "x"},
        ALLOWED)
    assert r.verdict == "reject" and r.policy == "Children's Products"
    assert r.product_is is None and r.policy_quote is None
    (hit,) = r.hits
    assert hit.detail["product_is"] is None
    assert hit.detail["policy_quote"] is None
    # pass 也一样:本体是排查面,取不到不影响放行
    r2 = audit_l3.parse_l3_reply({"verdict": "pass", "policy": "none"}, ALLOWED)
    assert r2.verdict == "pass" and r2.product_is is None


def test_解析_pass也带本体_排查误放行靠它():
    """pass **不落 hit**,本体在库里没有落点 —— 但结果对象要带着它,
    `judge_l3` 才打得出那行 INFO(误放行是看"本体认成了什么"才看得出来的)。"""
    r = audit_l3.parse_l3_reply(
        {"verdict": "pass", "policy": "none",
         "product_is": "带 USB 口与插座的实木收纳柜(家具)",
         "policy_quote": ""},
        ALLOWED)
    assert r.verdict == "pass" and r.policy == "none"
    assert r.product_is == "带 USB 口与插座的实木收纳柜(家具)"
    assert r.policy_quote is None          # pass 要求留空 → 归一成 None
    assert r.hits == []


def test_解析_政策名对不上枚举一律pending_不猜(caplog):
    """⚠ B1 删掉的降级:旧版把认不出的类别猜成 `intellectual property`。

    猜出来的类别会一路落库、进飞书 G 列、进申诉口径,而没有任何东西会红。
    现在:pending + `llm_bad_policy` 计数(成批出现 = 提示词/政策表出了问题)。
    """
    with caplog.at_level("WARNING", logger="services.audit_l3"):
        for policy in ("怪东西", "none", "", "brand_misuse"):
            r = audit_l3.parse_l3_reply({"verdict": "reject", "policy": policy,
                                         "detail": "x"}, ALLOWED)
            assert r.verdict == "pending", policy
            assert r.policy == "none" and r.confidence == "low"
            (hit,) = r.hits
            assert hit.rule_code == "llm_bad_policy" and hit.penalty == 0
            assert hit.detail["detail"] == "x"      # 原话留档,便于复盘
    assert audit_l3.STATS["llm_bad_policy"] == 4
    assert "intellectual property" not in \
        audit_l3.parse_l3_reply({"verdict": "reject", "policy": "怪东西"},
                                ALLOWED).policy


def test_解析_政策名容错到表内拼写_两条非政策类别也认():
    """大小写/词形靠 policy_names.resolve(仓内唯一一份归一化),不在这儿再写一份。"""
    for given, want in (("ALCOHOL", "Alcohol"),
                        ("  Offensive Content  ", "Offensive Content"),
                        ("childrens products", "Children's Products"),
                        ("类目准入", "类目准入"),
                        ("内部黑名单", "内部黑名单")):
        r = audit_l3.parse_l3_reply({"verdict": "reject", "policy": given},
                                    ALLOWED)
        assert (r.verdict, r.policy) == ("reject", want), given


def test_解析_detail截断500():
    r = audit_l3.parse_l3_reply({"verdict": "reject", "policy": "Alcohol",
                                 "detail": " " + "字" * 700}, ALLOWED)
    assert len(r.detail) == 500
    r2 = audit_l3.parse_l3_reply({"verdict": "reject", "policy": "Alcohol",
                                  "detail": "   "}, ALLOWED)
    assert r2.detail is None


def test_解析_is_real_brand强制翻拒_严格is_True():
    """确定性后处理:LLM 自述 pass 也翻 reject;字符串 'true' 不算(照迁口径)。"""
    r = audit_l3.parse_l3_reply(
        {"verdict": "pass", "policy": "none",
         "brand_verdicts": [{"brand": "top", "is_real_brand": False},
                            {"brand": "Dyson", "is_real_brand": True}]},
        ALLOWED)
    assert r.verdict == "reject"
    assert r.policy == "Intellectual Property" == resources.AUDIT_IP_POLICY
    assert r.detail == "未授权引用品牌名 Dyson"
    assert r.hits[0].rule_code == "llm_intellectual_property"
    for v in ("true", 1, "True"):
        r2 = audit_l3.parse_l3_reply(
            {"verdict": "pass", "policy": "none",
             "brand_verdicts": [{"brand": "x", "is_real_brand": v}]}, ALLOWED)
        assert r2.verdict == "pass", v
    r3 = audit_l3.parse_l3_reply({"verdict": "pass", "brand_verdicts": "nope"},
                                 ALLOWED)
    assert r3.brand_verdicts == [] and r3.verdict == "pass"


def test_解析_品牌翻拒不回头解析枚举():
    """⚠ 翻拒是**确定性后处理**,不是 LLM 的答案:再对一次枚举的话,枚举取
    不到(政策表读空 / 离线路径)就会把"确认是真品牌"降级成 pending,
    而合同写的是 reject + Intellectual Property。"""
    raw = {"verdict": "pass", "policy": "none",
           "brand_verdicts": [{"brand": "Dyson", "is_real_brand": True}]}
    for allowed in (audit_l3.policy_enum(frozenset()), frozenset(), ALLOWED):
        r = audit_l3.parse_l3_reply(raw, allowed)
        assert r.verdict == "reject", allowed
        assert r.policy == resources.AUDIT_IP_POLICY
        assert r.detail == "未授权引用品牌名 Dyson"
        (hit,) = r.hits
        assert hit.rule_code == "llm_intellectual_property"
        assert list(hit.detail) == ["policy", "detail", "confidence",
                                    "brand_verdicts", "prompt_version",
                                    "product_is", "policy_quote"]


@pytest.mark.parametrize("raw", [["not", "a", "dict"], "plain string", 42,
                                 None, ("t",)])
def test_解析_非dict输入按坏JSON处置(raw):
    """⚠ 可达路径,不是防御性编程:`llm_cache` 里躺着一行坏值(历史脏数据 /
    手工改过的 JSON)时,`cached` 拿回来的就可能是 list/str —— 旧写法在
    `raw.get(...)` 上抛 AttributeError,把"一行坏缓存"变成整轮崩。"""
    r = audit_l3.parse_l3_reply(raw, ALLOWED)
    assert r.verdict == "pending" and r.policy == "none"
    (hit,) = r.hits
    assert hit.rule_code == "llm_bad_json"
    assert r.raw == {}                       # 非 dict 不往下游传


def test_解析_非法verdict与坏JSON全部pending():
    for raw in ({}, {"_raw": "not json"}, {"verdict": "unknown"},
                {"verdict": "pending"}):
        r = audit_l3.parse_l3_reply(raw, ALLOWED)
        assert r.verdict == "pending", raw
        assert r.policy == "none" and r.confidence == "low"
        (hit,) = r.hits
        assert hit.rule_code == "llm_bad_json" and hit.penalty == 0
    assert len(audit_l3.parse_l3_reply({"_raw": "x" * 999}, ALLOWED)
               .hits[0].detail["raw"]) == 300


# ---------------------------------------------------------------- 入口


def _patch_llm(monkeypatch, reply=None, exc=None, calls=None):
    def fake(messages, *, temperature, max_tokens, purpose):
        if calls is not None:
            calls.append({"messages": messages, "temperature": temperature,
                          "max_tokens": max_tokens, "purpose": purpose})
        if exc is not None:
            raise exc
        return reply
    monkeypatch.setattr(audit_l3._llm_api, "chat_json", fake)
    return calls


def test_judge_调用参数与两产品system一致(monkeypatch):
    calls = _patch_llm(monkeypatch, reply={"verdict": "pass"}, calls=[])
    conn = FakeConn()
    ctx = _ctx(pt_meta={"Sneakers": {"notes": "⚠️T&S抽查48h内",
                                     "requirements": "CPC + ASTM F963"}})
    r1 = audit_l3.judge_l3(_product(), _l1(), _l2(), ctx, conn)
    r2 = audit_l3.judge_l3(_product(asin="B0OTHER", title="Baby Bib"),
                           _l1(walmart_category="Baby"), _l2(), ctx, conn)
    assert r1.verdict == "pass" and r2.verdict == "pass"
    assert [c["temperature"] for c in calls] == [0.1, 0.1]
    assert [c["max_tokens"] for c in calls] == [1500, 1500]
    assert [c["purpose"] for c in calls] == ["audit_l3", "audit_l3"]
    assert [m["role"] for m in calls[0]["messages"]] == ["system", "user"]
    # 前缀缓存生死线:两个产品的 system 段逐字节相同,user 段不同
    assert calls[0]["messages"][0] == calls[1]["messages"][0]
    assert calls[0]["messages"][1] != calls[1]["messages"][1]
    user0 = calls[0]["messages"][1]["content"]
    assert "飞书人工标注 (pt_meta.notes): ⚠️T&S抽查48h内" in user0
    # 本 PT 的准入要求从 ctx.pt_meta 带进来(judge 不查库)
    assert "# 本 PT 的沃尔玛准入要求\n\nCPC + ASTM F963" in user0


def test_judge_把L0证据也送进user段(monkeypatch):
    """接线钉子:phase0 的软 hit 必须到得了提示词(C 批品牌扫描迁 L0 的前提)。"""
    calls = _patch_llm(monkeypatch, reply={"verdict": "pass"}, calls=[])
    p0 = Phase0Result(blocked=False, hits=[
        RuleHit(stage="L0", rule_code="phase0_brand_mention", penalty=0,
                detail={"matches": [{"brand": "dyson",
                                     "matched_phrase": "Dyson V6"}],
                        "count": 1})])
    audit_l3.judge_l3(_product(), _l1(), _l2(), _ctx(), FakeConn(), phase0=p0)
    user = calls[0]["messages"][1]["content"]
    assert "* 文案提到黑名单品牌(共1个, 前10): dyson(原文:Dyson V6)" in user
    assert "\n  - dyson\n" in user          # 品牌词清单出自同一通道


def test_judge_每个产品打一行排查日志_pass也打(caplog, monkeypatch):
    """⚠ pass **不落 hit**:本体与政策原句在库里没有落点,只有这一行日志。

    所有者 2026-09-03 要的"明细"落在这里(屏幕 + logs/<workflow>.log,dry-run
    也照打);品牌只打真品牌那几个词。
    """
    _patch_llm(monkeypatch, reply={
        "verdict": "pass", "policy": "none",
        "product_is": "带 USB 口与插座的实木收纳柜(家具)",
        "brand_verdicts": [{"brand": "Dyson", "is_real_brand": False}]})
    with caplog.at_level("INFO", logger="services.audit_l3"):
        r = audit_l3.judge_l3(_product(), _l1(), _l2(), _ctx(), FakeConn())
    assert r.verdict == "pass"
    line = [m for m in caplog.messages if m.startswith("L3 ")][-1]
    assert "带 USB 口与插座的实木收纳柜(家具)" in line
    assert "真品牌=无" in line               # is_real_brand=false 的不进这一行
    assert "Dyson" not in line


def test_judge_命中缓存不调LLM(monkeypatch):
    calls = _patch_llm(monkeypatch, reply={"verdict": "pass"}, calls=[])
    conn = FakeConn()
    ctx = _ctx()
    audit_l3.judge_l3(_product(), _l1(), _l2(), ctx, conn)
    assert len(calls) == 1 and len(conn.put_log) == 1
    conn2 = FakeConn(cache={conn.put_log[0]: {"verdict": "reject",
                                              "policy": "Alcohol"}})
    r = audit_l3.judge_l3(_product(), _l1(), _l2(), ctx, conn2)
    assert len(calls) == 1                      # 未再调 LLM
    assert r.verdict == "reject" and r.policy == "Alcohol"
    assert conn2.put_log == []                  # 命中不重复写


@pytest.mark.parametrize("exc,rule_code", [
    (RuntimeError("LLM 调用连续 3 次失败:timeout"), "llm_chain_exhausted"),
    (ValueError("LLM 请求被拒 HTTP 400"), "llm_error"),
])
def test_judge_失败_pending_且不写缓存(monkeypatch, exc, rule_code):
    _patch_llm(monkeypatch, exc=exc)
    conn = FakeConn()
    r = audit_l3.judge_l3(_product(), _l1(), _l2(), _ctx(), conn)
    assert r.verdict == "pending" and r.confidence == "low"
    (hit,) = r.hits
    assert (hit.stage, hit.rule_code, hit.penalty) == ("L3", rule_code, 0)
    assert hit.detail["error"] == str(exc)[:500]
    assert conn.put_log == []


def test_judge_错误摘要截断500(monkeypatch):
    _patch_llm(monkeypatch, exc=RuntimeError("e" * 900))
    r = audit_l3.judge_l3(_product(), _l1(), _l2(), _ctx(), FakeConn())
    assert len(r.hits[0].detail["error"]) == 500
    assert len(r.raw["error"]) == 500
    assert r.detail == "LLM 全链路故障, 待人工复核"


@pytest.mark.parametrize("reply", [{}, {"_raw": "??"}, {"verdict": "maybe"},
                                   {"verdict": "reject", "policy": "怪东西"}])
def test_judge_坏输出_pending_且不写缓存(monkeypatch, reply):
    _patch_llm(monkeypatch, reply=reply)
    conn = FakeConn()
    r = audit_l3.judge_l3(_product(), _l1(), _l2(), _ctx(), conn)
    assert r.verdict == "pending"
    assert conn.put_log == []                   # pending 绝不写缓存


def test_judge_reject写缓存且分数不由L3动(monkeypatch):
    _patch_llm(monkeypatch, reply={"verdict": "reject",
                                   "policy": "Offensive Content",
                                   "detail": "冒犯图案"})
    conn = FakeConn()
    r = audit_l3.judge_l3(_product(), _l1(), _l2(), _ctx(), conn)
    assert r.verdict == "reject" and len(conn.put_log) == 1
    assert all(h.penalty == 0 for h in r.hits)


def _class_c(s1: str) -> str:
    """输入:S1 → 输出:只含 C 类的那一节。⚠ 终点必须是 D 类标题:切到「输出的五段」
    会把 D 类整节带进来,C 类的例子被删了断言照样过。"""
    return s1[s1.index("## C. 附条件允许"):s1.index("## D. ")]


def _class_d(s1: str) -> str:
    """输入:S1 → 输出:只含 D 类的那一节。"""
    return s1[s1.index("## D. "):s1.index("## E. ")]


def _class_e(s1: str) -> str:
    """输入:S1 → 输出:只含 E 类的那一节。"""
    return s1[s1.index("## E. "):s1.index("# 输出的五段")]


def _flat(text: str) -> str:
    """输入:提示词片段 → 输出:去掉折行的同一段(中文折行处不补空格)。"""
    return re.sub(r"(?<=[^\x00-\x7f])\n +|\n +(?=[^\x00-\x7f])", "", text).replace("\n", " ")


def test_S1_缺证即禁_写在Prohibited列的那一半也要判():
    """⚠ 2026-09-03 实遇(`B0FH2CYMGW` 儿童床架):`product_is` 认对了
    「儿童床架(家具)」,却仍判 pass、置信 high。

    根因是**框架缺口,不是这个产品特殊**:C 类的触发面原来只绑在
    「Allowed with restriction」那一列上,而儿童产品那篇根本没有这一列 ——
    它把同一件事写在 **Prohibited 列**、拴在「缺 CPC」上
    (`…any children's product that doesn't have a valid CPC`)。
    44 篇里有 21 篇只有 Prohibited | Allowed 两列,全靠这第二种写法。

    刹车同样要钉死:政策若把**适用范围**推给末尾原文之外的清单(通用消费品那篇
    只说 "regulated consumer product",具体哪些要查另一份监管目录),就**判不出
    → pass** —— 这是「判据只有末尾原文」的直接推论。少了这条刹车,
    模型会拿"受监管消费品"去连坐整个目录。
    """
    s1 = audit_l3._S1
    for must in (
            # 第二种写法(漏的就是它)
            "把禁令拴在「缺这份文件」上",
            "doesn't have a valid",
            "只有 Prohibited | Allowed 两列",
            # 不去 listing 里找"缺失"的证据
            '不要去 listing 里找"没有证书"的证据',
            # 刹车:表不在手里就不许猜
            "推给了末尾原文之外的清单 → 判不出 → pass",
            "不许猜谁在表上",
            # 反向护栏:本体定了就要用(B0FH2CYMGW 那条的病)
            "定了又不用,等于白定"):
        assert must in s1, must
    # 两条老护栏不许被这一节吃掉(D 类那节不许复述这两句,否则这里删了也不红)
    assert "拿不准不拒" in _class_c(s1) and "按类目名连坐整类" in _class_c(s1)
    # 顺序:先定本体 → 五类命中(C 类要引用本体的结论)
    assert s1.index("# 先定") < s1.index("## C. 附条件允许")


def test_S1_适用范围两个方向都举了例_不是产品清单():
    """所有者 2026-09-03 否过一次"专属某些产品的判断"。这一节给的是
    **怎么读政策的适用范围条款**(判得出 / 判不出各一个方向),不是产品名单 ——
    钉住"两个方向都在",防止以后只留下会拒的那一半。"""
    body = _class_c(audit_l3._S1)
    assert "落进去了" in body and "→ reject" in body      # 判得出的方向
    assert "判不出 → pass" in body                        # 判不出的方向


def test_S1_写的话印的字本身违禁_本体那一节给了出口():
    """⚠ 2026-12-22 所有者报的 B0D8HZNG29:木质门牌,本体合规,牌面印着粗口。
    A/B/C 判的都是商品本体,接不住,L3 放行,沃尔玛以 Offensive Content 下架。

    例外必须写在「先定本体」**那一节里**:先读到的说了算(规格 §8.7),只写在
    D 类里的话,模型定完本体就已经判 pass 了(「定了又不用」,规格 §8.11)。
    """
    s1 = audit_l3._S1
    body = s1[s1.index("# 先定"):s1.index("# 判定的五类命中")]
    assert "图案装饰" in body                          # 老护栏还在
    assert "**只有两种情况不看本体**,本体再合规也不算过关" in body
    assert "→ 走 D 类" in body and "→ 走 E 类" in body
    # 顺序:本体 < C < D < E < 输出五段 < 品牌段
    marks = ["# 先定", "## C. 附条件允许", "## D. ", "## E. ", "# 输出的五段",
             "# 品牌证据怎么判"]
    assert [s1.index(m) for m in marks] == sorted(s1.index(m) for m in marks)
    # 输出里要有 D/E 可填,否则判到只能硬标成 A,假理由进飞书和申诉
    assert "属 A/B/C/D/E" in _flat(s1)


def test_S1_D类的刹车一条都不许少():
    """⚠ 判拒的品如果此刻在架,次日就会被删 —— D 类少一道刹车就是成片误伤。
    下面每条对应政策原文里真实存在的一个坑,掉哪条就会拒(或放)哪一类商品。

    钉的是**带结论的整句**:只钉关键词的话,把「不算」改成「也算」照样全绿。
    换行不参与比较(重排段落不该红)。
    """
    d = _flat(_class_d(audit_l3._S1))
    for must in (
            # 触发:两样都要,每件都读
            "A/B/C 都放行之后,**每件商品都要**再把标题、五点、描述读一遍",
            "**两样都逐字拿得出来 → reject:**",
            "人尽皆知的口号、网络梗,按它通行的意思算",      # 政策点名 popular memes
            "要你自己再推一步、或去猜图片才成立的不算",
            # 部落名(Aztec / Navajo)当花纹名也拒:所有者 2026-12-22 定。政策主句写着
            # 「假冒原住民出品」,不写明这句,模型会拿主句放行,时拒时放
            "拿它当**花纹名、图案名、风格名**用也是引用,不要求文案自称出自那个族群",
            "泛称(tribal、southwestern)不是名字",
            "同一个词指的是国家、地名、车型、别人的品牌 → 也不是",
            # 刹车只管 D 类:漏到 A/B/C 会把该拒的保健品、化妆品放掉
            "**再过下面几关,一关不过就不算 D 类。这几关只筛 D 类**,A/B/C 的结论不受它们影响",
            "D 类命不命中,都不改变 A/B/C 的结论",
            # 逐条刹车
            "本体不是那类东西,同样的话也不适用",             # Foods that… 管不到项链
            "只在某些州不许卖)→ 判不出 → 不算",              # biodegradable 是分州限售
            "看整句在说什么,不看单个词",                     # Indian=印度、slave cylinder
            "碰巧同形 → 不是",
            "否定句与免责句(`not intended to treat …`)、讲功能的(removes X)→ 也不是",
            "讲材质的(contains X)不是宣称,那是物料,回 A 类看政策禁不禁这种物料",
            "**同一节**的 Allowed 与 Allowed with restriction 读完,落进去就放行",
            "弱脏字本来就长在那句俗语里、整句又不是在骂人 → 放行",
            "强脏字(含打码和谐音)不走这条",                  # 不写明,FTS 会走俗语放行
            "去掉它,话的意思一点没变)→ 不是俗语,不放行",
            "光看文案证伪不了 → 不算,也别拿「我们没证书」去补这个洞",
            "两句原话互相打架(如实写明来源的不叫打架)",      # viscose from bamboo
            "能**治疗或治好某种病**(点得出病名)",            # 药效宣称:会拒的一半
            "只说帮助预防、放松、助眠、舒缓、缓解酸痛的不算",  # 药效宣称:不拒的一半
            "照那篇的原话判,不套这里的门槛",                 # 化妆品那篇连 mitigate 都禁
            "不覆盖听着像的另一件事(PFAS-Free 不等于 BPA-Free)",
            "没说禁什么,不许拿来当 `policy_quote`",          # 兜底句
            "**内容标准两页不算**",                          # 全大写、促销词、年份
            "→ 不归 D 类,看 E 类和「品牌证据怎么判」",
            # 照实际执行判的几处:都有真实下架撑着(规格 §8.16),每处两头都钉
            "普通人听得出是哪个脏字,就算",
            "**实际照样成批下架,这一句不许拿来放行**",        # Allowed 列那句打码豁免
            "damn / hell / crap 这类弱脏字 → 不算",
            "打趣、贬低一类人** → 算",
            # 上架时 `listing_copy` 会改掉这个说法;审核先拒了就没机会改(2026-12-24)
            "(`chair for heavy people`、承重 500 lbs、big and tall)→ 不算,上架时系统会改掉这个说法",
            "过生日的人拿自己变老自夸的 → 不算",
            "没引出那句话 → 手里没有原文 → 不算",             # 只说 funny / gag 的
            "**把这句话从商品和文案里拿掉,商品是不是就能卖了?**"):
        assert must in d, must
    # ⚠ 不许出现「受限 = 不算禁止」一类的话:化妆品、保健品那几篇写的正是
    # restricted category,模型会拿去放行(2026-12-22 盲判实测漏过来一条)
    assert "restricted`" not in d and "受限" not in d
    # 给的是读法,不是产品名单(所有者 2026-09-03 否过「专属某些产品的判断」)
    for noun in ("门牌", "马克杯", "T 恤", "地毯", "锅"):
        assert noun not in d, noun


def test_S1_加D类时顺带改的三句():
    """都不在 D 类那节里,掉了不会有别的用例发现。"""
    s1 = _flat(audit_l3._S1)
    # C 类:那一列写的是「内容怎么写才可以」时不能当缺证拒(书、宗教符号、扮装)
    assert "**内容怎么写才可以**,就不归 C 类" in _flat(_class_c(audit_l3._S1))
    # 排查面:漏判时要看得出模型到底读没读到那句印字
    assert "商品上印了字的,把那句话原样放进括号" in s1
    # D 类条款多是「父句 + 子项」,只许抄一句的话会被当成「抄不出 = pass」
    assert "条款是「父句 + 子项」的,抄父句接那一条子项" in s1


def test_S1_E类_两样都要_刹车一条都不许少():
    """2026-12-22 逐件看过 456 件知产下架:一百多件是影视动漫、名人、球队周边,文案里
    就看得出是谁,而旧提示词没有任何一节讲「上游没给品牌证据时,角色周边怎么判」。
    放行的那几条同样要钉:掉了哪条,适配配件和节日用品就会成片误拒。"""
    e = _flat(_class_e(audit_l3._S1))
    for must in (
            "**每件商品都要**把标题、五点、描述再读一遍",
            "① **点得出是谁**", "② **那个名字是卖点**",
            "**拆开塞进别的词**",                             # Star Themed Wars 这种躲法
            "还有别的合理解释 → 不算",
            "写了 unofficial / inspired / not affiliated 不减轻",
            # 放行的五条
            "把那个名字换成一个尺寸或型号,**东西还是同一件** → 适配,不算",
            "**谁都能用的题材**", "圣诞老人、雪人、恐龙",
            "**没有具体名字的风格**:anime、K-pop、retro game、princess、football fan → 不算",
            "**碰巧同形**",
            "**这件商品自己的牌子**(品牌栏、标题开头那个)→ 归下面「品牌证据怎么判」"):
        assert must in e, must


def test_S1_战术与文案自加的用途_两头都写了():
    """`marketed as tactical` 是通知原话,政策页上没有,模型自己引不出来。
    同词没出事的在架品比出事的多一倍(橡皮筋、牵引绳、迷彩饭盒),放行那半句不能掉。"""
    s1 = _flat(audit_l3._S1)
    b = s1[s1.index("## B. "):s1.index("## C. ")]
    assert "`Walmart's policy prohibits the sale of items marketed as tactical.`" in b
    assert "带 MOLLE,或整条文案围着 tactical / police 讲 → 算" in b
    assert "拿它形容绳子扣子结实,`military grade`,军绿与迷彩花纹" in b and "→ 不算" in b
    assert "自称能当儿童座椅(child seat)" in b
    assert "成人通用品标题里顺手带一个 Kids / Girls" in b
