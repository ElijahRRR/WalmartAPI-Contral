"""过季款:亚马逊排名大跌、同词的货也大多跟着跌了的货,和那一季过完以后才来的季节货。**规则里没有节日名、没有日期**:
排名靠每周收的数据,往年哪一季哪天结束靠数据目录里的季节日历(一份 CSV,不在仓库里)。

输入→输出一览:
  parse_rank(text)                    采集的排名原文 → (大类排名, 大类名)
  week_of(day)                        哪一天 → 那一周的周一
  levels(before)                      此前各周的排名(从早到晚)→ (最好水平, 那以后的最低水平)
  fell(rank, peak, low)               排名 + 这两个水平 → 是不是大跌了、还没回升
  words(title, node_chain)            标题 + 亚马逊类目 ID 链 → 这款货的词
  ebbing(counts, goods, down)         {词: (款数, 大跌的)} + 全部货的两个数 → 退潮词
  read_calendar(path, today)          季节日历那份文件 → (里面的各个词 `Mark`, 用不了的话是为什么)
  pending(conn, today)                → 还没收的整周
  roll(conn, week)                    把一周的采集收成每款一行,写 `catalog.rank_weekly`
  learn(conn, week)                   统计那一周的退潮词,写 `catalog.season_terms`
  load(conn, day, asins, ever)        → `Tide`:近半年的退潮词、各大类前一成的排名线、在架各款自己的排名、当过季下掉还没到下一季的款、
                                      季节日历、在架各款哪一周才开始天天采到排名和哪天上的架,
                                      外加在架各款最早哪一周有排名、排名周表最早的一周(只给人看)
  held_back(conn, tide, today, goods) 还没上架的一批货 → 现在先不上的那些
  Tide.judge(…) / Tide.late(…)        在架的一款算不算过季(不算的话为什么)/ 还没上的一款该不该上
  Tide.came_late(…)                   在架的一款是不是那一季过完以后才来的(下面的第二条和第三条)
  Tide.closed(title, today)           只看标题和季节日历:带着它的候选现在先不上吗
  Tide.alone(…)                       在架的一款不看词、只看它自己,为什么不算(对照用)
  Tide.facts(…)                       在架的一款自己的排名史:第一次有排名的那一周、自己跌没跌、从哪一周起大跌(只给人看,不拿来判)

「什么算过季」只有这一处。在架的看 `Tide.judge`(`services/store_review.arrange`),三条规则依次看,命中一条就下。
**第一条,排名大跌**(`BY_FALL`),四样都满足才下:
  ① 自己大跌:上一个整周的排名,是它近半年里连续四周都达到过的最好水平的 `FALL` 倍以上(同一个大类里比),
     而且还没从那以后的最低水平回升 `FALL` 倍;
  ② 同词的货过半也在同一阵大跌:它的词里有近半年的「退潮词」,而且那个词退潮和它自己大跌是同一阵(`Tide.term`)。
     词 = 标题里的词、相邻两个词、亚马逊类目 ID,**程序每周自己统计**(`learn`),没有人写的词表;同一个父 ASIN 的变体
     只算一款;统计只和近一个季度比,算的是这一个季度刚掉下来的货,早就掉下去、一直躺在底下的不算;
  ③ 已经掉出本大类的前一成:掉了以后还排在前面的,还在大量卖;
  ④ 没有店在近 `STILL_SELLS` 天卖出过,也没有店在它大跌满 `STILL_SELLS` 天以后卖出过(掉下来以后还卖得动的是普通货)。
**第二条,退潮以后才来**(`BY_LATE`)**和第三条,按季节日历**(`BY_CAL`,都在 `Tide.came_late`;所有者 2026-12-30 定「从严下架」):
季后才来的货没在旺季里排过名,自己不会大跌,第一条看不见它们。标题开头得认得出是季节货(第二条靠退潮词,第三条靠日历里的词),
标题里带的日历上的词得全都过完了 `GRACE` 周,那一季结束以后它才开始天天采到排名、也才上的架,近 `UNSOLD` 天没有店卖过,
又不在本大类前一成,才下。那一季结束的时候,已经在架的货里天天采到排名的不到 `ENOUGH`,就说不清谁是季后才来的,不下(`Tide.cover`)。
还没上的看 `Tide.late`(候选池的硬闸、`store_review.ahead`、找回清单):它的词开始退潮还不到一个季度的,整类先不上;
过了一个季度,只拦它自己也大跌了的。两种都不拦退潮以后采到、还排在本大类前一成的。**排名是退潮以前采的不算数**:
旺季里的数说明不了现在,先不上、等重新采到,一直没重采的到上次采集满一年前 `LEAD` 周放行。**当过季下掉的另算**(`_gone`):
按一年一季,拦到它下一季开卖前 `LEAD` 周,不然半年以后它旺季的水平不在「近半年」里了,离下一季还有好几个月就会被重新分出去;
自己没大跌过的(后两条下的)说不出下一季在什么时候,拦一个季度。
**按季节日历的上架闸**(`Tide.closed`,所有者 2026-12-30 定):标题开头带季节词、带的词全都到了季末或者已经过季的先不上,从往年最早的
结束日前 `AHEAD` 周起,到下一季开头前 `LEAD` 周止。季末里近 `UNSOLD` 天有店卖过的、过季以后采到的排名还在前一成的照常上。

**下一季怎么放行**,也只看数据:① 只和近半年比:节日一年一次,过了半年,去年旺季的水平就不拿来比了(和去年旺季比
的话,今年旺季刚起来就会被当成过季);② 排名已经从谷底回升 `FALL` 倍的不算大跌(夏季、冬季这种一季好几个月的货,
淡季没有半年那么长);③ 整类拦的那一个季度从这个词**开始**退潮那一周算起,不从最后一次算:旺季长的货退潮会拖好几个
月,从最后一次算会一直拦到下一季起量(一个词安静了半年以后重新退潮,才算新的一阵,`load`)。数字都是通用的,没有哪一个
跟某个节日、某个日期有关;季节日历只供给「往年哪天结束、旺季几周」,推到今年的算法对每个词都一样(`Mark.phase`)。
来历与验证见 `docs/store_review.md`「过季」。日历文件没有、读不出来的时候,上架闸不按它拦,后两条规则也都不判(第二条要靠它看
带的词里有没有还没过季的),`Tide.lack` 说得出为什么。

表里只存事实(每款每周的排名),判断全在读的时候算:改了上面的数字,只要重算退潮词(`season_sync -p relearn=1`),
不用重读采集。排名周表由 `workflows/season_sync` 每周收一次;没收到上一周或上上周的,`Tide.judge` 谁也不判。
"""

import csv
import logging
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from functools import cached_property
from itertools import groupby
from pathlib import Path
from typing import NamedTuple

from registry import paths, resources
from services import product_events as pe
from services import variant_group
from services.category_blacklist import chain_ids
from services.kpi import CN_TZ

logger = logging.getLogger("services.season")

#: 排名变成最好水平的这么多倍算大跌
FALL = 3
#: 最好水平 = 此前连续这么多周都达到过的排名;此前不满 `MIN_BEFORE` 周的没得比
SUSTAIN, MIN_BEFORE = 4, 2
#: 一个季度几周
QUARTER = 13
#: 统计退潮词往回比这么多周:一个季度,加上守住水平的那四周(一个季度里从守住过的水平掉下来的,才算刚掉下来)
LEARN = QUARTER + SUSTAIN
#: 最好水平只往回找这么多周(半年),退潮词也只记这么久
MEMORY = 2 * QUARTER
#: 排名是这么多周以内的才算新:统计退潮词只算上周、上上周有排名的货;排名周表比这更旧就不拿去下架
RECENT = 2
#: 一周里这么多天采到过排名的才算常采的货(在架款天天采,候选只采一次):前一成的排名线只按它们算;
#: 一款从哪一周起到了这个数,就是从那一周「开始天天采到排名」(`Tide.since`)
STEADY = 3
#: 一个词至少这么多款(变体合并以后)、一个大类至少这么多款才统计
MIN_GOODS = 30
#: 退潮词:带这个词的货里大跌的占比(95% 把握的下限)到这个数,而且是全部货平均的 `LIFT` 倍
MOST, LIFT = 0.5, 3
#: 排名还在本大类前这么多的不算过季
TOP = 0.10
#: 近这么多天还有店卖出的本周先留;大跌满这么多天以后还有店卖出过的,当普通货
STILL_SELLS = 14
#: 当过季下掉的款,拦到它下一季开卖前 `LEAD` 周:下一季 = 它这一季开头的一年(`YEAR` 周)以后。最短拦一个季度,最长三个季度
YEAR, LEAD = 52, 8
#: 下架原因里的「过季」:下架计划写这个词,删除表和事件账本照抄,回头按它认(`_SQL_GONE`)
NAME = "过季"
#: 还没上的款凭什么先不上(`Tide.late`):整类拦、自己也掉了、以前有排名现在采不到、排名是退潮以前采的、当过季下掉的
HELD_CLASS, HELD_OWN, HELD_LOST, HELD_STALE, HELD_GONE = (
    "这一类刚过季", "这一款自己也掉了", "以前有排名、现在采不到排名了", "它的排名是这个词退潮以前采的,说明不了现在",
    f"当{NAME}下掉的,还没到它下一季开卖前 {LEAD} 周")
#: 带退潮词、可是没算过季的原因(`Tide.judge`)
NO_RANK, TOO_NEW, NOT_FALLEN, NOT_TOGETHER, NO_LINE, STILL_TOP, STILL_SOLD = (
    "上周和上上周都没有排名", "排名史不满三周", "自己没大跌", "自己大跌和同词的货不是同一阵", "所在大类货太少、没有排名线", "还在本大类前一成",
    f"近 {STILL_SELLS} 天、或大跌满 {STILL_SELLS} 天以后有店卖出过")
#: 不看词、只看它自己,三条都满足的(`Tide.alone` 交出 None 的)给人看的时候写什么(`Tide.facts`)
FALLEN = "自己大跌了、掉出了本大类前一成、掉下来以后没卖出过"

