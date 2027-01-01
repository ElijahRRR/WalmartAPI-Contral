import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def _rate_buckets_in_memory(monkeypatch):
    """稀缺桶在单测里不落 PG:统一改走进程内窗口。

    生产里 feeds.post.* / prices.put 等稀缺桶的限速状态落 ops.rate_events
    跨进程共享(api/_client._acquire_pg);单测没有 PG,若不改道,任何
    经过这些桶的用例都会因连不上库而炸(fail hard 是生产要的行为,
    不是测试要的)。专测 PG 路径的用例在 test_rate_bucket.py 里
    保存原函数直接调,不受本夹具影响。
    """
    from api import _client
    monkeypatch.setattr(_client, "_acquire_pg", _client._acquire_mem)
    monkeypatch.setattr(_client, "_try_pg", _client._try_mem)


@pytest.fixture(autouse=True)
def _title_sync_on_for_legacy_tests(monkeypatch):
    """标题维护整路停闸(所有者 2026-09-05,`maintenance_intents.TITLE_SYNC=False`)
    之前写的用例都活在"标题链开着"的世界里;它们钉的是标题判据本身,不是停闸。
    统一在这里把开关打开;停闸那一档另有 tests/test_title_sync_switch.py 钉
    (缺省必须是 False、生成侧不产、执行件不领、摘要要见人)。"""
    from services import maintenance_intents as mi
    monkeypatch.setattr(mi, "TITLE_SYNC", True)


@pytest.fixture(autouse=True)
def _reports_never_touch_the_real_data_root(monkeypatch, tmp_path):
    """报告 csv 一律落临时目录 —— **绝不允许写进真实 <DATA_ROOT>/reports/**。

    2026-08-24 实测的事故形态:`tests/test_alloc_audit.py` 里 16 处 `_wire(`
    只有 9 处传了 `reports=tmp_path`,其余 7 处直接用真实 `paths.reports_dir()`。
    于是在**生产机上跑一次 pytest**,所有者正照着做的六份处置清单
    (类目建议 / 渠道不符下架 / 类目不符下架 / 店铺总览 / 同 ASIN 冲突 /
    同品牌冲突)就被覆盖成夹具行 `B0AAAA0001,…,A107,…,下架`——
    文件名、表头、格式全对,**肉眼看不出已经不是真数据了**。

    为什么放这儿而不是逐个补 `reports=`:补 7 处只修了今天这一个文件,
    下一个写 workflow 回归的人照样会漏。`paths.reports_dir()` 是全仓报告类
    workflow 的唯一出口,在这里一次性掐断,以后新增用例默认就是安全的。
    显式传 `reports=` 的用例照常覆盖本夹具(monkeypatch 后设的胜出),不受影响。

    ⚠ **目录必须惰性建**:早建一个空目录会污染那些"断言 tmp_path 里什么都没有"
    的用例(test_backup 两条实测踩到)。没调用过 reports_dir() 的测试,
    磁盘上不该多出任何东西。
    """
    from registry import paths
    d = tmp_path / "_reports_guard"

    def _dir():
        d.mkdir(parents=True, exist_ok=True)
        return d

    monkeypatch.setattr(paths, "reports_dir", _dir)


@pytest.fixture(autouse=True)
def _listing_sheet_layout_matches_the_registry(monkeypatch):
    """上架表列布局在单测里默认 = registry 登记的列序(= 飞书表头没被人挪过)。

    `services.listing_sheet.layout()` 每进程首次使用会真读一次表头行
    (`A1:…1`)去认列;单测里没有飞书,不预置的话**任何**读写上架表的用例
    都会发起真请求(而且是在 fail-closed 的路径上,报的还是"表头对不上")。

    这里直接把进程内缓存塞成"表头顺序 = registry.LISTING_SHEET.columns 顺序",
    与生产上表头没被动过时算出来的映射逐字相同。要测表头定位本身
    (顺序打乱 / 缺列 / 重复)的用例,自己调 `listing_sheet.reset_layout_cache()`
    再打桩表头行 —— 本夹具 monkeypatch 设值,用例里的重置不会漏回来。
    """
    from registry import resources
    from services import listing_sheet
    monkeypatch.setattr(
        listing_sheet, "_LAYOUT",
        {f: i for i, f in enumerate(resources.LISTING_SHEET.columns, 1)})


@pytest.fixture(autouse=True)
def _the_season_calendar_is_never_the_real_one(monkeypatch, tmp_path):
    """季节日历一律读临时目录里的一份:只有一个编出来的词,哪条用例的标题都不带它。

    真的那一份在 <DATA_ROOT> 里,是所有者的数据:用例读到它,结论就跟着机器和年份变。给一份用得了的、不是「没有这份文件」:
    数据确认和摘要里那几行平常就该是用得了的样子。日子是写死的、都已经过去:用例站在 2026-12-20 前后,那时候这个词已经过季,
    结束日不旧,那几行在哪天跑都一样。

    ⚠ 目录必须惰性建(同 `_reports_never_touch_the_real_data_root`):没读过日历的用例,磁盘上不该多出任何东西。
    """
    from registry import paths
    f = tmp_path / "_season_calendar_guard" / "season_calendar.csv"

    def _file():
        if not f.exists():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("搜索词,别的写法,单独出现不算、要再配一个词,只拦候选、不拿它下架,往年旺季结束的那个周六,旺季一般几周\n"
                         "zzyx qwib,,,,2024-08-24 / 2025-08-23 / 2026-08-22,6\n", encoding="utf-8")
        return f

    monkeypatch.setattr(paths, "season_calendar_file", _file)
