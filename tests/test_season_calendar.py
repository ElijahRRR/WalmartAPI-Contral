"""季节日历(services/season):数据目录里那份 CSV 怎么读、怎么推到今年,带季节词的候选什么时候先不上,在架的怎么才算过了季。

守的是:写错一处整份不用、而且说得出哪一行;往年的结束日推得出今年每一段从哪天到哪天;拦的和下的都要标题开头认得出是季节货,下的还要认得准;
下架每一样都得对得上(缺一样就留着,说得出缺哪一样);下掉的不会第二天又放进来;换一个词、换一年里别的时候,结论一模一样。
**这里的词和日子都是编的**:真的那一份日历是所有者的数据,不进仓库。
"""

import datetime as dt
import random
import re
from dataclasses import replace
from itertools import groupby, permutations
from pathlib import Path

import pytest

from registry import paths
from services import product_pool, season, store_review as sr
from services.season import Mark, Off, Span, Tide
from tests.test_season import _NAMES
from tests.test_store_review import LIMIT, _open, _row
from workflows import store_review as wf

_REAL = paths.season_calendar_file            # conftest 会把它换成临时目录里的一份:专测真函数的用例用这个

D = dt.date.fromisoformat
TODAY, WEEK = D("2026-12-29"), D("2026-12-21")            # 周二;排名收到上一周
JULY, JUNE = D("2026-07-07"), D("2026-06-29")             # 另一个站的日子
E = D("2026-05-30")                                       # `blorp fnarg` 这一季结束的那个周六
CAT = "Home & Kitchen"
HEAD = "搜索词,别的写法,单独出现不算、要再配一个词,只拦候选、不拿它下架,往年旺季结束的那个周六,旺季一般几周"
days, weeks = (lambda n: dt.timedelta(days=n)), (lambda n: dt.timedelta(weeks=n))      # noqa: E731


def _m(term, ends, length, also=(), alone=True, soft=False) -> Mark:
    """日历里的一行。`ends` 是空格隔开的几个结束日。"""
    forms = tuple(tuple(season._tokens(x)) for x in (term, *also))
    return replace(season._mark(term, forms, alone, sorted(map(D, ends.split())), length), soft=soft)


BLORP = _m("blorp fnarg", "2024-06-01 2025-05-31 2026-05-30", 6)
ZIMBLE = _m("zimble", "2024-01-06 2025-01-04 2026-01-03", 9)                             # 一季跨着年底
SNARF = _m("snarf day", "2024-03-23 2025-02-22 2026-03-07", 6, ("snarfs day",))          # 每年日子不固定的
WIBBLE = _m("wibble", "2024-01-06 2025-01-18 2026-01-03", 7, alone=False)
GLORP = _m("glorp", "2026-05-30", 6)                                                    # 只有一年
QUUX = _m("quux mat", "2024-02-24 2025-05-31 2026-05-30", 6)                            # 各年差了一个季度以上
MARKS = (BLORP, ZIMBLE, SNARF, WIBBLE, GLORP, QUUX)
ROWS = ("blorp fnarg,,,,2024-06-01 / 2025-05-31 / 2026-05-30,6", "zimble,,,,2024-01-06 / 2025-01-04 / 2026-01-03,9",
        "snarf day,snarfs day,,,2024-03-23 / 2025-02-22 / 2026-03-07,6", "wibble,,要,,2024-01-06/2025-01-18/2026-01-03,7",
        "glorp,,,,2026-05-30,6", "quux mat,,,,2024-02-24/2025-05-31/2026-05-30,6")


def _file(tmp_path, *rows, head=HEAD, encoding="utf-8") -> Path:
    path = tmp_path / "calendar.csv"
    path.write_text("\n".join((head, *rows)) + "\n", encoding=encoding)
    return path


# ── 文件 ────────────────────────────────────────────────────────────────────

def test_the_calendar_lives_in_the_data_directory_not_in_the_repository(monkeypatch, tmp_path):
    monkeypatch.setenv("WALMART_DATA_ROOT", str(tmp_path))
    assert _REAL() == tmp_path / "reference" / "season_calendar" / "season_calendar.csv"
    monkeypatch.delenv("WALMART_DATA_ROOT")
    repo = Path(__file__).resolve().parent.parent
    assert repo not in _REAL().parents
    assert not [p for d in (".", "refdata", "docs", "tests") for p in (repo / d).glob("season_calendar*.csv")]


def test_only_six_columns_are_read(tmp_path):
    assert season.read_calendar(_file(tmp_path, *ROWS), TODAY) == (MARKS, "")
    # 有 BOM、列的次序不同、格子两边有空格、另有别的列(里面写什么都行)、有一行比表头多几格、有空行:读出来一样
    head = " 旺季一般几周 ,备注,搜索词,往年旺季结束的那个周六,别的写法, 单独出现不算、要再配一个词,只拦候选、不拿它下架,备注"
    odd = ["6,2026-13-99,blorp fnarg , 2024-06-01/2025-05-31 /2026-05-30 ,,,,x,多,出来", "9,,zimble,2024-01-06 / 2025-01-04 / 2026-01-03,,,,",
           ",乱写,,,,,,", "", "6,,snarf day,2024-03-23/2025-02-22/2026-03-07, snarfs day /,,,", "7,,wibble,2024-01-06/2025-01-18/2026-01-03,, 要 ,,",
           "6,,glorp,2026-05-30,,,,", "6,,quux mat,2024-02-24/2025-05-31/2026-05-30,,,,"]
    assert season.read_calendar(_file(tmp_path, *odd, head=head, encoding="utf-8-sig"), TODAY) == (MARKS, "")


def test_a_word_can_hold_candidates_without_taking_goods_down(tmp_path):
    """「只拦候选、不拿它下架」那一格和「要再配一个词」各管各的。老版本的文件没有这一列:整份不用,不能悄悄当成个个都拿来下架。"""
    row = "blorp fnarg,,{},{},2024-06-01 / 2025-05-31 / 2026-05-30,6"
    for pair in ("", "要"):
        for soft in ("", "要"):
            (mark,), flaw = season.read_calendar(_file(tmp_path, row.format(pair, soft)), TODAY)
            assert flaw == "" and (mark.alone, mark.soft) == (not pair, bool(soft))
    old = "搜索词,别的写法,单独出现不算、要再配一个词,往年旺季结束的那个周六,旺季一般几周"
    assert season.read_calendar(_file(tmp_path, "blorp fnarg,,,2026-05-30,6", head=old), TODAY) == ((), "表头里没有「只拦候选、不拿它下架」这一列")


SLASHED = "(要写成 年-月-日、用短横连着,几个日期之间才用 / 隔开)"
CANNOT = "文件打不开,或者不是 UTF-8 的 CSV(Excel 请「另存为 → CSV UTF-8(逗号分隔)」)"


@pytest.mark.parametrize("rows, said", [
    ([], "里面一个词也没有"), ([",,,,,", ""], "里面一个词也没有"),
    ([ROWS[0], ",blorp,,,2026-05-30,6"], "第 3 行的搜索词是空的"),
    (["of 12,,,,2026-05-30,6"], "第 2 行的「of 12」拆不出词"), (["blorp,a & b,,,2026-05-30,6"], "第 2 行的「a & b」拆不出词"),
    (["blorp,,是,,2026-05-30,6"], "第 2 行「blorp」的「单独出现不算、要再配一个词」那一格只能空着或者写「要」"),
    (["blorp,,,是,2026-05-30,6"], "第 2 行「blorp」的「只拦候选、不拿它下架」那一格只能空着或者写「要」"),
    (["blorp,,,,2026/5/30,6"], "第 2 行「blorp」的结束日期读不出来:2026" + SLASHED),                    # 表格软件另存一下就变成这样
    (["blorp,,,,2026-05-30 / 20250531,6"], "第 2 行「blorp」的结束日期读不出来:20250531" + SLASHED),
    (["blorp,,,,2026-W22-6,6"], "第 2 行「blorp」的结束日期读不出来:2026-W22-6" + SLASHED),
    (["blorp,,,,2026-02-30,6"], "第 2 行「blorp」的结束日期读不出来:2026-02-30" + SLASHED),               # 没有这一天
    (["blorp,,,,0026-05-30,6"], "第 2 行「blorp」的结束日期读不出来:0026-05-30" + SLASHED),
    (["blorp,,,,2026-05-30 / 2026-05-30,6"], "第 2 行「blorp」同一季写了两个结束日期"),
    (["blorp,,,,2026-01-17 / 2026-05-30,6"], "第 2 行「blorp」同一季写了两个结束日期"),
    (["blorp,,,,2026-05-30,六"], "第 2 行「blorp」的「旺季一般几周」不是整数"),
    (["blorp,,,,2026-05-30,\uff16"], "第 2 行「blorp」的「旺季一般几周」不是整数"),                       # 全角的数字
    (["blorp,,,,2026-05-30"], "第 2 行「blorp」的「旺季一般几周」不是整数"),                               # 比表头少一格
    ([ROWS[1], "wibble,zimble!,,,2026-05-30,6"], "第 3 行「wibble」和第 2 行是同一个词"),
    ([ROWS[1], '"fnarg\nblorp",,,,2026-05-30,6', "Fnarg-Blorp,,,,2026-05-30,6"], "第 5 行「Fnarg-Blorp」和第 4 行是同一个词"),      # 一格里换了行:行号照文件
    ([ROWS[1], "blorp,,,,2026-05-29,6"], "第 3 行「blorp」的结束日期和前面的不在同一个星期几上,多半有一格填错了"),
])
def test_a_calendar_with_one_mistake_is_not_used_and_the_line_is_named(tmp_path, caplog, rows, said):
    """有一处写错就整份不用:只跳过那一行的话,那个词的保护悄悄就没了。"""
    assert season.read_calendar(_file(tmp_path, *rows), TODAY) == ((), said)
    assert [r.getMessage() for r in caplog.records] == [f"季节日历用不了:{said}"]


def test_only_a_slash_separates_the_spellings(tmp_path):
    """别的写法之间写成了逗号、顿号、分号:几个写法会连成一长串,哪个标题都对不上,数据确认里却还是「通过」。所以整份不用。"""
    for mark in ",;|\\\u3001\uff0c\uff1b\uff0f\uff5c\uff3c":
        text = f"snarfs day{mark}snarf fest"
        assert season.read_calendar(_file(tmp_path, f'snarf day,"{text}",,,2026-03-07,6'), TODAY) == (
            (), f"第 2 行的「{text}」里有「{mark}」:搜索词一行写一个,别的写法几个之间只能用 / 隔开"), mark
    assert season.read_calendar(_file(tmp_path, "snarf day / snarfs day,,,,2026-03-07,6"), TODAY)[1].startswith("第 2 行的「snarf day / snarfs day」里有「/」")


def test_a_quote_that_never_closes_does_not_swallow_the_rows_after_it(tmp_path):
    """少一个双引号,后面的行会全被吞进一格里:一行都不报错的话,那几个词的闸和保护就悄悄没了。"""
    head, rest = HEAD + ",备注", [x + "," for x in ROWS[1:]]
    assert season.read_calendar(_file(tmp_path, ROWS[0] + ',"查过两遍', *rest, head=head), TODAY) == ((), "文件不是读得通的 CSV,多半是哪一格的双引号没有成对")
    assert season.read_calendar(_file(tmp_path, ROWS[0] + ',5" 宽', *rest, head=head), TODAY) == (MARKS, "")      # 写在一格中间的不碍事