#: 季节日历:到一个词往年最早的结束日前这么多周起,带它的候选不上(所有者 2026-12-30 定)
AHEAD = 4
#: 往年最晚的结束日再过这么多周才算这一季过完:各年结束的日子有出入,下架多等两周(复核 2026-12-30)
GRACE = 2
#: 近这么多天有店卖过的:在架的不按「季后才来」下,候选在季末不拦(半年;`STILL_SELLS` 那 14 天是排名大跌那一条的)
UNSOLD = 180
#: 一个词至少有这么多年的结束日才拿来推;只有一年的说不准
YEARS = 2
#: 推的时候只看一个词最新的这么多个结束日:年份越攒越多,固定日子的节令每五六年在 52 周一轮上挪一周,全算上闸会越开越早
PAST = 4
#: 标题开头 = 标题的词里前这么多分之一(回测里认出来的款九成四靠这一条)
HEAD = 3
#: 一季结束的时候,已经在架的货里至少这么大一份已经天天采到排名,才说得清谁是季后才来的(`Tide.cover`):五款里有四款那时候
#: 已经有了,还没有的那一款就是那时候还没来;收得少的时候,没有排名多半只是没采到
ENOUGH = 0.8
#: 一个词最新的结束日比这么多周以前还早 = 去年那一季没补进日历,提示重新取数
OLD = YEAR + QUARTER
#: 日历里一个词现在在哪一段:候选照常上 / 候选不上、在架的不动 / 候选不上、在架的季后才来的下 / 数据不够、不拦也不下
IN_SEASON, CLOSING, OUT, UNSURE = "还在季里", "季末", "已经过季", "说不准"
#: 季节日历的五列表头(只读这五列)和「要」
CAL_TERM, CAL_ALSO, CAL_PAIR, CAL_ENDS, CAL_WEEKS = "搜索词", "别的写法", "单独出现不算、要再配一个词", "往年旺季结束的那个周六", "旺季一般几周"
CAL_YES = "要"
#: 还没上的款按日历凭什么先不上(`Tide.late`)
HELD_CLOSING, HELD_OUT = (f"按往年这一季只剩最后 {AHEAD} 周、或者刚结束,现在上已经晚了", "按往年这一季已经过了,下一季还没到")
#: 当过季下掉、可是它自己的排名史里没有大跌的:说不出它那一季多长,从下掉那一周起拦一个季度(`_gone`)
HELD_KEPT = f"当{NAME}下掉还不满一个季度,它自己的排名没有大跌过、说不出下一季是什么时候"
#: 按日历拦下、可是这一季还没过完的候选,一律叫这个名字,不叫「过季」(`Off.label`)
SOON = "快到季末"
#: 在架的款是哪一条判出来的(`Off.rule`;空着 = 排名大跌那一条)
BY_FALL, BY_LATE, BY_CAL = "排名大跌", "退潮以后才来", "按季节日历"
#: 「季后才来」这一条为什么没下(`Tide.came_late`)
STILL_SEASON, NOT_HEAD, NO_COVER, NO_SINCE, RANKED_BEFORE, SOLD_LATELY = (
    "带的季节词里有还没过季的、或者日历说不准的", "认得出季节的词不在标题开头,或者只有一个单独出现不算的词",
    "这一季结束的时候,已经在架的货里天天采到排名的不够多,看不出它是不是季后才来的",
    "还没有哪一周天天采到过它的排名,看不出它是什么时候来的", "这一季结束以前就在架或者有排名", f"近 {UNSOLD} 天有店卖过")
#: 手搭的 `Tide` 没读过日历时 `Tide.lack` 说什么
NOT_READ = "这一趟没有读季节日历"

_CHUNK = 5000

#: 有效观测:完整采集、邮编生效(与 alloc_survey / maintenance_intents 同一口径)
VALID = ("coalesce(outcome, 'ok') = 'ok' "
         "AND coalesce(scrape_params ->> 'zip_verify', '') <> 'mismatch'")

#: 有货:没货的时候排名自己会往下掉,那不是没人要
IN_STOCK = "coalesce(stock_state = 'in_stock' OR stock_count > 0, false)"

# 一周里有货时采到的排名和父 ASIN,哪一天采的按北京时间。时间两头直接比 scraped_at,用得上它的索引
_SQL_WEEK = f"""
SELECT asin, (scraped_at AT TIME ZONE '{CN_TZ.key}')::date, raw ->> '{resources.AMZ_RANK_KEY}', raw ->> 'parent_asin'
FROM catalog.snapshots
WHERE scraped_at >= %(since)s AND scraped_at < %(until)s AND marketplace = 'US' AND {VALID} AND {IN_STOCK}
"""

_SQL_SAVE = """
INSERT INTO catalog.rank_weekly (asin, week, rank, cat, days, family)
SELECT t.asin, %(week)s, t.rank, t.cat, t.days, t.family
FROM unnest(%(asin)s::text[], %(rank)s::int[], %(cat)s::text[], %(days)s::int[], %(family)s::text[])
     AS t(asin, rank, cat, days, family)
"""

# 点名的款各周的排名(从早到晚)
_SQL_SERIES = """
SELECT asin, week, rank, cat FROM catalog.rank_weekly
WHERE asin = ANY(%(asins)s::text[]) AND week >= %(first)s AND week <= %(last)s ORDER BY asin, week
"""

# 点名的款各自最早有排名的那一周、最早天天采到排名的那一周(只看 monday 以前的):逐个 ASIN 顺着主键 (asin, week) 往后摸,
# 前一样只读头一行,后一样读到头一个采满 steady 天的那一周为止(一周都没采满的,只读它自己的那几行)
_SQL_EARLIEST = """
SELECT t.asin, r.week, s.week
FROM unnest(%(asins)s::text[]) AS t(asin)
JOIN LATERAL (
    SELECT week FROM catalog.rank_weekly WHERE asin = t.asin AND week < %(monday)s ORDER BY week LIMIT 1
) r ON true
LEFT JOIN LATERAL (
    SELECT week FROM catalog.rank_weekly
    WHERE asin = t.asin AND week < %(monday)s AND days >= %(steady)s ORDER BY week LIMIT 1
) s ON true
"""

# 排名周表里最早的一周(只看 monday 以前的):用得上 rank_weekly_week_idx,只摸索引的头一行
_SQL_START = "SELECT min(week) FROM catalog.rank_weekly WHERE week < %(monday)s"

# 全部款各周的排名:统计退潮词用
_SQL_ALL = """
SELECT asin, week, rank, cat, family FROM catalog.rank_weekly
WHERE week >= %(first)s AND week <= %(last)s ORDER BY asin, week
"""

_SQL_TITLES = """
SELECT asin, title, browse_node_chain FROM catalog.products
WHERE marketplace = 'US' AND asin = ANY(%(asins)s::text[]) AND btrim(coalesce(title, '')) <> ''
"""

# 点名的款最新一次有效采集的排名原文和哪天采的:逐个 ASIN 从最新往回摸,不扫整张快照表
_SQL_LATEST = f"""
SELECT t.asin, s.rank_text, s.day
FROM unnest(%(asins)s::text[]) AS t(asin)
JOIN LATERAL (
    SELECT raw ->> '{resources.AMZ_RANK_KEY}' AS rank_text, (scraped_at AT TIME ZONE '{CN_TZ.key}')::date AS day
    FROM catalog.snapshots
    WHERE marketplace = 'US' AND asin = t.asin AND {VALID}
    ORDER BY scraped_at DESC LIMIT 1
) s ON true
"""

# 当过季下掉的款、最后一次是哪天下的:事件账本里下架原因以「过季」开头的(用得上 product_events_event_idx)
_SQL_GONE = f"""
SELECT coalesce(asin, sku), max((occurred_at AT TIME ZONE '{CN_TZ.key}')::date) FROM catalog.product_events
WHERE event IN ('{pe.DELETE_SUBMITTED}', '{pe.RETIRE_SUBMITTED}') AND starts_with(detail ->> 'reason', '{NAME}')
  AND occurred_at >= %(since)s AND occurred_at < %(until)s
GROUP BY 1
"""

# 点名的款近 `UNSOLD` 天里最近一次有店卖出是哪天(所有店,取消的不算;用得上 order_lines_asin_idx)
_SQL_LAST_SOLD = f"""
SELECT asin, max((order_date AT TIME ZONE '{CN_TZ.key}')::date) FROM orders.order_lines
WHERE asin = ANY(%(asins)s::text[]) AND order_date >= %(since)s AND order_date < %(until)s
  AND coalesce(sale_status, '') <> 'Cancelled'
GROUP BY asin
"""

# 此前各周记下来的词(从早到晚);term = '' 那一行是那一周全部货的两个数
_SQL_TERMS = """
SELECT term, week, n, fell FROM catalog.season_terms
WHERE week < %(monday)s::date AND week >= %(monday)s::date - %(back)s::int ORDER BY week, term
"""

# 各大类前一成的排名线:只按常采的货算。算上只采一次的候选的话,哪一周选品多,线就跟着变严
_SQL_TOPS = """
SELECT cat, (percentile_disc(%(top)s) WITHIN GROUP (ORDER BY rank))::int FROM catalog.rank_weekly
WHERE week = %(week)s AND days >= %(steady)s GROUP BY cat HAVING count(*) >= %(least)s
"""


def parse_rank(text) -> tuple[int | None, str | None]:
    """输入:采集的排名原文(`#16,324 in Kitchen & Dining #341 in Food Container Sets`)
    → 输出:(大类排名, 大类名);没采到返回 (None, None)。取第一段,后面的是小类。"""
    m = re.search(r"([0-9][0-9,]*)\s+in\s+([^(#|;\n]+)", str(text or ""))
    if not m:
        return None, None
    return int(m.group(1).replace(",", "")), m.group(2).strip()


def week_of(day: date) -> date:
    """输入:哪一天 → 输出:那一周的周一。"""
    return day - timedelta(days=day.weekday())


def levels(before: list[int], whole: bool = True) -> tuple[int | None, int | None]:
    """输入:此前各周的排名(从早到晚,同一个大类)+ 这是不是它全部的排名史 → 输出:(最好水平, 那以后的最低水平);
    周数不够 = (None, None)。

    最好水平 = 连续 `SUSTAIN` 周都达到过的最好排名:每 `SUSTAIN` 周一段,取段里最差的那一周,再在各段里取最好的。
    只好了一两周的(促销、碰巧)不算数:拿最好的一周来比,常年货五款里有一款会被当成大跌;这样比不到百分之四。
    **刚开始采的头两三周也各算一段**(`whole`):旺季前两三周才开始采的货(刚上架的),在旺季里凑不满四周,不这样它永远
    判不出来。往回还有排名史、只是被回看的周数截掉了的(`whole=False`)不这样算:不然每过一周,就有另外两周轮到当「开头」,
    半年前碰巧好过两周的常年货也会被当成从那儿掉下来的。
    最低水平 = 最好的那一段以后,连续 `SUSTAIN` 周都没超过的最差排名(那以后不满 `MIN_BEFORE` 周 = None):谷底在哪。
    """
    first = MIN_BEFORE if whole else SUSTAIN
    if len(before) < first:
        return None, None
    held = [max(before[max(0, end - SUSTAIN):end]) for end in range(first, len(before) + 1)]
    peak = min(held)
    after = before[len(held) - held[::-1].index(peak) - 1 + first:]
    if len(after) < MIN_BEFORE:
        return peak, None
    m = min(SUSTAIN, len(after))
    return peak, max(min(after[i:i + m]) for i in range(len(after) - m + 1))


