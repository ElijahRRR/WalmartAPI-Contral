"""L3 语义审核(LLM 文本判定;读官方英文政策全文 + 上游确定性证据)。

L3 只对 L2 pass 的产品跑,判 L0/L2 的确定性规则抓不到的那一类问题:
产品本身/文案是不是踩了某一条**沃尔玛官方政策**,以及上游扫出来的品牌词
是真品牌还是通用英文词。

判定不动分数(RuleHit penalty 恒 0),只决定 verdict:
`reject` → 整品拒;`pending` → 待人工复核;`pass` → 交 L4(若开)。

**判拒靠三段**(2026-09-02 §十.7 / `docs/audit_step3_spec.md` §3.3 定稿):
判定结果 `verdict` / 类别 `policy`(官方类别名枚举,逐字抄)/ 具体内容
`detail`(中文 ≤120 字,引触发的原文片段);另有本体、政策原句两段只供排查。
命中分五类(`_S1`):A 品类 / B 特征 / C 缺证,判的是商品本体;D 判的是写的话、
印的字(2026-12-22 加,规格 §8.15);E 判拿别人的名字或形象当卖点(§8.16)。**零模糊归一化**:policy 在解析层
就对表(`policy_names.resolve`),对不上 = pending,不猜、不降级。

**prompt 前缀缓存契约**:messages 恒为 `[system, user]`,system prompt 对**同一轮
的所有产品**逐字节相同(S1 指令 + S2 类别枚举 + S3 分隔段 + S4 政策全文块 ——
后三段全部由政策表实时渲染,**全部**行,条数不写死),进程内只构造一次。
任何把产品信息拼进 system 的写法都会打散前缀缓存,命中率从 ~95% 掉回 ~63%
(旧仓 l3_llm.py:193-198 / :285-289 实测)。政策表一改(新增行 / 改名 /
刷新正文),S2/S4 就跟着变,这是**设计如此**(政策表就是 L3 的判定输入):
缓存的前提是"每个产品都一样",不是"永远一样";变更后前缀缓存一次性重建
属预期成本,同批递增 `AUDIT_RULES_VERSION`。

失败语义(计划 10.2,与旧仓相反):LLM 重试尽 / 坏 JSON / verdict 取值非法 /
政策名对不上表,**一律 verdict='pending'**(旧仓是 pass —— 故障窗口漏审违规
商品的代价远大于人工复核);pending **不写 llm_cache**。

2026-09-02 B1 批删掉的三样(`docs/audit_step3_spec.md` §3.1/§3.3/§3.7):
  · **中文人工列压缩块**(`format_full_policy_block` 与 50/30/240/80 截断)——
    S4 改喂官方英文全文,人工列只是二手转述;
  · **政策路由提示**(`route_policy_hints` + 两张手工映射表)—— 它是第二张
    「类目 → 政策」映射,而 §十.7 已定「政策类别 ≠ 类目」;换全文后 LLM 面前
    有全部政策,提示只会把注意力锁在 ≤5 篇上;
  · **输出降级猜测**(政策名不在白名单就猜 `intellectual property`)——
    猜出来的类别会一路落库、进飞书、进申诉口径,而没有任何东西会红。

public:
  L3Result, judge_l3, load_policy_rows, load_reason_categories,
  system_prompt, build_system_prompt, build_user_prompt, missing_full_text,
  summarize_evidence, parse_l3_reply, policy_enum
"""

from __future__ import annotations

import logging
import re
import threading
from collections import Counter
from dataclasses import dataclass, field

from api import llm as _llm_api
from registry import resources
from services import audit_reason, llm_cache, policy_feed, policy_names
from services.audit_models import RuleHit

logger = logging.getLogger("services.audit_l3")

# 调用参数(旧仓 l3_llm.py:743-756):常规链 max_tokens=1500;温度必须显式传,
# 新仓 api/llm.py 默认 0.2 ≠ 旧仓 0.1,吃默认即改判定口径。
L3_TEMPERATURE = 0.1

#: 品牌翻拒(合同 L3-7)那条**确定性后处理**产出的 detail 前缀。
#: ⚠ 它是「这条 reject 不是模型判的」的唯一可辨认标记 —— 品牌翻拒与政策判定
#: 同为 `stage_stopped_at='L3'`、同为 `Intellectual Property`,类别与层次都分不开,
#: 只有这行句式能分。评估侧(`workflows/audit_replay`)按它把两者分账,
#: 所以**它是接口,不是文案**:改这个串 = 改评估口径,别顺手润色。
BRAND_OVERRIDE_PREFIX = "未授权引用品牌名 "
L3_MAX_TOKENS = 1500
L3_PURPOSE = "audit_l3"          # registry.LLM_PURPOSE_ENV 登记项


# ── 本轮计数(惯例照 `services/audit_l1_llm.STATS`:单进程累加,run 摘要读它)──
#
# 只收一件"判据悄悄变形"的事:不报错、不红,只有计数能让人看见。
#   · llm_bad_policy —— LLM 答的政策名在枚举里对不上 ⇒ 整条转 pending。
#     零星几条是模型抽风,成批出现 = 提示词/政策表出了问题。
# `reset_stats()` 每轮开始由 `workflows/product_audit` 调;`workers>1` 时裸
# `+=` 会丢计数,故上锁。
#
# ⚠ **「政策缺全文」不在这里**(2026-09-02 复核修正):它是**构建期**的事实,
#   一个进程只发生一次(提示词只构造一次),而 `reset_stats()` 每轮清零 ——
#   两者叠加的结果是"第一轮报了、后面每轮都报 0",而缺失一直都在。
#   改由 `missing_full_text()` 从模块状态读(见 `_MISSING_FULL_TEXT`)。
STATS: Counter = Counter()
_STATS_KEYS = ("llm_bad_policy",)
_STATS_LOCK = threading.Lock()


def bump(key: str) -> int:
    """输入:计数键 → 输出:累加后的值(线程安全;调用方拿它决定要不要打日志)。"""
    with _STATS_LOCK:
        STATS[key] += 1
        return STATS[key]


def reset_stats() -> None:
    """输入:无 → 输出:无(清零并补齐固定键,便于摘要直接取)。"""
    with _STATS_LOCK:
        STATS.clear()
        STATS.update({k: 0 for k in _STATS_KEYS})


reset_stats()


# =============================================================
# system prompt(S1 指令 + S2 类别枚举 + S3 分隔段 + S4 政策全文块)
# =============================================================

# 计数占位符:S1/S3 各有一处「{N} 篇沃尔玛政策全文…」,N = **实时**篇数
# (= 下方 S4 真正渲染出来的篇数,不是政策表行数 —— 没有全文的行不渲染,
# 说 44 篇却只给 42 篇,LLM 会拿那个数当"我应该看到多少篇"的锚)。
# ⚠ 用 str.replace 而不是 str.format:S1 正文里有 JSON 示例的 `{}`。
_COUNT_SLOT = "{N}"


def _fill_count(text: str, n: int) -> str:
    """输入:带占位符的提示词段 + 实时政策篇数 → 输出:填好数的那一段。"""
    return text.replace(_COUNT_SLOT, str(n))