def test_a_file_that_cannot_be_read_says_what_to_do(tmp_path):
    def said(path, today=TODAY):
        marks, flaw = season.read_calendar(path, today)
        assert marks == ()
        return flaw
    assert said(tmp_path / "reference" / "season_calendar" / "season_calendar.csv") == "数据目录里没有这份文件(reference/season_calendar/season_calendar.csv)"
    assert said(tmp_path) == CANNOT and said(_file(tmp_path, *ROWS, encoding="gbk")) == CANNOT      # 一个目录;存成了 GBK
    (tmp_path / "empty.csv").write_bytes(b"")
    assert said(tmp_path / "empty.csv") == "里面一个词也没有"
    assert said(_file(tmp_path, ROWS[0], head=HEAD + ",别的写法")) == "表头里「别的写法」这一列出现了两次"
    assert said(_file(tmp_path, ROWS[0], head=HEAD.replace("旺季一般几周", "几周"))) == "表头里没有「旺季一般几周」这一列"
    # 结束日还没到,多半是年份填错了。不给今天就不查(钉住截止日回放的时候,日历里有那天以后的日子是正常的)
    late = _file(tmp_path, ROWS[0])
    assert said(late, E - days(1)) == "第 2 行「blorp fnarg」的结束日期 2026-05-30 还没到,多半是年份填错了"
    assert season.read_calendar(late, E) == season.read_calendar(late) == ((BLORP,), "")


def test_no_file_content_makes_reading_raise(tmp_path):
    """人手改坏的文件什么样都有:读不了就说读不了,不许让整轮 store_review 死在这里。"""
    rng, good = random.Random(7), _file(tmp_path, *ROWS).read_bytes()
    path, used = tmp_path / "bad.csv", 0
    for _ in range(600):
        b = bytearray(good)
        for _ in range(rng.randint(1, 6)):
            i, j = sorted(rng.randrange(len(b) + 1) for _ in range(2))
            match rng.randrange(5):
                case 0:
                    del b[i:min(j, i + 40)]
                case 1:
                    b[i:i + 1] = rng.randbytes(1)
                case 2:
                    b[i:i] = rng.choice([b",", b"\n", b'"', b"/", b"\x00", b"9" * 5000, b"\r", "要".encode()])
                case 3:
                    b[i:j] = b[i:j][::-1] if rng.random() < 0.1 else b[i:j]
                case 4:
                    b[i:i] = b[i:min(j, i + 30)]
        path.write_bytes(b)
        marks, flaw = season.read_calendar(path, TODAY)
        assert bool(marks) != bool(flaw)
        used += bool(marks)
        assert all(m.phase(day) for m in marks for day in (TODAY, JULY))
    assert 0 < used < 300


def test_thin_rows_only_protect(tmp_path):
    """数据太少不算写错:文件照用,这个词说不准,带它的款不拦也不下。"""
    rows = ["glorp,,,,2026-05-30,6", "quux mat,,,,2024-02-24/2025-05-31/2026-05-30,6", "vorpal,,,,,6", "zimble,,,,2025-01-18/2026-01-17,0",
            "wibble,,,,2025-02-01/2026-01-17,27", "snarf,,,,2025-02-22/2026-03-07," + "9" * 5000, "blorp,,,,2025-05-31/2026-05-30,26"]
    marks, flaw = season.read_calendar(_file(tmp_path, *rows), TODAY)
    assert flaw == "" and [m.term for m in marks if m.last] == ["blorp"]
    assert all(m.phase(TODAY) == Span(season.UNSURE) and m.phase(TODAY).shut is m.phase(TODAY).over is None for m in marks[:-1])


def test_load_reads_the_calendar_before_any_rank_week_exists(monkeypatch, tmp_path):
    """排名一周都没收过,日历照读:上架闸不用排名。结束日还没到的看的是真的今天,不是钉住的那一天。"""
    from tests.test_season import _Rows
    tide = season.load(_Rows([]), TODAY)
    assert tide.week is None and [m.term for m in tide.marks] == ["zzyx qwib"] and tide.lack() is None and tide.flaw == ""
    monkeypatch.setattr(paths, "season_calendar_file", lambda: tmp_path / "a" / "b" / "c.csv")
    none = season.load(_Rows([]), TODAY)
    assert (none.marks, none.lack()) == ((), "数据目录里没有这份文件(a/b/c.csv)") == (none.marks, none.flaw)
    assert Tide().lack() == season.NOT_READ
    tomorrow = dt.date.today() + days(1)
    monkeypatch.setattr(paths, "season_calendar_file", lambda: _file(tmp_path, f"blorp,,,,{tomorrow},6"))
    for day in (dt.date.today(), dt.date.today() - weeks(52)):
        assert season.load(_Rows([]), day).lack().endswith("还没到,多半是年份填错了")
    monkeypatch.setattr(paths, "season_calendar_file", lambda: _file(tmp_path, f"blorp,,,,{dt.date.today() - days(1)},6"))
    past = season.load(_Rows([]), dt.date.today() - weeks(52))                                   # 比钉住的那一天晚、比真的今天早:文件没填错
    assert past.lack() is None and [m.term for m in past.marks] == ["blorp"]


# ── 往今年推 ────────────────────────────────────────────────────────────────

def test_past_ends_are_laid_on_a_52_week_cycle():
    said = lambda m: (m.lo, m.hi, *m.phase(TODAY), m.phase(TODAY).shut, m.phase(TODAY).over)      # noqa: E731
    assert said(BLORP) == (0, 0, season.OUT, E, E, D("2027-02-21"), D("2026-05-23"), D("2026-06-13"))
    assert said(ZIMBLE) == (0, 0, season.CLOSING, D("2027-01-02"), D("2027-01-02"), D("2027-09-05"), D("2026-12-26"), D("2027-01-16"))
    assert said(SNARF) == (-14, 14, season.IN_SEASON, D("2027-02-20"), D("2027-03-20"), D("2027-11-14"), D("2027-02-13"), D("2027-04-03"))
    assert said(WIBBLE) == (0, 14, season.CLOSING, D("2027-01-02"), D("2027-01-16"), D("2027-09-19"), D("2026-12-26"), D("2027-01-30"))
    assert [(m.last, *m.phase(TODAY)) for m in (GLORP, QUUX)] == [(None, season.UNSURE, None, None, None)] * 2
    assert BLORP.phase(D("2027-03-01"))[1:] == (D("2027-05-29"), D("2027-05-29"), D("2028-02-20"))      # 下一轮


def test_the_phase_changes_on_these_days():
    for m, day, before, after in (
            (BLORP, "2027-02-21", season.OUT, season.IN_SEASON), (BLORP, "2027-05-22", season.IN_SEASON, season.CLOSING),
            (BLORP, "2027-06-12", season.CLOSING, season.OUT), (BLORP, "2028-02-20", season.OUT, season.IN_SEASON),
            (ZIMBLE, "2026-09-06", season.OUT, season.IN_SEASON), (ZIMBLE, "2026-12-26", season.IN_SEASON, season.CLOSING),
            (ZIMBLE, "2027-01-16", season.CLOSING, season.OUT)):
        assert (m.phase(D(day) - days(1)).phase, m.phase(D(day)).phase) == (before, after), (m.term, day)


def test_the_phases_tile_the_year():
    """随便什么样的一行(在说得准的范围里)、随便哪一天:三段接着排满一轮,不重叠也不留空,比文件里最早的那一年还早的日子也一样。"""
    rng = random.Random(3)
    for _ in range(500):
        spread = rng.randint(0, season.QUARTER * 7)
        lo = -rng.randint(0, spread)
        m = Mark("x", (("xxx",),), True, E + weeks(rng.randint(-52, 52)), lo, lo + spread, rng.randint(1, season.MEMORY))
        day = E + days(rng.randint(-1500, 1500))
        s = m.phase(day)
        ready = s.back - weeks(season.YEAR)
        assert ready <= s.shut <= s.over <= s.back and ready <= day < s.back
        assert s.phase == (season.IN_SEASON if day < s.shut else season.CLOSING if day < s.over else season.OUT)
        assert m.phase(day + weeks(season.YEAR)) == s._replace(early=s.early + weeks(52), late=s.late + weeks(52), back=s.back + weeks(52))


def test_only_the_newest_four_ends_count():
    """固定日子的节令每五六年有一回隔 53 周,折到 52 周一轮上就挪一周。年份全算上的话,闸会一年比一年关得早。"""
    back = lambda gaps: [E - weeks(sum(gaps[:i])) for i in range(len(gaps) + 1)]      # noqa: E731
    mark = lambda ends: season._mark("blorp fnarg", (("blorp", "fnarg"),), True, sorted(ends), 6)      # noqa: E731
    eight = back([52, 52, 52, 53, 52, 52, 52])
    assert mark(eight) == mark(eight[:4]) and (mark(eight).lo, mark(eight).hi, mark(eight).last) == (0, 0, E)
    newest = mark(back([53, 52, 52]))
    assert (newest.lo, newest.hi) == (-7, 0) and newest.phase(TODAY).shut == D("2026-05-16")
    assert mark([*back([52, 52, 52]), E - weeks(170)]).last == E                                # 早就不看的那一年差得再远,也不算说不准


# ── 认货 ────────────────────────────────────────────────────────────────────

def _spot(title, marks=MARKS):
    got, n = Tide(marks=marks).spot(title)
    return {m.term: i for m, i in got.items()}, n


def test_a_term_is_a_run_of_title_words():
    of = (_m("blorp of fnarg", "2025-05-31 2026-05-30", 6),)
    assert _spot("Blorp Fnarg Lamp", of) == _spot("Blorp of Fnarg Lamp", of) == ({"blorp of fnarg": 0}, 3)      # 一两个字母的词两边都不算
    assert _spot("Happy Snarf's Day Banner") == ({"snarf day": 1}, 4) == _spot("Happy SNARFS Day Banner")
    assert _spot("Snarfs&nbsp;D\u00e1y") == ({"snarf day": 0}, 2)                                      # HTML 转义、重音
    assert _spot("Blorp Lantern Fnarg") == _spot("Fnarg Blorp") == _spot("Blorps Fnarg") == _spot("Zimbles") == _spot(None) == ({}, 0)
    nested = (ZIMBLE, _m("zimble quux", "2025-05-31 2026-05-30", 6))
    assert _spot("Red Zimble Quux Mug, Zimble", nested) == ({"zimble": 1, "zimble quux": 1}, 5)      # 一个包着一个的都算带着,位置取最靠前的
    assert Tide().spot("Blorp Fnarg") == ({}, 0)


def test_the_quick_filter_never_drops_a_calendar_hit():
    slow = Tide(marks=MARKS)
    slow.__dict__["_firsts"] = re.compile("")                                                  # 不粗筛,一款一款拆
    for title in ("BL\u00d6RP FNARG", "x&amp;zimble", "home_zimble_mug", "zimble's", "Snarf\u2019s Day", "snarf's day", "wibble-wobble", "swibble",
                  "zimbles", "Quux  Mat", "quux", "", None):
        assert Tide(marks=MARKS).spot(title) == slow.spot(title), title