def fell(rank: int | None, peak: int | None, low: int | None = None) -> bool:
    """输入:排名 + `levels()` 的两个水平 → 输出:是不是大跌了、还没回升(排名数字越大越差)。

    比最好水平差 `FALL` 倍以上算大跌;已经比那以后的最低水平好了 `FALL` 倍的不算:那是下一季起来了。
    """
    return bool(rank and peak) and rank >= FALL * peak and not (low and rank * FALL <= low)


_WORD = re.compile(r"[a-z0-9]+")
_ENTITY = re.compile(r"&#?\w+;")


def _plain(title: str | None) -> str:
    """输入:标题 → 输出:去掉 HTML 转义和重音符号的小写文本(`Décor` 与 `decor` 是同一个词)。
    别的非 ASCII 字符(弯撇号、长横线)当空格:`Valentine’s` 和 `Valentine's` 拆出来的是同一个词。"""
    text = _ENTITY.sub(" ", title or "")
    if not text.isascii():
        text = "".join(c if c.isascii() else " " for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return text.lower()


def _tokens(title: str | None) -> list[str]:
    """输入:标题 → 输出:标题里的词,按原来的次序:三个字母以上的词和四位数。季节日历里的词也这样拆。"""
    return [w for w in _WORD.findall(_plain(title)) if (len(w) >= 3 and not w.isdigit()) or (len(w) == 4 and w.isdigit())]


def words(title: str | None, node_chain: str | None = "") -> frozenset[str]:
    """输入:标题 + 亚马逊类目 ID 链(`catalog.products.browse_node_chain`)→ 输出:这款货的词:
    标题里三个字母以上的词和四位数(年份)、相邻的两个词、`node:<类目 ID>`。"""
    ws = _tokens(title)
    return frozenset(ws) | {f"{a} {b}" for a, b in zip(ws, ws[1:])} | {f"node:{i}" for i in chain_ids(node_chain or "")}


def _floor(k: int, n: int) -> float:
    """输入:n 款里 k 款 → 输出:真实占比的下限(Wilson,95%)。款数少的时候,碰巧过半的不算数。"""
    if not n:
        return 0.0
    z, p = 1.96, k / n
    return (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)


def ebbing(counts: dict[str, tuple[int, int]], goods: int, down: int, most: float | None = None) -> dict[str, tuple[int, int]]:
    """输入:{词: (带这个词的款数, 其中大跌的)} + 全部货的款数、其中大跌的(+ 占比的线,不给 = `MOST`)→ 输出:退潮词 {词: (款数, 大跌的)}。

    过半才算:只比「是平均的几倍」的话,red、holiday 这种到处都有的词也会进来(圣诞后带 red 的货两成大跌,
    是平均的五倍,可是红色的锅铲不是圣诞货)。全部货里大跌的多到六分之一以上(整体行情不好)时线跟着抬高,
    到三分之一哪个词都过不了。
    """
    bar = line(goods, down, most)
    return {t: (n, k) for t, (n, k) in counts.items() if n >= MIN_GOODS and _floor(k, n) >= bar}


def line(goods: int, down: int, most: float | None = None) -> float:
    """输入:全部货的款数、其中大跌的(+ 占比的线,不给 = `MOST`)→ 输出:一个词大跌的占比(保守估计,`Off.sure`)要到多少才算退潮。"""
    return max(MOST if most is None else most, LIFT * down / goods) if goods else 1.0


# ── 季节日历 ────────────────────────────────────────────────────────────────

class Span(NamedTuple):
    """一个词在某一天所在的那一轮:`phase` 哪一段、`early` `late` 这一季最早最晚哪天结束、`back` 下一轮哪天起又能上。说不准的后三项是 None。"""
    phase: str
    early: date | None = None
    late: date | None = None
    back: date | None = None

    @property
    def shut(self) -> date | None:
        """候选从哪天起不上。"""
        return self.early and self.early - timedelta(weeks=AHEAD)

    @property
    def over(self) -> date | None:
        """从哪天起算这一季过完了。"""
        return self.late and self.late + timedelta(weeks=GRACE)


@dataclass(frozen=True)
class Mark:
    """季节日历里的一个词:`term` 文件里写的词、`forms` 它和别的写法各自拆出来的词串、`alone` 单独出现算不算、
    `last` 最新一年的结束日(说不准 = None)、`lo` `hi` 最新 `PAST` 个结束日相对 `last` 最早最晚差几天(放在 52 周一轮上比)、`weeks` 旺季一般几周。"""
    term: str
    forms: tuple[tuple[str, ...], ...]
    alone: bool
    last: date | None
    lo: int = 0
    hi: int = 0
    weeks: int = 1

    def phase(self, day: date) -> Span:
        """输入:哪一天 → 输出:这个词那一天在哪一段,和那一轮的几个日子(`Span`)。

        一轮 `YEAR` 周,从「又能上」那天(按往年最早的那一年算,旺季开头再往前 `LEAD` 周)转到下一轮的那天。最早的那一年管闸什么时候关、
        下一轮什么时候开,最晚的那一年管什么时候算过完。
        """
        if self.last is None:
            return Span(UNSURE)
        cycle = timedelta(weeks=YEAR)
        ready = self.last + timedelta(days=self.lo) - timedelta(days=7 * self.weeks - 1) - timedelta(weeks=LEAD)
        n = (day - ready).days // cycle.days                                # 往下取整:比文件里最早的那一年还早的日子是负数
        span = Span("", self.last + timedelta(days=self.lo) + n * cycle, self.last + timedelta(days=self.hi) + n * cycle,
                    ready + (n + 1) * cycle)
        return span._replace(phase=IN_SEASON if day < span.shut else CLOSING if day < span.over else OUT)


_CAL_HEADS = (CAL_TERM, CAL_ALSO, CAL_PAIR, CAL_ENDS, CAL_WEEKS)
#: 结束日期只认这一种写法;年份以 0 开头的一定是打错了
_CAL_DAY = re.compile(r"[1-9][0-9]{3}-[0-9]{2}-[0-9]{2}")
#: 词里不该有的隔开用的符号(半角的,和中文输入法打出来的顿号、全角的逗号、分号、斜线、竖线):留着的话几个词会连成一长串,
#: 哪个标题都对不上,那几个词就悄悄不管用了
_CAL_SPLIT = re.compile(r"[/,;|\\\u3001\uff0c\uff1b\uff0f\uff5c\uff3c]")


def read_calendar(path: Path, today: date | None = None) -> tuple[tuple[Mark, ...], str]:
    """输入:季节日历文件的路径(+ 今天:给了就查有没有还没到的结束日)→ 输出:(各个词, 用不了的话是为什么);
    用得了 = 第二项是空串,用不了 = 第一项是空的。

    文件是人手维护的:里面写成什么样都不抛异常。只读 `_CAL_HEADS` 那五列,别的列不看。**有一处写错就整份不用、说清楚是哪一行**:
    只跳过那一行的话,那个词的保护就悄悄没了。写得对、只是数据太少的行不算写错,那个词是「说不准」(`_mark`)。
    """
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f, strict=True)          # 不严的话,少一个引号会把后面的行全吞进一格里,一声不响
            heads, rows = list(reader.fieldnames or ()), [(reader.line_num, row) for row in reader]
    except FileNotFoundError:
        marks, flaw = (), f"数据目录里没有这份文件({'/'.join(path.parts[-3:])})"
    except (OSError, UnicodeDecodeError):
        marks, flaw = (), "文件打不开,或者不是 UTF-8 的 CSV(Excel 请「另存为 → CSV UTF-8(逗号分隔)」)"
    except csv.Error:
        marks, flaw = (), "文件不是读得通的 CSV,多半是哪一格的双引号没有成对"
    else:
        marks, flaw = _marks(heads, rows, today)
    if flaw:
        logger.warning("季节日历用不了:%s", flaw)
    return marks, flaw


def _marks(heads: list, rows: list[tuple[int, dict]], today: date | None) -> tuple[tuple[Mark, ...], str]:
    """输入:表头 + [(文件里的第几行, 那一行)] + 今天 → 输出:同 `read_calendar`:逐行查,碰到头一处写错的就停。"""
    if not heads or not rows:
        return (), "里面一个词也没有"
    names = [(h or "").strip() for h in heads]
    for head in _CAL_HEADS:
        if names.count(head) > 1:
            return (), f"表头里「{head}」这一列出现了两次"
    for head in _CAL_HEADS:
        if head not in names:
            return (), f"表头里没有「{head}」这一列"
    at, marks, used, weekday = [heads[names.index(head)] for head in _CAL_HEADS], [], {}, None
    for i, row in rows:
        term, also, pair, days, weeks = cells = [(row.get(h) or "").strip() for h in at]
        if not any(cells):
            continue
        if not term:
            return (), f"第 {i} 行的搜索词是空的"
        forms = {}                                                          # {拆出来的词串: 文件里怎么写的},次序照文件
        for text in (term, *_pieces(also)):
            if m := _CAL_SPLIT.search(text):
                return (), f"第 {i} 行的「{text}」里有「{m[0]}」:搜索词一行写一个,别的写法几个之间只能用 / 隔开"
            if not (form := tuple(_tokens(text))):
                return (), f"第 {i} 行的「{text}」拆不出词"
            forms.setdefault(form, text)
        if pair not in ("", CAL_YES):
            return (), f"第 {i} 行「{term}」的「{CAL_PAIR}」那一格只能空着或者写「{CAL_YES}」"
        ends = []
        for piece in _pieces(days):
            try:
                ends.append(date.fromisoformat(piece if _CAL_DAY.fullmatch(piece) else ""))
            except ValueError:
                return (), f"第 {i} 行「{term}」的结束日期读不出来:{piece}(要写成 年-月-日、用短横连着,几个日期之间才用 / 隔开)"
        if today and ends and max(ends) > today:
            return (), f"第 {i} 行「{term}」的结束日期 {max(ends):%Y-%m-%d} 还没到,多半是年份填错了"
        early = sorted(ends)
        if any((b - a).days < MEMORY * 7 for a, b in zip(early, early[1:])):
            return (), f"第 {i} 行「{term}」同一季写了两个结束日期"
        if not (weeks.isascii() and weeks.isdigit()):
            return (), f"第 {i} 行「{term}」的「{CAL_WEEKS}」不是整数"
        for form in forms:
            if form in used:
                return (), f"第 {i} 行「{term}」和第 {used[form]} 行是同一个词"
        used.update(dict.fromkeys(forms, i))
        for end in ends:
            weekday = end.weekday() if weekday is None else weekday
            if end.weekday() != weekday:
                return (), f"第 {i} 行「{term}」的结束日期和前面的不在同一个星期几上,多半有一格填错了"
        marks.append(_mark(term, tuple(forms), not pair, early, int(weeks) if len(weeks) < 5 else 0))      # 长得离谱的数当超出范围
    return (tuple(marks), "") if marks else ((), "里面一个词也没有")


def _pieces(cell: str) -> list[str]:
    """输入:用 / 隔开的一格 → 输出:里面的各段,空的不要。"""
    return [x.strip() for x in cell.split("/") if x.strip()]


