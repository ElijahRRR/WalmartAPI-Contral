"""每个在架款的浏览量:沃尔玛 LISTING_QUALITY 报表的请求、解析、落库与读取。

输入→输出一览:
  due(conn, stores)              → 该拿浏览量的店
  wanted(have, now)              库里已有的日子 + 此刻 → 这一轮要哪几天的报表(远的那份先要)
  request(day)                   哪一天 → (请求体, 台账备注)
  parse(rows)                    报表行 → ({SKU: 浏览量,空白 = None}, 拦截原因)
  days(conn, stores)             → {店: {库里已有的日子}}
  save(conn, store, day, …)      一家店一天的整份替换,顺手清掉不要的日子
  read(conn, stores, as_of)      → ({店: 看到哪一天}, {(店, SKU): (近 30 天, 再往前 30 天)}, {店: 两份各是哪天的})

一份报表 = 那家店全部在架款到 `snapshotDate` 那天为止 30 天的浏览量(`pageviews_30days`)。两年以内任何一天的
都能要,当天的不给;`BACK` 两份接起来正好是近 60 天,一天不重、一天不漏。拿报表的是 workflows/traffic_sync,
用它判「流量不好」的是 services/store_review。

**远的那份先要**(2026-12-29):判流量不好要两份都齐,可是「浏览量分几档、各档之后卖得怎样」(`store_review.by_views`,
所有者定门槛看的就是它)只用得上远的那份。创建额度比估的紧(第一次真跑,第二份被沃尔玛 429),一家店只到一份的时候,
到的是远的那份才有用。只到一份的店 `read()` 照样交出有的那一格,另一格是 None:None 的不判。

**空白不当 0**:官方没说一次都没人看的写 0 还是留空,拿不准的不拿去下架。报表里没有的 SKU 同理。
"""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from services import listing_value as lv

REPORT, VERSION = "LISTING_QUALITY", "v1"
#: 要哪几天的:最近那天,和它往前 30 天的那天
BACK = (0, 30)
#: 这么多天以内重跑接着用原来那几天(中断了重跑,已经拿到的不用再拿);`store_review` 最多用这么多天以前的
RESUME_DAYS, FRESH_DAYS = 3, 8
#: 在售的款里,最近那份报表有它的不到这个比例,多半不全(ITEM 报表有过在架 1,490 款只回 1 行)。刚上架的款还不在里面,定不了太高
MIN_COVER = 0.5

_SKU, _VIEWS = "sku_id", "pageviews_30days"


def _window(day: date) -> list[date]:
    return [day - timedelta(days=n) for n in BACK]


def wanted(have: set[date], now: datetime) -> list[date]:
    """输入:库里已有的日子 + 此刻 → 输出:这一轮要的日子,**远的那份在前**(先要它,理由见文件头)。

    沃尔玛按美国西部时间算天,当天的不给。`RESUME_DAYS` 天以内拿到过其中哪一份,都接着用原来那一对(按近的那天认)。
    """
    day = now.astimezone(ZoneInfo("America/Los_Angeles")).date() - timedelta(days=1)
    tops = [d + timedelta(days=n) for d in have for n in BACK]                           # 已有的日子各是哪一对里的,按近的那天记
    return sorted(_window(max((d for d in tops if 0 <= (day - d).days <= RESUME_DAYS), default=day)))


def request(day: date) -> tuple[dict, str]:
    """输入:哪一天 → 输出:(请求体, 台账备注)。备注用来认出「上回没等到的那一份是哪天的」。"""
    return {"additionalInfo": {"assortmentAdditionalMetaData": {"snapshotDate": str(day)}}}, f"snapshotDate={day}"


def _number(v) -> int | None:
    try:
        return round(float(str(v).replace(",", "")))
    except ValueError:
        return None