PAD = " Lantern Set Garden Patio Outdoor Decor Steel Lid Straw"                                 # 九个词


def test_what_recognises_a_seasonal_good():
    """认得出 = 在标题开头(前三分之一),而且单独出现就算、或者另有一个不相干的日历上的词。提到节令的常年货多半写在标题尾巴上。"""
    akin = _m("wibble hoop", "2025-05-31 2026-05-30", 6)

    def anchors(title, marks=MARKS):
        t = Tide(marks=marks)
        return [m.term for m in t._anchors(*t.spot(title))]
    assert anchors("Blorp Fnarg Lantern Set of 2 for Garden Patio Outdoor Decor") == ["blorp fnarg"]
    assert anchors("Stainless Steel Tumbler 20oz with Lid and Straw, Zimble Gift") == [] == anchors("Wibble Door Hanger")
    assert anchors("Wibble Zimble Door Hanger") == ["zimble", "wibble"] and anchors("Zimble Snarf Day Gift Box") == ["zimble", "snarf day"]
    assert anchors("Blorp Fnarg Glorp Lantern") == ["blorp fnarg"] and anchors("Blorp Lantern Fnarg") == []
    nine, ten = PAD.split()[:8], PAD.split()
    at = lambda words, i: " ".join([*words[:i], "Zimble", *words[i:]])      # noqa: E731
    assert [bool(anchors(at(nine, i))) for i in range(9)] == [True] * 3 + [False] * 6            # 9 个词:头 3 个
    assert [bool(anchors(at(ten, i))) for i in range(10)] == [True] * 4 + [False] * 6            # 10 个词:头 4 个
    assert anchors("Wibble Hoop Mug", (WIBBLE, akin)) == ["wibble hoop"] and anchors("Wibble Wobble", (WIBBLE, akin)) == []
    assert anchors("Wibble Hoop", (WIBBLE, _m("wibble hoop", "2025-05-31 2026-05-30", 6, alone=False))) == []      # 一个包着另一个,不能互相作证
    assert anchors(PAD + " Zimble Blorp Fnarg") == [] == anchors(PAD + " Zimble Zimble")         # 两个都不在开头、同一个出现两次:都不算


# ── 上架闸 ──────────────────────────────────────────────────────────────────

GATE = Tide(marks=MARKS, tops={CAT: 50_000})
OUT_KIND = "带季节词「blorp fnarg」,按往年这一季已经过了,下一季还没到"
CLOSING_KIND = "带季节词「zimble」,按往年这一季快结束了、或者刚结束,现在上已经晚了"


def _late(title, today=TODAY, *facts, **kw):
    return GATE.late("B0", title, None, today, *facts, **kw)


def test_candidates_wait_from_one_week_before_the_end_until_the_next_season_is_near():
    """所有者 2026-12-31:「从那一季结束前 1 周起不再选」。往年最早的结束日算起,下一季开头前八周放行。"""
    lamp = lambda day: _late("Blorp Fnarg Lantern", D(day))      # noqa: E731
    assert lamp("2027-05-21") is None and lamp("2027-05-22") == Off("blorp fnarg", 0, 0, back=D("2028-02-20"), how=season.HELD_CLOSING, rule=season.BY_CAL)
    assert (lamp("2027-06-11").how, lamp("2027-06-12").how) == (season.HELD_CLOSING, season.HELD_OUT)
    assert lamp("2028-02-19") and lamp("2028-02-20") is None
    held = _late("Blorp Fnarg Lantern Set of 2 for Garden Patio Outdoor Decor")
    assert (held.kind, str(held), held.label) == (OUT_KIND, OUT_KIND + "(估计 2027-02-21 以后放行)", "过季")
    held = _late("Zimble Table Runner")
    assert (held.kind, str(held), held.label) == (CLOSING_KIND, CLOSING_KIND + "(估计 2027-09-05 以后放行)", "季末")
    both = _late("Wibble Zimble Door Hanger")                                                   # 写结束最晚的那个词;放行看最早又能上的那个词
    assert (both.name, both.back, both.how) == ("wibble", D("2027-09-05"), season.HELD_CLOSING)
    assert _late("Blorp Fnarg Zimble Lamp").how == season.HELD_CLOSING                          # 有一个还没过完,就还不叫过季


def test_a_hold_names_the_word_that_is_still_closing():
    """认得出它的词早就过季了、没过完的是标题尾巴上的另一个词:两个都写,不把后一个的「快结束了」安在前一个头上。"""
    held = _late("Blorp Fnarg Lantern Set of Two for Garden Patio Decor Zimble")
    assert (held.name, held.other, held.label, held.back) == ("blorp fnarg", "zimble", "季末", D("2027-02-21"))
    assert held.kind == "带季节词「blorp fnarg」和「zimble」,「zimble」按往年这一季快结束了、或者刚结束,现在上已经晚了"
    assert _late("Zimble Mug for Garden Patio Decor Steel Lid Wibble").kind == CLOSING_KIND      # 认得出它的词自己就在季末:只写它
    assert _late("Blorp Fnarg Lantern Set of Two for Garden Patio Decor Zimble", D("2027-02-10")).kind == OUT_KIND      # 都过完了:也只写它


def test_a_term_in_season_or_unsure_keeps_the_gate_open():
    assert [_late(x) for x in ("Snarf Day Basket", "Zimble Snarf Day Gift Box", "Blorp Fnarg Glorp Lantern", "Quux Mat Blorp Fnarg", "Plain Mug", None)] == [None] * 6
    assert _late("Blorp Fnarg" + PAD + " Snarf Day") is None                                    # 护着它的词不用在标题开头


def test_without_an_anchor_the_gate_is_open():
    assert [_late(x) for x in ("Wibble Door Hanger", "Stainless Steel Tumbler 20oz with Lid and Straw, Zimble Gift")] == [None, None]


def test_only_a_top_tenth_rank_scraped_after_the_season_lets_a_candidate_through():
    over = D("2026-06-13")                                                                      # 从这天起算过完
    lamp = lambda rank, seen: _late("Blorp Fnarg Lantern", TODAY, rank, CAT, seen)      # noqa: E731
    assert lamp(50_000, over) is None and lamp(50_000, over - days(1)).how == season.HELD_OUT
    assert lamp(50_001, TODAY) and lamp(50_000, None) and _late("Blorp Fnarg Lantern", TODAY, 9, "Tiny Category", TODAY)
    assert _late("Zimble Table Runner", TODAY, 9, CAT, TODAY).how == season.HELD_CLOSING        # 季末:旺季里的排名再好也说明不了季后


def test_a_word_that_never_takes_goods_down_still_holds_candidates():
    """不拿来下架的词照样拦候选:少上一款不要紧。要再配一个词的,拦候选也还是要配。"""
    soft, pair = _m("quux", "2025-05-31 2026-05-30", 6, soft=True), _m("quux", "2025-05-31 2026-05-30", 6, alone=False, soft=True)
    ask = lambda mark, title: Tide(marks=(mark, BLORP)).late("B0", title, None, TODAY)      # noqa: E731
    assert ask(soft, "Quux Mug").how == season.HELD_OUT and ask(pair, "Quux Mug") is None and ask(pair, "Quux Blorp Fnarg Mug")


def test_the_gate_needs_no_ranks():
    assert Tide(marks=MARKS).week is None and Tide(marks=MARKS).late("B0", "Blorp Fnarg Lantern", None, TODAY).how == season.HELD_OUT


def test_goods_removed_as_out_of_season_keep_their_own_hold_first():
    """自己大跌过、当过季下掉的,照旧按它自己那一季的长短拦,日历先后都不改这一句。"""
    until = D("2027-02-01")
    t = Tide(marks=MARKS, gone={"B0": (until, 60_000, CAT)}, tops={CAT: 50_000})
    assert t.late("B0", "Blorp Fnarg Lantern", None, TODAY) == Off("", 0, 0, back=until, how=season.HELD_GONE)
    assert t.late("B0", "Blorp Fnarg Lantern", None, until).how == season.HELD_OUT               # 那一样到日子了,日历还拦着
    assert t.late("B0", "Blorp Fnarg Lantern", None, TODAY, 170_000, CAT, TODAY).how == season.HELD_OUT      # 排名回来了提前放行,日历照看


def test_the_learned_holds_still_run_when_the_calendar_does_not_hold():
    t = Tide(marks=MARKS, week=WEEK, terms={"basket": (40, 30, WEEK, WEEK)}, tops={CAT: 50_000})
    assert t.late("B0", "Glorp Basket", None, TODAY) == t.late("B0", "Basket", None, TODAY) == Off("basket", 40, 30, how=season.HELD_CLASS)
    assert t.late("B0", "Zimble Basket", None, TODAY).rule == season.BY_CAL                      # 两样都拦的写日历


def test_a_good_removed_without_a_fall_waits_one_quarter():
    """按日历下的货自己没大跌过,说不出下一季在什么时候:从下掉那一周起拦一个季度。"""
    until = D("2027-03-29")
    t = Tide(marks=MARKS, gone={"B0": (until, None, None)}, tops={CAT: 50_000})
    mug = lambda *a: t.late("B0", "Plain Mug", None, *a)      # noqa: E731
    held = mug(TODAY)
    assert held == Off("", 0, 0, back=until, how=season.HELD_KEPT) and held.label == "过季"
    assert str(held) == "当过季下掉还不满一个季度,它自己的排名没有大跌过、说不出下一季是什么时候(估计 2027-03-29 以后放行)"
    assert mug(until - days(1)) == held and mug(until) is None
    assert mug(TODAY, 50_000, CAT, TODAY - days(14)) is None and mug(TODAY, 50_000, CAT, TODAY - days(15)) == held      # 新采到的在前一成:提前放行
    assert mug(TODAY, 50_001, CAT, TODAY) == held                                               # 没有原来的水平可比,前一成以外的不放
    lamp = lambda day, until=until: Tide(marks=MARKS, gone={"B0": (until, None, None)}).late("B0", "Blorp Fnarg Lantern", None, day)      # noqa: E731
    assert lamp(TODAY) == held and lamp(D("2027-02-21")) == held                                 # 两样都拦:写放行晚的那一样
    assert lamp(TODAY, D("2027-02-01")).how == season.HELD_OUT and lamp(TODAY, D("2027-02-01")).back == D("2027-02-21")


class _Ask:
    """假连接:按问的是哪一句回哪几行(只回点了名的款),记下问过什么。"""

    def __init__(self, **rows):
        self.rows, self.asked = {getattr(season, k): v for k, v in rows.items()}, []

    def cursor(self, name=None):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, args=None):
        self.asked.append((sql, args))

    def fetchall(self):
        sql, args = self.asked[-1]
        return [r for r in self.rows.get(sql, ()) if r[0] in (args or {}).get("asins", (r[0],))]

    def __iter__(self):
        return iter(self.rows[self.asked[-1][0]])


