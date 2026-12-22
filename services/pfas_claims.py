"""PFAS 类「不含」宣称的字面识别(审核 L0 与上架载荷两道闸共用的唯一判据)。

沃尔玛政策原文(refdata/policy_pages/en/27-pfas-chemicals.md,Prohibited 列):
  「Any products that contain "PFAS-Free", "PFOA-Free", "PFOS-Free", "PTFE-Free"
    or other similar claim in the product title, product description or in any
    product images」
禁的是**写出来的这句话**,与商品是什么、是否真的不含 PFAS 都无关 —— 所以能用
字面规则判,不必问 LLM。生产实证(2026-11):玻璃保鲜盒,标题干净,五点写
"PFAS-free"、描述写 "NO PFAS or BPA"、上架时 LLM 自己又往
`state_chemical_disclosure` 里写了一句 "It is BPA-free and PFAS-free.",次日被删。

**认宣称句式,不认裸词**。下面这些不算,都有测试钉着:
  · PTFE / Teflon 当材料写(生料带、涂层、球阀密封座、鼠标脚贴);
  · 净水滤芯 "Removes PFAS, lead"、检测试纸 "PFAS test kit";
  · 反声明与披露 "not PFAS-free"、"contains PTFE"。
⚠ 说**水**不含的 "drinking water free of PFAS" 照拦:政策按「文案里出现这句话」
判,没有给净水留口子,而放过的代价是下架加删除。
图片上的字扫不到(视觉审核默认关),这是已知盲区。

⚠ **逐字段调用 `find`**,别把标题/五点/描述拼成一串再扫:清单句式会跨字段把
「free from rust」和下一条的「PTFE coating」连成一句。
纯函数:不连库、不打接口、不读文件。
"""

import html
import re
import unicodedata

# ── 归一化 ──────────────────────────────────────────────────────────────────
_ZERO = re.compile("[\u00ad\u200b-\u200f\u2060\ufeff]")
# ™ 与上标脚注要在 NFKC **之前**换成空格:NFKC 会把 ™ 展开成 "TM",词边界就没了
_MARK = re.compile("[™®©℠†‡*\u00b9\u00b2\u00b3]")
_BLOCK = re.compile(r"</?(?:br|p|li|ul|ol|div|tr|td)\b[^<>]*>", re.I)
_TAG = re.compile(r"</?[a-z][^<>]*>", re.I)
_DASH = re.compile("[\u2010-\u2015\u2212\ufe58\ufe63\uff0d]")
_DOTTED = re.compile(r"\bP\.\s?(?:F\.\s?(?:A|O)\.\s?(?:S|A)|T\.\s?F\.\s?E)\b\.?", re.I)

_ABBR = re.compile(r"\b(?:e\.g|i\.e)\b\.?", re.I)
_LEAD_IN = re.compile(r"(?<=\bfree (?:from|with))\s*\n\s*|(?<=\bfree of)\s*\n\s*", re.I)


def _norm(text) -> str:
    """输入:原始文案(可带 HTML / 实体 / 全角 / 特殊连字符)→ 输出:可扫描的文本。"""
    s = html.unescape(html.unescape(str(text or "")))
    s = _TAG.sub(" ", _BLOCK.sub("\n", _MARK.sub(" ", _ZERO.sub("", s))))
    s = _DASH.sub("-", unicodedata.normalize("NFKC", s))
    s = re.sub("[\u2018\u2019\u02bc`]", "'", s)
    s = re.sub("[\u201c\u201d\"]", "", s).replace("_", " ")
    s = re.sub(r"[^\S\n]+", " ", s)
    s = _DOTTED.sub(lambda m: re.sub(r"[.\s]", "", m.group(0)), s)
    s = _ABBR.sub(lambda m: m.group(0).replace(".", ""), s)     # e.g. 的点不是句号
    s = _LEAD_IN.sub(": ", s)                   # 「Free from\n- PFAS」是同一句
    return re.sub(r":\s*\n\s*", ": ", s)


# ── 物质词 ──────────────────────────────────────────────────────────────────
# 前四个是政策逐字点名的;PFC / Teflon / forever chemicals / 全称靠原文的
# "or other similar claim"。只说「无氟」(fluorine-free)的不收:政策没有依据
_SUB = (r"(?:PF(?:AS|OA|OS)|PTFE|PFTE|PFCs?|Teflon"
        r"|(?:per|poly)-? ?(?:and|&) ?-?(?:per|poly)-?fluoro-?alkyl(?: substances?)?"
        r"|per-?fluorinated (?:chemicals?|compounds?)|forever[ -]chemicals?)"
        r"(?:'?s)?(?![A-Za-z0-9])")
