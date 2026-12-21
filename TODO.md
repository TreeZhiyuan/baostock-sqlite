# 待办事项（TODO）

> 记录背景：针对 ETF（`stock_basic.type=5`）的下载与完整性检查改造完成后，遗留的两个已知问题。
> 相关已完成改动：
> - `src/downloaders/financial_downloader.py` 新增 `exclude_etf_codes()`，全量/增量下载财务数据时跳过 ETF。
> - `scripts/check_data_integrity.py` 的 `_load_stock_basic()` 用 `CAST(type AS INTEGER)=1` 加固，完整性检查仅覆盖普通股票。
>
> 创建日期：2026-12-06

---

## 待办 1：清理 `profit_data` 中的存量 ETF 占位脏数据

### 现象与证据

`profit_data` 表中存在 **11,212 条** ETF 的占位行，全部财务字段为 `NULL`，仅 `code` / `year` / `quarter` / `update_time` 有值。

示例（`sh.510050` 华夏上证50ETF）：

```text
('sh.510050', None, None, None, None, None, None, None, None, None, None, 2007, 1, '2026-12-05 12:38:40')
('sh.510050', None, None, None, None, None, None, None, None, None, None, 2007, 2, '2026-12-05 12:38:40')
```

各表 ETF 行数统计（ETF 总数 1752 只）：

| 表 | ETF 行数 |
|---|---|
| profit_data | 11,212 |
| operation_data | 0 |
| growth_data | 0 |
| balance_data | 0 |
| cash_flow_data | 0 |
| dupont_data | 0 |

### 根因

旧版 `FinancialDownloader._download_quarterly_data()` 在查询返回空结果且「非最近两年」时，会写入一行全 `NULL` 的占位 DataFrame（见 `financial_downloader.py` 中 `if not rows: ... _batch_dfs.append(df)` 分支）。ETF 本身没有季频财报，`query_profit_data()` 对 ETF 返回空，于是被当成"永久缺失季度"写入了 `NULL` 占位行。

> 为什么只有 `profit_data` 有、其余 5 张表是 0：2026-12-05 的下载跑完 `profit_data`（`download_all_financial` 的第一张表）后即中断（命中每日停止时间或配额），后续 5 张表未处理到 ETF。

### 影响

- 死数据：这些 `NULL` 占位行对任何分析无意义，白占存储、拖慢相关表的查询。
- 语义污染：ETF 被"伪装"成有财务记录的证券，未来若有人不按 `code` 关联 `stock_basic` 直接统计，会得到错误结果。

### 建议方案

写一次性清理脚本/ SQL，删除财务表中所有 ETF 的行：

```sql
DELETE FROM profit_data
WHERE code IN (SELECT code FROM stock_basic WHERE CAST(type AS INTEGER) = 5);
```

同样对 `operation_data` / `growth_data` / `balance_data` / `cash_flow_data` / `dupont_data` 各执行一遍（当前只有 `profit_data` 有存量，但保留完整性以防其他表后续也出现）。

> ⚠️ 该操作直接改 15GB 生产库，执行前需用户明确确认，并建议先备份或先用 `SELECT COUNT(*)` 预览影响行数。

---

## 待办 2：ETF 的 K 线 / 分红完整性处于无监控状态（范围不一致）

### 现象与证据

- 下载端 `config.yaml`：`stocks.filter = "type in ('1','5') AND status='1'"`，即**下载时包含 ETF**（日/周/月 K 线、分红、复权因子、公司报告等阶段都覆盖 ETF）。
- 完整性检查端 `check_data_integrity.py::_load_stock_basic()`：只加载 `CAST(type AS INTEGER)=1` 的普通股票。

结果：下载了 ETF 的 K 线，但 checker 的 L2（K 线覆盖率）/ L3（K 线空洞）**从不检查 ETF**。ETF K 线若出现缺失或空洞，`integrity_report` 发现不了。

### 影响

- 数据质量盲区：ETF K 线空洞无法被自动发现，需要人工排查。
- 报告口径偏窄：`integrity_report` 的股票总数 / 覆盖率只反映 5567 只普通股票，未反映实际下载的 ~7300 只证券（含 1752 只 ETF）。

### 建议方案（需用户确认方向后再动手）

方案 A —— **ETF K 线纳入监控（推荐，如果关心 ETF K 线完整性）**：

