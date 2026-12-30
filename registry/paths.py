"""DATA_ROOT 与所有本地路径的唯一出处。

全部以函数暴露而非模块常量:launchd 不读 shell 配置,环境变量可能在
cli.py 加载 .env 之后才就位,call-time 求值保证拿到最终值。
默认值必须能在无任何环境变量时独立工作(launchd 场景)。
"""

import os
from pathlib import Path

_SUBDIRS = ("specs", "cache", "logs", "backups", "locks", "reports")


def data_root() -> Path:
    """输入:无 → 输出:DATA_ROOT 绝对路径(env WALMART_DATA_ROOT 覆盖)。

    默认与仓库平级的 WalmartAPI_data:仓库在 ~/Projects/WalmartAPI-Contral
    则数据在 ~/Projects/WalmartAPI_data。按本文件位置推导,不依赖 cwd,
    换机器/换用户名不用改任何配置。
    """
    override = os.environ.get("WALMART_DATA_ROOT")
    if override:
        return Path(override).expanduser()
    repo_root = Path(__file__).resolve().parent.parent
    return repo_root.parent / "WalmartAPI_data"


def env_file() -> Path:
    """输入:无 → 输出:密钥文件 <DATA_ROOT>/.env 的路径(文件应 chmod 600)。"""
    return data_root() / ".env"


def specs_dir() -> Path:
    return data_root() / "specs"


def mp_item_spec_dir() -> Path:
    """输入:无 → 输出:MP_ITEM 按 PT 拆分 spec 目录(listing L2)。

    <DATA_ROOT>/specs/MP_ITEM/<版本串>/,版本串取 registry.FEED_SPEC_VERSIONS
    的 MP_ITEM 现值——spec 换版 = 并排放新目录 + 改 registry 一个版本串。
    """
    from registry import resources
    return specs_dir() / "MP_ITEM" / resources.FEED_SPEC_VERSIONS["MP_ITEM"]


def cache_dir() -> Path:
    return data_root() / "cache"


def logs_dir() -> Path:
    return data_root() / "logs"


def backups_dir() -> Path:
    return data_root() / "backups"


def locks_dir() -> Path:
    return data_root() / "locks"


def season_calendar_file() -> Path:
    """输入:无 → 输出:季节日历 <DATA_ROOT>/reference/season_calendar/season_calendar.csv 的路径。

    每个搜索词往年旺季是哪几周结束的,过季的上架闸和按日历下架都按它推(`services/season.read_calendar`)。
    是数据不是代码:不进 git(仓库是公开的),和类目标准的参考表一样放在 <DATA_ROOT>/reference/ 下;
    文件不在、读不出来都不报错,只是候选不按日历拦、在架的季后才来的两条不判,数据确认和摘要里会写明。
    """
    return data_root() / "reference" / "season_calendar" / "season_calendar.csv"


def reports_dir() -> Path:
    """输入:无 → 输出:人工处置清单落盘目录(<DATA_ROOT>/reports)。

    只放"给人打开看/照着做"的明细 csv(下架清单、类目建议、冲突处置),
    每次跑覆盖同名文件——它们是报告不是账本,权威始终在库里。
    """
    return data_root() / "reports"


def audit_replay_report() -> Path:
    """输入:无 → 输出:回放评估报告全文路径(<DATA_ROOT>/reports/audit_replay.txt)。

    `workflows/audit_replay` 的**唯一文件写出口**(另一个写是
    `audit.replay_results` 表)。文件名登记在这里而不是工作流里:切换手册
    (`docs/audit_step3_spec.md` §五)与所有者都按这个路径找报告,
    改名得只有一处(铁律 3:路径只准从 registry 取)。
    """
    return reports_dir() / "audit_replay.txt"


def frontend_scrape_file() -> Path:
    """输入:无 → 输出:影刀 RPA 抓取结果 latest.json 路径。

    env FRONTEND_SCRAPE_JSON 覆盖——并跑期指向旧项目的
    <旧项目根>/data/frontend_scrape/latest.json(影刀应用内部写死该路径,
    不跟脚本走;见 legacy_survey #daily_report 路径陷阱)。
    """
    override = os.environ.get("FRONTEND_SCRAPE_JSON", "").strip()
    if override:
        return Path(override).expanduser()
    return data_root() / "frontend_scrape" / "latest.json"