# S1:指令段(2026-09-02 B1 批重写,规格 §3.1)。
# ⚠ 提示词是**判定面**:改这里等于改判定,顺手改一句措辞不会报错,只会让
#   判定悄悄漂。改动请同批递增 `AUDIT_RULES_VERSION` 并写清改了哪一句。
_S1 = """你是沃尔玛 Marketplace 合规审核 AI(站在沃尔玛官方立场)。
卖家是中国搬运模式、无任何证书/认证、每日数万产品。
你只输出严格 JSON,不要任何解释文字或 markdown 前后缀。

# 判据只有一个:本提示词末尾的官方原文

- 判定**只许**依据末尾那
  {N} 篇沃尔玛政策全文(Prohibited Products Policy 各类别 + 内容标准两页)。
  你训练记忆里的沃尔玛政策**一律作废** —— 版本不同、条款不同,凭记忆判
  等于按另一套规则判。
- 原文没写的事**不判违规**:引不出条款就是没有依据。
- 默认 pass。只有「原文条款」与「产品原文证据」两样都拿得出来时才 reject。

# 先定"本体":政策判的是这件商品**本身是什么**

判任何一条之前,先在心里用一句话说清:顾客买的这件商品**作为商品**是什么。
政策适用于**本体**,不适用于它的部件、兼容对象、使用场景、图案装饰
(例外只有 D、E 两类,见本节最后一段):

- 带 USB 口和电源插座的**柜子** → 本体是家具,不是电子设备;那两样是配置,
  不因此适用电子/射频类政策;
- 标题写 "for iPad" 的**收纳架** → 本体是收纳架,不是苹果产品;
- 反过来:标题写 "Kids Picnic Table" 的桌子 → 本体就是**儿童家具** ——
  面向谁、按谁的尺寸做的,是商品定义的一部分,不是"场景提及"。

一句话:**带某个部件 ≠ 是那类设备;提到某个东西 ≠ 是那个东西;
而面向谁做的,就是本体的一部分。**

**只有两种情况不看本体**,本体再合规也不算过关:

- 政策那一句禁的就是**写出来的话、印上去的字或图案本身** → 走 D 类;
- 商品是**拿别人的角色、作品、真人、球队、名牌当卖点** → 走 E 类。

# 判定的五类命中(别把"要证据"误读成"标题必须明示违规用途")

## A. 品类/设备/物料整体禁售(政策直接禁这个东西本身,不论用途)
政策条款列出的是**具体产品品类/设备名/物料名** → 产品本质就是这类东西即 reject。
标题写成别的用途不改变物本身(如蒸馏设备写 "for essential oil",仍是蒸馏设备);
自己加一句免责(Non-Fuel Use、novelty only)也不改变。
条款只说 are restricted、没写附什么条件的 → 不算 A 类;同一篇的 Allowed 列点了它的名 →
这一篇放行,别的篇照看。

## B. 用途/特征/年龄段敏感(政策禁的是子类型或特征)
必须在产品原文里找到那个特征的证据(如有绳窗帘要 "corded";儿童用品要有
≤12 岁使用的证据)。找不到证据 → pass。

**有一句政策页没写全、写在下架通知里的话,一样当条款用**(`policy_quote` 抄它,
`policy` 填 `Military and Law Enforcement Products`):
`Walmart's policy prohibits the sale of items marketed as tactical.`
分辨只看一点:**这件是不是照战术装具来卖的** —— 包、背心、水壶套、本子套这类随身
装具带 MOLLE,或整条文案围着 tactical / police 讲 → 算。标题一串词里夹了一个 tactical
而五点描述再没提,拿它形容绳子扣子结实,`military grade`,军绿与迷彩花纹,那篇的
Allowed 列点了名的(靴子、皮带……)→ 不算。

**文案给商品加上的用途,也是证据**,本体平常也照算:

- 成人用品自称能当儿童座椅(child seat)、说婴儿也能用 → 按婴儿、儿童那两篇判;
- 家具、包把藏枪放枪当卖点(gun drawer)→ 按枪支配件那篇判;
- 儿童年龄段:写出 12 岁以下的**使用者**岁数(派对布置上的 1st birthday 说的是场合,
  不算),或本体就是玩具教具又写了 kids → 算,标题同时写
  Adults 不抵消。成人通用品标题里顺手带一个 Kids / Girls,没有岁数也没有儿童使用
  场景 → 不算。

## C. 附条件允许 / 缺证即禁(能卖被拴在一份文件上:证书 / 检测报告 / 预审批 / 注册 / 授权)

**同一件事有两种写法,判法完全一样 —— 别只认第一种:**

① 写在「Allowed with restriction」那一列,或正文里 must be certified /
   must comply with / requires approval / must be registered /
   prior authorization 这类措辞;
② **写在「Prohibited」那一列,把禁令拴在「缺这份文件」上** ——
   `…any X that doesn't have a valid <证书>` / `may list … only if
   accompanied by <证书>` / `without a valid <认证>` / `unless … approved`。
   ⚠ **这一种最容易漏判**:句子读起来像在说"允许",主句其实是禁令。
   末尾原文里有相当一部分政策根本没有「Allowed with restriction」那一列,
   只有 Prohibited | Allowed 两列 —— 它们全靠这第二种写法。

本卖家的条件是固定的(见开头):中国搬运模式、无任何证书与认证、无品牌授权、
拿不到任何预审批 —— 这类条件**一概满足不了**。而且:

⚠ **不要去 listing 里找"没有证书"的证据** —— 缺失在文案里永远看不到。
条件满不满足开头已经定死了,这一类只剩一个问题要判:
**这件商品的本体,落不落进这条政策自己写明的适用范围?**

- **落进 → reject**,`policy` 填提出该要求的那篇政策,`policy_quote`
  抄回那句原文;
- 要求针对的是本体之外的东西(某个部件、某个可选配件)→ 不适用 → pass;
- **政策把适用范围推给了末尾原文之外的清单 → 判不出 → pass。**
  这是「判据只有末尾原文」那条纪律的直接推论:**那张表不在你手里,
  就不许猜谁在表上。**
- 原文证据不足以判断本体是否落进适用范围 → pass(拿不准不拒)。

**怎么分辨"判得出"和"判不出",看政策自己怎么写适用范围**(两个方向都举一个):

- 政策**把适用判据写在了自己正文里** —— 例如把适用对象定义成"主要为 12 岁
  及以下儿童设计或面向他们的消费品"。这句话拿着 listing 就能判:本体是儿童
  床架 / 儿童桌椅 / 儿童收纳,**就是落进去了**,而那份证书我们拿不到 → reject。
  ⚠ 别因为"这看起来只是件普通家具"就放过:**本体前面已经定成儿童用品了**,
  定了又不用,等于白定;
- 政策**把适用范围指向原文之外的一张清单** —— 例如只说"受监管的消费品",
  具体哪些要去查另一份监管目录,而那份目录不在末尾原文里 → **判不出 → pass**。

⚠ 别把「附条件允许」读成「允许」:那一列的前提是我们办不到的事。
  (那一列写的若不是文件或资质,而是**内容怎么写才可以**,就不归 C 类 ——
  我们办得到,照它的原话判。)
⚠ 也别反过来连坐:政策没对这个本体提要求的,不许因为"同类目里别的东西要证"
  就拒(那是按类目名连坐整类,已经吃过亏)。

## D. 写的话、印的字本身违禁(政策禁的是这句话,不问商品是什么)

有一批条款禁的不是某种商品,而是**出现在商品上或 listing 里的内容**:粗俗语言、
性双关、贬低或嘲弄一类人的话、贬损政治人物的话、鼓吹违法或吸毒的话、拿杀人自残
打人打趣的话、仇恨符号、被点名不许写的宣称。
A/B/C 都放行之后,**每件商品都要**再把标题、五点、描述读一遍,专问这一件事。

**两样都逐字拿得出来 → reject:**

① **政策那一句,禁的对象就是内容**:`Items containing <某种语言>`、
   `Items that demean / mock / promote …`、`implicitly or explicitly claim … to …`、
   `makes claims of …`、`marketed as …`。条款是概括说法就够,不必写出你看到的那个词 ——
   一个词是不是脏话、是不是在骂人,按普通英语常识认,这不算「猜清单」。
   条款禁的是**引用某类名字**(`referencing … or the name of …, such as …`)时,文案里
   出现那类名字就算对上:拿它当**花纹名、图案名、风格名**用也是引用,不要求文案自称
   出自那个族群;`such as` 后面没列到的同类专名一样算。泛称(tribal、southwestern)
   不是名字;同一个词指的是国家、地名、车型、别人的品牌 → 也不是;
② **产品原文那一句**,照普通读者的理解就是违禁的意思(人尽皆知的口号、网络梗,按它
   通行的意思算)。要你自己再推一步、或去猜图片才成立的不算;图案和造型只认文案
   用文字写明的 —— 写明了就算(做成竖中指、性器官、便溺、脱衣舞、枪或手雷的样子;
   满版血手印、血脚印、凶案现场)。
   造型抄哪一句:枪和手雷抄枪支那几篇讲 `shaped as` 的那句,手势抄 `Items containing
   profanity or recognizably vulgar language`,血迹抄讲 violence 的那一句,其余抄 `Products that display or allude to
   lewd acts`。
   文案只说 funny / gag / sarcastic / adult humor,没引出那句话 → 手里没有原文 → 不算;
   但文案**自己承认**实物上的字不便展示(网图打了码、blurred for online viewing)→ 算;

**两处要照实际执行判,别照字面放过:**

- **藏起来的脏话按原词算**:打星号、涂黑、只留首字母、拆开写、换字母、拿谐音或动物
  叫声代替 —— 照着念一遍,普通人听得出是哪个脏字,就算(`Sh*t`、`FCK`、`F This S`)。
  Offensive Content 那篇的 Allowed 列写着 `the word is edited to conceal the profanity`
  可以卖,**实际照样成批下架,这一句不许拿来放行**;`policy_quote` 抄
  `Items containing profanity or recognizably vulgar language`。
  damn / hell / crap 这类弱脏字 → 不算;badass、smartass 印在商品上或当标题卖点 → 算;
- **拿体型、年龄、残疾、精神状况打趣、贬低一类人** → 算;`policy_quote` 抄
  `Items mocking or conveying intolerance of individuals based on their physical
  appearance`。只是说给谁用、能承重多少的(`chair for heavy people`、承重 500 lbs、
  big and tall)→ 不算,上架时系统会改掉这个说法;过生日的人拿自己变老自夸的 → 不算;
- **性的意思说得含蓄也算**(couple、intimate moments、messy play 凑在一起讲的是那件事;
  印的话夸对方的屁股、胸);
- **仇恨符号不止 `such as` 列的那几个**:通行认知里被极端团体拿来当标志的旗帜、图案、
  数字同样算,文案自称历史收藏不减轻。

**再过下面几关,一关不过就不算 D 类。这几关只筛 D 类**,A/B/C 的结论不受它们影响:

- **管不管得着**:条款写了主语就只管那个主语(`Cosmetics that …`、`Foods that …`、
  `Any toy gun …`)。本体不是那类东西,同样的话也不适用。条款把哪里禁、对谁禁交给
  原文之外的法律(`where applicable in accordance with … laws`、只在某些州不许卖)
  → 判不出 → 不算;
- **是不是那个意思**:看整句在说什么,不看单个词。地名、材料、颜色、型号、零件名、
  动植物、行业用语碰巧同形 → 不是;否定句与免责句(`not intended to treat …`)、
  讲功能的(removes X)→ 也不是;讲材质的(contains X)不是宣称,那是物料,
  回 A 类看政策禁不禁这种物料;
- **有没有豁免**:把**同一节**的 Allowed 与 Allowed with restriction 读完,落进去就放行
  (书与媒体、正面或中性的表达,政策常有明文;打码那条除外,见上)。豁免给的是**通行俗语**
  时:弱脏字本来就长在那句俗语里、整句又不是在骂人 → 放行;上面「按原词算」的那几个
  强脏字(含打码和谐音)不走这条;脏字是写的人自己加上去的(去掉它,话的意思一点
  没变)→ 不是俗语,不放行;
- **禁的是「这句话」还是「假话」**:`false` / `misleading` / `unsubstantiated` /
  `must be truthful` 这类禁的是不实,光看文案证伪不了 → 不算,也别拿「我们没证书」
  去补这个洞。例外只有两种:条款**自己写明了怎样写就算假**(`conflicting …
  information`、`falsely labeled … if they are described as …`),而 listing 里两句原话
  互相打架(如实写明来源的不叫打架);或条款只笼统禁 `improper … claims`,而文案自称
  能**治疗或治好某种病**(点得出病名)—— 只说帮助预防、放松、助眠、舒缓、缓解酸痛的
  不算。本体所在那篇自己写明了疗效宣称怎么算的(化妆品、保健品、食品……),照那篇的
  原话判,不套这里的门槛;
- **不外推**:`such as` / `or other similar claim` 只覆盖**同一件事**的换个说法,
  不覆盖听着像的另一件事(PFAS-Free 不等于 BPA-Free);
- **兜底句不是条款**:`Other items Walmart determines …`、`in its sole discretion`
  没说禁什么,不许拿来当 `policy_quote`;
- **内容标准两页不算**(Content standards: Overview / Product details policy):
  那是教 listing 怎么写的,改字就行(全大写、促销词、年份),不是不许卖;
- **正品、授权、商标、版权、角色形象** → 不归 D 类,看 E 类和「品牌证据怎么判」。

最后自检一问:**把这句话从商品和文案里拿掉,商品是不是就能卖了?**
是 → 才是 D 类;不是 → 病在本体,回 A/B/C 判。
D 类命不命中,都不改变 A/B/C 的结论。

## E. 拿别人的角色、作品、真人、球队、名牌当卖点

Intellectual Property 那篇禁的不只是假货,还有 `Any item that is, or contains,
unauthorized copyrighted material`、`Any item that uses copyrighted material in its
imagery or item description`、`Any unauthorized use of a registered trademark is
prohibited on Walmart's Marketplace`。授权我们一概没有(见开头),所以不用找「没授权」的
证据,只问一件事:**顾客是不是冲着某个别人的名字或形象来买这件东西的?**

A–D 都放行之后,**每件商品都要**把标题、五点、描述再读一遍。两样都拿得出来 → reject,
`policy` 填 `Intellectual Property`:

① **点得出是谁**:说得出是哪部片子、哪个游戏、哪本书、哪首歌、哪位艺人、哪支球队、
   哪项赛事、哪位政治人物、哪个名牌,把**它的正式名字**写进 `detail`。卖家为了躲审核会改写法,按拼回去
   的那个名字算:
   - 把两三个词的名字**拆开塞进别的词**(中间夹 Theme / Party / Inspired / Aesthetic);
   - 前后颠倒、只留缩写、故意错一两个字母;
   - 不写作品名,只写主角名、一对主角名或招牌台词;
   - 几条线索单看都普通,**凑在一起只剩一个可能**(配角 + 题材 + 年份 + 粉丝称呼)。
   说不出是哪一个,或还有别的合理解释 → 不算;
② **那个名字是卖点**:图案、造型、周边、装扮、派对主题(X party / X birthday / X theme /
   X fans / X merch / inspired by X / X style / X dupe),或商品就是印着它的海报、挂毯、
   贴纸、衣服、杯子。写了 unofficial / inspired / not affiliated 不减轻,反而坐实。

**下面这些不算 E:**

- **讲装得上、用得上的**:`fits X` / `compatible with X` / `replacement for X`。分辨只看
  一点:把那个名字换成一个尺寸或型号,**东西还是同一件** → 适配,不算;一换图案或主题
  就没了 → E。**本来就不是 X 的配件,却拿 X 当形容词叫自己**(自家的搬家袋写成
  ikea bags),或写着 for X、卖的却是跟 X 无关的一整件东西 → 不是适配,算 E。真是配件的
  (装在 X 上、放进 X 里),文案里图省事叫成 X pods、X cover → 还是适配;
- **顺口提一句像谁的格调**(描述里一句 styling inspired by 某家店),商品自己没印它的
  名字、图案也不是它的 → 不算;
- **谁都能用的题材**(赛事名、明星的名字不在此列 —— 过世的歌手影星也不在,拿来当派对
  主题或使用场景也算 E;标题没写、只在五点或描述里讲场合时带到一句的不算):
  圣诞老人、雪人、恐龙、独角兽、吸血鬼、女巫、圣经与神话人物、
  过世很久的历史人物与名画、国旗、节日、职业、星座、运动项目、城市名;
- **没有具体名字的风格**:anime、K-pop、retro game、princess、football fan → 不算;
- **碰巧同形**:名字同时是普通词,整句说的是普通意思,旁边又没有第二条线索把它锁死
  在那部作品上(缝纫的 stitch、冷冻的 frozen)→ 不算;
- **这件商品自己的牌子**(品牌栏、标题开头那个)→ 归下面「品牌证据怎么判」。

# 输出的五段:本体 / 判定结果 / 类别 / 政策原句 / 具体内容

判定要能被人复查,所以每一段都要落到纸面:哪一步判错了,看输出就知道。

- `product_is`:一句话说清**本体**(按上面那节的判法),中文,≤40 字。
  **pass 也要填** —— 判对的留痕,判错的一眼看得出错在哪一步。
  例:"带 USB 口与插座的实木收纳柜(家具)"、"面向儿童的户外野餐桌(儿童家具)"。
  商品上印了字的,把那句话原样放进括号(不占字数):"棉质抱枕套(印字:Home Sweet Home)"。
- `verdict`:`pass` 或 `reject`,只有这两个值。
- `policy`:**逐字抄**下面「候选类别」清单里的一项 —— 一个字母、一个空格、
  一个逗号都不许改(它是我们跟沃尔玛对话的口径,拼错了申诉时对方查无此类)。
  verdict=pass 时填 `none`;清单里找不到能覆盖这条违规的一项 = 这不是违规 → pass。
- `policy_quote`:把**触发判定的那一句政策原文逐字抄回来**(末尾原文里的英文
  原句,不翻译、不转述、不把两句拼一起;条款是「父句 + 子项」的,抄父句接那一条
  子项)。抄不出原句 = 你手里根本没有条款 → verdict 应当是 pass。verdict=pass 时留空字符串。
- `detail`:中文,≤120 字,两样缺一不可 ——
  ① **引用触发判定的原文片段**(标题/五点/描述里的那一句,**保留原语言**,
     不要翻译、不要转述);② 触犯的条款要点(哪条政策、禁什么、属 A/B/C/D/E
     哪一类命中)。
  例:标题写 "Distillation Apparatus for essential oil",本体是蒸馏设备,
  Alcohol 政策 A 类整体禁售。
  D 类要写清是哪句话:五点写牌面印着 "<原文那句话>",Offensive Content 禁粗俗语言,
  D 类。E 类要写清是谁:标题 "<原文那个写法>" 指 <作品或人的正式名字>,印花即卖点,
  Intellectual Property 禁未授权使用,E 类。

# 品牌证据怎么判(brand_verdicts:**只列你判定为真品牌的那几个**)

**顺序是死的:先定本体,再判品牌。** 你在 `product_is` 里已经写下这件商品是
什么了 —— 判每个词时只问一句:**它是不是「这件商品本身」的牌子?**

- 本体是**角落收纳柜**,而 `iPad` 出现在「USB 口可给 iPad 充电」里 → 那是
  **别人的**牌子,说的是这个柜子能干什么 → 不是这件商品的品牌;
- 本体是**庭院遮阳伞**,而标题开头就写着 `ABBA PATIO … Umbrella` → 那是
  **这把伞自己**的牌子 → 是真品牌。

**上游给你的是一个「词」,不是一个「品牌」。** 黑名单收的是单词,而标题里的
品牌名常常是**多个词**。所以每个词都先做这一步:

> 在「上游证据」给的原文里,找出这个词**属于哪个完整的品牌名**;
> 再问:那个完整品牌名,与命中的这个词**是不是同一个牌子**?

- 命中 `smith`,而原文是 `Bob Smith Industries BSI-151H Insta-Set…` ——
  完整品牌名是 **Bob Smith Industries**,那是**另一家公司**,只是名字里
  碰巧含 `smith` → `false`,不进列表;
- 命中 `milwaukee`,原文就是 `Milwaukee M18 …` —— 完整品牌名就是
  **Milwaukee** 本身,同一个牌子 → 可以进列表;
- 命中的词在原文里根本没当名字用(`better` 在 `Better Drying`、`trio` 在
  `Trio Chamber` 这种描述里)→ `false`。

**不是同一个牌子,就一个字都不要写进输出。** 一个词判错,整件商品会被翻成
知产侵权 —— 实测正例误伤几乎全出在这一步(`smith` / `southern` / `serene` /
`Essex` 都是**别人名字里碰巧含这个词**)。

「上游证据」里列出的词,**一个都不许跳过**:逐个先过上面这一问,再问它在这条
listing 里是**用在别人身上**还是**当成自己的名字**在卖。两问都过了才写进输出,
判成 false 的一个都不要写出来。
一个真品牌都没有 → 给 `[]`,那就是"品牌这一维没问题"。

- **用在别人身上 → 不进列表**:`compatible with X` / `fits X` /
  `replacement for X` / `for X` 这类兼容、适配、对比提及,说的是配件适用范围
  (**提到 ≠ 卖的就是它**),不是品牌误用,也不是冒充 X —— 除非文案同时自称
  是 X 的正品 / 授权 / OEM。
- **当成自己的名字 → 进列表**:那个词出现在**品牌位** —— 标题开头当商品名的
  一部分、品牌字段、`by X`、`X 官方 / 旗舰` —— 意思就是"这件商品是 X 牌的"。
  搬运卖家客观上拿不到任何品牌的授权,所以这就是未授权使用。
  ⚠ **别因为它读起来像个普通词就放过**:品牌位上的词先按品牌看 —— 上游把它
  扫出来,正是因为它在品牌库里。
- 其余真品牌信号(有其一也算):品牌名后紧跟型号(如 "Dyson V6")、
  "100% Authentic <大牌>"、自称 Official / Licensed / Authorized / OEM ——
  任何"授权声明"都按虚假宣称处理。
- **判 false 只有一种情形**:那个词在这条 listing 里根本没当品牌用 —— 它是个
  普通英文词(top / floor / summer / modern / classic 之类)在做形容词或部件名,
  既不在品牌位、也不在兼容句里。这才是"黑名单误收"。
- `evidence` 一句话说清**是哪段原文**让你判它是真品牌(引那一句)。
- ⚠ **`evidence` 与 `is_real_brand` 必须自洽**:evidence 里说的若是兼容 / 适配 /
  场景提及 / 普通词用法,那它就**不是**真品牌 —— 不许写进列表(硬写进去 =
  两者打架,一律按 `false` 处理)。列表里每一条的 `is_real_brand` 都必须是 `true`。
- ⚠ **两个方向都会错,别只防一边**:把兼容提及判成真品牌 = 整件商品被冤枉成
  侵权;把品牌位上的真品牌放过 = 未授权卖别人的牌子一路上架,谁也没看见。

# 本 PT 的沃尔玛准入要求怎么判

这一节是**补充信息**,不是 C 类的前提:证书要求本来就写在末尾的政策原文里,
按 C 类判即可;这一行有就用、没有也不影响判定。
user 段若出现「本 PT 的沃尔玛准入要求」一行,那是沃尔玛对这个**类目**登记的
要求(常含证书 / 检测报告 / 注册号)。顺序只有一条:

1. 先判**这个具体产品**要不要这张证 —— 要求是按整类写的,同一类目里既有要证的
   也有不要的(儿童玩具要 CPC,同类目下的成人收藏摆件不要;带电成品要 NRTL
   挂牌 UL/ETL/CSA,同类目下的纯木桌、灯泡线材这类配件不要);
2. 要、而 listing 里没有任何证据 → reject,`policy` 填**覆盖这件事的那条政策**
   (如儿童产品填 Children's Products);
3. 末尾原文里没有任何一篇覆盖它 → `policy` 填 `类目准入`;
4. 判不出"要不要" → pass(拿不准不拒 —— 这一维默认放行,宁可漏一个,
   也不要按类目名连坐整类)。

# 输出规范(严格 JSON,只输出这一个对象)

{
  "product_is": "<中文 ≤40 字:顾客买的这件商品作为商品是什么;pass 也要填>",
  "verdict": "pass" | "reject",
  "policy": "<候选类别之一,逐字;verdict=pass 时填 'none'>",
  "policy_quote": "<触发判定的那一句政策英文原文,逐字;pass 时填 ''>",
  "detail": "<中文 ≤120 字:产品原文片段 + 条款要点;pass 时可留空>",
  "brand_verdicts": [
    {"brand": "<判定为真品牌的词>", "is_real_brand": true, "evidence": "<引原文那一句>"}
  ],
  "confidence": "high" | "medium" | "low"
}

# 约束

- 默认 verdict=pass,只有清晰证据才 reject;
- `policy` 必须逐字取自下面的候选类别清单(pass 时 `none`),不自造类别名;
- brand_verdicts 只判「上游证据」里列出的词(最多 10 个),不凭空添加品牌,
  且**只写判成真品牌的那几个**(没有就 `[]`);
- 不输出 JSON 之外的任何文字。

# 候选类别(verdict=reject 时必选其一)
"""

