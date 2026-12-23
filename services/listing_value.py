"""货位产出模型:每个货位一个月大约卖多少钱,补什么货划算,哪些在架款该换掉。

输入→输出:在架明细(list[dict])→ 产出表 / 补货方向 / 单款预计月销售额与处置 / 逐月回测 / 逐店诊断。
**纯函数**:不连库、不读飞书、不调接口。取数与出表在 `workflows/store_review`,
设计与 W51 验证数据见 `docs/store_review.md`。

**为什么下架和补货要一起算**(2026-12-22 用 2026-W51 的 10.97 万个在架款实测):
  · 「60 天没单」分不出好坏:98% 的在架款都这样;
  · 换掉一款值不值,看补进来的是什么。同一个月里新上架的款,落在高产格子里的每个货位比其余的
    多卖七成以上,而其余的和该换掉的低产款差不多。补货方向不改,多下架等于白换。

五步:
  1. `fit()`         产出表:亚马逊类目 × 采购价带 → 每款每月出多少单;
  2. `directions()`  补货方向:每格每货位月销售额相当于全公司平均的几倍;
  3. `lookback()`    批次回看:同一格的货,不同时候上架的那一批实际卖得比预计好还是差;
  4. `new_yield()`   基准:高产格子里的新款实测每货位月销售额 = 换成它大约能卖多少;
  5. `decide()`      在「不再补、少补」的格子里、预计额又不到基准的一半(`BELOW`)→ 低产。
**自检** `replay()`:回到过去某一天,只用当时知道的数据跑一遍 1–5,看判低产的款之后 30 天实际
卖了多少、同期高产格子里的新款卖了多少。低产款没有明显少卖,本周就不许判低产(`Check.passed`)。
门槛只有一个、事先定死:挨个试几个门槛、用第一个通过的,等于多给自己几次碰运气的机会。

**已经不在架的款也要传进来**(近 60 天在架过的都要):卖过的款消失得比没卖过的快,只拿还在架的
算,宠物、美妆这类会被低估成几乎不出单。`directions` 与 `decide` 只看还在架的。

行字段(`rows` 里每个 dict,缺值一律 None,**不许填 0**):
  store sku asin online   身份;现在还在不在架
  cat cost price          亚马逊类目 / 采购价 / 沃尔玛售价
  listed age              上架日期(date) / 上架天数
  sell_days d60 d30       上架以来 / 近 60 天 / 近 30 天里**真正可卖**的天数(扣掉整店停售、
                          扣掉消失之后的日子)
  quiet                   订单看得见的那段时间里真正可卖的天数(没卖过的款 = 已经多久没单)
  o60 gmv60 o30 gmv30     本店这个 SKU 近 60 / 30 天的单数与销售额
  o_prev                  本店这个 SKU 更早(30 天以前)的单数
  sold                    全部店铺这个 ASIN 的单数(订单看得见的那段时间)

**亚马逊排名不进模型**:加进来区分度只从 0.667 到 0.675,而且我们一出单就去亚马逊采购,会把排名
推高,W51 的数据分不清是排名好才出单、还是出了单排名才好。拿到出单以前的排名再验。
"""

import hashlib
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
#: 上架不满 60 天 = 新款;真正可卖满 60 天才谈该不该换
NEW_MAX_AGE = 60
MIN_SELL_DAYS = 60
#: 低产门槛:预计额不到高产新款实测额的一半才换。另一半留给空窗期、候选质量不及平均、判断误差
BELOW = 0.5
#: 回测里判低产的款次、高产格子里新款的款次少于这么多就不下结论
MIN_CHECK, MIN_NEW = 500, 200
#: 本周的基准(高产格子里的新款)少于这么多款、这么多单,就不拿它当尺子
BENCH_LISTINGS, BENCH_ORDERS = 200, 20
#: 低产款每这么多款随机留一款不动,以后的自检靠它们(全换光就再也验不了规则对不对)
HOLD_OUT = 10
#: 类目、价带、格子的系数和批次系数往 1 收缩的力度(单位:单)。单数少的基本不动
CELL_K = 8.0
BATCH_K = 15.0
#: 单款之间差别的形状参数只在这个范围里取:W51 的似然在 0.05~0.3 之间都很平
SHAPE_RANGE = (0.05, 0.4)