def test_only_a_fall_tells_how_long_a_season_was():
    """`_gone`:自己大跌过的照旧按它自己那一季算;没大跌过的从下掉那一周起一个季度,过了就不在里面;下掉以前一行排名都没有的不拦。"""
    monday, back = season.week_of(TODAY), lambda n: WEEK - weeks(n)      # noqa: E731
    rows = [("B0AGO", back(n), 30_000, CAT) for n in range(20, 13, -1)] + [("B0FELL", back(n), 1000 if n > 3 else 9000, CAT) for n in range(9, -1, -1)]
    rows += [(a, back(n), 30_000, CAT) for a in ("B0FLAT", "B0LAST") for n in range(20, -1, -1)]
    conn = _Ask(_SQL_SERIES=rows, _SQL_GONE=[("B0AGO", TODAY - weeks(13)), ("B0LAST", TODAY - weeks(12)), ("B0FLAT", TODAY), ("B0FELL", TODAY), ("B0NONE", TODAY)])
    assert season._gone(conn, TODAY) == {"B0FELL": (back(3) + weeks(52 - 6 - 8), 1000, CAT), "B0FLAT": (monday + weeks(13), None, None),
                                         "B0LAST": (monday + weeks(1), None, None)}


SCRAPED = "2026-12-28"


def test_held_back_asks_the_database_only_what_a_verdict_needs():
    """候选池几十万款:日历只看标题;要用到的才去查排名。日历谁也不拦的时候,问的和没有日历的时候一模一样。"""
    tide = lambda marks: Tide(week=WEEK, marks=marks, terms={"vorpal": (40, 30, WEEK, WEEK)}, tops={CAT: 50_000},      # noqa: E731
                              gone={"B0GONE": (TODAY + weeks(9), 1000, CAT)})
    rows = {"_SQL_LATEST": [("B0TOP", f"#40,000 in {CAT}", D(SCRAPED)), ("B0OUT", f"#60,000 in {CAT}", D(SCRAPED)),
                            ("B0WORD", f"#60,000 in {CAT}", D(SCRAPED)), ("B0SOON", f"#40,000 in {CAT}", D(SCRAPED))]}

    def ask(goods, marks=MARKS):
        conn, t = _Ask(**rows), tide(marks)
        return season.held_back(conn, t, TODAY, {a: (title, None) for a, title in goods.items()}), conn.asked, t
    learned = {"B0GONE": "Plain Mug", "B0WORD": "Vorpal Mug", "B0MUG": "Coffee Mug", "B0SNARF": "Snarf Day Mug"}
    held, asked, _t = ask(learned)
    assert (held, asked) == ask(learned, ())[:2] and set(held) == {"B0GONE", "B0WORD"}
    assert [sql for sql, _a in asked] == [season._SQL_SERIES, season._SQL_LATEST]
    closing = {"B0SOON": "Zimble Mug", "B0SOLD": "Zimble Runner"}                                # 季末的:一律先不上,什么都不查
    held, asked, _t = ask(closing)
    assert set(held) == set(closing) and asked == []
    over = {"B0TOP": "Blorp Fnarg Mug", "B0OUT": "Blorp Fnarg Lamp"}                             # 已经过季的:只查最新排名
    held, asked, _t = ask(over)
    assert set(held) == {"B0OUT"} and [(sql, a["asins"]) for sql, a in asked] == [(season._SQL_LATEST, ["B0OUT", "B0TOP"])]
    mixed = {**learned, **closing, **over}
    held, _asked, t = ask(mixed)
    ranks = {a: (*season.parse_rank(text), day) for a, text, day in rows["_SQL_LATEST"]}
    want = {a: t.late(a, title, None, TODAY, *ranks.get(a, (None,) * 3)) for a, title in mixed.items()}
    assert held == {a: off for a, off in want.items() if off} and set(held) == {"B0GONE", "B0WORD", "B0SOON", "B0SOLD", "B0OUT"}


def test_the_candidate_pool_is_gated_by_the_calendar_alone(monkeypatch):
    """一个退潮词都没记着、最近也没下掉过季的:候选池照样按日历拦。"""
    monkeypatch.setattr(season, "load", lambda conn, today: Tide(marks=MARKS))
    conn = _Ask()
    conn.rows[product_pool._SQL_TITLES] = [("B0OUT", "Blorp Fnarg Mug", None), ("B0SOON", "Zimble Mug", None), ("B0MUG", "Coffee Mug", None)]
    assert product_pool._late(conn, TODAY, None)[0] == {"B0OUT": f"过季({OUT_KIND},先不上)", "B0SOON": f"季末({CLOSING_KIND},先不上)"}


def test_a_candidate_held_before_the_season_is_over_is_not_called_out_of_season(monkeypatch):
    """这一季还没过完的叫「季末」:候选池的归类、手里的货、摘要里都不许把它说成过季。"""
    tide = Tide(week=WEEK, marks=MARKS, tops={CAT: 50_000}, gone={"B0KEPT": (D("2027-03-29"), None, None)})
    titles = {"B0OUT": "Blorp Fnarg Mug", "B0SOON": "Zimble Mug", "B0KEPT": "Plain Mug", "B0MUG": "Coffee Mug"}
    monkeypatch.setattr(season, "load", lambda conn, today: tide)
    conn = _Ask()
    conn.rows[product_pool._SQL_TITLES] = [(a, title, None) for a, title in titles.items()]
    late, err = product_pool._late(conn, TODAY, None)
    soon = f"季末({CLOSING_KIND},先不上)"
    assert err is None and late == {"B0OUT": f"过季({OUT_KIND},先不上)", "B0SOON": soon,
                                    "B0KEPT": "过季(当过季下掉还不满一个季度,它自己的排名没有大跌过、说不出下一季是什么时候,先不上)"}
    monkeypatch.setattr(season, "held_back", lambda conn, t, today, goods: {a: off for a, (x, c) in goods.items() if (off := t.late(a, x, c, today))})
    conn.rows[sr._SQL_SOLD] = [(a, title, None, 1, None) for a, title in titles.items()]
    got = sr.ahead(conn, titles, lambda text, cost: ("数据太少", 0.0), TODAY, tide)
    assert {a: (x["first"], x["late"], x["held"]) for a, x in got.items()} == {
        "B0OUT": (False, True, "过季"), "B0SOON": (False, True, "季末"), "B0KEPT": (False, True, "过季"), "B0MUG": (True, False, "")}
    assert sr.HELD_AS == {"过季": "过季,先不上", "季末": "季末,先不上"}
    said = lambda *a: wf._stock_lines([], {}, *a)[0].split("一款都没有")[1]      # noqa: E731
    assert [said(), said(3), said(3, 2), said(0, 2)] == ["", "。另有 3 款被过季闸拦下,没算在里面", "。另有 3 款被过季闸拦下、2 款在季末、现在先不上,没算在里面",
                                                         "。另有 2 款在季末、现在先不上,没算在里面"]
    lost = lambda *a: wf._lost_lines([], *a)      # noqa: E731
    assert lost(0) == [] and "另有 3 款过了季,没算进来)" in lost(3)[1] and "另有 3 款过了季、2 款在季末、现在先不上,没算进来)" in lost(3, 2)[1]
    assert not any("过季" in x or "过了季" in x for x in (soon, said(0, 2), sr.HELD_AS[season.SOON]))


# ── 下架:按往年已经过季的 ──────────────────────────────────────────────────

LAMP = "Blorp Fnarg Lantern"
BASIS = "带季节词「blorp fnarg」,按往年这一季到 2026-05-30 已经结束;再过 2 周以后没有店卖出过,排名 #300,000 不在本大类前一成"
AUTUMN = D("2026-10-06")                                  # 离 `blorp fnarg` 下一季又能上(2027-02-21)还有一个季度以上


def _shelf(day=AUTUMN, rank=300_000, **kw) -> Tide:
    """站在 `day` 那天、在架一款 B0:上周排在 `rank`(本大类前一成的线是 #50,000),排名史太短,看不出自己跌没跌。"""
    week = season.week_of(day) - weeks(1)
    return Tide(**{"week": week, "marks": MARKS, "tops": {CAT: 50_000}, "own": {"B0": (rank, None, None, CAT, week, week)}, **kw})


def _verdict(tide, title=LAMP, today=AUTUMN, last=None, rank=310_000, cat=CAT):
    got = tide.judge("B0", title, None, today, last, rank, cat)
    assert got == tide.ended("B0", title, today, last, rank, cat)
    return got


def test_a_seasonal_good_goes_once_its_season_is_over():
    """所有者 2026-12-31:「季节货过了时间就应该下掉」。哪天来的都一样,不用等它自己的排名跌。"""
    off = _verdict(_shelf())
    assert off == Off("blorp fnarg", 0, 0, rank=300_000, rule=season.BY_CAL, end=E) and (str(off), off.drop, off.label) == (BASIS, 0.0, "过季")
    over = D("2026-06-13")                                                                          # 往年最晚的结束日再过两周
    assert _verdict(_shelf(over), today=over).rule == season.BY_CAL and _verdict(_shelf(over - days(1)), today=over - days(1)) == season.STILL_SEASON
    assert _shelf().off("B0", LAMP, None, AUTUMN) == off
    assert _verdict(_shelf(), "Coffee Mug") is None and _verdict(_shelf(week=D("2026-09-14"))) is None      # 常年货;排名太旧


def test_what_keeps_a_seasonal_good_on_the_shelf():
    """「这个要考虑误伤」:缺一样就留着,说得出缺哪一样。"""
    said = lambda title=LAMP, last=None, rank=310_000, cat=CAT, **kw: _verdict(_shelf(**kw), title, AUTUMN, last, rank, cat)      # noqa: E731
    gone = lambda x: isinstance(x, Off) and x.rule == season.BY_CAL      # noqa: E731
    # 带着的季节词有一个还没过完、或者说不准的,不管在标题哪里
    assert {said(x) for x in ("Zimble Runner", LAMP + PAD + " Zimble", "Blorp Fnarg Glorp Mug")} == {season.STILL_SEASON}
    assert said("Lantern" + PAD + " Blorp Fnarg") == season.NOT_HEAD
    # 卖:近两周卖过的先留,那一季过完(06-13)以后还卖出过的当常年货;只在旺季里卖过的照下
    assert said(last=AUTUMN) == said(last=AUTUMN - days(15)) == said(last=D("2026-06-13")) == season.SOLD_AFTER
    assert gone(said(last=D("2026-06-12"))) and gone(said(last=D("2026-05-20")))
    day = D("2026-06-20")
    at = lambda last: _verdict(_shelf(day), today=day, last=last)      # noqa: E731
    assert at(day - days(14)) == season.SOLD_AFTER and gone(at(day - days(15)))                      # 季末的尾单:满了两周就不再护着它
    # 排名:上周的、最新一次采到的,哪一个还在前一成都留着
    assert said(rank=40_000) == season.STILL_TOP == _verdict(_shelf(rank=50_000)) and gone(_verdict(_shelf(rank=50_001), rank=50_001))
    assert said(tops={}) == season.NO_LINE == said(rank=9, cat="Tiny Category") == said(tops={"Office": 9})
    none = _verdict(_shelf(own={}), rank=None, cat=None)                                             # 一直采不到排名的:没有这一层保护
    assert (none.rank, str(none)) == (None, BASIS.split(",排名")[0] + ",也采不到它的排名")
    assert _verdict(_shelf(own={})).rank == 310_000 and gone(said(rank=None, cat=None))              # 只有一样的看那一样
    old = (9, None, None, CAT, AUTUMN - weeks(4), AUTUMN - weeks(4))
    assert gone(_verdict(_shelf(own={"B0": old})))                                                   # 三周以前的好排名不算数


