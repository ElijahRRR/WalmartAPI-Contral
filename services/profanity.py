"""粗口的字面识别(审核 L0 用;只收「谁看都是粗口」的那几个词族)。

沃尔玛政策原文(refdata/policy_pages/en/25-offensive-content.md,Inappropriate 节
Prohibited 列):「Items containing profanity or recognizably vulgar language」。

**打码的也算。** 同一节 Allowed 列写着 "visible expletives in which the word is edited
to conceal the profanity" 可以卖,实际执行正相反:2026-12 逐件看过图文的 295 件冒犯类
下架里,42 件是打码 / 缩写 / 遮挡的粗口(Holy Sh*t、You F*cking Did It)。按实际执行判。
同一份数据量过误伤:本模块在 295 件里命中 24 件,在 4,238 件在架商品全文、5.2 万条没
出过事的标题里命中 0 件。

只收四个词族(f-word / s-word / a-hole / c-word)及其打码写法。**下面这些故意不收**,
交给 L3 看整句:
  · bitch / bastard / cock / tits / pussy:有正经词义(母犬、粗齿锉刀、山雀、柳芽);
  · damn / hell / crap / badass:弱脏字,在架卖着的有;
  · 谐音、首字母缩写(F-Caw-F、F This S、FTS):要懂那个梗才认得出。
书与影音不归这里管(政策允许 Books/media that contain profanity),由调用方按类目跳过。
纯函数:不连库、不打接口、不读文件。
"""

import html
import re
import unicodedata

# 采集来的描述里混着 `[Image: https://m.media-amazon.com/images/I/51X-P-FUqTL.jpg]`,
# 图片名是随机串,不先去掉就会撞出"粗口"
_URL = re.compile(r"(?:https?://|www\.)[^\s\]\)>\"']+", re.I)
_TAG = re.compile(r"</?[a-z][^<>]*>", re.I)
_ZERO = re.compile("[\u00ad\u200b-\u200f\u2060\ufeff]")

# 打码符。⚠ 不收 `&` `-` `.` `_` 空格 `/`:F&K、°F/°C、F-150、F (UL 会成片误中
_M = "[*#@!%\u2022\u25cf\u25a0-\u25a3\u2580-\u2593\u2605\u2606\u2731\u00d7]"
_END = r"(?![A-Za-z])"
_ING = r"(?:s|z|ed|er|ers|in|in'|ing|ings|face|head|off|up)?"

_PATTERNS = (
    # f-word:明写(允许拉长:fuuuck);不收 "fuk"(福 / 地名 Fukuoka)
    rf"(?<![A-Za-z])(?:mother|cluster|un)?f+u+c+k+{_ING}(?:ery|able|wit|ton)?{_END}",
    # f*ck f**k fu*k f@!k f#ck fuc* f***ing;必须有打码符
    rf"(?<![A-Za-z0-9])(?:mother|cluster|un)?f{_M}{{1,3}}c?k{_ING}{_END}",
    rf"(?<![A-Za-z0-9])(?:mother|cluster|un)?fu{_M}{{1,2}}k?{_ING}{_END}",
    rf"(?<![A-Za-z0-9])(?:mother|cluster|un)?fuc{_M}{_ING}{_END}",
    rf"(?<![A-Za-z0-9])f{_M}{{2,4}}(?:ing|in'|in|ed|er|s)?{_END}",
    # 省元音 / 换字母:fck fcking fxxk fvck fking phuck
    rf"(?<![A-Za-z0-9])(?:mother)?(?:fck|fxxk|fxck|fvck|phuck){_ING}(?![A-Za-z0-9]|-\d)",
    rf"(?<![A-Za-z0-9])f(?:k|cc?k)(?:ing|in'|in)(?![A-Za-z0-9])",
    # s-word:shiitake / shih tzu / Shitou 不中(后面还有字母就不算)
    rf"(?<![A-Za-z])(?:bull|horse|chicken|dip|bat|ape|dumb|holy)?sh+i+t+"
    rf"(?:s|ty|tier|show|shows|head|heads|less|storm|list|faced|hole|load|ting|ter|ters)?{_END}",
    rf"(?<![A-Za-z0-9])(?:bull|holy)?s(?:h{_M}{{1,2}}|{_M}{{1,2}}i|{_M}{{2}})t(?:s|ty|show|head)?{_END}",
    # a-hole / c-word
    rf"(?<![A-Za-z])ass+-?hole+s?{_END}",
    rf"(?<![A-Za-z0-9])(?:a{_M}{{1,2}}-?hole|as{_M}-?hole|assh{_M}le)s?{_END}",
    rf"(?<![A-Za-z])cunts?{_END}",
    rf"(?<![A-Za-z0-9])c{_M}nts?{_END}",
)
_RE = re.compile("|".join(f"(?:{p})" for p in _PATTERNS), re.I)


def _norm(text) -> str:
    """输入:原始文案(可带 HTML / 实体 / 全角 / 图片链接)→ 输出:可扫描的文本。"""
    s = html.unescape(html.unescape(str(text or "")))
    s = _TAG.sub(" ", _URL.sub(" ", _ZERO.sub("", s)))
    return re.sub("[\u2018\u2019\u02bc`]", "'", unicodedata.normalize("NFKC", s))


def find(text) -> str | None:
    """输入:一段文案 → 输出:第一个粗口片段(带前后各 30 字符),没有给 None。"""
    s = _norm(text)
    m = _RE.search(s)
    if not m:
        return None
    return re.sub(r"\s+", " ", s[max(0, m.start() - 30):m.end() + 30]).strip()


def scan(fields: dict) -> list[tuple[str, str]]:
    """输入:{字段名: 文案或文案列表} → 输出:[(字段名, 粗口片段)],按字段顺序。"""
    out = []
    for name, value in fields.items():
        for part in value if isinstance(value, (list, tuple)) else [value]:
            hit = find(part)
            if hit:
                out.append((name, hit))
    return out


__all__ = ["find", "scan"]
