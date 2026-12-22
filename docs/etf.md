# ETF 数据处理指南

本文汇总本项目中 ETF（证券类型 `type=5`，含场内基金/LOF/债券 ETF 等）的**特殊处理逻辑**、本次修复的问题根因，以及代码中所有涉及 ETF 的下载与数据完整性验证入口。供后续维护、排查与二次开发参考。

---

## 1. 核心结论（先看这里）

BaoStock 对 ETF 的 K 线复权支持**并不统一**，不能一概而论：

| ETF 类别 | 判定依据 | `adjustflag=1/2` 行为 | 本项目处理 |
|---|---|---|---|
| **有真实复权因子** | `adjust_factor` 表中存在 `divid_operate_date <> '9999-01-01'` 且因子非空的行 | 返回真正的后/前复权价，响应 `adjustflag` 字段为 `'1'/'2'` | 与股票一致，下载并校验 `adj=1/2/3` |
| **无真实复权因子** | 只有 `9999-01-01` 探测占位行，或完全没有因子行 | 请求 `adj=1/2` 仍返回**不复权价**，响应字段恒为 `'3'` | **跳过 `adj=1/2`**，只下载/校验 `adj=3` |

典型样本（实测）：
- `sh.510050`（上证 50ETF）：有真实因子 → 三种复权价不同，正常下载。
- `sh.510010`：只有 `9999-01-01` 占位 → 三种请求价格完全相同，字段恒为 `'3'`。
- `sh.551900`（债券 ETF）：按占位规则属"无因子"，但发现其 `adj=1` 价格**确实与 `adj=3` 不同**（`102.1503735` vs `101.15`）。这是清理脚本用"价格逐字段一致"作为安全条件、从而保留该行的原因（见 §7）。

**一句话口径**：只有有真实复权因子的 ETF 才支持 `adj=1/2`；无因子 ETF 的有效序列只有 `adj=3`。下载端、完整性检查端、容量估算端必须用同一口径。

---

## 2. 问题根因（本次修复）

### 2.1 现象

用户发现 `sh.510010` 反复下载多次，但 `all_stock_daily` 中始终没有 `adjustflag=1` 的数据。

### 2.2 根因链条

1. 日志显示 `sh.510010` 的 `adj=1/2/3` 都被反复请求过（每次 `rows=4126`）。
2. BaoStock 对这只无因子 ETF，无论请求哪种 `adjustflag`，返回的价格都是不复权价，且响应字段 `adjustflag` 恒为 `'3'`。
3. 落库时用的是**接口返回的 `adjustflag` 字段**（而非请求参数），表主键为 `(code, date, adjustflag)`。
4. 因此三次请求最终都 REPLACE 到同一组主键 `(sh.510010, date, 3)`，**永远写不出 `adj=1/2`**。
5. 副作用：`get_last_downloaded(..., adjustflag=1)` 永远返回 `None`，导致每趟都把 2009-12-15 至今全量重拉，白白消耗配额。

### 2.3 历史脏数据（本次已清理）

上述 bug 在周线/月线表遗留了大量"标签造假"数据——`adjustflag` 写成 `1/2`，但价格与 `adj=3` 逐字段完全相同：

| 表 | 清理行数 |
|---|---:|
| `all_stock_daily` | 1 |
| `all_stock_weekly` | 5,594 |
| `all_stock_monthly` | 139,018 |
| **合计** | **144,613** |

清理详情见 §7。

---

## 3. 统一判定工具：`src/utils/adjust.py`

所有 ETF 判定集中在此模块，避免各处口径漂移。

- `REAL_FACTOR_CONDITION`：真实复权因子的 SQL 条件——`divid_operate_date <> '9999-01-01'` 且 `fore_adjust_factor / back_adjust_factor / adjust_factor` 至少一个非空。
- `get_etf_codes(conn, codes=None)`：返回 ETF（`CAST(type AS INTEGER)=5`）代码集合。
- `get_etf_with_factor_codes(conn, codes=None)`：返回有真实复权因子、支持 `adj=1/2` 的 ETF 集合。
- `get_etf_without_factor_codes(conn, codes=None)`：返回无真实因子的 ETF 集合（`ETF - 有因子 ETF`）。