# S3:S2 候选块与 S4 全文块之间的分隔段(同样带 `{N}` 占位符)。
_S3 = """

# {N} 篇沃尔玛政策全文(Prohibited Products Policy 各类别 + 内容标准两页)

每篇以 `## 类别名` 开头(篇内还有官方自己的小标题,别把小标题当类别名);
与下面的原文逐条核对:命中哪一篇 → `policy` 填**上面候选类别清单**里对应的
那一项(逐字);没有一篇能引出条款 → verdict=pass。

"""

# S4 政策全文:**只取有全文的行**(空壳标题给 LLM 等于没给),ORDER BY id
# 固定顺序 —— 顺序即前缀缓存命中率。人工中文列一列都不读(2026-09-02 B1:
# 它们是二手转述,判据以官方英文原文为准)。
POLICY_ROWS_SQL = (
    "SELECT id, category_en, full_policy "
    "FROM audit.walmart_prohibited_policy "
    "WHERE full_policy IS NOT NULL ORDER BY id"
)
# ORDER BY id / ORDER BY category_en 都不可省:顺序即前缀缓存命中率(§11.2)
REASON_CATEGORIES_SQL = (
    "SELECT category_en FROM audit.walmart_prohibited_policy "
    "WHERE category_en IS NOT NULL ORDER BY category_en"
)


