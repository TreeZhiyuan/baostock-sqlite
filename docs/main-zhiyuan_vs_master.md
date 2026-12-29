# main-zhiyuan 分支差异文档（相对 master）

> 基准：`git merge-base main-zhiyuan master` = `719d094`（即当前 `master` 指向）；`master` 无独有提交，`main-zhiyuan` 领先 17 个提交。
> 规模：49 个文件变更，+5746 / -327（含文档、测试与脚本）。
> 分支定位：**ETF 全链路支持 + 停牌感知的完整度精准排查 + 周/月线历史空洞回补 + 配置化选股 + Windows 本地启动**。

---

## 一、功能清单

### 1. 停牌感知的完整度排查与交易状态管理（核心新增）
- **两张新表**（`src/db_manager.py`）：
  - `all_stock_snapshot`：每日 `query_all_stock(day)` 有效性台账（`row_count` / `normal_count` / `suspended_count` / `is_valid` / `error_msg`），仅 `is_valid=1` 的日期参与推断，防止空结果或截断被误判为全市场无证券。
  - `stock_trade_state`：固化 `SUSPENDED` / `NO_DATA` / `TERMINATED` 结论、`data_end_date`、跨日 `confirmations`、`next_probe_date`、`source`（snapshot/probe/manual）。
- **快照下载器** `src/downloaders/all_stock_downloader.py`：每交易日 1 次请求拉取全市场名单（含 ETF），按 `snapshot_min_rows`、`snapshot_min_ratio`、基准代码 `sh.000001`/`sz.000001` 校验有效性并写台账。
- **状态机** `src/utils/trade_state.py`：`TradeStateStore`（纯 DB 读写）与 `StockStateDetector`（复牌迁移、候选识别、零行探测交叉确认、TTL 重探），探测函数通过 `make_probe_fn` 注入、不耦合 baostock；`run_daily_state_detection` 在每日快照落库后自动执行。
- **三方联动截断尾部预期**：完整性检查（`check_data_integrity.py`）、下载端（`kline_downloader.py` / `index_downloader.py`）、补洞端（`fix_data_gaps.py`）按已确认状态的 `data_end_date` 截断预期，消除停牌/无数据/清算导致的永久假缺口，**保留历史中间空洞**。
- **安全不变量（设计 §4.5）**：出现晚于 `data_end_date` 的真实 K 线行或有效快照内 `tradeStatus=1`（复牌）即立即清除失效状态；`fix_data_gaps` 补洞重下仍 0 行时累计确认 `NO_DATA`，打破"检查—补洞"死循环。
- **管理 CLI** `scripts/manage_stock_state.py`：`list / confirm / revoke / migrate / detect / probe / preflight`。
- **接入点**：`update_daily.py`、`download_all.py` 在 K 线下载前自动拉取快照并运行状态探测（受 `snapshot.enabled` 门控，复用下载器会话与配额计数）。
- **实测验证**：`scripts/probe_query_all_stock_etf.py` 验证 `query_all_stock` 返回 ETF 交易状态（含 `sh.512390` 停牌 `tradeStatus=0` 实证），记录于 `docs/etf.md §10`、`docs/pythonAPI.md §10.2`。
- **设计文档**：`docs/superpowers/specs/2026-12-21-suspension-aware-integrity-check-design.md`。

### 2. ETF 全链路纳入与无复权因子修复
- `src/utils/adjust.py`：统一判定 ETF（`type=5`）、真实复权因子、无因子 ETF。
- **下载层**：日/周/月线对无真实复权因子的 ETF 跳过 `adj=1/2` 并推进 checkpoint，不再每趟全量重拉；财务数据（季频）、业绩快报、业绩预告跳过 ETF（`BaseDownloader.exclude_etf_codes` 上移复用），节省每日配额。
- **完整性检查**：ETF 纳入 K 线检查，无因子 ETF 只校验 `adj=3`；L1/L4 仍只统计普通股票，L5 区分 `9999-01-01` 占位因子；`backfill_etf_adjust_factor.py` 覆盖率统计排除占位因子。
- **容量估算与日报**：`estimate_data_volume.py`、`daily_report.py` 纳入 ETF 并按真实因子调整复权请求数，财报/业绩类仍只计普通股票。
- **历史脏数据清理**：`scripts/clean_fake_etf_adjustflags.py`（本次实际清空 144,613 行假复权数据）；`scripts/backfill_etf_adjust_factor.py`。
- **文档**：`docs/etf.md` 汇总处理口径与维护注意事项。