> 说明：`type` 列在库中既有 TEXT `'5'`（pandas 首建）又有 INTEGER `5`，统一用 `CAST(type AS INTEGER)=5` 兼容。`get_etf_with_factor_codes` 在旧库缺 `adjust_factor` 表时按"无因子"处理（捕获 `OperationalError`）。

`BaseDownloader`（`src/downloaders/base.py`）对这三个函数做了薄封装：`get_etf_codes()` / `get_etf_without_factor_codes()`，供下载器调用。

---

## 4. 下载层逻辑

### 4.1 K 线下载：`src/downloaders/kline_downloader.py`

- `download_daily_kline` / `download_weekly_kline` / `download_monthly_kline`：
  - 开始时调用 `self.get_etf_without_factor_codes(codes)` 得到无因子 ETF 集合 `unadjustable`，并打日志。
  - 把它作为参数 `unadjustable_etf_codes` 传给 `_download_kline_batch`。
- `_download_kline_batch`（核心跳过逻辑，约 56-65 行）：
  ```python
  if adjustflag != 3 and code in (unadjustable_etf_codes or ()):
      self._checkpoint_data = {... "last_code": code}
      continue
  ```
  - 对无因子 ETF，`adj=1/2` 直接跳过，**不发请求**。
  - 同时推进 `_checkpoint_data`，避免每趟从该 code 重扫（否则断点续传会卡在无因子 ETF 之前）。
  - `adj=3` 不受影响，照常下载。
- 分钟线：`download_minute_kline` 只用 `adj=3`（BaoStock 分钟数据本身不支持复权），不走 ETF 特判。
- 配置来源：`get_kline_adjustflags(freq)`（`src/config_loader.py`）默认 daily/weekly/monthly = `[1,2,3]`，minute = `[3]`。ETF 的跳过是在此基础上的客户端过滤，不改配置。

### 4.2 财务与报告下载：排除 ETF

ETF 没有季频财报（杜邦/现金流/偿债/盈利/营运/成长能力）以及业绩快报/业绩预告，查询只会浪费配额并产生空结果。

- `BaseDownloader.exclude_etf_codes(codes, reason="")`（base.py:689）：剔除 `type=5` 的代码。
- `FinancialDownloader.exclude_etf_codes`（financial_downloader.py:37）：覆写并传入专用 reason，在下载入口（约 355 行）调用。
- `ReportDownloader`（report_downloader.py:135）：业绩快报/预告下载前调用同一方法。

### 4.3 复权因子下载与占位：`src/downloaders/dividend_downloader.py`

- `download_adjust_factor`：按 `_find_stale_adjust_factor`（临时表 + LEFT JOIN）挑选需刷新代码。
- `_mark_adjust_checked(code)`：对**查询后确认无因子**的代码，写入 `('9999-01-01', NULL, NULL, NULL)` 占位行，避免同日重复查询。
- 占位行不是垃圾，是"今日已探测且无结果"的标记；`REAL_FACTOR_CONDITION` 会排除它。
- 若某 code 后续查到真实因子，先 `save_df` 落库，再 `DELETE ... WHERE divid_operate_date='9999-01-01'` 删除占位（约 290-294 行）。
- 分红表 `dividend` 同样用 `9999-01-01` 作空结果占位（约 84、100 行），完整性检查 L5 会排除该日期。

---

## 5. 数据完整性验证逻辑

### 5.1 检查器：`scripts/check_data_integrity.py`

`DataIntegrityChecker` 分两层代码集合：

- `self.stocks`（type=1 + type=5）：K 线覆盖率检查范围，**ETF 纳入**。
- `self.equity_codes`（仅 type=1）：L1 基础统计与 L4 财报检查范围，**ETF 排除**。

