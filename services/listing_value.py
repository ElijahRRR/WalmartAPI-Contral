"""货位产出模型:每个货位一个月大约卖多少钱,补什么货划算,每家店差在哪。

输入→输出:在架明细(list[dict])→ 产出表 / 补货方向 / 单款预计月销售额 / 逐月回测 / 逐店诊断。
**纯函数**:不连库、不读飞书、不调接口。取数与出表在 `workflows/store_review`,
设计与 W51 验证数据见 `docs/store_review.md`。

三步:
  1. `fit()`         产出表:亚马逊类目 × 采购价带 → 每款每月出多少单;
  2. `directions()`  补货方向:每格每货位月销售额相当于全公司平均的几倍;
  3. `judge()`       每个在架款:卖过没有、可卖满 60 天没有、预计每月卖多少(格子的单数照这一款在本店自己的记录修正;
                     只给过季的排先后、给人看)。
**自检** `replay()`:回到过去某一天,只用当时知道的数据算一遍补货方向,看之后 30 天新上架的款里,高产格子的
是不是真的比其余的卖得多。分不出高低,本周就不用这个方向(`Check.way_ok`)。

**预计卖得少,不能单独当下架的理由**(2026-12-23):W51 的数据里,上架满 60 天一直没单的款,和换上去的新款之后
30 天卖得分不出高低。该不该下看的是断货、退货、过季、有没有人看(`services/store_review`)。

**已经不在架的款也要传进来**(近 60 天在架过的都要):卖过的款消失得比没卖过的快,只拿还在架的
算,宠物、美妆这类会被低估成几乎不出单。`directions` 与 `judge` 只看还在架的。

行字段(`rows` 里每个 dict,缺值一律 None,**不许填 0**):
  store sku asin online   身份;现在还在不在架
  cat cost price          亚马逊类目 / 采购价 / 沃尔玛售价
  listed age              上架日期(date) / 上架天数
  sell_days d60 d30       上架以来 / 近 60 天 / 近 30 天里**真正可卖**的天数(扣掉整店停售、
                          扣掉消失之后的日子)
  quiet                   订单看得见的那段时间里真正可卖的天数(没卖过的款 = 已经多久没单)
  o60 gmv60 o30 gmv30     本店这个 SKU 近 60 / 30 天的单数与销售额
  own                     本店这个 SKU 在 `quiet` 那段时间里的单数。和 `quiet` 是**同一家店、同一段日子**,单款的预计只拿这一对算
  sold                    全部店铺这个 ASIN 的单数,本店没写 ASIN 的也算(订单看得见的那段时间)

**亚马逊排名不进模型**:加进来区分度只从 0.667 到 0.675,而且我们一出单就去亚马逊采购,会把排名
推高,W51 的数据分不清是排名好才出单、还是出了单排名才好。拿到出单以前的排名再验。
"""

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field

#: 采购价带(左闭右开)。档位只在这里定义
PRICE_BANDS = ((5, "$0-5"), (10, "$5-10"), (15, "$10-15"), (20, "$15-20"),
               (30, "$20-30"), (40, "$30-40"), (math.inf, "$40以上"))
UNKNOWN = "未知"
OTHER = "其他类目"

#: 在架款少于这么多的类目并进「其他类目」:单独成格只有几单,全是噪声
CAT_MIN = 800
#: 上架不满这么多天的不进产出表(还没被收录完)
FIT_MIN_AGE = 14
#: 上架不满 60 天 = 新款;真正可卖满 60 天才谈有没有人看、有没有人买
NEW_MAX_AGE = 60
MIN_SELL_DAYS = 60
#: 回测里高产格子里的新款少于这么多款次就不下结论
MIN_NEW = 200
#: 类目、价带、格子的系数往 1 收缩的力度(单位:单)。单数少的基本不动
CELL_K = 8.0
#: 单款之间差别的形状参数只在这个范围里取:W51 的似然在 0.05~0.3 之间都很平
SHAPE_RANGE = (0.05, 0.4)

#: 补货方向:相当于全公司平均的几倍(左闭右开);款数或单数太少的格子不给方向
WAYS = ((0.6, "不再补"), (1.0, "少补"), (1.5, "照常"), (math.inf, "多补"))
GOOD = ("照常", "多补")
THIN = "数据太少"
#: 补货方向回测没过的那一周,产出表里的方向一律写成它:谁也不算高产格子
OFF = "本周不用"
CELL_LISTINGS, CELL_ORDERS = 100, 5