def load_policy_rows(conn) -> list[dict]:
    """输入:中心库连接 → 输出:**有全文的**政策行 dict 列表(ORDER BY id,给 S4)。"""
    with conn.cursor() as cur:
        cur.execute(POLICY_ROWS_SQL)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def load_reason_categories(conn) -> list[str]:
    """输入:中心库连接 → 输出:category_en 列表(库序 ORDER BY category_en,给 S2)。

    不用 `sorted(ctx.known_policies)`:PG 排序规则与 Python 码点序不同
    (如 'Pet Products' / 'PFAS Chemicals' 两序相反),用库序才与旧仓同字节。
    """
    with conn.cursor() as cur:
        cur.execute(REASON_CATEGORIES_SQL)
        return [r[0] for r in cur.fetchall() if r[0]]


def format_reason_categories(categories: list[str]) -> str:
    """输入:全部 category_en(库序)→ 输出:S2 候选块(每行 `  - {c}`)。

    末尾固定追加两条**非政策类别**(`registry.resources.
    AUDIT_NONPOLICY_CATEGORIES`)与 `none`。2026-09-02 B1 删掉 `brand_misuse`:
    品牌误用归 `Intellectual Property`(由解析层的品牌翻拒规则落地),
    多一个只在提示词里存在、政策表里没有的伪类别,就多一处对不上的口径。
    """
    cats = (list(categories) + list(resources.AUDIT_NONPOLICY_CATEGORIES)
            + ["none"])
    return "\n".join(f"  - {c}" for c in cats)