def yingdao_input_file() -> Path:
    """输入:无 → 输出:影刀 RPA 的**输入**清单 input.json 路径。

    与 frontend_scrape_file()(影刀的输出)配对,构成影刀衔接的两端:
    本仓写 input.json → 影刀读它决定抓哪些卖家页 → 影刀写 latest.json → 本仓读。
    所有者定稿 2026-08-15:新影刀应用不再读飞书总览页,改读本文件
    (旧应用那条"先写飞书→影刀读飞书"的路径同期删除,不留双轨)。

    env YINGDAO_INPUT_JSON 覆盖——影刀应用内部很可能同样写死读取路径
    (latest.json 就是这么踩的坑),对不上就用这个变量指过去,不要改代码。
    """
    override = os.environ.get("YINGDAO_INPUT_JSON", "").strip()
    if override:
        return Path(override).expanduser()
    return data_root() / "frontend_scrape" / "input.json"


def yingdao_app() -> Path:
    """输入:无 → 输出:影刀主程序可执行文件路径(写进 launchd 代理的 plist)。

    env YINGDAO_APP 覆盖。它**只负责把客户端拉起来**,不带任何参数:
    2026-10-31 起「跑哪个机器人」改走本地任务接口(api/yingdao),
    1.22.x 已删掉 `shadowbot:Run` 协议(见 services/yingdao 模块头注)。
    """
    override = os.environ.get("YINGDAO_APP", "").strip()
    if override:
        return Path(override).expanduser()
    return Path("/Applications/影刀.app/Contents/MacOS/影刀")


def yingdao_instance_file() -> Path:
    """输入:无 → 输出:影刀本地接口的发现文件 instance.json 路径。

    影刀 1.22.x 客户端起来后把本地接口的端口、令牌、进程号写进这个文件
    (官方 1.22.20 安装包代码实读,2026-10-31):根目录先取 `$APPDATA`,
    没设就是 `~/Library/Application Support`,后接 `Shadowbot/shadowbot-cli/`。
    ⚠ 不是 `~/Library/Application Support/影刀/`(那是 Electron 自己的目录)。
    每次客户端重启端口与令牌都会换,所以调用方每次用前重读,不许缓存。
    env YINGDAO_INSTANCE_JSON 覆盖(现场路径对不上时用,不要改代码)。
    """
    override = os.environ.get("YINGDAO_INSTANCE_JSON", "").strip()
    if override:
        return Path(override).expanduser()
    root = os.environ.get("APPDATA", "").strip()
    base = Path(root).expanduser() if root else \
        Path.home() / "Library" / "Application Support"
    return base / "Shadowbot" / "shadowbot-cli" / "instance.json"


def audit_seed_file(name: str) -> Path:
    """输入:审核规则种子文件名 → 输出:refdata/audit/ 下的绝对路径
    (进 git 的只读参考资料,批次 A 迁入)。

    ⚠ **当前零消费方**(2026-09-03 C 批起):三份种子 yaml 随各自的规则依次
    下线 —— forbidden_categories_zh_seller.yaml(2026-08-20,13 条 L1
    excluded + 18 条 R2 禁售大类,与 R1 类目准入白名单讲同一件事)、
    nrtl_small_parts.yaml(2026-08-21 随 R3 收敛)、pt_nice_class.yaml
    (2026-09-03 随 R5 USPTO 商标整条删除)。目录里只剩
    `l3_keywords.yaml`,它是**参考资料**、代码从不加载(见该文件头注)。

    函数保留:审核规则代码取 refdata/audit 下的文件一律经此函数
    (铁律 3:路径不散落在 services),下一份种子文件照走这里。
    """
    repo_root = Path(__file__).resolve().parent.parent
    return repo_root / "refdata" / "audit" / name