def price_band(cost) -> str:
    """输入:采购价(None = 没采到)→ 输出:价带名。"""
    return UNKNOWN if cost is None else next(name for top, name in PRICE_BANDS if cost < top)


def is_new(r: dict) -> bool:
    """输入:一行 → 输出:是不是用来量「新款」的款(上架 14~60 天,有售价)。"""
    return FIT_MIN_AGE <= r["age"] < NEW_MAX_AGE and r["price"] is not None


@dataclass
class Table:
    """产出表。`rate[格]` = 每款每月单数;没见过的格子用两个主效应相乘。"""
    base: float
    effect: tuple[dict, dict]
    rate: dict
    cells: dict                       # 格 -> (单数, 款月数, 款数)
    shape: float
    big_cats: set = field(default_factory=set)

    def cell(self, row: dict) -> tuple[str, str]:
        cat = row.get("cat") or UNKNOWN
        return (cat if cat in self.big_cats else UNKNOWN if cat == UNKNOWN else OTHER, price_band(row.get("cost")))

    def orders(self, row: dict) -> float:
        """输入:一行 → 输出:同类款每月平均单数(不看它自己卖没卖过)。"""
        return self.expect(self.cell(row))

    def expect(self, c: tuple[str, str]) -> float:
        """输入:一格 → 输出:每款每月单数。"""
        return self.rate.get(c, self.base * math.prod(e.get(lv, 1.0) for e, lv in zip(self.effect, c)))

    def after_record(self, row: dict, orders: float, days: float) -> float:
        """输入:一行 + 这一款在 `days` 个可卖日里出了几单 → 输出:之后每月的预计单数。

        同一格里的款有好有差(差多少就是 `shape`,`fit()` 量出来的那一个):格子的每月单数 × (shape + 单数) ÷ (shape + 格子的
        每月单数 × 可卖月数)。一单没出的,可卖得越久估得越低;出过单的往上修,出得越多、用的日子越短修得越多。
        **单数和可卖天数要是同一家店、同一段日子的**:拿全部店的单数配本店的可卖天数,别的店卖了五单、本店才上架十天的款会估得离谱。
        **数的大小没校准过**,只拿来排先后:`shape` 是从单数的离散程度量的,第一次真跑里卖过的款照它估出来比之后实际卖的高
        (文档「补什么货」第 3 条的限度)。
        """
        mu = self.orders(row)
        return mu * (self.shape + orders) / (self.shape + mu * max(days, 0) / 30)


def fit(rows) -> Table:
    """输入:在架明细 → 输出:产出表。

    类目、价带两个系数逐轮校平(泊松回归),再给每个格子一个修正,三样都往 1 收缩:
    几百款只出过一单的小类目,不会被估成几乎不出单。样本是近 60 天,单数按真正可卖的天数折算。
    """
    big = {c for c, n in Counter(r.get("cat") or UNKNOWN for r in rows).items()
           if n >= CAT_MIN and c != UNKNOWN}
    t = Table(0.0, ({}, {}), {}, {}, SHAPE_RANGE[0], big)
    seen = defaultdict(lambda: [0.0, 0.0, 0])
    used = [r for r in rows if r["age"] >= FIT_MIN_AGE and r["d60"] > 0]
    for r in used:
        s = seen[t.cell(r)]
        s[0] += r["o60"]
        s[1] += r["d60"] / 30
        s[2] += 1
    total_o = sum(s[0] for s in seen.values())
    total_t = sum(s[1] for s in seen.values())
    if not total_o or not total_t:
        raise ValueError("近 60 天没有任何订单或没有可用的在架款,产出表算不出来")
    t.base = total_o / total_t
    m = dict.fromkeys(seen, t.base)
    for _ in range(200):
        worst = 0.0
        for k in range(2):
            got, want = defaultdict(float), defaultdict(float)
            for c, (o, mon, _n) in seen.items():
                got[c[k]] += o
                want[c[k]] += m[c] * mon
            for lv in want:
                old = t.effect[k].get(lv, 1.0)
                t.effect[k][lv] = (got[lv] + CELL_K) / (want[lv] / old + CELL_K)
                worst = max(worst, abs(math.log(t.effect[k][lv] / old)))
            for c in m:
                m[c] = t.base * math.prod(t.effect[i].get(c[i], 1.0) for i in range(2))
        if worst < 1e-6:
            break
    for c, (o, mon, n) in seen.items():
        t.rate[c] = m[c] * (o + CELL_K) / (m[c] * mon + CELL_K)
        t.cells[c] = (o, mon, n)
    t.shape = _shape(Counter((round(t.orders(r) * r["d60"] / 30, 4), r["o60"]) for r in used))
    return t