关键方法：

- `_load_stock_basic`（约 86-121 行）：加载 `type IN (1,5)` 到 `stocks`；同时把 ETF 记入 `etf_codes`，并用 `get_etf_with_factor_codes` 填充 `etf_with_factor_codes`。
- `_expected_adjustflags(code, freq)`（约 264-278 行）：核心兼容点——
  ```python
  if stock["type"] == 5 and code not in self.etf_with_factor_codes:
      return [flag for flag in flags if flag == 3]
  return flags
  ```
  即无因子 ETF 只期望 `adj=3`，不把 `adj=1/2` 缺失误报为数据空洞。
- `_check_coverage`：按 `_expected_adjustflags` 返回的复权类型逐项统计，无因子 ETF 只进 `adjustflag_3`。
- `check_L4_financial`（约 510 行）：ETF 无季频财报，不参与。
- `check_L5_dividend`（约 576 行）：
  - 统计 `adjust_factor_count` 与 `placeholder_adjust_factor_count`（`9999-01-01` 行数）。
  - `etf_without_adjust_factor = len(etf_codes - etf_with_factor_codes)`。
  - 校验"分红事件是否有对应复权因子"时排除 `9999-01-01` 占位。
- 报告输出：摘要与 L1/L2/L5 段落都打印 ETF 数量及有真实因子的数量；K 线覆盖段落注明"无真实复权因子的 ETF 仅 `adjustflag_3` 校验"。

### 5.2 容量与请求估算

- `scripts/estimate_data_volume.py`：
  - `load_stock_info` 加载 type=1 + type=5。
  - `_adjustflags_for(stock, etf_with_factor_codes)`：无因子 ETF 只算 1 种复权，其余 3 种。
  - K 线/分红估算纳入 ETF；财报类仍只算普通股票。
- `scripts/daily_report.py`：
  - `get_precise_estimates` / `get_api_request_estimates` 加载 type=1 + type=5，用 `get_etf_with_factor_codes` 调整 K 线请求数（无因子 ETF 每种频率只算 1 次请求）。
  - 业绩快报/预告估算仍排除 ETF；复权因子校验时排除 `9999-01-01`。

---

## 6. 辅助脚本

### 6.1 `scripts/backfill_etf_adjust_factor.py`

一次性补拉 ETF 复权因子（历史因增量路径用"最近交易日+1"作起点导致因子从未拉全）。用全量起点 `2007-01-01` 对所有在市 ETF 调用 `download_adjust_factor`。复核覆盖率时**排除 `9999-01-01` 占位**，只统计真实因子。

### 6.2 `scripts/clean_fake_etf_adjustflags.py`（本次新增）

清理历史遗留的假复权数据。

- **删除条件**（必须同时满足）：
  1. `code` 属于 ETF（type=5）且无真实复权因子；
  2. `adjustflag IN (1,2)`；
  3. 同 `code + date` 存在 `adjustflag=3` 行，且 `open/high/low/close`（日线另加 `preclose`）逐字段完全一致。
- 第 3 条保证价格确实不同的行（如 `sh.551900` 的 `adj=1`）被保留，不误删。
- 实现要点：先把候选行与 `adj=3` 参考行拉到内存比对，再批量删除——避免在千万级表上做多表自连接（曾因全表扫描被 OOM/超时中断）。
- 参数：`--dry-run`（只统计）、`--yes`（确认执行）、`--no-backup`、`--no-vacuum`、`--db`、`--backup`。
- 默认流程：备份 `<db>.bak` → 备份库 → 删除 → VACUUM。