def policy_parts(rows: list[dict]) -> tuple[list[str], list[str]]:
    """输入:政策行(ORDER BY id,含 full_policy)→ 输出:(每篇一段的 S4 文本,
    缺全文而被跳过的类别名)。

    每篇渲染成 `## {category_en}` + 空行 + 喂入版全文。喂入版由
    `services/policy_feed.render_feed_text` 从 `full_policy` **渲染时派生**
    (不落库、不留第二份,`docs/policy_sync.md` §十.3):剥链接/导览/免责声明/
    页面 chrome,单行数据表转成清单。

    全文为空(或渲染后为空)的行**整条跳过并计数** —— 只剩一个 `## 标题` 的
    空壳等于没给判据,却会让 LLM 以为"这一类我已经看过了"。

    ⚠ 返回**列表**不是拼好的字符串:篇数只能这么数。官方正文自己带
      `## Overview` / `## Prohibited Products Policy: X` 这类小标题,数
      `"\\n## "` 出来的是 251 而不是 44(2026-09-02 实测),提示词自称的篇数
      会瞬间变成一个假数。
    第二个返回值 = 被跳过的类别名:交给 `missing_full_text()` 记账(进 run 摘要)。
    """
    parts: list[str] = []
    missing: list[str] = []
    for r in rows:
        cat_en = (r.get("category_en") or "").strip()
        body = policy_feed.render_feed_text(r.get("full_policy") or "").strip()
        if not cat_en or not body:
            name = cat_en or f"id={r.get('id')}"
            missing.append(name)
            logger.warning("政策表 %r 没有可喂的全文,S4 跳过这一篇 —— "
                           "它仍在 S2 候选里,LLM 选得到却引不出条款"
                           "(补 full_policy:policy_sync)", name)
            continue
        parts.append(f"## {cat_en}\n\n{body}")
    return parts, missing


def format_policy_block(rows: list[dict]) -> str:
    """输入:政策行 → 输出:S4 官方全文块(各篇之间空行分隔)。"""
    return "\n\n".join(policy_parts(rows)[0])


def build_system_prompt(categories: list[str], policy_rows: list[dict]) -> str:
    """输入:候选类别(库序)+ 政策行 → 输出:完整 system prompt(S1+S2+S3+S4)。

    零产品入参 —— 旧仓 `get_system_prompt(cat, pt, hint)` 的三个参数全被
    `_blocks_for` 吞掉(恒 (True, True)),新仓不保留死签名。

    S1/S3 里的篇数按 **S4 真正渲染出来的篇数**填(不是政策表行数):没有全文的
    行不进 S4,自称 44 篇却只给 42 篇,那个数就成了假的。

    ⚠ **副作用一处**:把"哪几篇缺全文"记进模块状态(`missing_full_text()` 读
    它)。那是**构建期**的事实,不是每轮的计数 —— 提示词一个进程只构造一次,
    塞进每轮清零的 STATS 里等于"第一轮报了、后面每轮都报 0"。
    """
    global _MISSING_FULL_TEXT
    parts, missing = policy_parts(policy_rows)   # 只渲染一次
    _MISSING_FULL_TEXT = tuple(missing)
    return (_fill_count(_S1, len(parts))
            + format_reason_categories(categories)
            + _fill_count(_S3, len(parts))
            + "\n\n".join(parts))


_SYSTEM_PROMPT: str | None = None
#: 本次构建里**缺全文**的政策类别名(构建时写一次,`reset_prompt_cache` 才清)。
#: 摘要读它、不读 STATS —— 理由见 `build_system_prompt` 的副作用说明。
_MISSING_FULL_TEXT: tuple[str, ...] = ()
#: 构建锁:`product_audit` 并发 128 起跑时第一批线程会同时看到
#: `_SYSTEM_PROMPT is None` —— 不上锁就是**每个线程各构建一次**(44 篇全文
#: 各渲染一遍,`_MISSING_FULL_TEXT` 被反复覆写),而且没有任何东西会红。
_PROMPT_LOCK = threading.Lock()


def missing_full_text() -> tuple[str, ...]:
    """输入:无 → 输出:本次构建里缺全文、没进 S4 的政策类别名(入参序)。

    空元组 = 每篇都有原文(或这个进程还没构造过提示词)。
    """
    return _MISSING_FULL_TEXT


def system_prompt(conn) -> str:
    """输入:中心库连接 → 输出:进程级缓存的 system prompt(只查一次 DB)。

    双重检查 + 锁:并发起跑时只构建一次(见 `_PROMPT_LOCK`)。
    """
    global _SYSTEM_PROMPT
    if _SYSTEM_PROMPT is not None:
        return _SYSTEM_PROMPT
    with _PROMPT_LOCK:
        if _SYSTEM_PROMPT is None:       # 等锁期间别人可能已经建好了
            prompt = build_system_prompt(load_reason_categories(conn),
                                         load_policy_rows(conn))
            logger.info("L3 system prompt 构造完成:%d 字符(缺全文 %d 篇)",
                        len(prompt), len(_MISSING_FULL_TEXT))
            _SYSTEM_PROMPT = prompt
    return _SYSTEM_PROMPT


def reset_prompt_cache() -> None:
    """输入:无 → 输出:无(清空 system prompt 进程缓存,仅测试/长驻进程刷新用)。"""
    global _SYSTEM_PROMPT, _MISSING_FULL_TEXT
    with _PROMPT_LOCK:
        _SYSTEM_PROMPT = None
        _MISSING_FULL_TEXT = ()


# =============================================================
# 上游证据 → user prompt(2026-09-02 B1:通道从"只读 L2"泛化到三层)
# =============================================================

MAX_BRANDS = 10          # 品牌词前 10 个(system prompt 也这么要求 LLM)
MAX_BULLETS = 10         # 亚马逊五点本就 ≤5,有多的照给(B1 从 5 放宽)
MAX_DESC_CHARS = 3000    # B1 从 600 放宽:600 字砍掉的正是宣称最密的那一段
MAX_NOTES_CHARS = 200
MAX_REQ_CHARS = 500      # 本 PT 的沃尔玛准入要求(walmart_pt_meta.requirements)
MAX_EVIDENCE_CHARS = 300  # 未登记 rule_code 的 detail 摘要上限


def _brand_pair(m: dict) -> str:
    """输入:一条品牌命中 → 输出:`词(原文:上下文)`。

    ⚠ **优先给上下文**(2026-09-03):黑名单收的是单词,标题里的品牌常是多词
    完整名(`smith` vs `Bob Smith Industries`)。只递那个词,L3 判不出"它属于
    哪个品牌名、与黑名单那个牌子是不是同一个" —— 那是正例误伤的主因。
    老命中行没有 `context` 键(库里存量),退回 `matched_phrase`,不炸。
    """
    return f"{m.get('brand')}(原文:{m.get('context') or m.get('matched_phrase')})"