def parse(rows: list[dict]) -> tuple[dict[str, int | None], str]:
    """输入:报表行 → 输出:({SKU: 浏览量,空白 = None}, 拦截原因,没问题 = 空串)。同一个 SKU 有好几行的取最大的。"""
    if not rows:
        return {}, "报表 0 行"
    names = {str(c or "").strip().lower(): c for c in rows[0]}
    if missing := [c for c in (_SKU, _VIEWS) if c not in names]:
        return {}, f"报表没有 {'、'.join(missing)} 这一列(实际有:{'、'.join(names)[:300]})"
    out: dict[str, int | None] = {}
    for r in rows:
        if sku := str(r[names[_SKU]] or "").strip():
            seen = [n for n in (out.get(sku), _number(r[names[_VIEWS]])) if n is not None]
            out[sku] = max(seen, default=None)
    return out, ""


def due(conn, stores) -> set[str]:
    """输入:连接 + 店 → 输出:该拿浏览量的店:现在有在售的款,而且第一款上架满 60 天。更新的店一款都还判不了流量。"""
    with conn.cursor() as cur:
        cur.execute("SELECT store FROM catalog.walmart_items WHERE store = ANY(%s::text[]) GROUP BY store "
                    "HAVING bool_or(missing_since IS NULL AND published_status = 'PUBLISHED') "
                    "AND min(created_at) < now() - make_interval(days => %s)", (list(stores), lv.MIN_SELL_DAYS))
        return {s for s, in cur.fetchall()}


def days(conn, stores) -> dict[str, set[date]]:
    """输入:连接 + 店 → 输出:{店: {库里已有的日子}}。"""
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT store, day FROM catalog.item_traffic WHERE store = ANY(%s::text[])", (list(stores),))
        out: dict[str, set[date]] = {s: set() for s in stores}
        for store, day in cur.fetchall():
            out[store].add(day)
    return out


def save(conn, store: str, day: date, views: dict[str, int | None], keep) -> None:
    """输入:连接 + 店 + 哪一天 + `parse()` 产物 + 要留的日子 → 输出:无。这一天整份替换,`keep` 以外的日子删掉。"""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM catalog.item_traffic WHERE store = %s AND (day = %s OR day <> ALL(%s::date[]))",
                    (store, day, list(keep)))
        cur.execute("INSERT INTO catalog.item_traffic (store, sku, day, views) "
                    "SELECT %s, t.sku, %s, t.views FROM unnest(%s::text[], %s::int[]) AS t(sku, views)",
                    (store, day, list(views), list(views.values())))


def read(conn, stores, as_of: date) -> tuple[dict[str, date], dict[tuple[str, str], tuple], dict[str, tuple]]:
    """输入:连接 + 店 + 截止日 → 输出:({店: 看到哪一天}, {(店, SKU): (近 30 天, 再往前 30 天)},
    {店: (近的那份是哪天的, 远的那份是哪天的)})。

    每家店取一对:近的那天在截止日以前 `FRESH_DAYS` 天以内(只到了远的那份的,按它往后 30 天算);两份都齐的优先,
    一样的取最近的。**两份都齐的店才在第一项里**(判流量不好要两份)。只到一份的店在第三项里,没到的那份是 None,
    浏览量里它那一格也是 None。哪一份里没有这个 SKU,那一格同样是 None。
    """
    last, got = {}, {}
    for store, have in days(conn, stores).items():
        tops = {d + timedelta(days=n) for d in have for n in BACK}                       # 已有的日子各是哪一对里的,按近的那天记
        day = max((d for d in tops if d < as_of and (as_of - d).days <= FRESH_DAYS),
                  key=lambda d: (have.issuperset(_window(d)), d), default=None)
        if day:
            got[store] = (day, tuple(d if d in have else None for d in _window(day)))
            if have.issuperset(_window(day)):
                last[store] = day
    out: dict[tuple[str, str], list] = {}
    with conn.cursor() as cur:
        cur.execute("SELECT t.store, t.sku, w.day - t.day, t.views FROM catalog.item_traffic t "
                    "JOIN unnest(%s::text[], %s::date[]) AS w(store, day) ON w.store = t.store",
                    (list(got), [day for day, _two in got.values()]))
        for store, sku, back, views in cur.fetchall():
            if back in BACK:
                out.setdefault((store, sku), [None] * len(BACK))[BACK.index(back)] = views
    return last, {k: tuple(v) for k, v in out.items()}, {store: two for store, (_day, two) in got.items()}
