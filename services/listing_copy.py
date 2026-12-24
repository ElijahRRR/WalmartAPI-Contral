"""上架文案清洗:发给沃尔玛之前把几种犯规的写法改掉(**只改字,不拒商品**)。

唯一调用方是 `mp_mapper`(标题、五点、凑数用的详情、LLM 填的属性)。审核**不读**清洗
后的文案 —— 审核要看见原话。

收词要有依据,两种都没有的不加:
  · 沃尔玛「Product details policy」点名(refdata/policy_pages/en/44-…):premium quality、
    best-selling、top rated、hot sale、free shipping、clearance,其他零售商的名字、
    外部网址,标题里的 `$`;
  · 2026-11-23 ~ 12-22 的真实下架:五点提亚马逊 55 条、标题 premium quality 19 条、
    heavy people 类 11 条、faux cashmere 类 8 条;12-09 按词清过一批标题
    (clearance / 单数 must have / `$` / 把 ideal 打成 deal,**按词扫、不看意思**)。
判拒还是改字:对商品的**宣称**、图片包装上多半也印着 → 审核拒(PFAS、美国制造);
只是文案措辞 → 在这里改。

没命中的文本**逐字节原样返回**;命中的只收拾改动处两侧的空格、逗号、空括号。
纯函数:不连库、不打接口、不读文件。
"""

import re
import unicodedata

# 逐字符折叠:长度不变,在折叠后的文本上找、在原文上改。卖家爱用花体字
# (𝐟𝐨𝐫 𝐡𝐞𝐚𝐯𝐲 𝐩𝐞𝐨𝐩𝐥𝐞)和弯引号,直接匹配会漏
_SAME = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2033": '"',
                       "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-",
                       "\u200b": " "})


def _fold(text: str) -> str:
    """输入:原文 → 输出:同样长度、花体与全角换成普通字母的文本(只用来匹配)。"""
    if text.isascii():
        return text
    out = []
    for ch in text.translate(_SAME):
        n = unicodedata.normalize("NFKC", ch) if ch >= "\x80" else ch
        out.append(n if len(n) == 1 else ch)
    return "".join(out)


def _join(left: str, right: str) -> str:
    """输入:删掉一段之后的左右两截 → 输出:接好的文本(收掉空括号、连着的标点、悬空的 and / of)。"""
    a, b = left.rstrip(), right.lstrip()
    if a and b and a[-1] in "([\u3010" and b[0] in ")]\u3011":
        return _join(a[:-1], b[1:])
    if not b or b[0] in ",;|.)]\u3011":
        a = re.sub(r"\s+(?:and|of|with|for|an?|&)$", "", a, flags=re.I).rstrip(" ,;|-\u2013\u2014")
    elif re.match(r"(?:for|in|to|on|at|when)\b", b, re.I):
        a = re.sub(r"\s+an?$", "", a, flags=re.I)
    if not a:
        b = re.sub(r"^(?:[\s,;:|.\u2013\u2014-]+|(?:and|&)\s+)+", "", b, flags=re.I)
    elif a[-1] in ",;|([\u3010":
        b = re.sub(r"^(?:and|&)\s+", "", b, flags=re.I)
    tight = not a or not b or b[0] in ",.;:)]\u3011" or a[-1] in "([\u3010"
    return f"{a}{'' if tight else ' '}{b}"


def _sub(text: str, rx: re.Pattern, repl=None) -> str:
    """输入:原文 + 规则(+ 替换函数,不给就是删除)→ 输出:改后的原文。"""
    out, last = "", 0
    for m in rx.finditer(_fold(text)):
        mid = text[last:m.start()]
        out = (out + mid) if last == 0 or repl else _join(out, mid)
        if repl:
            out += repl(m)
        last = m.end()
    if not last:
        return text
    return out + text[last:] if repl else _join(out, text[last:])


def _word(word: str):
    """输入:新词 → 输出:替换函数,大小写跟着原词走。"""
    def like(m: re.Match) -> str:
        old = [c for c in m.group(0) if c.isalpha()]
        if all(c.isupper() for c in old):
            return word.upper()
        return word[0].upper() + word[1:] if old[0].isupper() else word
    return like


# ── 标题、五点、属性都改 ────────────────────────────────────────────────────
_PREMIUM = re.compile(r"\bpremium[\s-]+quality\b", re.I)
# 拿体型称呼人:沃尔玛按 Offensive Content / Intolerance(body image)下架;尺码名
# 「big and tall」不下。men / adults / users 前面要有 for / support 这类词才算 ——
# 「heavy women's coat」「heavy users of coffee」说的不是体型
_SIZE = r"(?:tall(?:er)?|big(?:ger)?|larger?)"
_BIG = rf"(?:{_SIZE}\s*(?:(?:and|&|or|,)\s*)?)?"
_HEAVY = (r"(?:heavy(?:[\s-]?(?:weight|set))?|heavier|over-?weight|obese)"
          rf"(?:\s*(?:and|&|or|,)\s*{_SIZE})?")