1. `_load_stock_basic()` 放宽为 `CAST(type AS INTEGER) IN (1, 5)`，让 ETF 进入 `self.stocks`。
2. 在 `check_L4_financial()` 内**单独**排除 `type=5`（ETF 无季频财报，财务覆盖率只查 type=1）。
3. 确认 L2/L3/L8 等其余层级对 ETF 的预期天数口径正确（ETF 上市日/退市日边界、指数对比基准等）。
4. 注意报告口径变化：股票总数会从 5567 → ~7300，需同步调整相关断言与告警阈值。

方案 B —— **维持现状**：明确"完整性检查只覆盖普通股票，ETF 不纳入监控"，并把该决策写进文档（当前代码已满足此语义）。

---

## 待办 3：清理 `stock_basic.status=0` 退市证券的存量数据

### 现象与证据

`stock_basic` 中 `status=0`（已退市/停编/到期）的证券共 **1214 只**：

| type | 含义 | 数量 |
|---|---|---|
| 1 | 股票 | 343 |
| 2 | 指数 | 33 |
| 4 | 可转债/债券 | 838 |

退市证券数据分布（实测，退市行数 > 0 的表共 14 张）：

| 表 | 数据类别 | 退市行数 |
|---|---|---|
| all_stock_daily | 个股日线 | 3,651,672 |
| all_stock_weekly | 个股周线 | 761,748 |
| profit_data | 利润表 | 14,639 |
| operation_data | 营运能力 | 14,639 |
| growth_data | 成长能力 | 14,187 |
| balance_data | 资产负债表 | 14,639 |
| cash_flow_data | 现金流量表 | 14,639 |
| dupont_data | 杜邦分析 | 12,769 |
| forecast_report | 业绩预告 | 7,960 |
| dividend | 分红送配 | 6,761 |
| performance_express | 业绩快报 | 1,153 |
| stock_industry | 行业分类 | 340 |
| adjust_factor | 复权因子 | 215 |
| stock_basic | 证券主数据 | 1,214 |

合计约 **451.7 万行**。无需处理：分钟线/月线（空表）、指数 K 线（退市指数无数据）、成分股表（sz50/hs300/zz500 退市股行数为 0）、无 code 字段的宏观/日历表。

### 根因

历史全量下载未按 `status` 过滤证券，退市证券在市期间的数据一并落库。当前 `config.yaml` 的 `stocks.filter = "type in ('1','5') AND status='1'"` 已只采在市证券，但**存量数据不会自动清除**。

### 影响

- 占用空间：约 451.7 万行，日线/周线占大头，约可回收 1.5~2 GB 逻辑空间（需 VACUUM 物理回收）。
- 语义污染：退市股混在市股数据中，未按 `code` 关联 `stock_basic` 直接统计时会得到错误结果。

### 关键代价（执行前必须明确）

> ⚠️ 删除退市证券数据 = **永久放弃退市股的历史数据**。退市股（ST 股、壳资源、退市风险研究、并购重组回测）的历史 K 线、财务、分红将无法再查。若未来可能做此类研究，应走"归档到独立库"而非删除。确认不需要再动手。

### 建议方案

详细设计见 `docs/delisted_data_cleanup_design.md`。执行要点：

1. 退市清单物化到临时表（避免删 `stock_basic` 后子查询失效）：
   ```sql
   CREATE TEMP TABLE delisted_codes AS
   SELECT code FROM stock_basic WHERE status = 0;
   ```
2. 先备份 CSV（`data/backup_delisted/`），再按序 DELETE：K线 → 财务 → 报告 → 分红/复权 → 行业 → 主数据，逐表提交。
3. 统一删除模板：`DELETE FROM <table> WHERE code IN (SELECT code FROM delisted_codes);`
4. 全部完成后 VACUUM 回收物理空间。
5. 执行前确认无 `download_all.py`/`update_daily.py` 在跑（避免锁冲突与重采）。

---

## 待办 4：为 K 线 `code + adjustflag` 查询添加复合索引（L2/L3 主瓶颈）

### 现象与证据

K 线表主键为 `PRIMARY KEY(code, date, adjustflag)`，而完整性检查的 L2/L3 查询条件为 `WHERE code=? AND adjustflag=?`（`_actual_periods()`、`check_L3_kline_gaps()` 中的 `DISTINCT date` / `MAX(date)`）。sqlite 只能利用主键前缀 `code`，把该股票 **3 个复权版本的全部行** 都扫一遍并临时排序。