def test_a_good_of_a_season_still_to_come_is_not_taken_down_with_its_neighbours():
    """同一个词、同一个亚马逊类目里别的季节的货跌了,会把下一季的货一起带进来(2026-12-31 实跑里就有一款):带的季节词没有一个过季、
    至少一个还在季里的,排名大跌那一条也先留着。季末的、已经过季的、说不准的、不带季节词的照旧看排名。只是在标题后半截提到的过季词、
    被还在季里的词包着的过季词,都不把它拉下来。"""
    day = AUTUMN
    week = season.week_of(day) - weeks(1)
    fallen = lambda title, marks=MARKS: _shelf(marks=marks, goods=100_000, down=4_000, terms={"mug": (400, 300, week, week)},      # noqa: E731
                                               own={"B0": (300_000, 60_000, None, CAT, week, week)}).judge("B0", title, None, day, None, 310_000, CAT)
    gone = lambda x: isinstance(x, Off) and x.rule == ""      # noqa: E731
    phase = {m.term: m.phase(day).phase for m in MARKS}
    assert (phase["zimble"], phase["blorp fnarg"], phase["glorp"]) == (season.IN_SEASON, season.OUT, season.UNSURE)
    assert fallen("Zimble Mug") == fallen("Coffee Mug Set Lamp Lid Hat Cup Jar Pot Zimble") == season.NOT_YET      # 词在哪个位置都算
    assert fallen("Zimble Glorp Mug") == season.NOT_YET
    assert gone(fallen("Zimble Blorp Fnarg Mug")) and gone(fallen("Blorp Fnarg Mug")) and gone(fallen("Glorp Mug")) and gone(fallen("Coffee Mug"))
    closing = _m("zimble", f"{day - weeks(52)} {day}", 9)
    assert closing.phase(day).phase == season.CLOSING and gone(fallen("Zimble Mug", (closing,)))      # 正在过去的那一季:排名的话算数
    assert gone(fallen("Zimble Mug", ()))                                                             # 没有日历:这一条和原来一样
    late = _m("snarf", f"{day - weeks(52)} {day}", 9)
    assert late.phase(day).phase == season.CLOSING and fallen("Snarf Zimble Mug", (ZIMBLE, late)) == season.NOT_YET      # 一个在季末、一个还在季里
    assert fallen("Zimble Mug", (replace(ZIMBLE, soft=True),)) == fallen("Zimble Mug", (replace(ZIMBLE, alone=False),)) == season.NOT_YET
    assert fallen("Zimble Mug Set Lamp Lid Hat Cup Jar Pot Blorp Fnarg") == season.NOT_YET              # 过季的词只在后半截提到
    assert gone(fallen("Blorp Fnarg Mug Set Lamp Lid Hat Cup Jar Pot Zimble"))                         # 反过来:过季的词在开头,后面顺带提到下一季
    pair = (ZIMBLE, replace(BLORP, alone=False))
    assert gone(fallen("Blorp Fnarg Zimble Mug", pair))                                               # 要再配一个词的,有别的季节词配着也算认得出
    long = _m("blorp fnarg mug", f"{day - weeks(48)} {day + weeks(4)}", 9)
    assert long.phase(day).phase == season.IN_SEASON and fallen("Blorp Fnarg Mug", (BLORP, long)) == season.NOT_YET      # 长的那个还在季里,看长的
    assert gone(fallen("Blorp Hat Blorp Fnarg Mug Lid Cup Jar Pot", (BLORP, long, _m("blorp hat", "2025-05-31 2026-05-30", 6))))      # 另有一个不相干的已经过季
    # 一个包着一个的,哪一个长都一样:有一个还在季里就当还没过。两个词不在标题里同一处也算;和别的过季词包着的不算
    short, out = _m("blorp", f"{day - weeks(48)} {day + weeks(4)}", 9), _m("blorp", "2025-05-31 2026-05-30", 6)
    assert short.phase(day).phase == season.IN_SEASON and fallen("Blorp Fnarg Mug", (BLORP, short)) == season.NOT_YET
    apart = _m("blorp fnarg", f"{day - weeks(48)} {day + weeks(4)}", 9)
    assert fallen("Blorp Hat Mug Blorp Fnarg", (out, apart)) == season.NOT_YET and gone(fallen("Blorp Fnarg Mug Zimble", (BLORP, out, ZIMBLE)))
    assert fallen("Glorp Zimble Mug") == season.NOT_YET                                                # 开头的词说不准,不拉下来
    sold = _shelf(goods=100_000, down=4_000, terms={"mug": (400, 300, week, week)}, own={"B0": (300_000, 60_000, None, CAT, week, week)})
    said = lambda title, rank: sold.judge("B0", title, None, day, day - days(1), rank, CAT)      # noqa: E731
    assert (said("Zimble Mug", 310_000), said("Coffee Mug", 170_000), said("Coffee Mug", 40_000)) == (season.STILL_SOLD, season.BACK_UP, season.STILL_TOP)
    assert season.NOT_YET == "同词的货跌了、可是按季节日历它那一季还没过"


def test_a_season_counts_as_still_to_come_until_the_very_day_it_closes():
    shut = ZIMBLE.phase(AUTUMN).shut
    t = Tide(marks=MARKS)
    assert t._coming("Zimble Mug", shut - days(1)) and not t._coming("Zimble Mug", shut) and not t._coming("Coffee Mug", AUTUMN)


def test_a_candidate_of_a_season_still_to_come_is_not_held_with_its_neighbours():
    """同一个词、同一个类目里别的季节的货刚跌,不把下一季的候选连着拦一个季度(`Tide._coming(sure=True)`)。它自己大跌了、采不到排名了的
    照拦;不带季节词的、季末的、过了季的照旧。认得比在架的严:后半截顺带提一句下一季的、开头是正在季末的货,照样先不上。"""
    day = AUTUMN
    week = season.week_of(day) - weeks(1)
    t = lambda marks=MARKS, **kw: Tide(week=week, terms={"mug": (400, 300, week, week)}, goods=100_000, down=4_000, tops={CAT: 50_000}, marks=marks, **kw)      # noqa: E731
    ask = lambda title, tide=t(), rank=310_000, seen=day: tide.late("B0", title, None, day, rank, CAT if rank else None, seen)      # noqa: E731
    assert ask("Coffee Mug").how == ask("Glorp Mug").how == season.HELD_CLASS and ask("Coffee Mug", seen=day - weeks(6)).how == season.HELD_STALE
    for title in ("Zimble Mug", "Zimble Mug Set Lamp Lid Hat Cup Jar Pot Blorp Fnarg"):
        assert ask(title) is None and ask(title, seen=day - weeks(6)) is None and ask(title, rank=None, seen=None) is None
    past = t(past={"B0": {CAT: (60_000, None)}})
    assert ask("Zimble Mug", past).how == ask("Zimble Mug", past, seen=day - weeks(6)).how == season.HELD_OWN and ask("Zimble Mug", past, rank=170_000) is None
    assert ask("Zimble Mug", past, rank=None, seen=None).how == season.HELD_LOST
    assert ask("Zimble Mug", t(())).how == season.HELD_CLASS and ask("Blorp Fnarg Zimble Mug").how == season.HELD_CLASS      # 没有日历;带着过季的词
    assert ask("Zimble Mug", t(past={"B0": {CAT: (10_000, None)}}), rank=40_000) is None                  # 比自己最好时差了四倍,可是在前一成里
    late = _m("snarf", f"{day - weeks(52)} {day}", 9)
    assert late.phase(day).phase == season.CLOSING
    for title, marks in (("Snarf Mug Set Lamp Lid Hat Cup Jar Pot Zimble", (ZIMBLE, late)), ("Snarf Zimble Mug", (ZIMBLE, late)), ("Coffee Mug Set Lamp Lid Hat Cup Jar Pot Zimble", MARKS)):
        tide = t(marks)
        assert tide._coming(title, day) and ask(title, tide).how == season.HELD_CLASS and ask(title, tide, seen=day - weeks(6)).how == season.HELD_STALE
    long = _m("snarf mug", f"{day - weeks(48)} {day + weeks(4)}", 9)
    assert ask("Snarf Mug", t((late, long))) is None                                                      # 季末的词包在还在季里的词里面:写的是同一样东西
    kept = t(gone={"B0": (day + weeks(4), 60_000, CAT)})
    assert ask("Zimble Mug", kept).how == season.HELD_GONE                                                # 当过季下掉过的照旧拦到它下一季


def test_a_title_must_name_the_season_early_and_clearly():
    """按日历下的不看它自己的排名跌没跌,所以标题要认得准:头四个词里起,不是只拿来拦候选的词,没有把四季都提一遍。"""
    said = lambda title, marks=MARKS: _verdict(_shelf(marks=marks), title)      # noqa: E731
    gone = lambda x: isinstance(x, Off)      # noqa: E731
    long = (PAD + PAD).split()
    at = lambda i: " ".join([*long[:i], "Blorp Fnarg", *long[i:]])      # noqa: E731
    assert [gone(said(at(i))) for i in range(8)] == [True] * 4 + [False] * 4 and {said(at(i)) for i in range(4, 7)} == {season.NOT_SURE}      # 21 个词:前三分之一有 7 个
    soft, other = _m("quux", "2025-05-31 2026-05-30", 6, soft=True), _m("vorpal", "2025-05-31 2026-05-30", 6)
    assert said("Quux Mug", (soft,)) == season.NOT_SURE == said("Quux Mug Set Lamp Lid Hat Vorpal", (soft, other))
    both = said("Quux Vorpal Mug Set Lamp Lid", (soft, other))                                               # 另有一个准的:由那个词下,依据里写它
    assert (both.term, both.other) == ("vorpal", "")
    far = lambda gap: (BLORP, _m("quux", f"{E + weeks(gap - 52)} {E + weeks(gap)}", 6))      # noqa: E731
    assert gone(said("Blorp Fnarg Quux Mug", far(13))) and said("Blorp Fnarg Quux Mug", far(14)) == season.NOT_SURE      # 隔了一个季度以上
    assert said("Blorp Fnarg Mug Lamp Lid Hat Quux", far(14)) == season.NOT_SURE                      # 另一季写在尾巴上也算
    pair = _m("quux", "2025-05-31 2026-05-30", 6, alone=False)
    assert said("Quux Mug", (pair, other)) == season.NOT_HEAD and gone(said("Quux Mug Set Lamp Lid Hat Vorpal", (pair, other)))


def test_seasons_on_both_sides_of_december_are_close():
    """一个在年头、一个在年尾的,其实只隔几周。"""
    a, b, day = _m("vorpal", "2025-01-18 2026-01-17", 6), _m("quux", "2024-12-21 2025-12-20", 6), D("2026-05-12")
    assert isinstance(_verdict(_shelf(day, marks=(a, b)), "Vorpal Quux Mug", day), Off)