def _mark(term: str, forms: tuple, alone: bool, ends: list[date], weeks: int) -> Mark:
    """输入:一个词、它的词串、单独出现算不算 + 各年的结束日(从早到晚)+ 旺季几周 → 输出:`Mark`。

    只看最新的 `PAST` 个结束日,放在 `YEAR` 周一轮上和最新的那一个比,各差几天。**说不准**(`last` = None)= 结束日不到 `YEARS` 个、
    各年差了一个季度以上、或者旺季周数不在 1 ~ `MEMORY`:这种词不拦也不下,带着它的款反而受保护(`Tide.came_late`、`Tide.closed`)。
    """
    cycle = YEAR * 7
    half = cycle // 2
    offs = [((e - ends[-1]).days + half - 1) % cycle - (half - 1) for e in ends[-PAST:]]
    if len(ends) < YEARS or not 1 <= weeks <= MEMORY or max(offs) - min(offs) > QUARTER * 7:
        return Mark(term, forms, alone, None)
    return Mark(term, forms, alone, ends[-1], min(offs), max(offs), weeks)


def _akin(a: Mark, b: Mark) -> bool:
    """输入:日历里的两个词 → 输出:是不是一个包在另一个里面(某一种写法是另一个某一种写法里连着的一段)。这样的两个词不能互相作证。"""
    within = lambda x, y: any(y[i:i + len(x)] == x for i in range(len(y) - len(x) + 1))      # noqa: E731
    return any(within(x, y) or within(y, x) for x in a.forms for y in b.forms)


@dataclass(frozen=True)
class Off:
    """过了季的一款。`term` 命中的退潮词,带它的 `goods` 款里 `down` 款刚大跌,`week` 是哪一周的数(就是最近一周 = None);
    `rank` `peak` 是这一款自己的排名和最好水平(只凭词拦下的候选没有,两个都是 None)。
    `how` 只有还没上的款有:凭什么先不上(`HELD_*`);`back` 是估计哪一天以后放行(当过季下掉的、排名是退潮以前采的、
    按日历拦下的才有;当过季下掉的不看词,`term` 是空的)。`rule` 是哪一条判出来的:空 = 排名大跌;`BY_LATE`;`BY_CAL`(按日历拦下的候选也是它;
    `term` 是季节日历里的词,`goods` `down` 都是 0)。后两条判出来的在架款多两项:`first` 它从哪一周起天天采到排名、
    `end` 到哪一天为止就在的都不算季后才来(按日历的 = 它带的季节词里结束最晚的那一个,按往年最晚哪天结束)。
    `other` 只有按日历的有:日子是标题里另一个季节词定的,那个词是哪个(空 = 就是 `term` 自己);不写出来的话,依据就把那个词的
    日子说成了 `term` 的。"""
    term: str
    goods: int
    down: int
    week: date | None = None
    rank: int | None = None
    peak: int | None = None
    back: date | None = None
    how: str = ""
    rule: str = ""
    first: date | None = None
    end: date | None = None
    other: str = ""

    @property
    def name(self) -> str:
        return self.term.replace("node:", "亚马逊类目 ")

    @property
    def label(self) -> str:
        """拦在候选池外的时候归在哪个名下:这一季还没过完的叫「快到季末」,其余的都叫「过季」。"""
        return SOON if self.how == HELD_CLOSING else NAME

    @property
    def drop(self) -> float:
        return self.rank / self.peak if self.rank and self.peak else 0.0

    @property
    def sure(self) -> float:
        """带这个词的货里大跌的占比至少是多少(保守估计,95% 把握的下限)。算不算退潮看的是它,不是 `down / goods`。"""
        return _floor(self.down, self.goods)

    @property
    def kind(self) -> str:
        """这一类货怎么了、凭什么先不上(不带这一款自己的数:候选池里原因相同的要能并成一行)。"""
        if not self.term:
            return self.how
        if self.rule == BY_CAL:
            if self.other:
                return f"带季节词「{self.name}」和「{self.other}」," + (f"「{self.other}」{self.how}" if self.how else
                                                                f"按往年到 {self.end:%Y-%m-%d} 都已经结束")
            return f"带季节词「{self.name}」," + (self.how or f"按往年这一季到 {self.end:%Y-%m-%d} 已经结束")
        if self.rule == BY_LATE:
            return f"带退潮词「{self.name}」,到 {self.end:%Y-%m-%d} 它带的词都已经开始退潮、或者按往年已经结束"
        when = f"{self.week:%m-%d} 那一周," if self.week else ""
        return (f"{when}带「{self.name}」的 {self.goods:,} 款里 {self.down / self.goods:.0%} 的排名比近一个季度掉了 {FALL} 倍以上"
                + (f";{self.how}" if self.how else ""))

    def __str__(self) -> str:
        if self.back:
            return f"{self.kind}(估计 {self.back:%Y-%m-%d} 以后放行)"
        if self.rule in (BY_LATE, BY_CAL):
            return (f"{self.kind};它 {self.first:%Y-%m-%d} 那一周才开始天天采到排名,近 {UNSOLD} 天没有店卖过,"
                    f"排名 #{self.rank:,} 不在本大类前一成")
        return (f"排名从 #{self.peak:,} 掉到 #{self.rank:,};" if self.peak else "") + self.kind