### 3. 周/月线单股下限回补与校验扩展
- 周/月线起点从"全表最大日期 + 1"改为配置下限 `2000-01-01`，底层 `_download_kline_batch` 按单股 `max(config_start, 单股 last, ipo_date)` 增量，既拉新数据也回补单股历史空洞，空表可自举；`last >= end` 时零请求不耗配额。
- 保留周五/上一完整自然月 guard；修复新上市标的 `ipo > end` 的倒置日期 bug（`BaseDownloader.query_with_retry` 返回占位空集，不浪费重试与配额；默认重试改为 5 次并附带 `last_error`）。
- `check_data_integrity.py`：L2/L3/L6 覆盖周/月线，周期键按 ISO 周/自然月归一；新增 `--start` 限定 K 线检查起始日。
- `fix_data_gaps.py`：新增 `--freq {daily,weekly,monthly}` 与 `--full`，支持周/月线历史空洞强制整段重下与 upsert。

### 4. 完整度检查与补洞其他修复
- `check_data_integrity.py` 将退市股（`status=0`）从数据检查集合剔除，仅作 L1 元数据统计，消除误报缺口/缺失退市日期；`docs/delisted_data_cleanup_design.md`、`scripts/delete_pre2000_kline.sql` 仅作设计与 SQL 草案（未执行）。
- `update_daily.py` 修正复权因子下载起点，改用历史起点而非"最近交易日"，避免遗漏历史除权事件。
- `tests/` 新增单只查询失败容错、新上市跳过等回归测试（K 线 / 指数）。

### 5. 选股逻辑配置化与配置变更
- `download_all.py`、`update_daily.py` 两处硬编码 SQL 改为读取 `config.yaml` 的 `stocks.filter`（行为变化：全量下载由"所有 type=1 含退市"变为按配置筛选的上市股票与 ETF）。
- `config.yaml` 主要调整：`stocks.filter` 改为 `type in ('1','5') AND status='1'`、`batch_size` 200 → 60、`daily.kline.daily.start_date` 1990-12-19 → 2000-01-01、周/月线补 `start_date: 2000-01-01`、`daily_request_limit` 46000 → 48600、邮件开关关闭、新增 `snapshot:` 配置段；`config_loader.py` 显式 UTF-8 读取并新增 snapshot 读取函数。

### 6. Windows 本地运行支持
- `baostock_download.bat` + `scripts/win_runner.py`：提供 `init / full / update / check / status / logs / help` 命令，UTF-8 控制台输出与参数透传；bat 默认指向本机 `python3.11` 环境。
- 新增 `requirements.txt`、`.gitignore` 调整、`AGENTS.md`、`TODO.md`（记录遗留待办）。

---

## 二、Commit 对照（17 条）

| Commit | 主题 | 归类 |
|---|---|---|
| `3574d18` | 统一股票代码筛选逻辑，两处硬编码 SQL 改为 `stocks.filter` 配置驱动 | 配置化 |
| `52558bc` | configure just for zhiyuan | 本地配置 |
| `60cc01f` | add windows script | Windows |
| `c20db85` | update my local execute info | 本地配置 |
| `1a32a34` | 周/月线单股下限回补 + L2/L3/L6 周月线完整性校验 + Windows 测试修复 | 周月线 |
| `2595909` | 添加待办列表 | 文档 |
| `f0747e3` | refactor download info | 重构 |
| `4e48a9d` | ETF 跳过业绩快报/业绩预告下载 | ETF |
| `1eb812e` | 修正复权因子下载起点并补充性能待办 | 修复 |
| `4b39fd0` | add AGENTS.md | 文档 |
| `cdc92a0` | 修复无复权因子 ETF 的复权下载与完整性校验（清理 144,613 行脏数据，347 passed） | ETF |
| `2e59378` | 完整性检查剔除退市股，补洞支持周月线历史空洞 | 完整度 |
| `48714e0` | 记录 `query_all_stock` 返回 ETF 交易状态实测验证 | 停牌/ETF |
| `edebb4e` | 停牌感知排查设计文档确认纳入 ETF | 文档 |
| `79ce325` | 停牌感知完整度排查与交易状态管理主体实现 | 停牌感知 |
| `9810ca2` | 更新 Windows 启动脚本 Python 环境路径 | Windows |
| `661c835` | 每日快照后自动探测停牌状态并落实安全失效不变量 | 停牌感知 |

---

## 三、常用新入口

| 命令 | 用途 |
|---|---|
| `python scripts/manage_stock_state.py preflight` | 上线前预检 |
| `python scripts/manage_stock_state.py list / detect / probe / migrate` | 查看状态、只读识别候选、零行探测确认、复牌迁移 |
| `python scripts/manage_stock_state.py confirm <code> <state> [--data-end ...] / revoke <code>` | 人工确认/撤销状态 |
| `python scripts/check_data_integrity.py --start 2000-01-01` | 限定起始日的完整度检查 |
| `python scripts/fix_data_gaps.py --freq weekly --freq monthly --full` | 强制重下周/月线历史空洞 |
| `python scripts/probe_query_all_stock_etf.py` | 实测 `query_all_stock` 对 ETF 的交易状态返回 |
| `baostock_download.bat <init\|full\|update\|check\|status\|logs\|help>` | Windows 一键入口 |