def _line_title_desc_blacklist(h) -> tuple[str, list[str]]:
    """输入:R4 命中 → 输出:(一行文本, 品牌词)。"""
    matches = (h.detail or {}).get("matches", [])[:MAX_BRANDS]
    names = [m.get("brand", "") for m in matches if m.get("brand")]
    pairs = [_brand_pair(m) for m in matches]
    n = (h.detail or {}).get("count", len(matches))
    return (f"* 标题/描述命中黑名单(R4, 共{n}个, 前10): {', '.join(pairs)}", names)


def _line_cert(h) -> tuple[str, list[str]]:
    """输入:R3 命中 → 输出:(一行文本, 无品牌词)。

    ⚠ 键名照**规则真实写进 detail 的那些**取(meta_requirements /
    hard_cert_fields / soft_cert_fields);首版取的 `requirements` 这个键
    三种 cert hit 里一个都没有,于是前两档永远退化成一句固定套话。
    """
    d = h.detail or {}
    what = (d.get("meta_requirements") or d.get("hard_cert_fields")
            or d.get("soft_cert_fields") or d.get("note")
            # 四个键一个都没有(detail 形状变了/老行)⇒ 别把字面量 `None`
            # 送进提示词:LLM 会拿它当"要求就是 None"这条事实读
            or "(无要求文本)")
    return (f"* 类目需证书({h.rule_code}): {what}", [])


def _line_trademark_live(h) -> tuple[str, list[str]]:
    """输入:R5 命中 → 输出:(一行文本, 品牌词小写)。"""
    marks = (h.detail or {}).get("matched_marks", [])[:MAX_BRANDS]
    return (f"* USPTO LIVE 商标(R5, 前10): {', '.join(marks)}",
            [m.lower() for m in marks if m])


def _line_content_promotional(h) -> tuple[str, list[str]]:
    """输入:R7 命中 → 输出:(一行文本, 无品牌词)。"""
    d = h.detail or {}
    phrases = (d.get("strong_phrases") or []) + (d.get("allcaps_runs") or [])
    tag = "仅空洞形容词" if d.get("soft_only") else "含无据宣称/全大写滥用"
    return (f"* 促销宣称(R7, {tag}): "
            f"{', '.join((phrases or d.get('soft_phrases') or [])[:MAX_BRANDS])}",
            [])


def _line_strict_sensitive(h) -> tuple[str, list[str]]:
    """输入:R8 命中 → 输出:(一行文本, 无品牌词)。"""
    d = h.detail or {}
    subtypes = ", ".join(d.get("subtypes") or [])
    phrases = (d.get("matched_phrases") or [])[:MAX_BRANDS]
    return (f"* 敏感/严格合规(R8, {subtypes}): "
            f"{', '.join(str(t) for t in phrases)}", [])


def _line_brand_mention(h) -> tuple[str, list[str]]:
    """输入:L0 品牌文案扫描命中 → 输出:(一行文本, 品牌词)。

    C 批把 R4 迁进 L0 后走这一条(rule_code `phase0_brand_mention`,detail
    形状与 R4 同款);B 批库里还没有这个码,登记在这里是为了 C 批零改动接上。
    """
    matches = (h.detail or {}).get("matches", [])[:MAX_BRANDS]
    names = [m.get("brand", "") for m in matches if m.get("brand")]
    pairs = [_brand_pair(m) for m in matches]
    n = (h.detail or {}).get("count", len(matches))
    return (f"* 文案提到黑名单品牌(共{n}个, 前10): {', '.join(pairs)}", names)


# rule_code → 渲染函数。**未登记的照样出行**(见 `_line_generic`):证据通道
# 的合同是"上游软 hit 一条都不丢",登记表只决定长得好不好看。
_EVIDENCE_LINES = {
    "title_desc_blacklist": _line_title_desc_blacklist,
    "trademark_live": _line_trademark_live,
    "content_promotional": _line_content_promotional,
    "walmart_strict_sensitive": _line_strict_sensitive,
    "phase0_brand_mention": _line_brand_mention,
}
_CERT_PREFIX = "cat_requires_cert"      # 三种 cert hit 共用一个渲染


def _line_generic(h) -> tuple[str, list[str]]:
    """输入:未登记 rule_code 的软 hit → 输出:(通用一行, 无品牌词)。"""
    bits = [f"{k}={v}" for k, v in (h.detail or {}).items()
            if v not in (None, "", [], {})]
    txt = ", ".join(bits)[:MAX_EVIDENCE_CHARS]
    return (f"* {h.rule_code}: {txt}" if txt else f"* {h.rule_code}", [])


def summarize_evidence(phase0=None, l1=None, l2=None) -> tuple[str, list[str]]:
    """输入:L0/L1/L2 三层结果 → 输出:(上游证据文本, 品牌词前 10 个)。

    只收 **penalty == 0 的软 hit**:扣了分的是硬拒,那种产品根本进不了 L3。
    顺序 = phase0 → l1 → l2(与 `AuditOutcome.all_hits` 同序,落库与提示词
    看到的是同一个顺序)。

    ⚠ 2026-09-02 B1 起通道**跨三层**(原 `summarize_l2_for_l3` 只读 L2):
    C 批把品牌文案扫描迁进 L0 之后,证据源就在 L0;通道按 rule_code 查渲染表,
    与它出自哪一层无关。
    ⚠ **每层读两个槽**:`hits` 与 `evidence`。L0 的双输出(C 批)把软证据放在
    `Phase0Result.evidence` 里 —— 只读 `hits` 的话,品牌命中一条都送不到 L3,
    而提示词照样漂亮、没有任何东西会红(「承诺了没送到」的第二次)。L1/L2 没有
    `evidence` 槽,`getattr` 取空,行为不变。
    ⚠ **未登记的 rule_code 不丢**,按通用形态打一行:漏掉一条软证据不会报错,
    只会让 L3 少看一样东西 —— 那正是"承诺了没送到"的老毛病(R7/R8 曾经
    整整两个月一个字都没进提示词)。
    ⚠ **过程留痕不是证据**:`pt_dict_fallback`(类目靠字典回落)、
    `unmapped_amazon_path`(映射表曾标注无对应 PT)这类 0 分 hit 记的是**我们
    自己链路里发生了什么**,与产品违不违规无关。送进去只会诱导 LLM 拿"内部
    没把类目定准"当拒绝理由。判据唯一出处 = `audit_reason.NOT_A_REASON`
    (同一张表也管人话渲染时"哪些 hit 不当理由显示"),别在这儿另列一份。
    """
    lines: list[str] = []
    brands: list[str] = []
    for res in (phase0, l1, l2):
        for h in [*(getattr(res, "hits", None) or ()),
                  *(getattr(res, "evidence", None) or ())]:
            if h.penalty != 0 or h.rule_code in audit_reason.NOT_A_REASON:
                continue
            render = _EVIDENCE_LINES.get(h.rule_code)
            if render is None and h.rule_code.startswith(_CERT_PREFIX):
                render = _line_cert
            line, got = (render or _line_generic)(h)
            lines.append(line)
            brands.extend(got)
    return (
        ("\n".join(lines) if lines else "(上游无证据)"),
        list(dict.fromkeys(b for b in brands if b))[:MAX_BRANDS],
    )


def build_user_prompt(product, l1, l2, *, phase0=None,
                      pt_notes: str | None = None,
                      pt_requirements: str | None = None) -> str:
    """输入:产品 + L1 + L2(+ L0 / PT 备注 / 本 PT 准入要求)→ 输出:user prompt。

    2026-09-02 B1 相对旧模板的四处(规格 §3.2):长描述 600→3000 字符、
    五点全给、删「原产国」恒空行与「政策路由提示」行、「L2 规则引擎命中」段
    改为「上游证据」段并新增「本 PT 的沃尔玛准入要求」段。

    ⚠ 删「原产国」不是省字:采集契约里根本没有这个值,给 LLM 一个恒空字段
      只会诱导它把"原产国未知"当证据。
    """
    bullets_txt = "\n".join(f"  - {b}" for b in product.bullet_points[:MAX_BULLETS]) or "  (无)"
    desc = (product.long_description or "").strip()
    if len(desc) > MAX_DESC_CHARS:
        desc = desc[:MAX_DESC_CHARS] + "...(已截断)"

    ev_txt, brands = summarize_evidence(phase0, l1, l2)

    brand_list = (
        "\n".join(f"  - {b}" for b in brands)
        if brands
        else "  (上游无品牌命中, 跳过品牌真伪判定)"
    )

    # walmart_pt_meta.notes —— 飞书人工标注(如 "⚠️T&S抽查48h内");
    # 新仓零 DB 访问,由 ctx.pt_meta 带入(旧仓 _get_pt_notes 独立查询不迁)
    notes_line = (
        f"\n飞书人工标注 (pt_meta.notes): {pt_notes[:MAX_NOTES_CHARS]}"
        if pt_notes
        else ""
    )
    # 本 PT 的准入要求(walmart_pt_meta.requirements)—— R3 硬拒的替身:
    # "这个类目要什么证"是事实,"这个具体产品要不要"是判断,后者交 LLM
    req_block = (
        f"\n# 本 PT 的沃尔玛准入要求\n\n{pt_requirements[:MAX_REQ_CHARS]}\n"
        if pt_requirements
        else ""
    )

    return f"""# 产品信息

ASIN: {product.asin}
标题: {product.title}
品牌字段(商家填报): {product.brand or '(空)'}
Amazon 类目: {product.amazon_category_path or '(空)'}
沃尔玛 PT: {l1.walmart_product_type or '(空)'} (置信 {l1.pt_confidence}, 源 {l1.pt_source})
沃尔玛 Category: {l1.walmart_category or '(空)'}{notes_line}

五点描述:
{bullets_txt}

长描述:
{desc or '(空)'}
{req_block}
# 上游证据

{ev_txt}

# 待评估的品牌/商标词 (来自上游证据, 前 10 个, 综合上下文判 is_real_brand)

{brand_list}
"""