_WHO, _WHO2 = r"(?:people|persons?|individuals?|folks)\b(?!')", r"(?:adults|men|women|guys|users)\b(?!'| of\b)"
_HEAVY_WHO = re.compile(
    rf"\b{_BIG}{_HEAVY}(?=[\s-]+{_WHO})"
    rf"|(?:(?<=\bfor )|(?<=\bsupport )|(?<=\bsupports )|(?<=\bgives )|(?<=\bfits ))"
    rf"{_BIG}{_HEAVY}(?=[\s-]+{_WHO2})", re.I)
# 「仿羊绒」本来就不是羊绒,换个词意思不变;光写 cashmere 是在宣称材质,不在这里改
_CASHMERE = re.compile(
    r"\b(?:faux|imitation|artificial|synthetic|simulated|fake)[\s-]+cashmere\b"
    r"|\bcashmere(?=[\s-]+(?:like|feel|touch)\b)", re.I)

# ── 只改标题 ────────────────────────────────────────────────────────────────
_HEAVY_FOR = re.compile(rf"\bfor\s+{_BIG}{_HEAVY}[\s-]+(?:{_WHO}|{_WHO2})", re.I)
_PROMO = re.compile(r"\b(?:best[\s-]?sell(?:ing|ers?)|top[\s-]rated|hot[\s-]sale|free[\s-]shipping)\b", re.I)
_MUST = re.compile(r"\bmust[\s-]+have\b", re.I)         # 复数 must haves 那天 0 件,不收
_DEAL = re.compile(r"(?<!great )(?<!good )(?<!best )(?<!hot )(?<!big )(?<!a )\bdeal(?= (?:for|as)\b)", re.I)
# clearance 讲空隙的换成 space(前面是尺寸或床底、门下这类位置,后面不接别的名词),
# 其余当清仓删掉
_GAP = re.compile(
    r"(?:\d\s*-?(?:\"|''|inch(?:es)?|in|cm|mm|ft)\.?\s+(?:[a-z-]+\s+)?"
    r"|\b(?:ample|zero|high|low|extra|more|full|adjustable|under-?bed|under|bed|door|toilet|shelf|floor"
    r"|ground|storage|head|height)\s+)(clearance)(?=\s*(?:[,.;|)]|$|(?:for|of|and|fits)\b))"
    r"|\band (clearance)(?= for\b)", re.I)
_CLEARANCE = re.compile(r"\bclearance\b", re.I)
_NUM = r"(\d[\d,]*(?:\.\d+)?\+?)"
_MONEY = re.compile(rf"\$\s?{_NUM}(?:\s*-\s*\$\s?{_NUM})?(?:\s+dollars?\b)?", re.I)
_JUNK_TAIL = re.compile(r"\s*\$\$[A-Z].*$")             # 「…, Black$$Sport & Recreation Other」
_SIGN = re.compile(r"(?<!\w)\$(?!\w)")

# ── 只管五点与详情 ──────────────────────────────────────────────────────────
# 亚马逊鹦鹉、雨林和它自家的设备不是在说平台
_AMAZON = (r"\bamazon\b(?!(?:'s)?\s+(?:parrots?|river|rain\s?forest|jungle|basin|sword|tribes?|birds?"
           r"|green|forest|warriors?|basics|alexa|echo|fire|kindle)\b)")
_ELSEWHERE_SRC = rf"{_AMAZON}|https?://\S+|\bwww\.\S+|[\w.+-]+@[\w-]+\.\w+|\b[\w-]{{3,}}\.com\b"
_ELSEWHERE = re.compile(_ELSEWHERE_SRC, re.I)
_PAREN = re.compile(rf"[(\[][^()\[\]]{{0,90}}?(?:{_ELSEWHERE_SRC})[^()\[\]]{{0,90}}[)\]]", re.I)
# 同一条里讲亚马逊页面怎么点的句子,没写亚马逊三个字也跟着删(只在这条提到亚马逊时才看)
_PAGE_STEPS = re.compile(r"contact seller|seller contact|\byour (?:orders|messages|account)\b|search box", re.I)
_STEP_LIST = re.compile(r"\b1\. .*\b2\. ")
# 句号后面接小写字母的不算断句(「etc.) when you …」「3.7''」「0.24 inch」);分号算
_END = re.compile(r"[.!?]+[)\"']?(?=\s+[^a-z\s]|[A-Z(]|\s*$)|;(?=\s)|[\u3002\uff01\uff1f\uff1b]")
_HEAD = re.compile(r"\s*(?:[^\w\s\u3010\[(]+\s*)?(?:\u3010[^\u3011]{1,90}\u3011|\[[^\]]{1,90}\]"
                   r"|[^.:!?\u3010\u3011]{2,70}[:\uff1a])\s*")