**VACUUM 注意事项**（已内置到脚本）：SQLite VACUUM 需约等于库大小的临时空间，默认写系统 TEMP（C 盘）常空间不足，报 `database or disk is full`。脚本改为：
```python
conn.execute("PRAGMA journal_mode = DELETE")               # 先退出 WAL
conn.execute(f"PRAGMA temp_store_directory = '{tmp}'")     # tmp 指向数据库所在盘
conn.execute("VACUUM")
conn.execute("PRAGMA journal_mode = WAL")                  # 恢复原模式
```

---

## 7. 本次清理记录（2026-12-11）

- 用清理前完整备份 `data/baostock.db.bak`（15GB）做交叉验证，确认无误删。
- 删除 144,613 行，三表行数变化与预期精确吻合：
  - 日线 `55,672,776 → 55,672,775`（-1）
  - 周线 `11,278,257 → 11,272,663`（-5,594）
  - 月线 `2,720,829 → 2,581,811`（-139,018）
- 验证结果：
  - `adj=3` 三表行数差异均为 0（不复权数据未动）；
  - 被删行中"非 adj=1/2 / 非 ETF / 有真实因子"= 0，与 `adj=3` 价格不一致 = 0；
  - 当前库新增行 = 0；
  - `sh.551900` 的 `adj=1` 保留行在备份库与当前库完全一致。
- VACUUM 后数据库 `15063.5 MB → 14949.1 MB`，journal 模式恢复为 WAL。
- 备份 `baostock.db.bak` 用户选择**保留**，可作回滚点（data/ 目录合计约 30GB）。

---

## 8. 测试覆盖

- `tests/test_etf_adjustflag.py`（本次新增）：
  - `test_etf_factor_helpers`：三个判定函数的分类正确。
  - `test_batch_skips_adjust_1_2_for_unadjustable_etf`：无因子 ETF 不发起 `adj=1` 请求，有因子 ETF 仍下载，checkpoint 正确推进。
  - `test_batch_adjust_3_keeps_unadjustable_etf`：`adj=3` 时无因子 ETF 照常下载。
  - `test_integrity_checker_expects_only_adj3_for_unadjustable_etf`：完整性检查中无因子 ETF 只期望 `adj=3`，不进低覆盖列表。
- `tests/test_kline_adjustflags.py`：适配新增的 `unadjustable_etf_codes` 参数。
- 全套测试：**347 passed**。

---

## 9. 维护注意事项（踩坑清单）

1. **不要用 `adjustflag` 请求参数直接覆盖落库字段**（除非确认接口支持）。无因子 ETF 请求 `adj=1` 返回的是 `'3'`，按返回值落库才正确；跳过才是根治。
2. **跳过时必须推进 checkpoint**，否则断点续传每趟都卡在无因子 ETF 前，退化为全量重拉。
3. **判定口径要三端一致**：下载（`kline_downloader`）、完整性检查（`check_data_integrity`）、估算（`estimate_data_volume` / `daily_report`）都调用 `src/utils/adjust.py`，新增逻辑请勿另写一套。
4. **`9999-01-01` 是占位不是真实因子**：任何"是否有复权因子"的判断都要排除它；但不要随意删除占位行，它是"今日已探测"的标记。
5. **ETF 无财报/业绩数据**：财务、杜邦、业绩快报/预告下载与 L1/L4 检查都要排除 `type=5`。
6. **不要对所有 ETF 一刀切跳过复权**：`sh.510050` 等有真实因子的 ETF 必须保留 `adj=1/2`。
7. **清理大表用内存比对 + 批量删除**，避免千万级表自连接导致 OOM/超时。
8. **VACUUM 前把临时目录切到数据盘**，并在结束后恢复 WAL 模式。

---

## 10. `query_all_stock` 对 ETF 交易状态的返回（2026-12-22 实测）

### 10.1 接口口径

官方文档：<https://www.baostock.com/mainContent?file=pythonAPI.md#query_all_stock>（项目本地副本 `docs/pythonAPI.md` §10.2）。