#: 补货方向:相当于全公司平均的几倍(左闭右开);款数或单数太少的格子不给方向
WAYS = ((0.6, "不再补"), (1.0, "少补"), (1.5, "照常"), (math.inf, "多补"))
GOOD, POOR = ("照常", "多补"), ("不再补", "少补")
THIN = "数据太少"
#: 补货方向回测没过的那一周,产出表里的方向一律写成它:谁也不算高产格子
OFF = "本周不用"
CELL_LISTINGS, CELL_ORDERS = 100, 5


def price_band(cost) -> str:
    """输入:采购价(None = 没采到)→ 输出:价带名。"""
    return UNKNOWN if cost is None else next(name for top, name in PRICE_BANDS if cost < top)


def batch_of(day) -> str:
    """输入:上架日期 → 输出:半月批次名,如 `2026-10上`。"""
    return f"{day:%Y-%m}{'上' if day.day <= 15 else '下'}"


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

    def after_silence(self, row: dict, days: float) -> float:
        """输入:一行 + 已经连续多少个可卖日 0 单 → 输出:之后每月的预计单数。"""
        mu = self.orders(row)
        return mu * self.shape / (self.shape + mu * max(days, 0) / 30)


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


def new_yield(rows) -> tuple[Rate, Rate]:
    """输入:在架明细 → 输出:(高产格子里的新款, 其余新款)近 30 天的实测。

    格子高不高产用另一半 ASIN 定(两折交叉),不让新款自己给自己打分;另一半一单都没有的,都算其余。
    窗口和 `lookback()` 一样是近 30 天:节后单量往下掉的时候,一边看 30 天一边看 60 天,会把好好的款也判成低产。
    """
    good, rest = Rate(), Rate()
    for h in (0, 1):
        train, way = [r for r in rows if _half(r) != h], {}
        try:
            t = fit(train)
            way = directions([r for r in train if r["online"]], t)
        except ValueError:
            pass
        for r in rows:
            if _half(r) == h and is_new(r):
                c = way and way.get(t.cell(r))
                (good if c and c.way in GOOD else rest).add(r["gmv30"], r["d30"], r["o30"])
    return good, rest


def _half(r) -> int:
    return hashlib.md5((r["asin"] or r["sku"]).encode()).digest()[0] & 1


# ── 批次回看 ────────────────────────────────────────────────────────────────

@dataclass
class Batch:
    """一个上架批次的回看:30 天前一直没单的款,随后 30 天实测 vs 产出表预计。"""
    listings: int = 0
    orders: int = 0
    slots: float = 0.0                # 款月数
    actual: float = 0.0               # 实测销售额
    expected: float = 0.0             # 产出表预计销售额
    factor: float = 1.0


def lookback(rows, t: Table) -> dict[str, Batch]:
    """输入:在架明细 + 产出表 → 输出:{批次: 回看结果}。

    一批货往往集中在一两家店,所以批次系数和店铺系数一起校平:店弱的部分归店,不算在那批货头上
    (换一款新的进同一家店,店还是那么弱)。所有店近 30 天都多卖(或少卖)的那部分不是店的事,要乘回
    批次系数里:丢掉的话,预计额和拿来比的基准就不在同一个单量水平上。
    """
    out: dict[str, Batch] = defaultdict(Batch)
    seen = defaultdict(lambda: [0.0, 0.0])                       # (批次, 店) -> [实测, 预计]
    prices = 0.0
    for r in rows:
        if r["age"] < NEW_MAX_AGE or r["o_prev"] or r["price"] is None or r["d30"] <= 0:
            continue
        prices += r["price"]
        k, mon = batch_of(r["listed"]), r["d30"] / 30
        b, want = out[k], t.after_silence(r, r["quiet"] - r["d30"]) * r["price"] * mon
        b.listings += 1
        b.orders += r["o30"]
        b.slots += mon
        b.actual += r["gmv30"]
        b.expected += want
        s = seen[k, r["store"]]
        s[0] += r["gmv30"]
        s[1] += want
    orders = sum(b.orders for b in out.values())
    ticket = (sum(b.actual for b in out.values()) / orders if orders      # 一单都没有时用平均售价垫,
              else prices / max(sum(b.listings for b in out.values()), 1))    # 不然系数会掉到 0
    pad, factor = BATCH_K * ticket, ({}, {})
    for _ in range(100 if pad else 0):
        for k in (0, 1):
            got, want = defaultdict(float), defaultdict(float)
            for c, (actual, expected) in seen.items():
                got[c[k]] += actual
                want[c[k]] += expected * factor[1 - k].get(c[1 - k], 1.0)
            factor[k].update({x: (got[x] + pad) / (want[x] + pad) for x in want})
    want = {c: expected * factor[0].get(c[0], 1.0) for c, (_, expected) in seen.items()}
    total = sum(want.values())
    level = sum(x * factor[1].get(c[1], 1.0) for c, x in want.items()) / total if total else 1.0
    for k, b in out.items():
        b.factor = factor[0].get(k, 1.0) * level
    return dict(out)