def test_every_pair_of_seasons_in_a_title_must_be_close():
    """三个季节各隔十周:头尾隔了二十周,不下。远近量的是各自最晚的结束日;只拦候选的词、要再配一个词的词,季节照样算数。"""
    a, b, c = (_m(w, f"{E + weeks(g - 52)} {E + weeks(g)}", 6) for w, g in (("blorp", 0), ("quux", 10), ("vorpal", 20)))
    day = D("2026-11-05")
    assert {_verdict(_shelf(day, marks=marks), "Blorp Quux Vorpal Mug", day) for marks in permutations((a, b, c))} == {season.NOT_SURE}
    for kw in ({}, {"soft": True}, {"alone": False}):
        wide = _m("quux", f"{E - weeks(40)} {E + weeks(14)}", 6, **kw)                               # 最早的那年早两周:按最早的比只隔 12 周
        assert (wide.lo, wide.hi) == (-14, 0) and _verdict(_shelf(marks=(BLORP, wide)), "Blorp Fnarg Quux Mug") == season.NOT_SURE, kw


def test_the_sure_word_must_itself_open_the_title():
    """拿来下架的那个词,自己就得在标题开头、又不是只拦候选的:两样分别由两个词凑齐的不算。只拦候选的词可以给别的词作证。"""
    soft, other = _m("quux", "2025-05-31 2026-05-30", 6, soft=True), _m("vorpal", "2025-05-31 2026-05-30", 6)
    assert _verdict(_shelf(marks=(soft, other)), "Quux Mug Vorpal Lamp Lid Hat") == season.NOT_SURE       # 6 个词,vorpal 是第三个:不在前三分之一
    pair = _m("vorpal", "2025-05-31 2026-05-30", 6, alone=False)
    assert isinstance(_verdict(_shelf(marks=(soft, pair)), "Vorpal Quux Mug"), Off)


def test_all_the_words_in_the_title_decide_when_it_can_come_back():
    """离下一季多远、那一季过完没过完、过完以后卖没卖过,都看标题里全部的季节词,只拦候选的也算。"""
    title = "Blorp Fnarg Quux Mug"
    for kw in ({}, {"soft": True}):
        soon = _shelf(marks=(BLORP, _m("quux", f"{E - weeks(62)} {E - weeks(10)}", 6, **kw)))         # quux 又能上是 12-13,不到一个季度
        assert _verdict(soon, title) == _verdict(soon, LAMP + PAD + " Quux") == season.NEXT_SOON
        assert soon.late("NEW", LAMP + PAD + " Quux", None, AUTUMN).back == D("2026-12-13")
        late = _shelf(marks=(BLORP, _m("quux", f"{E - weeks(42)} {E + weeks(10)}", 6, **kw)))         # quux 到 08-22 才算过完
        assert isinstance(_verdict(late, title, last=D("2026-08-21")), Off) and _verdict(late, title, last=D("2026-08-22")) == season.SOLD_AFTER
        now = _shelf(marks=(BLORP, _m("quux", f"{AUTUMN - weeks(102)} {AUTUMN - weeks(50)}", 6, **kw)))      # quux 还在季里
        assert now.late("NEW", title, None, AUTUMN) is None and _verdict(now, title) == season.STILL_SEASON


def test_small_things_the_reason_says():
    """依据里写的是往年最晚的结束日;同一个位置上一个包着一个的,写哪个不看文件里的次序;两样都占的先说「又快能上」。"""
    assert _verdict(_shelf(marks=(_m("quux", "2025-05-17 2026-05-30", 6),)), "Quux Mug").end == E
    a, b = _m("quux", "2025-05-31 2026-05-30", 6), _m("quux lamp", "2025-05-31 2026-05-30", 6)
    assert {_verdict(_shelf(marks=marks), "Quux Lamp Mug").term for marks in ((a, b), (b, a))} == {"quux"}
    day = D("2026-11-30")
    assert _verdict(_shelf(day), today=day, last=day) == season.NEXT_SOON
    # 各年的结束日正好差一个季度的还推得出来,再多一周就说不准
    assert _m("quux", "2025-03-01 2026-05-30", 6).last == E and _m("quux", "2025-02-22 2026-05-30", 6).last is None


def test_goods_without_any_rank():
    """一直采不到排名的:照下,也排进这一周的下架计划;可是一条排名线都算不出来的那一周,谁也不下。"""
    assert _verdict(_shelf(tops={}, own={}), rank=None, cat=None) == season.NO_LINE
    row = _row(0, title=LAMP, bsr=None, cat=None)
    sr.arrange([row], {}, {}, {}, {}, LIMIT, _open(60), AUTUMN, tide=_shelf(own={}))
    assert row["act"] == sr.SEASON and "也采不到它的排名" in row["why"]


def test_the_plan_hands_the_category_chain_to_the_fall_rule():
    """只凭亚马逊类目认出来的退潮货(标题里没有退潮词),下架计划里照样判得出来。"""
    since = D("2026-09-28")
    tide = _shelf(terms={"node:77": (40, 30, since, since)}, own={"B0": (300_000, 60_000, None, CAT, since, since)})
    row = _row(0, title="Plain Mug", node="1,77", bsr=None)
    sr.arrange([row], {}, {}, {}, {}, LIMIT, _open(60), AUTUMN, tide=tide)
    assert row["act"] == sr.SEASON and row["season"].term == "node:77"


def test_a_sale_long_ago_but_after_the_season_still_counts():
    """旺季只有两周的词,过完半年多还没到下一季:季后那一单在 180 天以前,也还算卖过(`build` 的 `last` 不只看近 180 天)。"""
    from tests.test_store_review import _raw
    short, day = _m("quux", "2025-05-31 2026-05-30", 2), D("2026-12-20")                              # 06-13 算过完
    at = lambda d: dt.datetime(d.year, d.month, d.day, 12, tzinfo=dt.timezone.utc)      # noqa: E731
    for sold, said in ((D("2026-06-13"), season.SOLD_AFTER), (D("2026-06-12"), None)):
        raw = _raw(orders=[("A001", "S1", "B000000001", at(sold), 10.0)], goods={"B000000001": ("Quux Mug", None)},
                   items=[("A001", "S1", "B000000001", "Quux Mug", 10.0, at(D("2026-01-05")), True, None)])
        row, = sr.build(raw, day, True)
        got = _shelf(day, marks=(short,)).ended("B0", row["title"], day, row["last"], 310_000, CAT)
        assert (row["sold"], row["last"]) == (0, sold) and (got == said if said else isinstance(got, Off))


def test_a_good_whose_next_season_is_near_stays():
    """离下一季又能上(02-21)不到一个季度的留着:下了马上又要上,而当过季下掉的至少要拦一个季度,下一季反而赶不上。"""
    near = D("2026-11-23")                                                                          # 再过十三周减一天是 02-21
    assert isinstance(_verdict(_shelf(near - days(1)), today=near - days(1)), Off) and _verdict(_shelf(near), today=near) == season.NEXT_SOON


def test_the_latest_ending_term_decides():
    """带好几个词的,按结束最晚的那个算,那个词在哪个位置、认不认得出这款货都一样;依据里两个词都写。"""
    late = _m("quux", "2025-08-23 2026-08-22", 6)                                                    # 比 `blorp fnarg` 晚十二周结束
    tail, marks = LAMP + PAD + " Quux", (BLORP, late)
    off = _verdict(_shelf(marks=marks), tail)
    assert (off.term, off.other, off.end) == ("blorp fnarg", "quux", D("2026-08-22"))
    assert str(off).startswith("带季节词「blorp fnarg」和「quux」,按往年到 2026-08-22 都已经结束;再过 2 周以后没有店卖出过,")
    head = _verdict(_shelf(marks=marks), "Quux Blorp Fnarg Mug")
    assert (head.term, head.other) == ("quux", "") and str(head).startswith("带季节词「quux」,按往年这一季到 2026-08-22 已经结束;")
    before = D("2026-09-04")                                                                        # 晚的那一季还差一天才算过完
    assert _verdict(_shelf(before, marks=marks), tail, before) == season.STILL_SEASON
    assert _verdict(_shelf(marks=marks), tail, last=D("2026-09-04")).other == "quux" and _verdict(_shelf(marks=marks), tail, last=D("2026-09-05")) == season.SOLD_AFTER


def test_without_a_calendar_only_the_fall_rule_runs():
    """日历用不了的那一趟,按日历一款都不下;排名大跌的照判。"""
    none = _shelf(marks=(), flaw="里面一个词也没有")
    assert none.ended("B0", LAMP, AUTUMN) is None and none.judge("B0", LAMP, None, AUTUMN) is None
    fallen = _shelf(marks=(), terms={"blorp": (40, 30, D("2026-09-28"), D("2026-09-28"))})
    assert fallen.judge("B0", LAMP, None, AUTUMN) == season.TOO_NEW
    fallen.own["B0"] = (300_000, 60_000, None, CAT, fallen.week, fallen.week)
    assert fallen.judge("B0", LAMP, None, AUTUMN).rule == ""


def test_a_listed_good_whose_latest_scrape_is_in_the_top_tenth_stays():
    """上周的排名掉出了前一成、最新一次采到的又回来了:不下。下了的话,候选那道闸看的是后一个数,第二天就又放得进来。"""
    for bsr, act in ((50_000, sr.lv.KEEP), (50_001, sr.SEASON)):
        row = _row(0, title=LAMP, bsr=bsr, cat=CAT)
        sr.arrange([row], {}, {}, {}, {}, LIMIT, _open(60), AUTUMN, tide=_shelf())
        assert row["act"] == act
        assert act == sr.SEASON or row["spared"] == row["cal"] == season.STILL_TOP


def test_the_fall_rule_still_wins_and_reads_as_before():
    """自己大跌了的还是原来那一条,话一个字不变;没大跌的,带退潮词的写原来的原因,按日历的结果另外问得到。"""
    terms = {"blorp": (40, 30, JUNE, JUNE)}
    fallen = _shelf(JULY, terms=terms, own={"B0": (300_000, 60_000, None, CAT, JUNE, JUNE)})
    off = fallen.judge("B0", LAMP, None, JULY, None, 310_000, CAT)
    assert off == Off("blorp", 40, 30, None, 300_000, 60_000) and off.rule == "" and off.label == "过季"
    assert str(off) == "排名从 #60,000 掉到 #300,000;带「blorp」的 40 款里 75% 的排名比近一个季度掉了 3 倍以上"
    kept = _shelf(JULY, terms=terms)
    assert kept.judge("B0", LAMP, None, JULY).rule == season.BY_CAL                                  # 排名史太短、前一条看不出来的:日历下它
    sold = JULY - days(3)
    assert (kept.judge("B0", LAMP, None, JULY, sold), kept.ended("B0", LAMP, JULY, sold)) == (season.TOO_NEW, season.SOLD_AFTER)


# ── 前后对得上 ──────────────────────────────────────────────────────────────

def test_what_the_calendar_removes_the_gate_holds_until_the_next_season():
    """今天按日历下掉的,明天不会又放进来:同一个标题、同一个排名,到下一季开卖前八周才放行。"""
    t, back = _shelf(), D("2027-02-21")
    assert isinstance(_verdict(t), Off)
    until = season.week_of(AUTUMN) + weeks(13)
    t.gone = {"B0": (until, None, None)}
    held = lambda day, *facts: t.late("B0", LAMP, None, day, *(facts or (310_000, CAT, AUTUMN)))      # noqa: E731
    assert until < back and all(held(AUTUMN + days(n)) for n in range((back - AUTUMN).days)) and held(back) is None
    t.gone = {}
    assert all(held(AUTUMN + days(n)) for n in range((back - AUTUMN).days)) and held(back) is None
    # 唯一提早回来的路:季后采到的排名进了本大类前一成。那样的在架款也不会下掉
    assert held(AUTUMN, 40_000, CAT, AUTUMN) is None and _verdict(t, rank=40_000) == season.STILL_TOP