`EXPLAIN QUERY PLAN` 实测：

```text
SEARCH all_stock_daily USING COVERING INDEX sqlite_autoindex_all_stock_daily_1 (code=?)
-- 预期：SEARCH ... (code=? AND adjustflag=?)
```

数据量：`all_stock_daily` 55,638,297 行、`all_stock_weekly` 11,278,257 行、`all_stock_monthly` 2,720,829 行；普通股票 5,568 只。

### 建议方案（DDL，待用户 review 后决定是否启用）

```sql
CREATE INDEX IF NOT EXISTS idx_daily_code_adj_date   ON all_stock_daily(code, adjustflag, date);
CREATE INDEX IF NOT EXISTS idx_weekly_code_adj_date  ON all_stock_weekly(code, adjustflag, date);
CREATE INDEX IF NOT EXISTS idx_monthly_code_adj_date ON all_stock_monthly(code, adjustflag, date);
```

### 收益与代价

- 收益：索引扫描量降到 1/3；`MAX(date)` 由逐行扫描变为索引定位；`DISTINCT date` 无需临时 B-tree。
- 代价：日线预计新增约 1.5–2 GB，周线约 300 MB、月线约 80 MB；每日 `INSERT OR REPLACE` 写入成本上升。
- 备选：磁盘紧张时只建 `WHERE adjustflag = 3` 的部分索引（约 1/3 体积），覆盖 L3 与 L8，但 L2 的 adj 1/2 仍慢。
- 已有 `idx_daily_code` 与主键前缀重复，新索引建成后可评估清理。

> ⚠️ 55M 行建索引需数分钟并持写锁、WAL 会增长；须在下载窗口外执行，执行前确认无 `download_all.py` / `update_daily.py` 在跑。

---

## 待办 5：为 L8 质量检查添加极小 partial index（消除 5 次全表扫描）

### 现象与证据

`check_L8_data_quality()` 的 5 条检查均对 55M 行 `all_stock_daily` 做全表扫描，实测单条 24–38 秒、合计约 2.5 分钟。而当前命中行数极少：

| 检查条件 | 命中行数 |
|---|---|
| `close IS NULL` | 9 |
| `close <= 0 AND adjustflag = 3` | 0 |
| `high < low` | 0 |
| `volume < 0` | 0 |
| `ABS(pct_chg) > 22` | 14,541 |

### 建议方案（DDL，待用户 review 后决定是否启用）

```sql
CREATE INDEX IF NOT EXISTS idx_daily_abnormal_pct    ON all_stock_daily(ABS(pct_chg)) WHERE ABS(pct_chg) > 22;
CREATE INDEX IF NOT EXISTS idx_daily_close_null      ON all_stock_daily(close) WHERE close IS NULL;
CREATE INDEX IF NOT EXISTS idx_daily_close_nonpos_a3 ON all_stock_daily(close) WHERE adjustflag = 3 AND close <= 0;
CREATE INDEX IF NOT EXISTS idx_daily_neg_volume      ON all_stock_daily(volume) WHERE volume < 0;
CREATE INDEX IF NOT EXISTS idx_daily_high_low_inv    ON all_stock_daily(code) WHERE high < low;
```

### 收益与注意事项

- 已在内存库用 `EXPLAIN QUERY PLAN` 验证：5 条查询全部命中索引（`SEARCH` / `SCAN INDEX`），L8 可从约 2.5 分钟降到秒级。
- 部分索引只存异常行，体积极小（KB 级）、写入成本近乎为零，可随时执行。
- 部分索引谓词必须与脚本 WHERE 字面一致；`high < low` 无法用普通 B-tree 索引，但可用部分索引退化为扫描一个空索引。
- 小表可选项（收益有限）：`trade_dates(is_trading_day, calendar_date)`、`stock_basic(CAST(type AS INTEGER))`、`dividend(divid_operate_date)`。

---

## 待办 6：完整性检查的逻辑层优化（索引解决不了）

### 6.1 L4 约 250 万次点查询

`check_L4_financial()` 对 5,568 只股票 × 约 20 年 × 4 季度 × 6 张财务表逐条 `SELECT COUNT(*)`。这些表主键 `PRIMARY KEY(code, year, quarter)` 已是点查最优，加索引无收益。

