"""eBay 上架前的采集刷新(设计 docs/ebay_design.md §6.1;所有者 2026-12-11:
「需要推采集,像沃尔玛上架那样」)。

做法与沃尔玛上架链一步一步对应,用的也是沃尔玛侧现成的那几块积木(只调用、不修改):

  1. 新不新鲜:`amz_source.latest_seen`(12 小时内采过的不重刷,与审核补采、沃尔玛
     上架同一个判据、同一个常量);
  2. 推批次:`api.scraper.submit_batch`,最快形态(不切邮编、不截图);
  3. 记台账:`scrape_batches.record`(全项目共用的采集台账);
  4. 插队:`scrape_batches.prioritize`(本侧在等这批,不插队多半等不到);
  5. 等采完:`scrape_batches.wait_settled`(超时不是失败);
  6. 按批摄取:`product_ingest.pump_batches`(只拉自己这批,不需要锁);
  7. 落定台账:`scrape_batches.check_open`(只圈 eBay 自己前缀的批次)。

沃尔玛那边把第 1~4 步写在它的上架工作流里(工作流之间不准互相 import),所以这里
照同样的顺序另排一遍;每一步的判据都不是 eBay 自己的。

**推采集失败、等不到、摄取不全都不阻塞上架**:没刷到的产品照旧过「亚马逊数据在
48 小时内」那道闸,过不了就写明原因,下一轮再来。但每一种都要出现在摘要里。
"""

import logging
from datetime import datetime

from api import scraper
from registry import db, ebay
from services import amz_source, product_ingest, scrape_batches

logger = logging.getLogger("services.ebay_refresh")


def _batch_name() -> str:
    """批次名按北京时间戳,不按日界:同一天再跑不撞名(防重靠新鲜度判据,不靠名字)。"""
    return ebay.SCRAPE_BATCH_PREFIX + datetime.now(ebay.CN_TZ).strftime("%Y%m%dT%H%M%S")


def stale_of(asins) -> tuple[list[str], int]:
    """输入:ASIN 列表 → 输出:(要刷新的 ASIN, 其中从没采过的个数)。"""
    want = sorted({str(a) for a in asins if a})
    seen = amz_source.latest_seen(want)
    stale = [a for a in want if not seen[a].fresh]
    return stale, sum(1 for a in stale if seen[a].scraped_at is None)


def refresh(asins, *, execute: bool, wait_minutes: int, who: str = "ebay_list_new") -> list[str]:
    """输入:本轮要看的 ASIN + 是否真跑 + 最多等几分钟(+ 哪条工作流在推)→ 输出:给摘要的几行。

    `execute=False`(空跑)只报「真跑时将推多少个」,不推、不等、不写台账。
    `wait_minutes=0`:只推不等(这一轮多半用不上新数据,下一轮用)。
    `who` 只写进采集台账的备注,给人看这批是上架推的还是同步推的。
    """
    want = sorted({str(a) for a in asins if a})
    if not want:
        return []
    stale, never = stale_of(want)
    hours = amz_source.SNAPSHOT_FRESH_HOURS
    if not stale:
        return [f"采集:本轮要看的 {len(want)} 个 ASIN 都在 {hours} 小时内采过,不推采集"]
    scope = (f"本轮要看的 {len(want)} 个 ASIN 里 {len(stale)} 个超过 {hours} 小时没采"
             + (f"(其中 {never} 个从没采过)" if never else ""))
    name = _batch_name()
    if not execute:
        return [f"采集:{scope};真跑时会先推采集批次刷新它们、最多等 {wait_minutes} 分钟,"
                "所以下面按现有数据判的结果,真跑时可能不同"]

    lines = []
    try:
        resp = scraper.submit_batch(name, stale)
        batch_id = resp.get("batch_id")
        scrape_batches.record(name, batch_id, len(stale), "pushed",
                              f"{who} 同轮闭环 inserted={resp.get('inserted')}")
        jumped = scrape_batches.prioritize(name, batch_id)
        lines.append(f"采集:{scope},已推批次 {name}(入库 {resp.get('inserted')})"
                     + ("" if jumped else ",⚠ 插队没成功(按常规优先级采,可能等不到)"))
    except scraper.BatchExistsError as e:
        # 撞名 = 上一次推送其实成功了(网络超时后的安全重试语义),接着等它。
        scrape_batches.record(name, e.batch_id, len(stale), "pushed", "撞名 409:沿用已有批次")
        scrape_batches.prioritize(name, e.batch_id)
        lines.append(f"采集:{scope},批次 {name} 采集侧已有同名(上一次推送其实成功了),接着等它")
    except Exception as e:                              # noqa: BLE001 不阻塞上架,但要说出来
        logger.warning("eBay 推采集失败(%s;不阻塞,没刷到的按现有数据处理):%s", who, e)
        scrape_batches.record(name, None, len(stale), "failed", str(e)[:200])
        return [f"⚠ 采集:{scope},推采集失败({e});没刷到的按现有数据处理"[:400]]

    if wait_minutes <= 0:
        lines.append("  只推不等(gap_wait=0):新数据下一轮才用得上")
        return lines
    note, _open = scrape_batches.wait_settled([name], wait_minutes)
    _results, ingest = product_ingest.pump_batches(scraper, db, [name])
    lines.append(f"  {note};{ingest}")
    try:
        lines += [f"  {x.strip()}" for x in
                  scrape_batches.check_open(ebay.SCRAPE_BATCH_PREFIX, ebay.SCRAPE_TIMEOUT_HOURS)]
    except Exception as e:                              # noqa: BLE001 台账落定不成不影响上架
        logger.warning("eBay 采集台账落定失败:%s", e)
        lines.append(f"  ⚠ 采集台账没落定:{e}"[:300])
    return lines