def test_whatever_goes_by_the_calendar_is_also_held_at_the_gate():
    """随便什么标题、哪一天、什么排名:在架按日历下掉的,同一天当候选一定拦得住;在季里的、季末的,在架一款都不下。"""
    rng, words = random.Random(5), ["Blorp Fnarg", "Zimble", "Snarf Day", "Wibble", "Quux", "Quux Mat", "Glorp", "Lamp", *["Mug", "Lid", "Hat", "Set"] * 4]
    marks, off = (*MARKS, _m("quux", "2025-08-23 2026-08-22", 5, soft=True), _m("lamp", "2025-10-04 2026-10-03", 4, alone=False)), 0
    for _ in range(12_000):
        title, day = " ".join(rng.choices(words, k=rng.randint(2, 9))), TODAY + days(rng.randint(-400, 400))
        rank = rng.choice([None, 40_000, 60_000])
        t = _shelf(day, rank=rng.choice([40_000, *[300_000] * 4]), marks=marks)
        got = t.ended("B0", title, day, rng.choice([None, None, day - days(rng.randint(0, 200))]), rank, CAT if rank else None)
        spans = [m.phase(day).phase for m in t.spot(title)[0]]
        if isinstance(got, Off):
            off += 1
            assert set(spans) == {season.OUT} and t.late("B0", title, None, day, rank, CAT if rank else None, day).how == season.HELD_OUT, (title, day)
        assert (got is None) == (not spans)
    assert off > 150


def _replay(word: str, end: dt.date) -> list:
    """一个词连着三年都在 `end` 往前整年的那天结束、旺季六周。从结束后第三天起每周站一次,走 60 周:这个词在哪一段、一款没有排名也
    没卖过的候选拦不拦、在架的一款怎么判。日子换成离 `end` 几天、词换成 <w> 再交出去。"""
    mark = season._mark(word, (tuple(season._tokens(word)),), True, [end - weeks(104), end - weeks(52), end], 6)
    plain = lambda x: x.replace(word, "<w>") if isinstance(x, str) else (x - end).days if isinstance(x, dt.date) else x      # noqa: E731
    flat = lambda got: tuple(plain(getattr(got, f)) for f in ("term", "how", "back", "rule", "end")) if isinstance(got, Off) else got      # noqa: E731
    out = []
    for k in range(60):
        today = end + days(3) + weeks(k)
        tide = _shelf(today, marks=(mark,))
        out.append((mark.phase(today).phase, flat(tide.late("NEW", f"{word.title()} Lamp", None, today)),
                    flat(tide.judge("B0", f"{word.title()} Mug", None, today, None, 310_000, CAT))))
    return out


def test_another_word_at_another_time_of_year_follows_the_same_calendar():
    """所有者 2026-12-29:「现在能用,但是下一次其他节日就不管用」。换一个词、挪到一年里别的时候(连跨年底的也算),每一周的结论一模一样。"""
    got = _replay("blorp fnarg", E)
    assert _replay("zimble quux", D("2026-09-19")) == got == _replay("vorpal", D("2027-01-30"))
    phase, gate, shelf = zip(*got)
    runs = lambda xs: [(x, len([*g])) for x, g in groupby(xs)]      # noqa: E731
    closing, out = season.CLOSING, season.OUT
    assert runs(phase) == [(closing, 2), (out, 36), (season.IN_SEASON, 13), (closing, 3), (out, 6)]
    held = lambda how, back: ("<w>", how, back, season.BY_CAL, None)      # noqa: E731
    assert runs(gate) == [(held(season.HELD_CLOSING, 267), 2), (held(season.HELD_OUT, 267), 36), (None, 13),
                          (held(season.HELD_CLOSING, 631), 3), (held(season.HELD_OUT, 631), 6)]
    off = lambda end: ("<w>", "", None, season.BY_CAL, end)      # noqa: E731
    assert runs(shelf) == [(season.STILL_SEASON, 2), (off(0), 23), (season.NEXT_SOON, 13), (season.STILL_SEASON, 16), (off(364), 6)]


# ── 给人看的 ────────────────────────────────────────────────────────────────

def test_the_check_row_says_when_the_calendar_cannot_be_used_or_is_old():
    line, effect = "读得出来,每个词都有 2 年以上的结束日,最新的不早于 65 周以前", "说不准的词不拦也不下;日子旧的词是照更早的年份推的,越推越不准:重新导出搜索词排名,把去年那一季的结束日补进日历"
    assert sr._calendar_check(Tide(flaw="里面一个词也没有"), TODAY) == (
        "季节日历", "用不了:里面一个词也没有", line, "不通过",
        "季末的、按往年已经过季的候选都没按日历拦;在架的按季节日历那一条这一趟也没判;排名大跌那一条照判,可是季节还没过的货没有日历护着,确认下架以前先看标题。把日历放好再跑")
    assert sr._calendar_check(Tide(marks=(BLORP, ZIMBLE, SNARF)), TODAY) == ("季节日历", "3 个词:还在季里 1 个、季末 1 个、已经过季 1 个", line, "通过", effect)
    assert sr._calendar_check(Tide(marks=MARKS), TODAY) == ("季节日历", "6 个词:还在季里 1 个、季末 2 个、已经过季 1 个、说不准 2 个", line, "提示", effect)
    old = ZIMBLE.last + weeks(65)
    assert sr._calendar_check(Tide(marks=(BLORP, ZIMBLE)), old)[3] == "通过"
    assert sr._calendar_check(Tide(marks=(BLORP, ZIMBLE)), old + days(1)) == (
        "季节日历", "2 个词:还在季里 1 个、已经过季 1 个;1 个词的结束日旧了,最旧的停在 2026-01-03", line, "提示", effect)


CALENDAR = ["  季节日历 6 个词(日子都是按往年推的):",
            "    季末 2 个,带它们的候选现在不上:「zimble」(01-16 起算过季)、「wibble」(01-30 起算过季)",
            "    已经过季 1 个,候选不上(季后采到的排名在前一成的照常上);在架的不拿它们下(不到一个季度又能上,或者日历里写着只拦候选):「blorp fnarg」(02-21 起放行)",
            "    还在季里 1 个:「snarf day」(02-13 起不上)",
            "    说不准 2 个(结束日不够 2 年、各年差得太远,或者旺季周数填得不对),带它们的款不拦也不下:「glorp」、「quux mat」"]
WAITING = [x if "在架的不拿" not in x else "    已经过季 1 个,候选不上(季后采到的排名在前一成的照常上);在架的本周不判:「blorp fnarg」(02-21 起放行)" for x in CALENDAR]


def _judged(tide, today, *rows, queued=None) -> list[dict]:
    rows = [_row(i, title=title, asin=asin, bsr=None, last=last) for i, (asin, title, last) in enumerate(rows)]
    sr.arrange(rows, {("A001", k): ("排着", "删除") for k in queued or ()}, {}, {}, {}, LIMIT, _open(60), today, tide=tide)
    return rows


def test_the_summary_shows_the_calendar_and_how_each_good_was_judged(monkeypatch):
    tide = _shelf(TODAY, goods=4000, down=160)
    text = wf._season_lines(_judged(tide, TODAY, ("B0", LAMP, None), ("B1", "Coffee Mug", None)), tide, TODAY)
    kept = ("带的季节词里有还没过季的、或者日历说不准的 0、认得出季节的词不在标题开头,或者只有一个单独出现不算的词 0、标题认得不够准(季节词不在头 4 个词里、"
            "日历里写着不拿它下架,或者带的几个季节隔了一个季度以上) 0、近 14 天、或这一季过完以后有店卖出过 0、还在本大类前一成 0、离它下一季又能上不到一个季度,下了马上又要上 1")
    control = "  对照:不带退潮词也不带季节词的在架款 1 款里,0 款(0.0%)自己的排名也大跌、掉出了前一成、掉下来以后没卖出过;带退潮词的常年货被错判的机会拿这个比例估"
    none = "▍过季:没有(排名收到 12-21 那一周,全部货里 4.0% 的排名比近一个季度掉了 3 倍以上)"
    said = "  带季节词的在架款 1 款(其中 0 款按排名大跌判了过季),按季节日历逐款的结果,不管那一行写的是什么原因:该下的 {} 款(其中 0 款已经按别的原因判了);按日历不下的:{}"
    spared = "  带退潮词或季节词、没算过季的在架款 1 款:离它下一季又能上不到一个季度,下了马上又要上 1"
    assert text == [none, *CALENDAR, said.format(0, kept), spared, control]
    # 离下一季还远的时候下得了
    tide = _shelf(goods=4000, down=160)
    text = wf._season_lines(_judged(tide, AUTUMN, ("B0", LAMP, None), ("B1", "Coffee Mug", None)), tide, AUTUMN)
    assert text[:2] == ["▍过季 1 款(排名收到 09-28 那一周,全部货里 4.0% 的排名比近一个季度掉了 3 倍以上;按带的词分:「blorp fnarg」1):本周下 1 款",
                        "  怎么判出来的:按季节日历 1 款(两条都对得上的记在前一条)"] and text[-2:] == [said.format(1, kept[:-1] + "0"), control]
    # 排名判不了的两种情况:日历照写(上架闸不用排名),可是不说在架的会下
    assert wf._season_lines([], Tide(marks=MARKS), TODAY) == ["▍过季:本周不判(亚马逊排名一周都没收过,先跑 season_sync)", *WAITING]
    assert wf._season_lines([], Tide(week=WEEK, marks=MARKS), TODAY)[1:] == WAITING != CALENDAR
    lack = "  季节日历用不了:里面一个词也没有。带季节词的候选这一趟没按日历拦,在架的也没按日历下"
    assert wf._season_lines([], Tide(flaw="里面一个词也没有"), TODAY)[1:] == [lack]
    # 只按排名大跌判出来的那一周:不写两条各多少
    fallen = _tide_fallen()
    text = wf._season_lines(_judged(fallen, TODAY, ("B0", "Vorpal Mug", None)), fallen, TODAY)
    assert text[0].startswith("▍过季 1 款") and text[1] == lack.replace("里面一个词也没有", season.NOT_READ) and len(text) == 2
    # 词多的只列先变的几个
    monkeypatch.setattr(wf, "SEASON_TERMS", 1)
    assert wf._calendar_lines(_shelf(JULY), JULY, False)[1].endswith(":「zimble」(09-06 起放行),其余 3 个")
    # 正好列得完的:不写「其余 0 个」
    monkeypatch.setattr(wf, "SEASON_TERMS", 2)
    assert not any("其余" in x for x in wf._calendar_lines(Tide(week=WEEK, marks=MARKS), TODAY))