建议：每张表一次全表加载，按 `(code, year, quarter)` 建 `set` 在内存比对，把 250 万次 SQL 往返降到 6 次扫描。

### 6.2 `_expected_periods()` 重复计算

L2 中同一 `code + freq` 在每个 `adjustflag` 循环里重复调用（3 倍冗余），每次都全量遍历 13,162 个交易日，约 6.5 亿次 Python 迭代。

建议：按 `(code, freq)` 缓存结果；用 `bisect` 在有序交易日列表上定位 `[start, end]` 区间，避免全量遍历。

### 6.3 L3 `MAX(date)` 重复查询

同一 `code` 在空洞检测和截止日检查中各查一次，应复用首次结果。

### 6.4 `missing_dividend` 恒为空

`check_L5_dividend()` 中 `result["missing_dividend"]` 初始化后从未填充，报告里恒为空数组。需确认是遗漏实现还是有意废弃。

---

## 待办 7：停牌/清算 ETF 完全未被识别——元数据滞后 + 项目无"停牌"概念，产生永久假缺口

> 记录日期：2026-12-16。涉及标的：`sh.512390`、`sh.512970`（该问题适用于一切"停牌/清算但 BaoStock 元数据未更新"的证券）。

### 前因（现象与排查链条）

1. 完整性检查 L3 报告把 `sh.512390` / `sh.512970` 列为日线缺口标的，但补洞脚本反复补、永远 0 rows、缺口永远补不上。
   - `sh.512390` 缺失起点 **2026-09-09**（补齐区间 09-09 ~ 12-15，三个复权口径全 0 rows）；
   - `sh.512970` 缺失起点 **2026-12-07**（补齐区间 12-07 ~ 12-15，同样全 0 rows）。
2. 第一层疑似原因曾是增量跳过（`kline_downloader.py` `_download_kline_batch` 中 `if last and last >= effective_end: continue`，日志中 `Downloading...` 与 `0 rows` 之间无 `[API_REQ]` = 根本没发请求）。
3. 用 `python scripts/fix_daily_only.py --force --code sh.512390` 绕开增量跳过后，这次日志**有 `[API_REQ]`**，BaoStock 对三个 adjustflag 全部返回 rows=0 —— 数据源确认无数据，排除下载端 bug。
4. WebSearch 核实上交所公告（铁证）：
   - `sh.512390` 平安MSCI中国A股低波动ETF：2026-09-07 停牌、09-08 最后运作日、**09-09 进入清算**、10-27 终止上市；
   - `sh.512970` 平安粤港澳大湾区发展主题ETF：2026-12-03 停牌、**12-07 进入清算**；
   - 库内缺失起点与清算开始日**精确吻合** → BaoStock 返回 0 行是正确行为（清算后无交易数据）。

### 根因（两层叠加）

1. **数据源元数据滞后**：BaoStock `query_stock_basic` 对这两只仍返回 `status=1`、`outDate` 为空（512390 摘牌一个多月后 status 仍未翻 0）。而全量下载每天用查询结果 `if_exists="replace"` 整表重建 `stock_basic`，源头不改，刷多少次元数据都纠正不回来。
2. **项目全链路没有"停牌"概念**（已逐码核实，无任何针对这两只的识别或标记）：
   - 下载名单 `config.yaml` `stocks.filter = "type in ('1','5') AND status='1'"` 只认 status → 停牌/清算标的**每天照旧进下载名单**；
   - K 线退市跳过逻辑依赖 `out_date`（`_download_kline_batch` 第 96-104 行），out_date 为空 → **不生效**；
   - 唯一"痕迹"`daily_probe_memo`（scope=`zero_new`，item_key=`表|code|adj`）只在**当日内**免重查，次日失效重新探测——它是配额备忘，不是停牌标记；
   - 日线 `tradestatus` 字段（0=停牌）虽随数据落库，但**没有任何逻辑消费它**做识别；
   - 完整性检查 L3 `_effective_end()` 仅对 `status=0` 用 out_date 截断期望值 → 这两只被当在市标的按交易日历把 expected 算到检查基准日，**恒产生永远补不上的假缺口**。

### 影响

