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

## 附：相关代码位置速查

| 事项 | 文件 | 关键位置 |
|---|---|---|
| ETF 财务下载跳过 | `src/downloaders/financial_downloader.py` | `exclude_etf_codes()`、`download_all_financial()` 入口 |
| 财务占位行写入（根因） | `src/downloaders/financial_downloader.py` | `_download_quarterly_data()` 中 `if not rows:` 分支 |
| 完整性检查股票过滤 | `scripts/check_data_integrity.py` | `_load_stock_basic()` |
| 财务覆盖率检查 | `scripts/check_data_integrity.py` | `check_L4_financial()` |
| 下载端证券范围 | `config.yaml` | `stocks.filter` |
| 证券类型定义 | `src/db_manager.py` | `_create_stock_basic()`（1 股票 / 2 指数 / 3 其它 / 4 可转债 / 5 ETF） |