_HAS_SUB = re.compile(r"PF(?:AS|OA|OS|C|TE)|PTFE|Teflon|fluoro-?alkyl"
                      r"|per-?fluorinated|forever[ -]chemical", re.I)
#: 也是正经卖点材料 / 别的行业的缩写(PFC = 电源的功率因数校正),判得更严
_MATERIAL = re.compile(r"PTFE|Teflon|PFTE", re.I)
_AMBIGUOUS = re.compile(r"PTFE|Teflon|PFTE|PFCs?$", re.I)

# ── 词表:判「这一串是不是在列有害物」。**白名单**:PTFE 前后夹着表外的词
#    (drips / silicone / durable)就是在说产品本身,不是在列不含什么 ──────────
_CHEM_WORDS = frozenset("""
bpa bpas bps bpf bisphenol pvc vinyl pfas pfoa pfos pfcs pfc ptfe pfte pfoas teflon
forever lead cadmium mercury nickel arsenic chromium aluminum aluminium heavy metal
metals phthalate phthalates dehp formaldehyde melamine latex paraben parabens nmp nep
apeo toxin toxins chemical chemicals substance substances compounds plastic plastics
petroleum glue flame retardant retardants fluorine fluorocarbon fluorocarbons genx
""".split())
_FILLER_WORDS = frozenset("""
a an any all of and or nor the other added intentionally potentially harmful toxic
hazardous dangerous nasty unhealthy synthetic traditional conventional with made using
use used containing contain contains coating coatings nonstick non stick like such as
including eg ie etc from
""".split())
#: 净水 / 过滤类文案里「去掉了什么」的宾语清单,只用来认 "Reduces chlorine, PFAS…"
_WATER_WORDS = frozenset("""
up to over more than out from most taste odor odors smell chlorine chloramine
chloramines sediment sediments bacteria virus viruses contaminant contaminants
impurities pesticide pesticides herbicide herbicides microplastic microplastics
fluoride nitrate nitrates rust sand limescale scale particles pharmaceuticals asbestos
iron copper zinc uranium manganese vocs voc tds bad unpleasant hard water drinking tap
your in
""".split())


def _only(text: str, *vocab) -> bool:
    """输入:一小段文本 + 词表 → 输出:里面的词是否全在词表内(数字与标点不计)。"""
    return all(any(w in v for v in vocab)
               for w in re.findall(r"[a-z]+", text.lower()))


# ── 句式 A:X-free / X, Y and Z free ─────────────────────────────────────────
_GLUED = re.compile(r"(?<![A-Za-z])(?:PF(?:AS|OA|OS)|PTFE)free\b", re.I)
_SUB_AT = re.compile(rf"(?<![A-Za-z0-9]){_SUB}", re.I)
_FREE = re.compile(
    r"(?<![A-Za-z])free(?! (?:of|from|ship\w*|deliver\w*|returns?|replace\w*)\b)"
    r"(?![A-Za-z])", re.I)
_SEP = re.compile(r",|/|&|\+|\(|\)|\band\b|\bor\b", re.I)
_CLAUSE_END = re.compile(r"[.;!?\n|•:]")
_NOUN = re.compile(r"^(?:toxic |harmful )?(?:chemicals?|substances?|coatings?)$", re.I)
_LIST_SPAN = 160                 # 物质词到 free 的最大字符数(同句内)
_ITEM_WORDS = 3                  # 清单里每一项最多几个词,再长就不是清单了


def _suffix_claims(s: str):
    """输入:归一后文本 → 输出:逐个产出「物质词 …(清单)… free」的原短语。

    ⚠ 不写成一条带嵌套重复的正则:那种写法在长清单上是指数级回溯(实测
    5,500 字符 6 秒),审核一轮扫几十万个品,一条脏文案就能卡死一个 worker。
    """
    last = 0
    for m in _SUB_AT.finditer(s):
        if m.start() < last:            # 上一条宣称里的第二个物质词,不重复报
            continue
        tail = s[m.end():m.end() + _LIST_SPAN]
        stop = _CLAUSE_END.search(tail)
        tail = tail[:stop.start()] if stop else tail
        f = _FREE.search(tail)
        if not f:
            continue
        between = tail[:f.start()]
        first, *rest = [x.strip(" -") for x in _SEP.split(between)]
        if (first and not _NOUN.match(first)) or any(
                len(x.split()) > _ITEM_WORDS for x in rest):
            continue
        end = m.end() + f.end()
        if _is_suffix_claim(s, m, between, s[m.start():end]):
            last = end
            yield s[m.start():end]