def _shape(counts) -> float:
    """输入:{(预计单数, 实际单数): 款数} → 输出:似然最大的形状参数(限在 SHAPE_RANGE 内)。"""
    def loss(lr):
        r = math.exp(lr)
        return -sum(n * (math.lgamma(r + y) - math.lgamma(r) + r * math.log(r / (r + e))
                         + (y * math.log(e / (r + e)) if y else 0.0))
                    for (e, y), n in counts.items() if e > 0)
    a, b = (math.log(v) for v in SHAPE_RANGE)
    g = (math.sqrt(5) - 1) / 2
    c, d = b - g * (b - a), a + g * (b - a)
    fc, fd = loss(c), loss(d)
    while b - a > 0.01:
        if fc < fd:
            b, d, fd = d, c, fc
            c = b - g * (b - a)
            fc = loss(c)
        else:
            a, c, fc = c, d, fd
            d = a + g * (b - a)
            fd = loss(d)
    return math.exp((a + b) / 2)


# ── 补货方向 ────────────────────────────────────────────────────────────────

@dataclass
class Cell:
    """产出表里的一格(或一个类目的小计)。"""
    listings: int                     # 还在架的款数
    orders: float                     # 近 60 天单数(含已经不在架的)
    rate: float                       # 每款每月单数
    value: float                      # 每货位月销售额
    rel: float = 0.0                  # 相当于全公司平均
    way: str = THIN


def directions(rows, t: Table) -> dict[tuple, Cell]:
    """输入:还在架的行 + 产出表 → 输出:{(类目, 价带): Cell};类目小计的键是 (类目, None)。

    类目或采购价没采到的格子、款数或单数太少的格子,方向都是「数据太少」。
    """
    prices = defaultdict(list)
    for r in rows:
        if r["price"] is not None:
            prices[t.cell(r)].append(r["price"])
    out = {}
    for c, p in prices.items():
        out[c] = Cell(len(p), t.cells.get(c, (0,))[0], t.expect(c), t.expect(c) * sum(p) / len(p))
    total = sum(x.listings for x in out.values())
    mean = sum(x.listings * x.value for x in out.values()) / total if total else 0.0
    for cat in {c[0] for c in out}:
        xs = [x for c, x in out.items() if c[0] == cat]
        n = sum(x.listings for x in xs)
        out[cat, None] = Cell(n, sum(x.orders for x in xs), sum(x.listings * x.rate for x in xs) / n,
                              sum(x.listings * x.value for x in xs) / n)
    for c, x in out.items():
        x.rel = x.value / mean if mean else 0.0
        if x.listings >= CELL_LISTINGS and x.orders >= CELL_ORDERS and UNKNOWN not in c:
            x.way = next(name for top, name in WAYS if x.rel < top)
    return out


# ── 实测与区间 ──────────────────────────────────────────────────────────────

@dataclass
class Rate:
    """一组款的实测每货位月销售额 = 合计销售额 ÷ 合计可卖月数。"""
    n: int = 0
    orders: int = 0
    money: float = 0.0
    months: float = 0.0
    square: float = 0.0               # 每款销售额的平方和,算误差用

    def add(self, money: float, days: float, orders: int) -> None:
        if days > 0:
            self.n, self.orders = self.n + 1, self.orders + orders
            self.money, self.months = self.money + money, self.months + days / 30
            self.square += money * money

    @property
    def value(self) -> float:
        return self.money / self.months if self.months else 0.0

    def __add__(self, o: "Rate") -> "Rate":
        return Rate(self.n + o.n, self.orders + o.orders, self.money + o.money, self.months + o.months,
                    self.square + o.square)


def gaps(pairs) -> tuple[float, float]:
    """输入:[(a, b)](每家店每个月份一对实测)→ 输出:a − b 的 95% 区间(没有数据就是 (-inf, inf))。

    **先在同一家店、同一个月份里相减,再合起来**:旺季和淡季、强店和弱店的单量差很多,混在一起比,
    会把季节和店铺当成货的好坏。每一对的分量是 `a月数 × b月数 ÷ 两者合计`:只有一边款多的那一对说明不了什么。
    误差取两种算法里大的:两组合在一起算,碰巧没怎么出单的那一组才不会显得很准;各算各的,款少又卖得多的
    那一组才不会被低估。
    """
    use = [(a, b, a.months * b.months / (a.months + b.months)) for a, b in pairs if a.months and b.months]
    w = sum(k for _, _, k in use)
    if not w:
        return -math.inf, math.inf
    d = sum(k * (a.value - b.value) for a, b, k in use) / w
    both = sum(k * (a.square + b.square) / (a.months + b.months) for a, b, k in use)
    each = sum(k * k * (a.square / a.months ** 2 + b.square / b.months ** 2) for a, b, k in use)
    half = 1.96 * math.sqrt(max(both, each)) / w
    return d - half, d + half