@dataclass
class Tide:
    """潮水:`week` 排名算到哪一周(没算过 = None)、`terms` 近半年的退潮词 {词: (款数, 大跌的, 最后一次是哪一周, 这一阵头一次是哪一周)}、
    `goods` `down` 最近一周全部货的款数和其中大跌的、`tops` {大类: 前一成的排名线}、
    `own` 在架的 {ASIN: (排名, 最好水平, 那以后的最低水平, 大类, 哪一周, 从哪一周起一直大跌)}、
    `past` 还没上架的 {ASIN: {大类: (最好水平, 那以后的最低水平)}}、
    `gone` 当过季下掉、还没到下一季的 {ASIN: (哪一周放行, 下掉时的最好水平, 大类)}(`_gone`;自己没大跌过、只拦一个季度的,后两项是 None)、
    `near` 最近一周到了线的一半、还没过线的词 {词: (款数, 大跌的)}(只拿来说明,不拿来判)。空的(缺省)= 谁也不判。
    `first` 在架的 {ASIN: 排名周表里它最早的那一周}、`start` 排名周表里最早的一周(表是空的 = None):这两样也只拿来说明
    (`facts`),哪一条判断都不看它们;和别的一样,只看 `load` 站着的那一周以前的行(`_earliest`)。
    `since` 在架的 {ASIN: 它从哪一周起天天采到排名}(头一个采满 `STEADY` 天的周;一周都没有的不出现)、`listed` 在架的
    {ASIN: 最早哪天上的架}(`load` 没给日子就是空的):「季后才来」的两条看它们(`came_late`、`cover`)。
    `ever` {ASIN: 我们自己任何一家店最早哪天上过架}(没参与的店、已经不在架的行都算):只拿来证明「早就在」(`_there`),
    不进 `cover`:那里数的是在架的货。
    `marks` 季节日历里的词(`read_calendar`;空的 = 上架闸不按日历拦,「季后才来」的两条也不判)、`flaw` 日历用不了的话是为什么。"""
    week: date | None = None
    terms: dict[str, tuple[int, int, date, date]] = field(default_factory=dict)
    goods: int = 0
    down: int = 0
    tops: dict[str, int] = field(default_factory=dict)
    own: dict[str, tuple] = field(default_factory=dict)
    past: dict[str, dict[str, tuple]] = field(default_factory=dict)
    gone: dict[str, tuple[date, int, str]] = field(default_factory=dict)
    near: dict[str, tuple[int, int]] = field(default_factory=dict)
    first: dict[str, date] = field(default_factory=dict)
    start: date | None = None
    since: dict[str, date] = field(default_factory=dict)
    listed: dict[str, date] = field(default_factory=dict)
    ever: dict[str, date] = field(default_factory=dict)
    marks: tuple[Mark, ...] = ()
    flaw: str = ""

    def fresh(self, today: date) -> bool:
        """输入:今天 → 输出:排名是不是算到了上一周或上上周。再旧的不拿去下架。"""
        return self.week is not None and (week_of(today) - self.week).days <= RECENT * 7

    def gap(self, today: date) -> str | None:
        """输入:今天 → 输出:排名不够新的话缺在哪(一句话);够新 = None。"""
        if self.fresh(today):
            return None
        return f"亚马逊排名只收到 {self.week:%m-%d} 那一周" if self.week else "亚马逊排名一周都没收过"

    def lack(self) -> str | None:
        """输入:无 → 输出:季节日历用不了的话是为什么(一句话);用得了 = None。"""
        return None if self.marks else self.flaw or NOT_READ

    def gate(self, today: date) -> str | None:
        """输入:今天 → 输出:还没上的款这道闸现在拦得对不对:不对的话一句话(缺在哪、后果、先做什么);没毛病 = None。

        排名不够新:只拦得住记得的词,那以后才过季的货拦不住。够新、可是一条前一成的排名线都算不出来(那一周采集停过):
        带退潮词的候选排名再好也先不上。季节日历用不了:按日历的闸谁也没拦。都得让人看见(分配的摘要里「⚠ 过季闸」那一行)。
        """
        said = None
        if why := self.gap(today):
            said = f"{why},新过季的货拦不住。先跑 season_sync"
        elif self.terms and not self.tops:
            said = (f"排名收到 {self.week:%m-%d} 那一周,可是没有哪个大类常采的货够 {MIN_GOODS} 款,前一成的排名线算不出来:"
                    "带退潮词的候选排名再好也先不上。先查采集和 season_sync 的摘要")
        if why := self.lack():
            cal = f"季节日历用不了({why}),带季节词的候选这一趟没按日历拦。先把季节日历放好再跑"
            return f"{said};{cal}" if said else cal
        return said

    @cached_property
    def _maybe(self):
        """粗筛:标题里有没有退潮词用到的词、类目链里有没有退潮的类目。候选池几十万款,不用逐款拆词。"""
        parts = sorted({w for t in self.terms if not t.startswith("node:") for w in t.split()})
        return (re.compile(r"(?<![a-z0-9])(?:" + "|".join(parts) + r")(?![a-z0-9])") if parts else None,
                {t[5:] for t in self.terms if t.startswith("node:")})

    def term(self, title: str | None, node_chain: str | None, since: date | None = None) -> tuple[str, int, int, date, date] | None:
        """输入:标题 + 类目 ID 链(+ 这一款从哪一周起一直大跌)→ 输出:它带的退潮词 (词, 款数, 大跌的, 最后一次是哪一周, 头一次是哪一周);
        一个都不带 = None。

        带好几个的,取开始退潮最晚的(刚过的那一季);一样晚的先取标题里的词(比类目编号好认),再取大跌占比高的。
        **给了 `since` 就只认和它同一阵退潮的词**:它开始大跌那一周,不早于这个词开始退潮前一个季度,不晚于这个词最后一次退潮后
        `RECENT` 周。词要记半年,这半年里带这个词的常年货因为别的事大跌(断供、被跟卖)的不少,那不是过季。
        """
        if not self.terms:
            return None
        text, nodes = self._maybe
        if not (text and text.search(_plain(title)) or nodes.intersection(chain_ids(node_chain or ""))):
            return None
        hits = [(first, not t.startswith("node:"), k / n, n, t)
                for t in words(title, node_chain) if t in self.terms for n, k, last, first in [self.terms[t]]
                if since is None or first - timedelta(weeks=QUARTER) <= since <= last + timedelta(weeks=RECENT)]
        if not hits:
            return None
        t = max(hits)[-1]
        n, k, last, first = self.terms[t]
        return t, n, k, last, first

    @cached_property
    def _firsts(self):
        """粗筛:日历里每一种写法的头一个词。标题里一个都没有的不用拆词。"""
        firsts = sorted({f[0] for m in self.marks for f in m.forms})
        return re.compile(r"(?<![a-z0-9])(?:" + "|".join(firsts) + r")(?![a-z0-9])") if firsts else None

    def spot(self, title: str | None) -> tuple[dict[Mark, int], int]:
        """输入:标题 → 输出:({它带的日历上的词: 从标题的第几个词起(0 = 头一个)}, 标题一共几个词);一个都不带 = ({}, 0)。

        带 = 这个词的某一种写法是标题里连着的几个词、次序也一样。一个包着一个的都算带着。
        """
        if not (self._firsts and self._firsts.search(_plain(title))):
            return {}, 0
        ws, got = _tokens(title), {}
        for m in self.marks:
            if at := [i for f in m.forms for i in range(len(ws) - len(f) + 1) if tuple(ws[i:i + len(f)]) == f]:
                got[m] = min(at)
        return (got, len(ws)) if got else ({}, 0)

    @staticmethod
    def _anchors(got: dict[Mark, int], n: int) -> list[Mark]:
        """输入:`spot()` 的两样 → 输出:其中认得出这款货的词:在标题开头(前 1/`HEAD`),而且单独出现就算,或者标题里另有一个
        不包着它、也不被它包着的日历上的词。一个都没有的,碰巧提到节令而已,日历不管它。"""
        return [m for m, i in got.items() if i * HEAD < n and (m.alone or any(o is not m and not _akin(m, o) for o in got))]

    @staticmethod
    def _named(marks: list[Mark], spans: dict[Mark, Span], got: dict[Mark, int]) -> Mark:
        """输入:认得出这款货的词(给它带的全部的词,就是问日子是哪个词定的)+ 各自的那一轮 + 各自在标题里的位置
        → 输出:写进依据的那一个:结束最晚的;一样晚取靠前的,再按词排。"""
        return max(sorted(marks, key=lambda m: (got[m], m.term)), key=lambda m: spans[m].late)      # max 取头一个最大的

    def seasons(self, day: date) -> dict[str, list[tuple[Mark, date | None]]]:
        """输入:哪一天 → 输出:{哪一段: [(日历里的词, 这一段到哪天为止)]},先变的在前;说不准的没有日子。没有词的段不出现。只给人看。"""
        out: dict[str, list] = {}
        for m in self.marks:
            s = m.phase(day)
            out.setdefault(s.phase, []).append((m, {IN_SEASON: s.shut, CLOSING: s.over, OUT: s.back}.get(s.phase)))
        return {phase: sorted(xs, key=lambda x: (x[1] or day, x[0].term)) for phase, xs in out.items()}

    def dated(self, day: date) -> list[Mark]:
        """输入:哪一天 → 输出:日历里结束日旧了的词:最新的一个也在 `OLD` 周以前,去年那一季没补进来。"""
        return [m for m in self.marks if m.last and (day - m.last).days > OLD * 7]

    @cached_property
    def _covers(self) -> dict[date, float | None]:
        """`cover` 算过的,一季只算一回。"""
        return {}

    def cover(self, edge: date) -> float | None:
        """输入:一季结束的那一天 → 输出:那一周以前就在架的款里,到那时候已经天天采到排名的占多少;在架的不到 `MIN_GOODS` 款 = None。

        到了 `ENOUGH`,「那时候还没有排名」才说明那时候还没来;不到的话多半只是没采到。
        """
        if edge not in self._covers:
            there = [self.since.get(a) for a, day in self.listed.items() if day < week_of(edge)]
            self._covers[edge] = sum(w is not None and w <= edge for w in there) / len(there) if len(there) >= MIN_GOODS else None
        return self._covers[edge]

    def strong(self, rank: int | None, cat: str | None) -> bool:
        """输入:排名 + 大类 → 输出:是不是还在本大类的前一成(没排名、大类太小没有线的 = 不是)。"""
        return rank is not None and cat in self.tops and rank <= self.tops[cat]

    def _hit(self, hit: tuple, rank=None, peak=None, how: str = "", back: date | None = None) -> Off:
        """输入:`term()` 的产物 + 这一款自己的排名与最好水平(+ 还没上的款凭什么拦、估计哪天以后放行)
        → 输出:`Off`(词是最近一周退的潮就不写哪一周)。"""
        term, n, k, week, _first = hit
        return Off(term, n, k, None if week == self.week else week, rank, peak, back, how)

    def judge(self, asin: str | None, title: str | None, node_chain: str | None, today: date,
              last: date | None = None, rank: int | None = None, cat: str | None = None) -> Off | str | None:
        """输入:在架的一款(ASIN、标题、类目 ID 链)+ 今天 + 最近一次有店卖出是哪天 + 最新一次采集的排名、大类(后两条规则用)
        → 输出:过季的依据(`Off`);带退潮词或季节词、可是没算过季的,是没算的原因(一句话);两种词都不带、或排名不够新 = None。

        先看排名大跌那一条(`_fell`),没命中再看季后才来的两条(`came_late`)。都没命中的,带退潮词的写前一条的原因,
        只带季节词的写后两条的原因。
        """
        if not self.fresh(today):
            return None
        hit = self.term(title, node_chain)
        if not hit and not self.spot(title)[0]:
            return None
        old = self._fell(asin, title, node_chain, today, last) if hit else None
        if isinstance(old, Off):
            return old
        more = self.came_late(asin, title, node_chain, today, last, rank, cat)
        return more if isinstance(more, Off) else old or more

    def _fell(self, asin: str | None, title: str | None, node_chain: str | None, today: date, last: date | None) -> Off | str:
        """输入:在架、带退潮词的一款 + 今天 + 最近一次有店卖出是哪天 → 输出:排名大跌那一条的依据(`Off`);没算的是原因(一句话)。

        还在卖的留着:近 `STILL_SELLS` 天有店卖出过的本周先留;**大跌满 `STILL_SELLS` 天以后还有店卖出过的当普通货**,
        这一轮大跌里都不下(头两周卖出的是旺季的尾单,不算数)。
        """
        why = self.alone(asin, today, last)
        if why in (NO_RANK, TOO_NEW, NOT_FALLEN):
            return why
        rank, peak, _low, _cat, _week, since = self.own[asin]
        if not (hit := self.term(title, node_chain, since)):
            return NOT_TOGETHER
        return why or self._hit(hit, rank, peak)

    def alone(self, asin: str | None, today: date, last: date | None = None) -> str | None:
        """输入:在架的一款 + 今天 + 最近一次有店卖出是哪天 → 输出:不看词、只看它自己,它为什么不算(一句话);自己那三条都满足 = None。

        排名大跌那一条(`_fell`)的①③④就是它。不带退潮词、也不带季节词的在架款拿它数一遍当对照(`store_review` 的摘要):常年货里碰巧三条都满足的占多少,
        带退潮词的常年货被错当成过季的机会就拿这个比例估。
        """
        row = self._recent(asin)
        if row is None:
            return NO_RANK
        rank, peak, low, cat, _week, since = row
        if peak is None:
            return TOO_NEW
        if not fell(rank, peak, low):
            return NOT_FALLEN
        if why := self._under(rank, cat):
            return why
        if last and ((today - last).days <= STILL_SELLS or (last - since).days >= STILL_SELLS):
            return STILL_SOLD
        return None

    def _recent(self, asin: str | None) -> tuple | None:
        """输入:在架的一款 → 输出:它在 `own` 里的那一行;上周和上上周都没有排名 = None。"""
        row = self.own.get(asin)
        return row if row and row[0] is not None and (self.week - row[4]).days < RECENT * 7 else None

    def _under(self, rank: int, cat: str | None) -> str | None:
        """输入:排名 + 大类 → 输出:为什么不算掉出了本大类前一成(大类没有排名线、还在前一成);掉出去了 = None。"""
        return NO_LINE if cat not in self.tops else STILL_TOP if rank <= self.tops[cat] else None

    def came_late(self, asin: str | None, title: str | None, node_chain: str | None, today: date, last: date | None = None,
                  rank: int | None = None, cat: str | None = None) -> Off | str | None:
        """输入:在架的一款(ASIN、标题、类目 ID 链)+ 今天 + 最近一次有店卖出是哪天 + 最新一次采集的排名、大类
        → 输出:「季后才来」的依据(`Off`,`rule` 是 `BY_LATE` 或 `BY_CAL`);带退潮词或季节词、可是没下的,是没下的原因(一句话);
        两种词都不带、排名不够新、或季节日历用不了 = None。

        **日历用不了的那一趟两条都不判**,退潮词那一条也不:没有日历,看不出它带的词里有没有还在季里的,季后也不知道该从哪天算起。
        删掉一款要赔一次删除和一个新码,等日历放好再判不迟。依次看:
          · 标题里带的日历上的词(不管在哪个位置、认不认得出这款货)得全都已经过季:有一个没过完、或者说不准,就留着;
          · 标题开头得认得出它是季节货。退潮词认得出的(`_word`)走 `BY_LATE`,日历上的词认得出的(`_anchors`)走 `BY_CAL`,
            两条都对得上先记 `BY_LATE`;
          · 它得是**那一季结束以后才来的**(`_there`)。那一季结束 = 带的日历上的词里结束最晚的那一天;`BY_LATE` 另外和它的词
            开始退潮那一周的前一天比,取晚的;
          · 近 `UNSOLD` 天没有店卖过;上周的排名和最新一次采到的排名都不在本大类前一成(后一个和候选那道闸看的是同一个数:
            只看前一个的话,今天下掉的明天又放得进来)。
        """
        if not self.fresh(today) or self.lack():
            return None
        hit, (got, n) = self.term(title, node_chain), self.spot(title)
        if not (hit or got):
            return None
        spans, cases = {m: m.phase(today) for m in got}, []
        if any(s.phase != OUT for s in spans.values()):
            return STILL_SEASON
        end = max((s.late for s in spans.values()), default=date.min)
        if word := self._word(title, hit, bool(got), today):
            cases.append((self._hit((word, *self.terms[word])), BY_LATE, max(hit[4] - timedelta(days=1), end)))
        if marks := self._anchors(got, n):
            mark, by = self._named(marks, spans, got), self._named(list(got), spans, got)
            cases.append((Off(mark.term, 0, 0, other=by.term if spans[mark].late < end else ""), BY_CAL, end))
        if not cases:
            return NOT_HEAD
        row = self._recent(asin)
        if row is None:
            return NO_RANK
        for base, rule, edge in cases:
            if not (why := self._there(asin, edge)):
                break
        if why:
            return why
        if last and (today - last).days <= UNSOLD:
            return SOLD_LATELY
        return self._under(row[0], row[3]) or (STILL_TOP if self.strong(rank, cat) else
                                               replace(base, rank=row[0], rule=rule, first=self.since[asin], end=edge))

    def _there(self, asin: str | None, edge: date) -> str | None:
        """输入:在架的一款 + 那一季结束的那一天 → 输出:为什么不算那以后才来的(一句话);那以后才来的 = None。

        那以前就天天采到排名、或者那以前就在哪家店上过架的(没参与的店、后来下了架的都算,`ever`),都是早就在的。上架日期只拿来
        证明「早就在」:日期早的一定早就在,日期晚的不一定是后来的(换过码、在别的店上过)。另一半要两样都有:它天天采到排名是
        那以后的事,而且那时候已经在架的货大多已经天天采到排名(`cover`),它没有才说明它还没来。
        """
        since, share = self.since.get(asin), self.cover(edge)
        if any(d and d <= edge for d in (since, self.listed.get(asin), self.ever.get(asin))):
            return RANKED_BEFORE
        if share is None or share < ENOUGH:
            return NO_COVER
        return None if since else NO_SINCE

    def _word(self, title: str | None, hit: tuple | None, paired: bool, today: date) -> str | None:
        """输入:标题 + `term()` 的产物 + 标题带不带日历上的词 + 今天 → 输出:标题开头认得出这款货的那个退潮词;认不出 = None。

        只认标题里的词(类目不算),它自己这一阵得是近一个季度里开始退潮的(标题里别的词刚退潮不算数)。两个词连着的单独就算;
        只有一个词的,标题里还得有日历上的词、或者另一个不包着它的退潮词作证:光凭一个词认出来的,回测里都不是季节货。
        好几个都行的取开始退潮最晚的,再取大跌占比高的。
        """
        if not hit:
            return None
        ws, since = _tokens(title), week_of(today) - timedelta(weeks=QUARTER + 1)
        at = [(i, t) for i, w in enumerate(ws) for t in (w, " ".join(ws[i:i + 2])) if t in self.terms]
        ok = {t for i, t in at if i * HEAD < len(ws) and self.terms[t][3] >= since
              and (" " in t or paired or any(t not in o.split() for _i, o in at))}
        return max(ok, key=lambda t: (self.terms[t][3], self.terms[t][1] / self.terms[t][0], self.terms[t][0], t), default=None)

    def facts(self, asin: str | None, today: date, last: date | None = None) -> tuple[date | None, str, date | None]:
        """输入:在架的一款 + 今天 + 最近一次有店卖出是哪天
        → 输出:它自己的排名史里的三件事 (第一次有排名的那一周, 自己的排名跌没跌, 从哪一周起大跌);没有的是 None、空串、None。

        **只给人看,不拿来判**(`store_review` 写进在架逐款;带不带退潮词的款都写,不带词的款别处看不到这些)。
        第一次有排名的那一周 = 排名周表里它最早的一行,整张表里找,不只是回看的那半年(`first`;和别的一样只看 `load` 站着的那一周
        以前的行,`_earliest`);那以前一行都没有 = None。表是从 `start` 那一周才开始有的:等于 `start` 的,只说明它至少从那时起就有排名。
        跌没跌 = `alone` 的那一句,自己那三条都满足的写 `FALLEN`。**排名不够新(`fresh`)的时候后两项都不写**:旧数不当成现在的结论。
        从哪一周起 = 它连着算大跌的头一周(`own` 的第六项),只有现在还算大跌的才写(跌没跌那一句是 `NO_LINE`、`STILL_TOP`、
        `STILL_SOLD`、`FALLEN` 的);别的款那一项只是排名所在的那一周(`load` 只给大跌的款问从哪一周起),写出来会被读成刚掉下来。
        """
        first = self.first.get(asin)
        if not self.fresh(today):
            return first, "", None
        why = self.alone(asin, today, last)
        return first, why or FALLEN, None if why in (NO_RANK, TOO_NEW, NOT_FALLEN) else self.own[asin][5]

    def off(self, asin: str | None, title: str | None, node_chain: str | None, today: date, last: date | None = None) -> Off | None:
        """输入:同 `judge` → 输出:过季的依据;不算过季 = None。(只要结论、不要原因的时候用;下架计划走 `judge`。)"""
        got = self.judge(asin, title, node_chain, today, last)
        return got if isinstance(got, Off) else None

    def closed(self, title: str | None, today: date) -> tuple[str, Mark, date, date, str] | None:
        """输入:标题 + 今天 → 输出:只看标题和季节日历,候选现在拦不拦:(`HELD_CLOSING` 或 `HELD_OUT`, 写进依据的那个词,
        估计哪天以后放行, 哪天起算过完, 还没过完的是标题里另一个词的话是哪个);不拦 = None。不读库,不看排名,也不看卖没卖过。

        带的词里有一个还在季里、或者说不准的就不拦,标题开头认不出是季节货的也不拦。带好几个词的,有一个还没过完就是季末,
        放行看最早又能上的那一个。
        """
        got, n = self.spot(title)
        spans = {m: m.phase(today) for m in got}
        if any(s.phase in (IN_SEASON, UNSURE) for s in spans.values()) or not (marks := self._anchors(got, n)):
            return None
        out, mark = all(s.phase == OUT for s in spans.values()), self._named(marks, spans, got)
        other = "" if out or spans[mark].phase == CLOSING else self._named(list(got), spans, got).term
        return (HELD_OUT if out else HELD_CLOSING, mark, min(s.back for s in spans.values()), max(s.over for s in spans.values()), other)

    def _held_by_calendar(self, title: str | None, today: date, rank: int | None, cat: str | None, seen: date | None,
                          sold: date | None) -> Off | None:
        """输入:还没上架的一款的标题 + 今天 + 最新一次采集的排名、大类、哪天采的 + 最近一次有店卖出是哪天
        → 输出:按季节日历先不上的依据;日历不拦 = None。

        季末(这一季还没过完):近 `UNSOLD` 天有店卖过的照常上;排名再好也拦,旺季里的数说明不了季后。
        已经过季:那以后采到的排名还在本大类前一成的照常上;卖过的一样拦。
        """
        if not (hold := self.closed(title, today)):
            return None
        how, mark, back, over, other = hold
        if how == HELD_CLOSING and sold is not None and (today - sold).days <= UNSOLD:
            return None
        if how == HELD_OUT and seen is not None and seen >= over and self.strong(rank, cat):
            return None
        return Off(mark.term, 0, 0, back=back, how=how, rule=BY_CAL, other=other)

    def late(self, asin: str | None, title: str | None, node_chain: str | None, today: date,
             rank: int | None = None, cat: str | None = None, seen: date | None = None, sold: date | None = None) -> Off | None:
        """输入:还没上架的一款(ASIN、标题、类目 ID 链)+ 今天 + 最新一次采集的排名、大类、哪天采的 + 最近一次有店卖出是哪天
        (不知道就不给;只有季末那一段看它)→ 输出:现在先不上的依据;可以上 = None。

        **当过季下掉的,拦到它下一季开卖前**(`gone`):不看词还记不记得,也不看那个旧排名。只有近 `RECENT` 周新采到的排名
        已经回到它原来水平的 `FALL` 倍以内(或者回到本大类前一成)才提前放行:它那一季回来了。下掉时自己没大跌过的(季后才来的),
        从下掉那一周起拦一个季度,近 `RECENT` 周新采到的排名在本大类前一成才提前放行。
        **再看季节日历**(`_held_by_calendar`)。日历和上面那一个季度都拦的,写放行晚的那一样。
        其余的看它带不带记着的退潮词。**排名是这个词这一阵开始退潮以前采的,不算数**:那是旺季里的数,说明不了现在(候选只采
        一次,旺季里排在前一成的圣诞货,过了节拿着那个排名照样像好货)。这种先不上,等重新采到;一直没重采的,按一年一季,
        到上次采集满一年前 `LEAD` 周放行,那以后当它没有排名。
        排名是退潮以后采的:还在本大类前一成的照常上;它的词开始退潮还不到一个季度,这一类还在往下掉,自己还没掉的也不上;
        过了一个季度,只拦自己也大跌了的(最新排名和它自己近半年的水平比,`recall` 取),以前采到过排名、现在连排名都没有了
        的也拦。带同一个词的常年货、没有排名史的新款照常上。
        """
        (until, level, home), kept = self.gone.get(asin) or (None, None, None), None
        if until and week_of(today) < until:
            new = rank is not None and seen is not None and (today - seen).days <= RECENT * 7
            if not (new and (self.strong(rank, cat) or (level and cat == home and rank < FALL * level))):
                kept = Off("", 0, 0, back=until, how=HELD_GONE if level else HELD_KEPT)
                if level:
                    return kept
        held = self._held_by_calendar(title, today, rank, cat, seen, sold)
        if held or kept:
            return max((x for x in (held, kept) if x), key=lambda x: x.back)
        hit = self.term(title, node_chain)
        if not hit:
            return None
        if seen is not None and week_of(seen) < hit[4]:
            if today < (back := seen + timedelta(weeks=YEAR - LEAD)):
                return self._hit(hit, how=HELD_STALE, back=back)
            rank = cat = None
        if self.strong(rank, cat):
            return None
        if (week_of(today) - hit[4]).days <= (QUARTER + 1) * 7:
            return self._hit(hit, how=HELD_CLASS)
        past = self.past.get(asin) or {}
        if rank is None:
            return self._hit(hit, how=HELD_LOST) if past else None
        peak, low = past.get(cat, (None, None))
        return self._hit(hit, rank, peak, HELD_OWN) if fell(rank, peak, low) else None