# ── 单款处置 ────────────────────────────────────────────────────────────────

LOW, SOLD, WATCH, KEEP = "低产", "卖过", "观察", "保留"


def held_out(r) -> bool:
    """输入:一行 → 输出:低产时留不留作对照。只由(店, SKU)定,每周都一样。"""
    return hashlib.md5(f"{r['store']}|{r['sku']}".encode()).digest()[1] % HOLD_OUT == 0


def decide(rows, t: Table, way: dict, batches: dict[str, Batch], bench: float,
           below: float = BELOW, on: bool = True, min_days: int = MIN_SELL_DAYS) -> None:
    """输入:还在架的行 + 产出表 + 补货方向 + 批次回看 + 高产新款实测额 + 门槛 + 本周许不许判低产
    + 真正可卖满几天才判 → 输出:无,结果写回每一行。

    写回的键:`est` 预计月销售额(放在平均水平的店里)、`ratio` 与高产新款之比、`verdict` 四选一、
    `why` 一句话依据。只判"产出"这一件事;断货、退货、已排队由调用方先挑走。
    """
    for r in rows:
        r["est"] = r["ratio"] = None
        if r["sold"] or r["o60"] or r["o_prev"]:
            r["verdict"], r["why"] = SOLD, "有店铺卖出过"
            continue
        if r["price"] is None or r["cost"] is None or not r["cat"]:
            r["verdict"], r["why"] = WATCH, "缺售价、采购价或类目,先不判"
            continue
        c, b = t.cell(r), batches.get(batch_of(r["listed"]))
        r["est"] = t.after_silence(r, r["quiet"]) * r["price"] * (b.factor if b else 1.0)
        r["ratio"] = r["est"] / bench if bench else None
        kind = way[c].way if c in way else THIN
        said = f"预计每月卖 ${r['est']:.2f}" + (f",是高产新款的 {r['ratio']:.0%}" if bench else "")
        if r["sell_days"] < min_days:
            r["verdict"], r["why"] = WATCH, f"真正可卖 {int(r['sell_days'])} 天,不满 {min_days} 天"
        elif r["ratio"] is None:
            r["verdict"], r["why"] = WATCH, "没有高产新款可比,先不判"
        elif r["ratio"] >= below:
            r["verdict"], r["why"] = KEEP, said
        elif kind not in POOR:
            r["verdict"], r["why"] = KEEP, f"{said};但这一格的补货方向是「{kind}」,不算低产"
        elif not on:
            r["verdict"], r["why"] = WATCH, "预计产出偏低,但本周低产规则停用,先不动"
        else:
            r["verdict"] = LOW
            since = f"可卖 {int(r['quiet'])} 天{'以上' if r['sell_days'] > r['quiet'] else ''}没出过单"
            r["why"] = f"{since},{said}({c[0]},采购价 {c[1]},补货方向「{kind}」)"


# ── 自检:回到过去跑一遍 ────────────────────────────────────────────────────