# ── 单款 ────────────────────────────────────────────────────────────────────

SOLD, WATCH, KEEP = "卖过", "观察", "保留"


def judge(rows, t: Table) -> None:
    """输入:还在架的行 + 产出表 → 输出:无,写回每一行。

    `est` 预计月销售额 = 格子的每月单数照这一款在本店自己的记录修正(`Table.after_record`:`own` 单、`quiet` 个可卖日)× 售价;
    没有售价的算不出 = None。格子的单数是全公司的,没按这家店的强弱另调。`verdict` 三选一、`why` 一句话依据。
    **`est` 不进 `verdict`**:只给过季的排先后(排名掉得一样多的,先下预计卖得少的),和写进在架逐款给人看。
    原来不管卖没卖过都按「一单没出」算(2026-12-29 改):第一次真跑里卖过的款和从没卖过的估出来一样多,实测前者是后者的六倍上下。
    """
    for r in rows:
        r["est"] = None if r["price"] is None else t.after_record(r, r["own"], r["quiet"]) * r["price"]
        if r["sold"]:
            r["verdict"], r["why"] = SOLD, "有店铺卖出过"
        elif r["sell_days"] < MIN_SELL_DAYS:
            r["verdict"], r["why"] = WATCH, f"真正可卖 {int(r['sell_days'])} 天,不满 {MIN_SELL_DAYS} 天"
        else:
            r["verdict"] = KEEP
            r["why"] = f"可卖 {int(r['quiet'])} 天{'以上' if r['sell_days'] > r['quiet'] else ''}没出过单"


# ── 自检:回到过去跑一遍 ────────────────────────────────────────────────────

@dataclass
class Month:
    """一家店一个月的回测:高产格子里的新款、其余新款,之后 30 天各自的实测。"""
    good: Rate = field(default_factory=Rate)
    rest: Rate = field(default_factory=Rate)


@dataclass
class Check:
    """补货方向的自检:各家店、几个月的回测放在一起。"""
    months: list[Month] = field(default_factory=list)

    @property
    def good(self) -> Rate:
        return sum((m.good for m in self.months), Rate())

    @property
    def rest(self) -> Rate:
        return sum((m.rest for m in self.months), Rate())

    @property
    def gap(self) -> tuple[float, float]:
        """在每家店每个月份里比「高产格子的新款 − 其余新款」,再合起来的 95% 区间。"""
        return gaps([(m.good, m.rest) for m in self.months])

    @property
    def way_ok(self) -> bool:
        """高产格子里的新款明显好于其余新款 → 补货方向可信。"""
        return self.good.n >= MIN_NEW and self.gap[0] > 0


def replay(past, later) -> list[Month]:
    """输入:站在过去某天看到的行 + 30 天以后看到的行 → 输出:这一个月的回测结果,每家店一份。

    `past` 里只能有当时已经知道的事;`later` 的 d30 / o30 / gmv30 正好是这中间的 30 天。
    """
    t, out = fit(past), defaultdict(Month)
    way = directions([r for r in past if r["online"]], t)
    for r in later:
        if is_new(r):
            c, m = way.get(t.cell(r)), out[r["store"]]
            (m.good if c and c.way in GOOD else m.rest).add(r["gmv30"], r["d30"], r["o30"])
    return list(out.values())


# ── 逐店诊断 ────────────────────────────────────────────────────────────────

#: 低于这个倍数才算短板(在架数平时就有一成左右的周转空位,单店结构差一成也正常)
WEAK = 0.85
#: 全公司的平均货位产出连目标所需的一成都不到:是目标和在架上限配得不对,不是店的问题
MISMATCH = 0.1
#: 近 30 天的货位有一半以上给了上架不满这么多天的款 = 刚补满的店。新款头几周卖得少,不能算店弱
SETTLE_AGE, SETTLE_SHARE = 45, 0.5
#: 近 15 天的单数和该有的差这么多倍误差才说在涨、在掉;照公司走势本该不到这么多单的不下结论
TREND_Z, TREND_MIN = 2.0, 5
#: 哪一项都不短的店;一款都不在架、近 30 天也没有单的店(比如刚恢复的):还没开卖,不拿短板去说它
EVEN, UNOPENED = "没有单店短板", "还没开卖"