- 签名：`bs.query_all_stock(day=None)`，**唯一参数是交易日期**（`YYYY-MM-DD`，为空取当天），没有按 `code` 过滤的入口。
- 返回字段：`code`、`tradeStatus`（`1` 正常交易 / `0` 停牌）、`code_name`；覆盖该交易日的 A 股、指数与 ETF。
- 与日 K 线同时更新（闭市后）；非交易日或当日日 K 未更新时返回空集，`error_code` 仍为 `'0'`。

### 10.2 验证方法与抽样结果

验证脚本：`scripts/probe_query_all_stock_etf.py`（原始响应 `data/query_all_stock_etf_probe.json`，可读报告 `data/query_all_stock_etf_probe.md`）。从 `stock_basic WHERE type='5'`（1752 只）以 `seed=20261222` 随机抽 3 只，分别用其 `ipo_date` 调用接口，再按 `code` 在结果集中匹配：

| 抽样 ETF | day | error_code / msg | 响应行数（ETF 类 `sh.51*/sz.15*`） | 命中行 |
|---|---|---|---|---|
| `sz.158061` 天弘创业板算力基础设施ETF | 2026-09-16 | 0 / success | 7394（1179） | `['sz.158061', '1', '天弘创业板算力基础设施ETF']` |
| `sh.516750` 富国中证全指建筑材料ETF | 2021-11-05 | 0 / success | 5660（559） | `['sh.516750', '1', '富国中证全指建筑材料ETF']` |
| `sh.513050` 易方达中证海外中国互联网50(QDII-ETF) | 2017-01-18 | 0 / success | 3791（148） | `['sh.513050', '1', '易方达中证海外中国互联网50(QDII-ETF)']` |

公共响应结构：`fields=['code','tradeStatus','code_name']`、`per_page_count=2000`、`cur_page_num` 依次为 4/3/2（通过 `rs.next()` 自动翻页拉全）、`response_day` 回显请求日期。统一查询 `day=2026-12-15`（库内最新日线日）时三只 ETF 同样全部命中且 `tradeStatus=1`。

### 10.3 停牌 ETF 的 `tradeStatus=0` 实证

结合 TODO 7 中清算停牌标的交叉验证：`day=2026-09-08`（`sh.512390` 停牌日）返回 7380 行、其中 10 条 `tradeStatus=0`，明确包含：

```text
['sh.512390', '0', '平安MSCI中国A股低波动ETF']
['sh.512970', '1', '平安粤港澳大湾区发展主题ETF']
```

**结论：`query_all_stock` 同样返回 ETF 的 `tradeStatus`（含停牌 `0`），可直接用于 ETF 的交易状态识别，但必须按交易日全量拉取后按 `code` 匹配，不能按代码直接查询。**

### 10.4 使用边界与踩坑

1. 空结果 ≠ 无 ETF：非交易日 / 日 K 未更新时 `row_count=0` 但 `error_code='0'`，需先核对 `row_count`。
2. 服务端偶发中途断连：2026-12-15 一次调用中途打印 `timed out / 接收数据异常` 且恰停在 6000 行，疑似截断；拉取全市场清单后应校验行数/完整性，不可把恰好整千的行数当全量。
3. 不要把 ETF 代码当 `day` 传入：baostock 内置 `socketutil.send_msg()` 的 `recv()` 无超时，非法请求会导致无限阻塞。脚本通过对 `context.default_socket` 设置 `settimeout()` + 超时重登规避；此时返回 `10002007 网络接收错误` 是本地超时，并非服务端对非法日期的明确错误码。
4. 清算/摘牌 ETF 在清单中是消失还是保留 `tradeStatus=0`，取决于 BaoStock 当日名单；目前 `stock_basic` 的 `status` 存在滞后（见 TODO 7），不能拿 `stock_basic.status` 与 `query_all_stock.tradeStatus` 混用。

复跑命令（项目根目录）：

```bash
C:/Users/czy20/miniconda3/envs/py3.11/python.exe scripts/probe_query_all_stock_etf.py --count 3 --seed 20261222
```