@dataclass
class Month:
    """一家店一个月的回测:判低产的款(`old` 是其中当时已经可卖满 60 天的)、同期高产格子里的新款、
    同期其余新款,之后 30 天各自的实测。"""
    low: Rate = field(default_factory=Rate)
    old: Rate = field(default_factory=Rate)
    good: Rate = field(default_factory=Rate)
    rest: Rate = field(default_factory=Rate)


@dataclass
class Check:
    """规则自检:各家店、几个月的回测放在一起。"""
    months: list[Month] = field(default_factory=list)

    def total(self, name: str) -> Rate:
        return sum((getattr(m, name) for m in self.months), Rate())

    def gap(self, a: str, b: str) -> tuple[float, float]:
        """输入:两组的名字 → 输出:在每家店每个月份里比 a − b、再合起来的 95% 区间。"""
        return gaps([(getattr(m, a), getattr(m, b)) for m in self.months])

    @property
    def passed(self) -> bool:
        """判低产的款明显不如同期高产格子里的新款(95%)→ 本周才许判低产。"""
        return self.total("low").n >= MIN_CHECK and self.gap("good", "low")[0] > 0

    @property
    def way_ok(self) -> bool:
        """高产格子里的新款明显好于其余新款 → 补货方向可信。"""
        return self.total("good").n >= MIN_NEW and self.gap("good", "rest")[0] > 0


def replay(past, later, below: float = BELOW) -> list[Month]:
    """输入:站在过去某天看到的行 + 30 天以后看到的行 + 门槛 → 输出:这一个月的回测结果,每家店一份。

    `past` 里只能有当时已经知道的事;`later` 的 d30 / o30 / gmv30 正好是这中间的 30 天。
    按「再过 30 天还没单」来判:当时可卖满 30 天就算,预计额也按多没单 30 天算 —— 过了这 30 天,它就是
    现在要判的那批款,不这样就只能验很小一部分。两处和现在不完全一样:这中间出了单的,现在已经被「卖过」
    保住;当时上架不满 60 天的批次,还没有批次系数。中途被下架的款只算它在架的那几天。
    """
    t, out = fit(past), defaultdict(Month)
    live = [dict(r, quiet=r["quiet"] + 30) for r in past if r["online"]]
    way = directions(live, t)
    decide(live, t, way, lookback(past, t), new_yield(past)[0].value, below, min_days=MIN_SELL_DAYS - 30)
    low = {(r["store"], r["sku"]): r["sell_days"] >= MIN_SELL_DAYS for r in live if r["verdict"] == LOW}
    for r in later:
        key, m, groups = (r["store"], r["sku"]), out[r["store"]], ()
        if key in low:
            groups = (m.low, m.old) if low[key] else (m.low,)
        elif is_new(r):
            c = way.get(t.cell(r))
            groups = (m.good if c and c.way in GOOD else m.rest,)
        for g in groups:
            g.add(r["gmv30"], r["d30"], r["o30"])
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


def diagnose(s: dict, avg_yield: float) -> dict:
    """输入:一家店的计量 + 全公司每货位月销售额 → 输出:达成率拆成的五个数、主要短板、其余短板。

    `s` 要有:target(日目标,没填 = None)、cap(有效目标在架数)、online(现在在架几款)、gmv30(近 30 天销售额,
    含已不在架的款)、slots(近 30 天的货位月数 = 每款可卖天数 ÷ 30 加起来,含已不在架的款)、sell30(近 30 天可卖天数)、
    mix(本店货的预计产出 ÷ 全公司平均)、spread(店铺系数的误差,按**预计**销售额算:照实际单量算,
    几乎没单的店会显得毫无误差)、young(近 30 天的货位里新上架的占几成)、blocked(名额被不可售的款占着)、
    before(上一个 30 天的店铺系数,算不出 = None)、silent(最近几天突然一单都没有:排在所有短板前面,先查清再谈货)。
    上满率用 30 天的平均在架数:刚补满的新店不会被说成「店铺自身偏弱」。30 天一直停售的店看现在在架几款,不算短板。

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
    return {**out, "主要短板": short[0] if short else "没有单店短板", "其余短板": "、".join(short[1:])}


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