def diagnose(s: dict, avg_yield: float) -> dict:
    """输入:一家店的计量 + 全公司每货位月销售额 → 输出:达成率拆成的五个数、主要短板、其余短板。

    `s` 要有:target(日目标,没填 = None)、cap(有效目标在架数)、online(现在在架几款)、gmv30(近 30 天销售额,
    含已不在架的款)、slots(近 30 天的货位月数 = 每款可卖天数 ÷ 30 加起来,含已不在架的款)、sell30(近 30 天可卖天数)、
    mix(本店货的预计产出 ÷ 全公司平均)、spread(店铺系数的误差,按**预计**销售额算:照实际单量算,
    几乎没单的店会显得毫无误差)、young(近 30 天的货位里新上架的占几成)、blocked(名额被不可售的款占着)、
    before(上一个 30 天的店铺系数,算不出 = None)、silent(最近几天突然一单都没有:排在所有短板前面,先查清再谈货)。
    上满率用 30 天的平均在架数:刚补满的新店不会被说成「店铺自身偏弱」。30 天一直停售的店看现在在架几款,不算短板。
    现在一款都不在架、近 30 天也没有销售额的店是「还没开卖」(`UNOPENED`):五个数照算,只是不点短板。

    恒等式:达成率 = 上满率 × 可卖天数率 × 结构系数 × 店铺系数 × 公司产出 ÷ 目标所需产出。
    最后一项对所有店都一样小的时候,问题不在某一家店。没填目标的店,达成率和最后一项留空,其余照算。
    """
    need = s["target"] * 30 / s["cap"] if s["target"] else None
    days = s["sell30"] / 30
    full = s["slots"] / days / s["cap"] if days else s["online"] / s["cap"]
    slot = s["gmv30"] / s["slots"] if s["slots"] else 0.0
    own = slot / (avg_yield * s["mix"]) if avg_yield * s["mix"] else 0.0
    out = {"达成率": s["gmv30"] / 30 / s["target"] if need else None, "目标所需每货位": need, "实际每货位": slot,
           "上满率": full, "可卖天数率": days, "结构系数": s["mix"], "店铺系数": own,
           "公司产出÷所需": avg_yield / need if need else None}
    if not s["online"] and not s["gmv30"]:
        return {**out, "主要短板": UNOPENED, "其余短板": ""}
    first = ["突然没单"] if s["silent"] else []
    if need and avg_yield / need < MISMATCH:
        first.append("目标与上限不匹配")
        return {**out, "主要短板": first[0], "其余短板": "、".join(first[1:])}
    weak, unsure = {"停售过": days}, False
    if days:
        weak["名额被不可售的款占着" if s["blocked"] else "没上满"] = full
    if s["slots"]:                                       # 近 30 天一款都没在架的店,谈不上货和店的好坏
        weak["货的结构偏低"] = s["mix"]
        sure = own + 2 * s["spread"] < 1 and s["young"] <= SETTLE_SHARE      # 误差范围内的、刚补满的不下结论
        if sure:                                         # 两个月都弱才说是店的事:一个月的会随停售、旺季来回变
            weak["店铺自身偏弱" if s["before"] is not None and s["before"] < WEAK else "店铺近 30 天偏弱"] = own
        unsure = own < WEAK and not sure
    short = first + [name for name, v in sorted(weak.items(), key=lambda kv: kv[1]) if v < WEAK]
    if unsure:
        short.append("店铺可能偏弱,单太少或刚补满,还不能确定")
    return {**out, "主要短板": short[0] if short else EVEN, "其余短板": "、".join(short[1:])}


def trend(near: int, before: int, share: float) -> str:
    """输入:一家店近 15 天的单数 + 之前 45 天的单数 + 照全公司的走势近 15 天该占几成 → 输出:走势一句话。

    跟全公司比,不跟自己以前比:节后大家一起往下掉,不是这家店的事。
    """
    n = near + before
    want = n * share
    if want < TREND_MIN or share >= 1:
        return "单太少,看不出"
    z = (near - want) / math.sqrt(want * (1 - share))
    word = "在涨" if z >= TREND_Z else "在掉" if z <= -TREND_Z else "跟公司一样"
    return word if word == "跟公司一样" else f"{word}(近 15 天 {near} 单,跟公司一样的话是 {want:.0f} 单)"