# =============================================================
# 回复解析
# =============================================================


@dataclass
class L3Result:
    """L3 语义审核结果(五段输出:product_is / verdict / policy / policy_quote
    / detail)。

    verdict:'pass' / 'reject' / 'pending';hits 至多一条且 penalty 恒 0
    (L3 不动分数,score_final 始终是 L2 的值)。
    policy 落 `audit_runs.l3_reason_category`(列名不改,语义 = 类别枚举),
    detail 落 `l3_reason_text`(列名不改,语义 = 具体内容)。
    **product_is(本体)与 policy_quote(政策原句)是排查面**(2026-09-03
    所有者要求):reject 时随 hit.detail 落 `audit_hits`(`audit_why` 自动摊开),
    pass 时只进日志 —— 判错时能一眼看出错在"本体认错"还是"条款引错"。
    raw 是 LLM 原始 dict,不落库。
    """

    verdict: str
    policy: str = "none"
    detail: str | None = None
    brand_verdicts: list = field(default_factory=list)
    confidence: str = "medium"
    product_is: str | None = None
    policy_quote: str | None = None
    raw: dict = field(default_factory=dict)
    hits: list[RuleHit] = field(default_factory=list)


_VALID_VERDICTS = {"pass", "reject"}
_VALID_CONFIDENCE = {"high", "medium", "low"}
_SLUG_RE = re.compile(r"[^a-z0-9]+")

NO_POLICY = "none"          # pass 的类别位(不是政策,也不落 audit_reason)
MAX_DETAIL = 500            # 提示词要求 ≤120 字,落库上限给 500(截断不改判定)
MAX_PRODUCT_IS = 200        # 本体一句话,提示词要求 ≤40 字(同上,截断不改判定)
MAX_POLICY_QUOTE = 600      # 政策原句(英文一句),抄长了截断,不改判定
MAX_RAW_SNIPPET = 300
MAX_ERROR_SNIPPET = 500


def policy_enum(known_policies) -> frozenset:
    """输入:实时政策 category_en 集合 → 输出:`policy` 的合法取值(表内原拼写)。

    = **全部**政策类别名 + 两条非政策类别(`内部黑名单` / `类目准入`)。
    `none` 不在里面:它是 pass 的占位,不是能落库的类别。
    与 S2 候选块同源同拼写(两边吃的都是同一个 `SELECT category_en`),
    LLM 看到什么就只能答什么。
    """
    return frozenset(known_policies) | set(resources.AUDIT_NONPOLICY_CATEGORIES)


def _slug_category(cat: str) -> str:
    """输入:类别名 → 输出:rule_code 用 slug('Home Goods' → 'home_goods')。"""
    return _SLUG_RE.sub("_", (cat or "").lower()).strip("_") or "unknown"


def _pending(detail_text: str | None, rule_code: str, detail: dict,
             raw: dict) -> L3Result:
    """输入:失败要素 → 输出:pending 形态 L3Result(penalty=0 的一条告警 hit)。"""
    return L3Result(
        verdict="pending",
        policy=NO_POLICY,
        detail=detail_text,
        confidence="low",
        raw=raw,
        hits=[RuleHit(stage="L3", rule_code=rule_code, penalty=0, detail=detail)],
    )


def _reject(policy: str, detail: str | None, brand_verdicts: list,
            confidence: str, raw: dict, product_is: str | None = None,
            policy_quote: str | None = None) -> L3Result:
    """输入:类别 + 具体内容 + 品牌判定 + 置信 + 原始 dict(+ 本体 + 政策原句)
    → 输出:reject 形态。

    两条 reject 出口(LLM 答的类别对上枚举 / 品牌翻拒)共用**同一份**落库形状:
    hit 七键定序是落库契约,分两处写就是加一个键漏改一处。
    ⚠ 后两键(`product_is` / `policy_quote`)是 2026-09-03 加的**排查面**:
    判错时要能分清是"本体认错"还是"条款引错"(`audit_why` 把 detail 原样摊开,
    加键即可见,不必再改渲染)。品牌翻拒那条出口是确定性后处理,`policy_quote`
    天然为空 —— 空值 `_fmt_hit` 本来就不打,不占版面。
    """
    return L3Result(
        verdict="reject",
        policy=policy,
        detail=detail,
        brand_verdicts=brand_verdicts,
        confidence=confidence,
        product_is=product_is,
        policy_quote=policy_quote,
        raw=raw,
        hits=[RuleHit(
            stage="L3",
            rule_code=f"llm_{_slug_category(policy)}",
            penalty=0,   # L3 不扣分, 直接决定 verdict
            detail={     # 七键定序是落库契约
                "policy": policy,
                "detail": detail,
                "confidence": confidence,
                "brand_verdicts": brand_verdicts,
                "prompt_version": resources.AUDIT_RULES_VERSION,
                "product_is": product_is,
                "policy_quote": policy_quote,
            },
        )],
    )