def test_the_summary_tells_the_words_that_take_goods_down_from_those_that_do_not():
    """已经过季的词分两行:在架的真会下的一行;只拦候选的、又快能上的另一行。混着写的话,排在前面的几个恰好都是不下的。"""
    soft = _m("quux", "2025-05-31 2026-05-30", 6, soft=True)
    head, gone, stay, *_ = wf._calendar_lines(_shelf(JULY, marks=(BLORP, ZIMBLE, soft)), JULY)
    wait = "已经过季 {} 个,候选不上(季后采到的排名在前一成的照常上);在架的"
    assert gone == "    " + wait.format(1) + "里标题认得准、季后没卖出过、又不在前一成的下掉:「blorp fnarg」(02-21 起放行)"
    assert stay == "    " + wait.format(2) + "不拿它们下(不到一个季度又能上,或者日历里写着只拦候选):「zimble」(09-06 起放行)、「quux」(02-21 起放行)"
    tide = _shelf(JULY, marks=(BLORP, ZIMBLE, soft))                                                  # 说的和判的是同一回事
    assert [isinstance(_verdict(tide, f"{x} Mug", JULY), Off) for x in ("Blorp Fnarg", "Zimble", "Quux")] == [True, False, False]


def _tide_fallen() -> Tide:
    return Tide(week=WEEK, terms={"vorpal": (40, 30, WEEK, WEEK)}, goods=4000, down=160, tops={CAT: 500}, own={"B0": (9000, 1000, None, CAT, WEEK, WEEK)})


def test_the_calendar_count_does_not_depend_on_the_reason_a_row_shows():
    """带退潮词的款那一行写的是排名大跌那一条的原因,光数那些原因会少数:按日历逐款的结果另起一行,各种结果加起来 = 带季节词的款数。"""
    goods = [("GO", LAMP, None), ("QUEUED", LAMP, None), ("WORD", LAMP, JULY - days(3)), ("OVER", "Snarf Day Mug", None), ("SOON", "Zimble Mug", None),
             ("TAIL", "Lantern" + PAD + " Snarf Day", None), ("LATER", "Mug Lamp Lid Hat Blorp Fnarg" + PAD, None), ("GUARD", "Glorp Mug", None),
             ("FELL", LAMP, None), ("MUG", "Coffee Mug", None), ("THIN", "Snarf Day Cup", None)]
    own = {a: (300_000, None, None, CAT, JUNE, JUNE) for a, *_ in goods} | {
        "FELL": (300_000, 60_000, None, CAT, JUNE, JUNE), "THIN": (300_000, None, None, "Tiny Category", JUNE, JUNE), "OVER": (9, None, None, CAT, JUNE, JUNE)}
    tide = _shelf(JULY, terms={"blorp": (40, 30, JUNE, D("2026-06-08"))}, goods=4000, down=160, own=own)
    rows = _judged(tide, JULY, *goods, queued=["S1"])
    line, = wf._ended_line(rows)
    assert line == ("  带季节词的在架款 10 款(其中 1 款按排名大跌判了过季),按季节日历逐款的结果,不管那一行写的是什么原因:该下的 3 款(其中 2 款已经按别的原因判了);按日历不下的:"
                    "带的季节词里有还没过季的、或者日历说不准的 1、认得出季节的词不在标题开头,或者只有一个单独出现不算的词 1、标题认得不够准(季节词不在头 4 个词里、"
                    "日历里写着不拿它下架,或者带的几个季节隔了一个季度以上) 1、近 14 天、或这一季过完以后有店卖出过 1、还在本大类前一成 1、"
                    "离它下一季又能上不到一个季度,下了马上又要上 1、所在大类货太少、没有排名线 1")
    assert [r["act"] for r in rows[:2]] == [sr.SEASON, sr.QUEUED] and rows[8]["act"] == sr.SEASON and rows[9]["cal"] is None
    assert rows[2]["spared"] == season.TOO_NEW and rows[2]["cal"] == season.SOLD_AFTER
    text = wf._season_lines(rows, tide, JULY)
    assert text[1] == "  怎么判出来的:排名大跌 1 款、按季节日历 1 款(两条都对得上的记在前一条)" and wf._ended_line(rows[9:10]) == []
    # 自己大跌判了过季、日历却不下的(季节词在标题尾巴上),也算在「按排名大跌判了过季」里
    tide.own["TAILFELL"] = (300_000, 60_000, None, CAT, JUNE, JUNE)
    line, = wf._ended_line(_judged(tide, JULY, ("TAILFELL", "Mug Lamp Lid Hat Blorp Fnarg" + PAD, None)))
    assert "1 款(其中 1 款按排名大跌判了过季)" in line and "该下的 0 款(其中 0 款已经按别的原因判了)" in line


def test_calendar_removals_queue_behind_the_goods_that_fell():
    """一周的下架额度不够:自己大跌的先下,按日历下的排在后面,预计卖得少的先下。"""
    tide = _shelf(JULY, terms={"vorpal": (40, 30, JUNE, JUNE)})
    tide.own.update(B1=tide.own["B0"], B2=(300_000, 60_000, None, CAT, JUNE, JUNE))
    rows = [_row(0, title=LAMP, est=0.2), _row(1, title=LAMP, est=0.1), _row(2, title="Vorpal Mug", est=0.9)]
    sr.arrange(rows, {("A001", f"S{i}"): ("q", "删除") for i in range(10, 15)}, {}, {}, {}, {"A001": {"retire": 1}}, _open(60), JULY, tide=tide)
    assert [r["act"] for r in rows] == [sr.SEASON] * 3
    sr.arrange([*rows, *(_row(i) for i in range(3, 8))], {}, {f"B{i}": "o" for i in range(3, 8)}, {}, {}, {"A001": {"retire": 1}}, _open(60), JULY, tide=tide)
    assert [r["act"] for r in rows] == [sr.WAIT, sr.SEASON, sr.SEASON] and rows[0]["why"] == f"过季({rows[0]['season']}),本周额度不够"


def test_the_recover_list_leaves_out_goods_that_cannot_be_listed_now():
    """找回清单和候选走同一道闸:已经过季的、在季末的都不列,分开数出来。"""
    from tests.test_store_review import _raw
    at = lambda n: dt.datetime(2026, 12, 29, 12, tzinfo=dt.timezone.utc) - days(n)      # noqa: E731
    keys = {"SOON": "Zimble Mug", "OVER": LAMP, "MUG": "Mug"}
    raw = _raw(orders=[("A001", k, f"B0{k}", at(60), 10.0) for k in keys], goods={f"B0{k}": (title, None) for k, title in keys.items()},
               lost=[("A001", k, None, at(2), None, None, None, "过季", at(3), "product_clear") for k in keys], tide=GATE)
    late = []
    assert [x["sku"] for x in sr.lost_items(raw, TODAY, late)] == ["MUG"] and sorted(late) == [("A001", "OVER", "过季"), ("A001", "SOON", "季末")]


def test_the_gate_sentence_names_an_unusable_calendar():
    """日历用不了的时候分配的摘要要点名、说先做什么;原来那两句照旧在前面。"""
    cal = "季节日历用不了(里面一个词也没有),带季节词的候选这一趟没按日历拦,下一季的也可能跟着别的季节的货被拦下。先把季节日历放好再跑"
    fresh = {"week": WEEK, "tops": {CAT: 500}, "terms": {"vorpal": (40, 30, WEEK, WEEK)}}
    assert Tide(**fresh, marks=MARKS).gate(TODAY) is None and Tide(**fresh, flaw="里面一个词也没有").gate(TODAY) == cal
    for t in (Tide(flaw="里面一个词也没有"), Tide(**{**fresh, "tops": {}}, flaw="里面一个词也没有")):
        said = Tide(week=t.week, terms=t.terms, marks=MARKS).gate(TODAY)
        assert said and t.gate(TODAY) == f"{said};{cal}"


def test_nothing_here_names_an_occasion():
    """用例和 conftest 那份日历里的词都是编的:这个仓库是公开的,真的那一份不许抄进来。"""
    here = Path(__file__).read_text(encoding="utf-8")
    assert not re.search(_NAMES, here, re.I) and not re.search(_NAMES, paths.season_calendar_file().read_text(encoding="utf-8"), re.I)



def test_the_word_whose_season_ends_last_is_named():
    """拦下的理由写哪个词:结束最晚的那个;一样晚的写标题里排在前面的。"""
    a, b = _m("blorp", "2025-05-31 2026-05-30", 6), _m("quux", "2025-05-31 2026-05-30", 6)
    for marks in ((a, b), (b, a)):
        assert Tide(marks=marks).late("B0", "Quux Blorp Mug Set Lamp Lid", None, TODAY).term == "quux"
    early, wide = _m("blorp", "2025-05-31 2026-05-30", 6), _m("quux", "2024-05-18 2025-06-14 2026-05-30", 6)
    assert Tide(marks=(early, wide)).late("B0", "Blorp Quux Mug Set Lamp Lid", None, TODAY).term == "quux"


def test_two_words_that_need_a_partner_vouch_for_each_other():
    """两个「单独出现不算」的词同时在标题开头,互相作证。"""
    a, b = _m("wibble", "2025-05-31 2026-05-30", 6, alone=False), _m("quux", "2025-05-31 2026-05-30", 6, alone=False)
    assert Tide(marks=(a, b)).late("B0", "Wibble Quux Mug Set", None, TODAY)


def test_ends_in_any_order_and_the_same_word_under_another_spelling(tmp_path):
    """结束日期不按先后写也读得对;别的写法里重了的也算同一个词;只看最新的四个结束日。"""
    assert season.read_calendar(_file(tmp_path, "blorp fnarg,,,,2026-05-30 / 2024-06-01 / 2025-05-31,6"), TODAY) == ((BLORP,), "")
    assert season.read_calendar(_file(tmp_path, "blorp,fnarg,,,2026-05-30,6", "zimble,fnarg,,,2026-05-30,6"), TODAY)[1] == "第 3 行「zimble」和第 2 行是同一个词"
    four = [E - weeks(x) for x in (0, 52, 104, 157)]
    assert season._mark("x", (("xxx",),), True, sorted(four), 6).lo == -7



def test_the_gate_waits_for_the_last_season_to_be_over():
    """带两个词的:「季过完以后采到的排名」从最晚过完的那一季算起。"""
    late = _m("quux", "2025-09-20 2026-09-19", 6)
    ask = lambda seen: Tide(marks=(BLORP, late), tops={CAT: 50_000}).late("B0", "Blorp Fnarg Quux Lamp", None, TODAY, 9, CAT, seen)      # noqa: E731
    assert ask(D("2026-09-19") + days(13)).how == season.HELD_OUT and ask(D("2026-09-19") + weeks(2)) is None


def test_a_removed_good_without_a_rank_before_is_not_held():
    """下掉那一周以后才有排名的:说不出它自己的那一季,不按「当过季下掉」拦。"""
    conn = _Ask(_SQL_SERIES=[("B0NEW", WEEK, 30_000, CAT)], _SQL_GONE=[("B0NEW", WEEK + days(2))])
    assert season._gone(conn, TODAY) == {}



def test_a_word_inside_another_spelling_is_no_partner():
    """一个词包在另一个词的别的写法里,不能互相作证。"""
    a, b = _m("snarf", "2025-05-31 2026-05-30", 6, ("wibble hoop",), alone=False), _m("wibble", "2025-05-31 2026-05-30", 6, alone=False)
    assert Tide(marks=(a, b)).late("B0", "Wibble Hoop Mug Set", None, TODAY) is None



def test_the_oldest_of_two_dated_words_is_named():
    """好几个词都该重新取数的,写最旧的那一个日子。"""
    assert "最旧的停在 2026-01-03" in sr._calendar_check(Tide(marks=(BLORP, ZIMBLE)), D("2028-01-01"))[1]