def policy_pages_dir(lang: str = "en") -> Path:
    """输入:语种(`en` / `zh`)→ 输出:`refdata/policy_pages/<lang>/` 绝对路径。

    沃尔玛官方禁售政策的**逐字转录件**(进 git 的只读参考资料,skill
    `policy-refresh` 产出;重跑该流程后 git diff 就是政策变更审计记录):

      - `en/` —— 官方英文转录,**权威判据源**:`policy_sync` 入库
        `audit.walmart_prohibited_policy` 与 L3 提示词的唯一文本来源;
      - `zh/` —— 人读中文译本,**永不进 LLM 提示词**(语言原则:给 LLM 的是
        官方英文原文,给人的是中文;定稿 `docs/policy_sync.md` §八.1)。

    路径只准从这里取(铁律 3):工作流不许自己拼 `refdata/…`。
    """
    if lang not in ("en", "zh"):
        raise ValueError(f"policy_pages 只有 en / zh 两个语种,给的是 {lang!r}")
    repo_root = Path(__file__).resolve().parent.parent
    return repo_root / "refdata" / "policy_pages" / lang


def pg_tool(name: str) -> str:
    """输入:PostgreSQL 客户端工具名(pg_dump/pg_restore)→ 输出:可执行路径。

    env PG_BIN_DIR 指定目录:Homebrew 多版本共存时 PATH 里的 pg_dump 可能是
    旧大版本(生产实证 2026-08-13:PATH 是 16、服务器是 17,pg_dump 拒绝
    version mismatch);未设则用 PATH 裸名。
    """
    bin_dir = os.environ.get("PG_BIN_DIR", "").strip()
    if bin_dir:
        return str(Path(bin_dir).expanduser() / name)
    return name


def stores_snapshot_file() -> Path:
    """输入:无 → 输出:店铺凭证本地快照文件路径(含密钥,写入后 chmod 600,不进 git)。"""
    return cache_dir() / "stores_snapshot.json"


def ensure_data_root() -> list[str]:
    """输入:无 → 输出:本次实际新建的目录名列表(幂等,已存在则跳过)。"""
    created = []
    for name in _SUBDIRS:
        p = data_root() / name
        if not p.exists():
            p.mkdir(parents=True, exist_ok=True)
            created.append(name)
    return created


def match_spec_file() -> Path:
    """输入:无 → 输出:MP_ITEM_MATCH 官方 feed 规范原件的绝对路径(refdata/specs/)。

    所有者 2026-09-07 从开发者门户下载的 `MP_ITEM_MATCH_Consolidated_Schema.zip`
    里的那份 JSON,版本 5.0.20260607-22_38_54-api。消费方两个:
    services/match_feed(按原件 Item.properties 过滤 SPEC 预填模板里规范外的键)与
    tests/test_match_spec_v5.py(守门:header/Item/inventory 形状逐项对原件)。
    换版把文件换掉、这里改名,别处不动(铁律 3:路径只从 registry 取)。
    """
    repo_root = Path(__file__).resolve().parent.parent
    return repo_root / "refdata" / "specs" / "MP_ITEM_MATCH_5.0.20260607-22_38_54-api.json"


def item_report_dump_file(store: str, request_id: str, suffix: str) -> Path:
    """输入:店名 + requestId + 扩展名(.zip/.csv)→ 输出:探针留存的报表原件路径。

    <DATA_ROOT>/reports/item_report_<店>_<requestId><suffix>:探针每次下载都原样留一份,
    「报表只有 1 行」这类问题要拿原件才分得清是沃尔玛只给了 1 行还是解析吞了
    (2026-09-07 C021 探针:55 列对上、在架 1490 行却只解析出 1 行)。
    """
    return reports_dir() / f"item_report_{store}_{request_id}{suffix}"


def item_report_header_file() -> Path:
    """输入:无 → 输出:沃尔玛 ITEM 报表(On-request Reports)实测表头原件的绝对路径。

    所有者 2026-09-07 从 Seller Center 导出的 `ItemReport_10002762917_2026-08-31…csv`
    首行,55 列,一列一行。消费方两个:services/item_reports(守门:SKU / Item ID /
    Item Page URL 三列必须在;整表漂移只报不拦)与 tests/test_item_id_sync.py。
    沃尔玛改版把文件换掉、这里不动(铁律 3:路径只从 registry 取)。
    """
    repo_root = Path(__file__).resolve().parent.parent
    return repo_root / "refdata" / "specs" / "item_report_header.txt"