def _is_suffix_claim(s: str, m, between: str, hit: str) -> bool:
    """输入:全文 + 物质词匹配 + 它到 free 之间的文本 + 整段 → 输出:算不算宣称。"""
    left = s[max(0, m.start() - 90):m.start()]
    if _NOT_FREE.search(left):
        return False
    if not _SEP.search(between):
        # 紧邻的 "PFAS-free":free 修饰的就是它。只有空格相连时还要防五点被拼成
        # 一段("…reduces PFAS" + "Free gift box")
        return "-" in between or not _removes(left, contains=False)
    # 清单:free 可能只修饰最后一项
    if _TOPIC.search(hit) or _removes(left):
        return False
    if _AMBIGUOUS.match(m.group(0)):
        # "PTFE (asbestos-free)":括号里说的是别的物质,PTFE 是材料。括号里真有
        # PFOA 的("Teflon (BPA & PFOA free)")由 PFOA 自己那一轮命中
        return (not between.lstrip().startswith("(")
                and _only(between, _CHEM_WORDS, _FILLER_WORDS)
                and not _MADE_WITH.search(left) and bool(_JOINED.search(between)))
    return True


# ── 句式 B:no / free of / without / does not contain … X ────────────────────
_HEAD = re.compile(
    r"(?<![A-Za-z0-9])(?:free(?:dom)?[ -]*(?:of|from)|(?:de)?void of|no|zero|without"
    r"|neither|nor|sin|sans|w/o|libres? de)(?![A-Za-z])"
    r"|(?:\bnot|n't|\bnever|\bcannot) (?:(?:be|been|ever|intentionally) )?"
    r"(?:contain|us|includ|add|ma[dk]e|hav|coat|treat|releas|leach|emit)\w*"
    r"|不含有?|无|\U0001F6AB|[❌✖✗✘]", re.I)
_HEAD_SPAN = 160                 # 否定词到物质词的最大字符数(同句内)
_SENTENCE_END = re.compile(r"[.;!?\n|•]")
# ── 句式 C:non-PFAS / 0% PFAS;句式 D:PFAS not added / PFAS: None ──────────
_NEAR = re.compile(
    rf"(?<![A-Za-z0-9./])(?:non[ -]?|0 ?%? ){_SUB}(?P<tail>[^.;!?\n|•]{{0,30}})", re.I)
_POST = re.compile(
    rf"(?<![A-Za-z0-9]){_SUB} ?(?:(?:is|are|was|were) )?"
    r"(?:(?:not|never) (?:\w+ )?(?:added|used|present|detected)"
    r"|[:=?] ?(?:no|none|zero|0%?|false|not detected)\b)", re.I)

# ── 排除 ────────────────────────────────────────────────────────────────────
#: 否定词与物质词之间出现这些 = 已经换了话题("No sticking with PTFE coating")
_TOPIC = re.compile(
    r" - |\b(?:lined|features?|featuring|has|is|are|provid\w+|ensur\w+|offers?|while"
    r"|but|thanks|our|built|constructed|crafted|stay|via|due|because|allow\w*"
    r"|mak(?:es|ing)|remov\w+|reduc\w+|filter\w*|eliminat\w+|block\w*|test\w*|for|so"
    r"|needed|sticking|scratch\w*|leaks?|rust|burrs?|knots?|stain\w*|oil|smell|need)\b",
    re.I)
#: 物质词后面跟着这些 = 说的是一个部件 / 用品("No Teflon tape needed")
_PART = re.compile(
    r"^[ -]*(?:thread\w*|plumber\w*|pipe|tapes?|seal\w*|paste|tub\w+|hoses?|gaskets?"
    r"|sheets?|bearings?|grease|filters?|test\w*|kits?|removal|reduction"
    r"|(?:\w+ ){0,2}(?:needed|required|necessary)|function|products?|-?\d+)\b", re.I)
_MADE_OF = re.compile(
    r"^[ -]*(?:coat\w*|lin(?:ed|er)|nonstick|non-stick|surface|finish)\b", re.I)
_COATED = re.compile(r"^[ -]*coated\b", re.I)
#: 去除 / 检测 / 含有某物质的**动词**。⚠ 只收动词形态:词干写法会把 containers、
#: tested、coffee filters 也当成动词,「glass containers are BPA, PFAS, and lead free」
#: 就漏过去了 —— 而保鲜盒正是出事的品类
_REMOVE_VERB = re.compile(
    r"\b(?:remov(?:es?|ing|al(?: of)?)|reduc(?:es?|ing|tion(?: of)?)"
    r"|(?<!coffee )(?<!paper )(?<!tea )(?<!reusable )filters?(?: out)?|filtering"
    r"|eliminat(?:es?|ing)|targets?|detects?|tests? for|contains?|captur(?:es?|ing)"
    r"|absorbs?)\b", re.I)
_CLAUSE_TAIL = re.compile(r"[^.;:!?\n|•]*$")
_MADE_WITH = re.compile(r"\b(?:with|of|material:?)\b[^.;!?\n|•,]{0,30}$", re.I)
#: "is not PFAS-free" 是反声明;"not only PFAS-free" 仍是声明
_NOT_FREE = re.compile(
    r"(?:\bnot|n't|\bcannot|\bnever)\s(?!only)(?:[\w%]+ ){0,3}$", re.I)