def _median(xs: list[int]) -> int:
    """输入:几个排名 → 输出:中位数(偶数个取靠前的那个,不取平均:排名是整数)。"""
    return sorted(xs)[(len(xs) - 1) // 2]


def _series(conn, asins, first: date, last: date):
    """输入:连接 + ASIN + 从哪一周到哪一周 → 逐款给出 (ASIN, [(周, 排名, 大类), …]),从早到晚;没有排名的款不出现。"""
    asins = sorted({a for a in asins if a})
    with conn.cursor() as cur:
        for i in range(0, len(asins), _CHUNK):
            cur.execute(_SQL_SERIES, {"asins": asins[i:i + _CHUNK], "first": first, "last": last})
            for asin, rows in groupby(cur.fetchall(), key=lambda r: r[0]):
                yield asin, [r[1:] for r in rows]


def _earliest(conn, asins, monday: date, since: dict | None = None) -> tuple[dict[str, date], date | None]:
    """输入:连接 + ASIN + 站在哪一周(周一)(+ 收集器)→ 输出:({ASIN: 排名周表里它最早的那一周}, 整张表最早的一周);那一周以前没有排名的款
    不出现,那一周以前表是空的 = None。`since` 给了就把 {ASIN: 它最早天天采到排名的那一周}(头一个采满 `STEADY` 天的周)填进去,
    一周都没采满的不填。

    整张表里找,不只是回看的那半年;可是**只看站着的那一周以前的**,和 `load` 别的一样:钉住截止日回放的时候看不见后来的事,
    交出来的和判过季用的也是同一段排名。正式跑的时候这一条平常什么也不挡(排名周表只收过完了的整周),**只有一个时候挡**:
    排名周表按北京时间收(`season_sync`),`store_review` 的截止日是 UTC 的日期,周一北京时间 8 点以前,刚收进来的上一周还是
    「站着的那一周」,这一趟看不见它(判过季用的排名也一样,晚一周)。那一周才第一次有排名的款这一趟不出现,过了 8 点再跑就有了。
    一款只读它自己开头的几行,表再大也不扫(`_SQL_EARLIEST`)。
    """
    asins, first = sorted({a for a in asins if a}), {}
    with conn.cursor() as cur:
        cur.execute(_SQL_START, {"monday": monday})
        start = next((w for w, in cur.fetchall()), None)
        for i in range(0, len(asins), _CHUNK):
            cur.execute(_SQL_EARLIEST, {"asins": asins[i:i + _CHUNK], "monday": monday, "steady": STEADY})
            for asin, week, steady in cur.fetchall():
                first[asin] = week
                if steady and since is not None:
                    since[asin] = steady
    return first, start


def _now(rows: list[tuple], back: int = MEMORY) -> tuple:
    """输入:一款各周的 (周, 排名, 大类),从早到晚,最后一行是站在的那一周 + 往回比几周
    → 输出:(排名, 最好水平, 那以后的最低水平, 大类, 哪一周)。两个水平只在同一个大类、此前 `back` 周里找。
    `rows` 里带着回看以前的排名(同一个大类)的,它就不是刚开始采的;没带的才靠 `_whole` 猜。"""
    at, rank, cat = rows[-1]
    mine = [(w, r) for w, r, c in rows[:-1] if c == cat]
    before = [(w, r) for w, r in mine if (at - w).days <= back * 7]
    return (rank, *levels([r for _w, r in before], len(before) == len(mine) and _whole(before, at, back)), cat, at)


def _state(rows: list[tuple], week: date, back: int = MEMORY, dated: bool = True) -> tuple | None:
    """输入:一款各周的 (周, 排名, 大类),从早到晚 + 算到哪一周 + 往回比几周(+ 要不要问从哪一周起)
    → 输出:(排名, 最好水平, 那以后的最低水平, 大类, 哪一周, 从哪一周起一直算大跌);那一周和前一周都没有排名 = None。

    **从哪一周起**:往回一周一周地问「站在那一周、用那一周自己的回看,它算不算大跌」,连着算的头一周(最多往回 `back` 周;
    现在没大跌的、`dated=False` 的就是这一周)。不能拿现在的最好水平去量以前各周:旺季的水平出了回看以后,「最好水平」
    会换成回落途中的某一段,开头跟着往后挪,掉下来以后卖出过的那一单就成了「大跌以前的」(2026-12-29 评审:留了一个淡季
    的货在下一季开头被判过季)。要问得准,`rows` 得往回带够 2 × `back` 周。
    """
    if (week - rows[-1][0]).days >= RECENT * 7:
        return None
    rank, peak, low, cat, at = _now(rows, back)
    since = at
    if dated and fell(rank, peak, low):
        for i in range(len(rows) - 2, -1, -1):
            if (at - rows[i][0]).days > back * 7:
                break
            if rows[i][2] == cat:
                if not fell(*_now(rows[:i + 1], back)[:3]):
                    break
                since = rows[i][0]
    return rank, peak, low, cat, at, since


def _whole(before: list[tuple], at: date, back: int) -> bool:
    """输入:回看的那几周里的 (周, …),从早到晚 + 站在哪一周 + 回看几周 → 输出:这是不是它(在这个大类里)全部的排名史。

    看头一行落在哪:回看的头 `SUSTAIN` 周里就有排名的,多半更早也有、只是被截掉了;头一行更晚才出现,才是刚开始采的。
    只是猜:更早有排名、回看的头四周正好断货没采到的常年货,也会被当成刚开始采的,断货回来碰巧好过两三周的话,半年以后有一周
    会被算成大跌。所以要下架的款不只靠它:`load` 给大跌的款往回多读半年,读到更早的排名就不这样算(`_now`)。
    """
    return not before or (at - before[0][0]).days <= (back - SUSTAIN) * 7


def pending(conn, today: date) -> list[date]:
    """输入:连接 + 今天 → 输出:还没收的整周(周一,从早到晚)。一周都没收过的,从 `MEMORY` 周以前收起。"""
    last = week_of(today) - timedelta(days=7)
    with conn.cursor() as cur:
        cur.execute("SELECT max(week) FROM catalog.season_terms WHERE term = ''")
        have, = cur.fetchone()
    first = have + timedelta(days=7) if have else last - timedelta(weeks=MEMORY)
    return [first + timedelta(weeks=i) for i in range((last - first).days // 7 + 1)]


def learned(conn) -> list[date]:
    """输入:连接 → 输出:算过退潮词的各周(从早到晚)。"""
    with conn.cursor() as cur:
        cur.execute("SELECT week FROM catalog.season_terms WHERE term = '' ORDER BY week")
        return [w for w, in cur.fetchall()]


def covered(conn, week: date) -> int:
    """输入:连接 + 哪一周(周一)→ 输出:那一周常采的货(采到 `STEADY` 天以上)收了多少款。只采一次的候选哪一周选品多就多,不算。"""
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM catalog.rank_weekly WHERE week = %s AND days >= %s", (week, STEADY))
        return cur.fetchone()[0]


def roll(conn, week: date) -> int:
    """输入:连接 + 哪一周(周一,北京时间)→ 输出:写了多少款。那一周整份替换。

    一款一行,只存事实:大类(一周里换过大类的取天数多的那个,一样多取后出现的)、那个大类里排名的中位数(一天一个数,
    一天采了几次的先取当天的中位数)、有排名的天数、家族键(父 ASIN,没有的是自己)。只算有货时采到的。
    """
    since = datetime.combine(week, time.min, CN_TZ)
    seen: dict[str, dict] = {}
    parent: dict[str, str] = {}
    with conn.cursor(name="rank_week") as cur:
        cur.execute(_SQL_WEEK, {"since": since, "until": since + timedelta(days=7)})
        for asin, day, text, up in cur:
            rank, cat = parse_rank(text)
            if rank and rank < 2 ** 31:                                   # 采坏了的天文数字不收:一条就会让整周写不进库
                seen.setdefault(asin, {}).setdefault((cat, day), []).append(rank)
                if up:
                    parent[asin] = up
    rows = []
    for asin in sorted(seen):
        days = Counter(c for c, _d in seen[asin])
        cat = max(days, key=lambda c: (days[c], max(d for c2, d in seen[asin] if c2 == c)))
        daily = [_median(r) for (c, _d), r in seen[asin].items() if c == cat]
        rows.append((asin, _median(daily), cat, len(daily), variant_group.family_key(parent.get(asin), asin)))
    with conn.cursor() as cur:
        cur.execute("DELETE FROM catalog.rank_weekly WHERE week = %s", (week,))
        for i in range(0, len(rows), _CHUNK):
            cols = list(zip(*rows[i:i + _CHUNK]))
            cur.execute(_SQL_SAVE, {"week": week, "asin": list(cols[0]), "rank": list(cols[1]), "cat": list(cols[2]),
                                    "days": list(cols[3]), "family": list(cols[4])})
    return len(rows)


def learn(conn, week: date) -> Tide:
    """输入:连接 + 哪一周(周一,已经收好)→ 输出:那一周的 `Tide`(只有词和全部货的两个数),同时写 `catalog.season_terms`。

    那一周整份替换。只算那一周或前一周有排名、而且有得比的货。**只和近一个季度比**(`LEARN` 周:一个季度,加上守住水平的
    那四周):算的是这一个季度刚掉下来的货;和半年比的话,早就过了季、一直躺在底下的货也算在里面,词会多「退潮」一个季度,
    全部货里大跌的占比也跟着涨、把线抬高。只看 13 周又太短:每周掉一成出头的季节货(入秋以后的泳池用品)过不了线。**同一个父 ASIN 的变体只算
    一款**(过半的变体大跌才算它大跌,词取 ASIN 最小的那个变体的):变体的排名常常是同一个,一款货三十个颜色一起掉,
    不说明这一类货都在掉。全部货的两个数记在 term = '' 那一行:哪怕一个词都没有,也看得出这一周算过了。
    **到了线的一半的词都记下来**,过没过线读的时候再判(`_tide`):报告里说得出哪些词「还没过半」,调 `MOST` 也不用重算。
    """
    state = {}
    with conn.cursor(name="season_all") as cur:
        cur.execute(_SQL_ALL, {"first": week - timedelta(weeks=LEARN + RECENT - 1), "last": week})
        for asin, rows in groupby(cur, key=lambda r: r[0]):
            rows = list(rows)
            now = _state([r[1:4] for r in rows], week, LEARN, dated=False)
            if now and now[1]:
                state[asin] = (fell(*now[:3]), rows[-1][4])
    fams: dict[str, list] = {}
    asins = sorted(state)
    with conn.cursor() as cur:
        for i in range(0, len(asins), _CHUNK):
            cur.execute(_SQL_TITLES, {"asins": asins[i:i + _CHUNK]})
            for asin, title, chain in cur.fetchall():
                f = fams.setdefault(state[asin][1], [0, 0, asin, title, chain])
                f[0], f[1] = f[0] + 1, f[1] + state[asin][0]
                if asin < f[2]:
                    f[2:] = asin, title, chain
    goods = [(2 * k > n, title, chain) for n, k, _asin, title, chain in fams.values()]
    down = Counter(t for f, title, chain in goods if f for t in words(title, chain))
    maybe = {t for t, k in down.items() if k >= MIN_GOODS * MOST / 4}      # 大跌的款里出现得够多的词才到得了半条线,只数它们
    with_term = Counter(t for _f, title, chain in goods for t in words(title, chain) if t in maybe)
    total, fallen = len(goods), sum(f for f, _t, _c in goods)
    terms = ebbing({t: (with_term[t], down[t]) for t in maybe}, total, fallen, MOST / 2)
    rows = [("", week, total, fallen), *((t, week, n, k) for t, (n, k) in sorted(terms.items()))]
    with conn.cursor() as cur:
        cur.execute("DELETE FROM catalog.season_terms WHERE week = %s", (week,))
        cur.execute("INSERT INTO catalog.season_terms (week, term, n, fell) "
                    "SELECT %s, t.term, t.n, t.fell FROM unnest(%s::text[], %s::int[], %s::int[]) AS t(term, n, fell)",
                    (week, [r[0] for r in rows], [r[2] for r in rows], [r[3] for r in rows]))
    return _tide(rows)


def _tide(rows: list[tuple], remember: date | None = None) -> Tide:
    """输入:`catalog.season_terms` 的行 (词, 周, 款数, 大跌的),从早到晚(+ 最后一次退潮不早于哪一周的词才记着)
    → 输出:`Tide`(只有词和全部货的两个数);一周都没算过 = 空的。

    过没过线在这里判(`ebbing`,各周用各周全部货的两个数):过线的记最后一次的两个数和这一阵头一次是哪一周;最近一周没过线的
    进 `near`。**一阵**:上一次退潮还在 `MEMORY` 周以内(这个词还记着)的接着算同一阵;安静了半年以后再退潮,才是新的一阵。
    """
    base = {w: (n, k) for t, w, n, k in rows if not t}
    if not base:
        return Tide()
    tide = Tide(week=max(base), goods=base[max(base)][0], down=base[max(base)][1])
    for week, group in groupby((r for r in rows if r[0]), key=lambda r: r[1]):
        counts = {t: (n, k) for t, _w, n, k in group}
        ebb = ebbing(counts, *base.get(week, (0, 0)))
        for t, (n, k) in ebb.items():
            was = tide.terms.get(t)
            tide.terms[t] = (n, k, week, was[3] if was and (week - was[2]).days <= MEMORY * 7 else week)
        if week == tide.week:
            tide.near = {t: x for t, x in counts.items() if t not in ebb}
    if remember:
        tide.terms = {t: x for t, x in tide.terms.items() if x[2] >= remember}
    return tide


def load(conn, day: date, asins=(), ever: dict[str, date] | None = None) -> Tide:
    """输入:连接 + 站在哪一天 + 在架的 ASIN(给 {ASIN: 最早哪天上的架} 的话,`listed` 也有;不知道哪天的给 None)
    + {ASIN: 我们自己任何一家店最早哪天上过架}(原样放进 `ever`)
    → 输出:那天能用的 `Tide`;一周都没算过 = 除了 `first` `start` `since` `listed` `ever` 和季节日历都是空的。

    只用那天所在的那一周以前算好的:退潮词取此前 `MEMORY` 周里算出来过的,各记最后一次和这一阵头一次;排名线取最近算过的
    那一周;`own` 里只有那一周或前一周有排名的款。还没上架的款另用 `held_back`。

    词的行往回多读一个季度:整类拦的那一个季度(`Tide.late`)从这一阵头一次退潮算起,一个词安静了半年以后再退潮才算新的一阵
    (`_tide`)。只读 `MEMORY` 周的话,早先那几周一过期,后面零星的一周就成了「头一次」,隔了半年又拦一回;多读的这一个季度,
    正好够看清近一个季度里开始的那一阵,之前是不是真的安静了半年。

    `first` `start`(在架各款最早哪一周有排名、排名周表最早的一周,`_earliest`)词算没算过都读:只给人看(`Tide.facts`),不进判断。
    也只看那一周以前的行,往回不设限。`since`(哪一周起天天采到排名)和它们一起读,那一个是要判的(`Tide.came_late`)。

    季节日历每次都读(`read_calendar`),和排名收没收过无关:上架闸不用排名。结束日还没到的查的是真的今天,不是站着的那一天:
    钉住截止日的时候,读的也是现在这一份日历。
    """
    listed, since = {a: d for a, d in asins.items() if a and d} if isinstance(asins, dict) else {}, {}
    asins = list(asins)
    seen = _earliest(conn, asins, week_of(day), since)
    with conn.cursor() as cur:
        cur.execute(_SQL_TERMS, {"monday": week_of(day), "back": (MEMORY + QUARTER + 1) * 7})
        tide = _tide(cur.fetchall(), week_of(day) - timedelta(weeks=MEMORY))
        tide.first, tide.start = seen
        tide.since, tide.listed, tide.ever = since, listed, dict(ever or {})
        tide.marks, tide.flaw = read_calendar(paths.season_calendar_file(), date.today())
        if tide.week is None:
            return tide
        cur.execute(_SQL_TOPS, {"week": tide.week, "top": TOP, "steady": STEADY, "least": MIN_GOODS})
        tide.tops = dict(cur.fetchall())
    for asin, rows in _series(conn, asins, tide.week - timedelta(weeks=MEMORY + RECENT - 1), tide.week):
        if now := _state(rows, tide.week, dated=False):
            tide.own[asin] = now
    down = [a for a, now in tide.own.items() if fell(*now[:3])]            # 大跌的款再往回多读半年:更早有没有排名、是从哪一周起大跌的
    for asin, rows in _series(conn, down, tide.week - timedelta(weeks=2 * MEMORY + RECENT - 1), tide.week):
        tide.own[asin] = _state(rows, tide.week)
    tide.gone = _gone(conn, day)
    return tide


def _gone(conn, day: date) -> dict[str, tuple[date, int | None, str | None]]:
    """输入:连接 + 站在哪一天 → 输出:当过季下掉、还没到下一季的款 {ASIN: (哪一周放行, 下掉时的最好水平, 大类)}。

    下掉以后不再采它,排名史停在下架那一周:过半年,它旺季的水平就不在「近半年」里了,只看自己的排名会把它放出来,
    离下一季还有好几个月;再晚一点连词也不记得了。所以当过季下掉的另算:**按一年一季**,这一季从它守在最好水平的头一周算起,
    一年以后再来,提前 `LEAD` 周放行好赶上开卖。也就是拦到「开始大跌那一周 + (`YEAR` − 守了几周 − `LEAD`) 周」,
    最短一个季度、最长三个季度。守了几周 = 开始大跌以前三个季度里排名在最好水平 `FALL` 倍以内的周数(只数近半年的话,一季
    五个月以上、掉下来好几周才下掉的货会少数几周);旺季过了一半才开始采的货数出来偏少,拦得偏久(到上限为止),不会偏短。
    **下架那一周以前的排名史读不出大跌的**(季后才来的;排名表重收过的)说不出它那一季多长:从下掉那一周起拦一个季度,
    后两项是 None。那以前一周排名都没有的不拦。
    """
    monday, most = week_of(day), 3 * QUARTER
    with conn.cursor() as cur:
        cur.execute(_SQL_GONE, {"since": datetime.combine(monday - timedelta(weeks=most), time.min, CN_TZ),
                                "until": datetime.combine(day + timedelta(days=1), time.min, CN_TZ)})
        left = dict(cur.fetchall())
    out = {}
    for asin, rows in _series(conn, left, monday - timedelta(weeks=2 * most + MEMORY + RECENT), monday - timedelta(weeks=1)):
        rows = [r for r in rows if r[0] < week_of(left[asin])]
        if not rows:
            continue
        now = _state(rows, rows[-1][0])
        if not fell(*now[:3]):
            if (until := week_of(left[asin]) + timedelta(weeks=QUARTER)) > monday:
                out[asin] = (until, None, None)
            continue
        _rank, peak, _low, cat, at, since = now
        held = sum(c == cat and w < since and (since - w).days <= most * 7 and r < FALL * peak for w, r, c in rows)
        until = since + timedelta(weeks=min(max(YEAR - held - LEAD, QUARTER), most))
        if until > monday:
            out[asin] = (until, peak, cat)
    return out


def recall(conn, tide: Tide, today: date, asins) -> None:
    """输入:连接 + `Tide` + 今天 + 还没上架的 ASIN → 把它们各自近 `MEMORY` 周、各个大类里的两个水平读进 `tide.past`(原地)。"""
    asins, monday = {a for a in asins if a} - set(tide.past), week_of(today)
    tide.past.update({a: {} for a in asins})
    for asin, rows in _series(conn, asins, monday - timedelta(weeks=MEMORY), monday - timedelta(weeks=1)):
        for cat in {c for _w, _r, c in rows}:
            mine = [(w, r) for w, r, c in rows if c == cat]
            tide.past[asin][cat] = levels([r for _w, r in mine], _whole(mine, monday, MEMORY))


def held_back(conn, tide: Tide, today: date, goods: dict[str, tuple]) -> dict[str, Off]:
    """输入:连接 + `Tide` + 今天 + 还没上架的 {ASIN: (标题, 类目 ID 链)} → 输出:{ASIN: 现在先不上的依据}。

    候选池的硬闸和 `store_review.ahead` 都走这里,同一款两边判得一样。**要用到的才去读库**:带退潮词的、当过季下掉过的款读它自己的
    排名史和最新一次有效采集的排名;季节日历只看标题,日历上已经过季的读最新的排名,到了季末的读近 `UNSOLD` 天卖没卖过。
    """
    shut = {a: hold for a, (title, _chain) in goods.items() if (hold := tide.closed(title, today))}
    known = {a: g for a, g in goods.items() if a in tide.gone or tide.term(*g)}
    recall(conn, tide, today, known)
    names, ranks = sorted(known.keys() | {a for a, hold in shut.items() if hold[0] == HELD_OUT}), {}
    with conn.cursor() as cur:
        for i in range(0, len(names), _CHUNK):
            cur.execute(_SQL_LATEST, {"asins": names[i:i + _CHUNK]})
            ranks.update({a: (*parse_rank(text), day) for a, text, day in cur.fetchall()})
    sold = _last_sold(conn, {a for a, hold in shut.items() if hold[0] == HELD_CLOSING}, today)
    return {a: off for a, (title, chain) in goods.items() if (a in known or a in shut)
            and (off := tide.late(a, title, chain, today, *ranks.get(a, (None, None, None)), sold=sold.get(a)))}


def _last_sold(conn, asins, today: date) -> dict[str, date]:
    """输入:连接 + ASIN + 今天 → 输出:{ASIN: 近 `UNSOLD` 天里最近一次有店卖出是哪天};没卖过的不出现。一个 ASIN 都没给就不问库。"""
    asins, out = sorted(asins), {}
    for i in range(0, len(asins), _CHUNK):
        with conn.cursor() as cur:
            cur.execute(_SQL_LAST_SOLD, {"asins": asins[i:i + _CHUNK],
                                         "since": datetime.combine(today - timedelta(days=UNSOLD), time.min, CN_TZ),
                                         "until": datetime.combine(today + timedelta(days=1), time.min, CN_TZ)})
            out.update(cur.fetchall())
    return out