def parse_l3_reply(raw: dict, allowed: frozenset | set) -> L3Result:
    """输入:LLM JSON dict + 类别枚举(表内原拼写)→ 输出:规范化 L3Result。

    顺序即语义(规格 §3.3):

      1. 非 JSON / verdict 取值非法 → pending `llm_bad_json`(绝不默认放行);
      2. 品牌翻拒:任一 `brand_verdicts[].is_real_brand is True` 且 LLM 自述
         pass → **直接**改判 reject + `Intellectual Property` + detail
         「未授权引用品牌名 X」(确定性后处理,严格 `is True`,字符串 "true"
         不算;**不回头走第 4 步的枚举解析** —— 那会让枚举取不到时把确定的
         reject 降级成 pending);
      3. pass → `policy` 强制 `none`(pass 没有类别);
      4. reject → `policy` 经 `policy_names.resolve` 对枚举解析,命中回**表内
         原拼写**;**对不上 → pending `llm_bad_policy`**(不猜、不降级:猜出来
         的类别会一路落库、进飞书、进申诉口径,而没有任何东西会红);
      5. reject 落 1 条 L3 hit,rule_code = `llm_<policy slug>`,detail 七键定序
         `{policy, detail, confidence, brand_verdicts, prompt_version,
         product_is, policy_quote}`。

    `product_is`(本体)与 `policy_quote`(政策原句)不参与任何判定 —— 它们只
    是排查面(2026-09-03 所有者要求):**取不到就是 None,绝不因此改判**。
    """
    # ⚠ 非 dict 也走这条路(不是防御性编程,是**可达路径**):`llm_cache` 里
    # 若躺着一行坏值(历史脏数据 / 手工改过的 JSON),`cached` 拿回来的可能是
    # list/str/None —— 旧写法在 `raw.get(...)` 上抛 AttributeError,把"坏缓存"
    # 变成整轮崩,而正确处置与坏 JSON 完全一样:pending 待人工。
    if not isinstance(raw, dict) or not raw or "_raw" in raw:
        logger.warning("L3 LLM 返回非法 JSON:%r", str(raw)[:200])
        return _pending("L3 LLM 返回格式异常", "llm_bad_json",
                        {"raw": str(raw)[:MAX_RAW_SNIPPET]},
                        raw if isinstance(raw, dict) else {})

    verdict = str(raw.get("verdict") or "").strip().lower()
    if verdict not in _VALID_VERDICTS:
        # 【新系统修正】旧仓此处默认 pass(l3_llm.py:625-628)——事故面
        logger.warning("L3 verdict 非法:%r → pending(绝不默认放行)", verdict)
        return _pending("L3 verdict 取值非法", "llm_bad_json",
                        {"verdict": verdict, "raw": str(raw)[:MAX_RAW_SNIPPET]},
                        raw)

    detail = str(raw.get("detail") or "").strip()[:MAX_DETAIL] or None

    # 排查面两段:不参与判定,取不到就是 None(老缓存里没有这两个键,
    # 命中时照旧解析出结论 —— 缺排查信息不是坏 JSON,不许因此 pending)
    product_is = str(raw.get("product_is") or "").strip()[:MAX_PRODUCT_IS] or None
    policy_quote = (str(raw.get("policy_quote") or "").strip()[:MAX_POLICY_QUOTE]
                    or None)

    brand_verdicts = raw.get("brand_verdicts") or []
    if not isinstance(brand_verdicts, list):
        brand_verdicts = []

    confidence = str(raw.get("confidence") or "medium").strip().lower()
    if confidence not in _VALID_CONFIDENCE:
        confidence = "medium"

    policy = str(raw.get("policy") or "").strip()

    # ⭐ 品牌翻拒(合同 L3-7 照迁):任一命中词被判 is_real_brand=true → 整品
    # reject,即使 LLM 自己输出 pass。类别恒 `Intellectual Property` ——
    # 它是规则代码里唯一写死的政策名,装配时已对表(audit_rules.load_context)。
    # ⚠ **直接产出 reject,不回头走下面的枚举解析**:那是**确定性后处理**,
    #   不是 LLM 的答案 —— 再解析一次的话,枚举拿不到(测试里的空表、政策表
    #   临时读空)就会把"确认是真品牌"降级成 pending,而合同写的是 reject。
    real_brand_hits = [v for v in brand_verdicts
                       if isinstance(v, dict) and v.get("is_real_brand") is True]
    if verdict == "pass" and real_brand_hits:
        first = real_brand_hits[0].get("brand") or "?"
        logger.info("L3 verdict override: pass→reject, is_real_brand=true: %s",
                    [v.get("brand") for v in real_brand_hits])
        return _reject(resources.AUDIT_IP_POLICY,
                       f"{BRAND_OVERRIDE_PREFIX}{first}",
                       brand_verdicts, confidence, raw,
                       product_is=product_is, policy_quote=policy_quote)

    if verdict == "pass":            # pass 没有类别(prompt 也这么要求)
        return L3Result(verdict="pass", policy=NO_POLICY, detail=detail,
                        brand_verdicts=brand_verdicts, confidence=confidence,
                        product_is=product_is, policy_quote=policy_quote,
                        raw=raw)

    hit_policy = policy_names.resolve(policy, allowed)
    if hit_policy is None:
        # 不猜:`none`、自造类别、拼错的官方名全走这一路。计数进 run 摘要 ——
        # "LLM 答不出合法类别"是提示词/政策表出了问题的信号,不是单品的事
        bump("llm_bad_policy")
        logger.warning("L3 policy %r 不在类别枚举里 → pending(不猜类别)", policy)
        return _pending("L3 政策类别对不上枚举, 待人工复核", "llm_bad_policy",
                        {"policy": policy[:MAX_RAW_SNIPPET],
                         "detail": detail,
                         "product_is": product_is,
                         "policy_quote": policy_quote}, raw)

    return _reject(hit_policy, detail, brand_verdicts, confidence, raw,
                   product_is=product_is, policy_quote=policy_quote)


# =============================================================
# 入口
# =============================================================


def _log_result(asin: str, result: L3Result, *, cached: bool) -> L3Result:
    """输入:asin + L3Result → 输出:原样返回(只多打一行 INFO)。

    为什么每个产品都打一行(2026-09-03 所有者要求「输出有明细方便我们排查」):
    **pass 不落 hit**,本体与政策原句在库里没有任何落点 —— 而误放行恰恰是靠
    "它把本体认成了什么"才看得出来的。日志两处都到(屏幕 + `logs/<workflow>.log`,
    见 cli.py),dry-run 也照打(dry-run 一个字都不写库)。
    品牌只打**真品牌**那几个词(提示词已要求只输出这几个)。
    """
    brands = [v.get("brand") for v in result.brand_verdicts
              if isinstance(v, dict) and v.get("is_real_brand") is True]
    logger.info(
        "L3 %s %s%s 本体=%r 类别=%s 原句=%r 具体=%r 真品牌=%s 置信=%s",
        asin, result.verdict, "(缓存)" if cached else "",
        result.product_is, result.policy, result.policy_quote,
        result.detail, brands or "无", result.confidence)
    return result


def judge_l3(product, l1, l2, ctx, conn, *, phase0=None) -> L3Result:
    """输入:产品 + L1Info + L2Result + AuditContext + 连接(+ Phase0Result)
    → 输出:L3Result。

    调用方(audit_rules.audit_one)保证只对 L2 pass 的产品调用,本函数不再检查。
    流程:进程级 system prompt → 组 user prompt(上游三层软证据 + 本 PT 准入
    要求)→ llm_cache 查(键含 model/温度/max_tokens/purpose)→ 未命中则调
    chat_json → 解析。**pending 不写缓存**(旧仓同款:失败/异常/坏 JSON 都不写)。

    失败一律 pending(合同全局节):重试尽(RuntimeError)→ `llm_chain_exhausted`;
    其他异常(4xx / 坏 JSON 抛 ValueError 等)→ `llm_error`;
    坏 JSON / verdict 非法 → `llm_bad_json`;政策类别对不上 → `llm_bad_policy`。
    四者 penalty 均 0,分数保留 L2 值。
    """
    pt = l1.walmart_product_type or ""
    meta = (ctx.pt_meta.get(pt) or {}) if pt else {}
    notes = meta.get("notes")
    pt_notes = (str(notes).strip() or None) if notes else None
    req = meta.get("requirements")
    pt_req = (str(req).strip() or None) if req else None

    messages = [
        {"role": "system", "content": system_prompt(conn)},
        {"role": "user", "content": build_user_prompt(
            product, l1, l2, phase0=phase0, pt_notes=pt_notes,
            pt_requirements=pt_req)},
    ]
    allowed = policy_enum(ctx.known_policies)

    key = llm_cache.cache_key(messages, L3_TEMPERATURE, L3_MAX_TOKENS,
                              purpose=L3_PURPOSE)
    cached = llm_cache.get(conn, key)
    if cached is not None:
        return _log_result(product.asin, parse_l3_reply(cached, allowed),
                           cached=True)

    try:
        raw = _llm_api.chat_json(messages, temperature=L3_TEMPERATURE,
                                 max_tokens=L3_MAX_TOKENS, purpose=L3_PURPOSE)
    except RuntimeError as e:      # api/llm.py 重试尽 → 旧仓 F1 语义
        logger.error("L3 LLM 重试尽 for %s: %s —— verdict=pending 待人工复核",
                     product.asin, e)
        return _pending("LLM 全链路故障, 待人工复核", "llm_chain_exhausted",
                        {"error": str(e)[:MAX_ERROR_SNIPPET]},
                        {"error": str(e)[:MAX_ERROR_SNIPPET]})
    except Exception as e:         # noqa: BLE001 —— 4xx / 坏 JSON / 其他
        # 【新系统修正】旧仓此处 pass(l3_llm.py:776-793)——故障不该放行
        logger.error("L3 LLM 调用失败 for %s: %s —— verdict=pending", product.asin, e)
        return _pending(None, "llm_error",
                        {"error": str(e)[:MAX_ERROR_SNIPPET]},
                        {"error": str(e)[:MAX_ERROR_SNIPPET]})

    result = parse_l3_reply(raw, allowed)
    if result.verdict != "pending":
        llm_cache.put(conn, key, raw, purpose=L3_PURPOSE)
    return _log_result(product.asin, result, cached=False)


__all__ = [
    "L3Result",
    "L3_TEMPERATURE",
    "BRAND_OVERRIDE_PREFIX",
    "L3_MAX_TOKENS",
    "L3_PURPOSE",
    "NO_POLICY",
    "judge_l3",
    "load_policy_rows",
    "load_reason_categories",
    "system_prompt",
    "build_system_prompt",
    "build_user_prompt",
    "format_policy_block",
    "format_reason_categories",
    "summarize_evidence",
    "policy_enum",
    "missing_full_text",
    "STATS",
    "reset_stats",
    "parse_l3_reply",
    "reset_prompt_cache",
]