# 靠上一句才成立的话跟着一起删。「If damaged, contact us … We will send a replacement」只删前半,
# 就成了对所有订单的退换承诺
_DANGLING = re.compile(
    r"(?:this means|that means|this way|that way|so that|to help|no questions asked|include your"
    r"|we(?:'ll| will) (?:\w+ly )?(?:send|issue|refund|replace))\b", re.I)
_MIN_LEFT = 20                      # 删完只剩小标题或半句话,整条不要
# 采集带进来的页面残留:排名行、图片占位、版块小标题
_RANK = re.compile(r"\s*(?:best sellers rank\b.*|#[\d,]+\s+in\s?\S.*)$", re.I)
_IMAGE = re.compile(r"\[Image:[^\]]*\]", re.I)
_LABEL = re.compile(r"\s*(?:product description|from the (?:brand|manufacturer))\s*$", re.I)


def clean_words(text: str) -> str:
    """输入:任意一段文案 → 输出:换掉三种写法后的文本(没命中原样返回)。

    premium quality → quality;heavy people → big and tall people;faux cashmere → plush。
    """
    for rx, new in ((_PREMIUM, "quality"), (_HEAVY_WHO, "big and tall"), (_CASHMERE, "plush")):
        text = _sub(text, rx, _word(new))
    return text


def clean_title(text: str) -> str:
    """输入:商品标题 → 输出:去掉犯规写法的标题(没命中原样返回)。"""
    s = _JUNK_TAIL.sub("", str(text or ""))
    for rx in (_PREMIUM, _HEAVY_FOR, _PROMO, _MUST):
        s = _sub(s, rx)
    space = _word("space")
    s = _sub(s, _GAP, lambda m: m.group(0)[:-9] + space(re.match(".*", m.group(1) or m.group(2))))
    s = _sub(_sub(s, _CLEARANCE), _DEAL, _word("ideal"))
    s = _sub(s, _MONEY, lambda m: f"{m.group(1)}{'-' + m.group(2) if m.group(2) else ''} Dollar")
    return clean_words(_SIGN.sub("Dollar", s))


def _drop_elsewhere(text: str) -> str:
    """输入:一条五点 → 输出:删掉叫买家去亚马逊 / 某网址的整句(写在括号里的只删括号)。"""
    s = _sub(text, _PAREN)
    f = _fold(s)
    if not _ELSEWHERE.search(f):
        return s
    if _STEP_LIST.search(f) and _PAGE_STEPS.search(f):
        return ""                               # 整条是「第一步点哪、第二步点哪」
    head = _HEAD.match(f)
    at = head.end() if head and not _ELSEWHERE.search(head.group(0)) else 0
    ends = [m.end() for m in _END.finditer(f, at)]
    if not ends or ends[-1] < len(s):
        ends.append(len(s))
    spans = list(zip([at] + ends[:-1], ends))
    hit = [bool(_ELSEWHERE.search(f[a:b]) or _PAGE_STEPS.search(f[a:b])) for a, b in spans]
    keep = []
    for i, (a, b) in enumerate(spans):
        # 「有问题吗?」的下一句删了,它就没头没尾
        orphan = (f[a:b].rstrip().endswith("?") and any(hit[i + 1:i + 2])
                  or i > 0 and hit[i - 1] and bool(_DANGLING.match(f[a:b].strip())))
        if not hit[i] and not orphan:
            keep.append(s[a:b].strip())
    body = " ".join(keep).strip(" ;\uff1b")
    return f"{s[:at]}{body}".strip() if len(body) >= _MIN_LEFT else ""


def clean_line(text: str) -> str:
    """输入:一条五点 → 输出:改好的五点(没命中原样返回;整条都不能留返回空串)。"""
    text = str(text or "")
    return "" if _RANK.match(_fold(text)) else clean_words(_drop_elsewhere(text))


def clean_long(text: str) -> str:
    """输入:详情长文 → 输出:去掉图片占位、版块标题、排名行,并逐行清洗后的长文。

    详情只在五点不够时拆句补进载荷,补进去的就是发出去的。
    """
    lines = (_IMAGE.sub(" ", ln) for ln in str(text or "").split("\n"))
    return "\n".join(x for x in (clean_line(ln) for ln in lines if not _LABEL.match(ln)) if x.strip())