- L3 假缺口（512390 自 09-09 起约 70 个交易日、512970 自 12-07 起约 6 个交易日）无法修复，拉低整体完整度、误导修复投入（本轮已实际踩坑：先怀疑检查脚本，再怀疑增量跳过，最终确认是数据源+元数据问题）。
- 下载端每趟对它们白耗请求（adj=3 每次发、返回 0 行；无因子 ETF 的 adj=1/2 已被 ETF 规则跳过，属既有机制）。
- 非孤例：市场任何"停牌→清算→摘牌"进程中 BaoStock 元数据未同步的证券都会复现同一模式。

### 修复建议（均未实施，动手前需确认方向）

1. **数据层根治（手动 patch）**：将确认清算标的在 `stock_basic` 置 `status='0'`、`out_date=库内最后数据日`（512390 为 2026-09-08、512970 为 2026-12-06，以 `MAX(date)` 实测为准）。⚠️ 每日元数据 replace 会冲掉 patch——需配套改造 `download_stock_basic()`（replace 改 upsert、或 replace 后重放本地覆盖表），否则只能接受每日重打。
2. **检查端兜底（推荐先做，改动小）**：L3 对"实际最后数据日远早于检查基准日（如连续 ≥20 个交易日无新增）且最近探测 rows=0"的标的，按停牌/清算处理：期望值截断到实际最后数据日，另列"疑似停牌/清算"清单，不计入缺口。
3. **修复端永久标记**：`--force` 整段重下仍 0 rows 的标的，写入"数据源确认无数据"标记（可仿 `adjust_factor` 的 `9999-01-01` 占位思路），下载/修复端见标记即跳过；设 TTL（如 30 天）到期重探，防止误杀复牌标的。
4. 日报/完整性摘要中单列"疑似停牌/清算标的"段落，便于人工对照交易所公告复核。

### 复核 SQL

```sql
-- ① 主数据仍被标"在市"（status=1、out_date 空即为命中）
SELECT code, code_name, type, status, ipo_date, out_date
FROM stock_basic WHERE code IN ('sh.512390','sh.512970');

-- ② 库内实际最后数据日（应与清算日前最近交易日吻合）
SELECT code, MAX(date) FROM all_stock_daily
WHERE code IN ('sh.512390','sh.512970') AND adjustflag=3 GROUP BY code;

-- ③ 当日空结果探测备忘（只是配额备忘，非停牌标记）
SELECT * FROM daily_probe_memo
WHERE item_key LIKE '%512390%' OR item_key LIKE '%51297%';
```

---

## 附：相关代码位置速查

| 事项 | 文件 | 关键位置 |
|---|---|---|
| ETF 财务下载跳过 | `src/downloaders/financial_downloader.py` | `exclude_etf_codes()`、`download_all_financial()` 入口 |
| 财务占位行写入（根因） | `src/downloaders/financial_downloader.py` | `_download_quarterly_data()` 中 `if not rows:` 分支 |
| 完整性检查股票过滤 | `scripts/check_data_integrity.py` | `_load_stock_basic()` |
| 财务覆盖率检查 | `scripts/check_data_integrity.py` | `check_L4_financial()` |
| 下载端证券范围 | `config.yaml` | `stocks.filter` |
| 证券类型定义 | `src/db_manager.py` | `_create_stock_basic()`（1 股票 / 2 指数 / 3 其它 / 4 可转债 / 5 ETF） |
| L2/L3 K线覆盖与空洞 | `scripts/check_data_integrity.py` | `_actual_periods()`、`_expected_periods()`、`check_L3_kline_gaps()` |
| L8 质量检查 | `scripts/check_data_integrity.py` | `check_L8_data_quality()` |
| L5 分红检查 | `scripts/check_data_integrity.py` | `check_L5_dividend()` |
| 退市/停牌跳过判定（依赖 out_date） | `src/downloaders/kline_downloader.py` | `_download_kline_batch()` 中 `stock_out` 分支 |
| 停牌/清算假缺口期望值截断 | `scripts/check_data_integrity.py` | L3 `_effective_end()`（仅 status=0 截断） |
| 当日空结果探测备忘（非停牌标记） | `src/downloaders/base.py` | `is_probed_today()` / `mark_probed()`（表 `daily_probe_memo`） |
| stock_basic 元数据整表重建（replace 冲掉本地 patch） | `src/downloaders/meta_downloader.py` | `download_stock_basic()` |
| 索引创建入口 | `src/db_manager.py` | `_create_all_stock_daily()` 等 `_create_*()`（仅 `IF NOT EXISTS` 创建，无 DROP） |