_JOINED = re.compile(r"&|/|\+|\(|\band\b|\bor\b", re.I)
_DO_NOT_USE = re.compile(
    r"(?:^|[.!:;\n]\s*|please )(?:do not|don't|never) use$", re.I)
#: "Say no to PFAS"、"no worries about PFAS":没有声称不含
_NOT_ABOUT = re.compile(r"^\s*(?:to|worr\w+|concerns?)\b", re.I)


def _removes(left: str, contains: bool = True) -> bool:
    """输入:物质词左侧文本(+ 「含有」算不算)→ 输出:它是不是「去除 / 检测 /
    含有」的宾语之一。"""
    clause = _CLAUSE_TAIL.search(left).group(0)
    return any((contains or not v.group(0).lower().startswith("contain"))
               and _only(clause[v.end():], _CHEM_WORDS, _FILLER_WORDS, _WATER_WORDS)
               for v in _REMOVE_VERB.finditer(clause))


def _negated(s: str, h) -> str | None:
    """输入:全文 + 否定词匹配 → 输出:「否定词 … 物质词」原短语(不算宣称 None)。"""
    left, word = s[max(0, h.start() - 40):h.start()], h.group(0).lower()
    is_free = word.startswith("free")
    if is_free and _NOT_FREE.search(left):
        return None
    rest = s[h.end():h.end() + _HEAD_SPAN + 60]
    stop = _SENTENCE_END.search(rest)
    rest = rest[:stop.start()] if stop else rest
    for m in _SUB_AT.finditer(rest):
        mid, tail = rest[:m.start()].lstrip(" :-"), rest[m.end():]
        if len(mid) > _HEAD_SPAN or _TOPIC.search(mid) or _NOT_ABOUT.match(mid):
            return None
        if _MATERIAL.match(m.group(0)) and (
                not _only(mid, _CHEM_WORDS, _FILLER_WORDS)      # No drips, durable PTFE
                or (mid.rstrip().endswith(",") and _MADE_OF.match(tail))
                or (mid.strip() and _COATED.match(tail))        # a Teflon-coated blade
                or _DO_NOT_USE.search(left + h.group(0))):      # Do not use PTFE …
            continue            # 这个 PTFE 是材料;同一句后面还可能列着 PFOA
        if _PART.match(tail) or (m.group(0).upper() == "PFC" and not is_free):
            return None         # "without PFC" 是电源的功率因数校正
        return s[h.start():h.end() + m.end()]
    return None


def find(text) -> list[str]:
    """输入:一个字段的原始文本 → 输出:命中的宣称原短语(空 = 没有)。"""
    s = _norm(text)
    if not _HAS_SUB.search(s):
        return []
    out = [m.group(0) for rx in (_GLUED, _POST) for m in rx.finditer(s)]
    for m in _NEAR.finditer(s):
        if not _PART.match(m["tail"]):
            out.append(s[m.start():m.start("tail")])
    out.extend(_suffix_claims(s))
    out.extend(x for h in _HEAD.finditer(s) if (x := _negated(s, h)))
    return [re.sub(r"\s+", " ", x).strip() for x in out]


def scan(value, path: str = "") -> list[tuple[str, str]]:
    """输入:文本 / 列表 / 嵌套 dict → 输出:[(字段路径, 宣称短语)],逐个叶子扫。

    审核侧喂 {title, bullet_points, long_description},上架出口喂整份载荷。
    只扫**值**不扫键名:键名是沃尔玛 spec 定的,不是我们写的宣称。
    """
    if isinstance(value, dict):
        return [x for k, v in value.items()
                for x in scan(v, f"{path}.{k}" if path else str(k))]
    if isinstance(value, (list, tuple)):
        return [x for i, v in enumerate(value) for x in scan(v, f"{path}[{i}]")]
    return [(path, c) for c in find(value)] if isinstance(value, str) else []


def drop_claims(attrs: dict) -> tuple[dict, list[str]]:
    """输入:LLM 写的属性 → 输出:(去掉带宣称的值之后的属性, 被去掉的字段名)。

    列表只删带宣称的那几项,其余整字段删(改写句子等于替厂商造一句新话)。
    删掉的必填字段由 `mp_conform.fill_missing_required` 按 spec 补默认值。
    """
    out, dropped = {}, []
    for k, v in (attrs or {}).items():
        if not scan(v):
            out[k] = v
            continue
        dropped.append(k)
        if isinstance(v, list):
            keep = [x for x in v if not scan(x)]
            if keep:
                out[k] = keep
    return out, dropped
