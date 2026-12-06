# 退市证券数据清理设计文档

> 版本：v1.0　日期：2026-12-05
> 目标：根据 `stock_basic` 表中 `status = 0`（已退市/已停用）的证券，梳理并清理其在各数据表中的关联数据。

---

## 1. 背景与目标

### 1.1 背景

数据库 `data/baostock.db` 通过 BaoStock 采集了 A 股市场的多类数据。`stock_basic` 表是证券主数据表，其中 `status` 字段标识证券的存续状态：

| status | 含义 | 数量（当前库） |
|--------|------|----------------|
| `0` | 已退市 / 已停用 / 已到期 | **1214** |
| `1` | 正常上市 / 存续 | 7853 |

随着时间推移，大量证券已退市（股票退市、指数停编、可转债到期/摘牌）。这些证券的历史数据仍保留在各类数据表中，占据了不必要的存储空间，且对多数以"当前在市证券"为分析对象的场景没有价值。

### 1.2 目标

1. **梳理**：明确退市证券数据分布在哪些表、各有多少行、占比多少。
2. **设计**：给出安全、可回滚、可增量执行的清理方案与 SQL。
3. **配套**：备份策略、执行顺序、验证方式、风险与回滚。

### 1.3 关键口径约定

- **退市证券判定**：`stock_basic.status = 0`。
- **type 字段含义**（BaoStock `query_stock_basic` 返回的证券类型）：
  | type | 含义 | 退市数量 |
  |------|------|----------|
  | `1` | 股票 | 343 |
  | `2` | 指数 | 33 |
  | `4` | 可转债/债券 | 838 |
  | `5` | ETF | 0 |
- **关联键**：所有数据表通过 `code` 字段与 `stock_basic.code` 关联，`code` 格式为 `sh.xxxxxx` / `sz.xxxxxx`。

---

## 2. 数据分布梳理（实测）

对当前库全量扫描，退市证券（1214 只）的数据分布如下：

### 2.1 含退市证券数据的表（共 15 张）

| 表名 | 数据类别 | 总行数 | 退市证券行数 | 占比 |
|------|----------|--------|--------------|------|
| all_stock_daily | 个股日线 | 55,601,874 | 3,651,672 | 6.57% |
| all_stock_weekly | 个股周线 | 11,273,397 | 761,748 | 6.76% |
| all_stock_monthly | 个股月线 | 0 | 0 | — |
| profit_data | 利润表 | 264,663 | 14,639 | 5.53% |
| operation_data | 营运能力 | 260,632 | 14,639 | 5.62% |
| growth_data | 成长能力 | 244,345 | 14,187 | 5.81% |
| balance_data | 资产负债表 | 260,627 | 14,639 | 5.62% |
| cash_flow_data | 现金流量表 | 260,627 | 14,639 | 5.62% |
| dupont_data | 杜邦分析 | 208,913 | 12,769 | 6.11% |
| forecast_report | 业绩预告 | 91,913 | 7,960 | 8.66% |
| performance_express | 业绩快报 | 23,314 | 1,153 | 4.95% |
| dividend | 分红送配 | 111,620 | 6,761 | 6.06% |
| adjust_factor | 复权因子 | 3,475 | 215 | 6.19% |
| stock_industry | 行业分类 | 4,000 | 298 | 7.45% |
| stock_basic | 证券主数据 | 9,067 | 1,214 | 13.39% |

### 2.2 不含退市证券数据的表（无需处理，共 11 张）

| 表名 | 说明 |
|------|------|
| all_stock_5min/15min/30min/60min | 分钟线，当前为空 |
| all_stock | 当前为空 |
| index_daily/weekly/monthly | 指数 K 线，退市指数（type=2）不在指数 K 线下载范围内 |
| sz50_stocks / hs300_stocks / zz500_stocks | 指数成分股，退市证券不会出现在成分名单中 |
| 其余无 code 字段的表 | 宏观利率、货币供应、交易日历、请求计数等（不按证券维度存储） |

> **结论**：实际需要清理的表为 **15 张**（含 stock_basic 本身）。

### 2.3 关键观察

1. **退市数据主要集中在日线/周线**：合计约 441 万行，占退市证券总数据量的绝大部分。
2. **财务类 6 张表行数高度一致**（约 1.46 万行），因为财务数据按季度统一采集，退市股与在市股的采集范围一致。
3. **type=2（退市指数）**：虽 status=0，但其 `index_daily` 等指数 K 线表中数据为 0——因为指数 K 线下载走的是独立的指数代码清单，与 stock_basic 的 type=2 记录无直接关联。
4. **type=4（可转债）**：占退市证券的大头（838 只），主要影响日线/周线，以及少量分红、复权因子数据。

---

## 3. 清理方案设计

### 3.1 总体原则

1. **先备份、后删除**：所有待删数据先导出 CSV 备份，再执行 DELETE。
2. **可回滚**：备份文件 + 主数据快照，保证可恢复。
3. **增量、分批**：按表分批执行，每批独立提交，失败可重入。
4. **幂等**：删除 SQL 以 `code IN (退市清单)` 为条件，重复执行结果一致。
5. **不误删在市证券**：严格以 `stock_basic.status = 0` 的 code 清单为准，绝不使用 `status != 1` 之类反向条件。

### 3.2 删除清单的生成

```sql
-- 退市证券 code 清单（1214 只）
SELECT code FROM stock_basic WHERE status = 0;
```

### 3.3 删除顺序（按依赖关系）

推荐顺序：**先删明细数据表，最后删主数据表**，避免外键/引用悬空（本库无外键约束，但保留逻辑顺序更清晰）。

| 阶段 | 表 | 说明 |
|------|-----|------|
| 1 | all_stock_daily, all_stock_weekly, all_stock_monthly | K 线数据，体量最大 |
| 2 | profit_data, operation_data, growth_data, balance_data, cash_flow_data, dupont_data | 财务数据 |
| 3 | forecast_report, performance_express | 报告类 |
| 4 | dividend, adjust_factor | 分红/复权 |
| 5 | stock_industry | 行业分类 |
| 6 | stock_basic | 主数据（最后删） |

### 3.4 统一删除模板

```sql
-- 以退市 code 清单为条件（用临时表或 IN 子查询）
DELETE FROM <table>
WHERE code IN (SELECT code FROM stock_basic WHERE status = 0);
```

> **注意**：删除 `stock_basic` 自身前，务必先完成所有明细表删除，否则子查询 `SELECT code FROM stock_basic WHERE status=0` 会因主数据已被删而失效。建议将退市清单物化到临时表或脚本变量中，而非依赖运行时子查询。

### 3.5 推荐：清单物化方式

```sql
-- 方式 A：临时表（同一连接内）
CREATE TEMP TABLE delisted_codes AS
SELECT code FROM stock_basic WHERE status = 0;

DELETE FROM all_stock_daily  WHERE code IN (SELECT code FROM delisted_codes);
DELETE FROM all_stock_weekly WHERE code IN (SELECT code FROM delisted_codes);
-- ... 其余表同理 ...
DELETE FROM stock_basic WHERE code IN (SELECT code FROM delisted_codes);
```

### 3.6 备份策略

| 备份对象 | 格式 | 说明 |
|----------|------|------|
| 每张表退市证券数据 | CSV | 按表导出，含表头，与删除同步生成 |
| stock_basic 退市记录 | CSV | 主数据备份，含 code/名称/ipo/退市日期/type/status |
| 退市 code 清单 | txt/csv | 保留清单，便于核对与回滚 |

建议备份目录：`data/backup_delisted/`。

---

## 4. 空间收益预估

| 类别 | 待删行数 |
|------|----------|
| 个股日线 | 3,651,672 |
| 个股周线 | 761,748 |
| 财务类 6 表 | ~85,512 |
| 报告类 2 表 | 9,113 |
| 分红/复权 | 6,976 |
| 行业分类 | 298 |
| 主数据 | 1,214 |
| **合计** | **约 4,516,533 行** |

按日线/周线行均占用估算，删除后约可回收 **1.5~2 GB** 逻辑空间（实际物理回收需 VACUUM）。

---

## 5. 执行步骤（建议流程）

1. **生成退市清单**：`SELECT code FROM stock_basic WHERE status=0`，落盘保存。
2. **备份**：按第 3.6 节导出全部待删数据 CSV。
3. **执行删除**：按第 3.3 节顺序，逐表 DELETE 并逐表提交。
4. **验证**：每张表删除后 `COUNT(*)` 核对剩余退市数据应为 0。
5. **VACUUM**：全部删除完成后执行，回收物理空间（15GB 库耗时约 10~15 分钟）。
6. **记录**：更新项目日志，留存清单与备份路径。

---

## 6. 风险与注意事项

1. **不可逆**：DELETE 物理删除，务必先完成备份并核对行数。
2. **WAL 模式**：库为 WAL 模式，删除后空间不会立即释放，需 VACUUM；VACUUM 会锁库，应避开下载进程运行时段。
3. **指数数据边界**：type=2 退市指数在 `index_*` 表中本无数据，清理时无需处理 `index_*` 表，但应保留 type=2 在 stock_basic 中的记录删除（属主数据清理范畴）。
4. **成分股表**：`sz50/hs300/zz500_stocks` 中退市证券行数为 0，但设计上应预留——若未来指数成分历史回溯涉及退市股，需重新评估。
5. **下载进程冲突**：清理前确认无 `download_all.py` / `update_daily.py` 运行（当前下载进程可能正在写入 K 线表，DELETE 与写入并发会导致锁等待或数据不一致）。
6. **重新下载的副作用**：若后续重新运行全量下载，退市证券数据可能被再次采集。若需"永久清理"，应在下载层（`stocks.filter` 配置）同步排除 status=0，见第 7 节。

---

## 7. 后续建议（可选）

- **从源头排除**：当前 `config.yaml` 中 `stocks.filter = "type in ('1','5') AND status='1'"` 已默认只采集在市股票（type=1/5 且 status=1）。但历史存量数据仍含退市股，本清理正是为处理存量。
- **定期清理任务**：可考虑接入自动化，定期（如每月）识别新增退市证券并清理，避免再次积累。
- **归档而非删除**：若需保留审计，可将退市证券数据迁移到独立归档库（如 `delisted_archive.db`），而非直接删除。

---

## 附录 A：退市证券 type 分布

| type | 含义 | 数量 | 代码示例 |
|------|------|------|----------|
| 1 | 股票 | 343 | sh.600001 邯郸钢铁、sz.301139 |
| 2 | 指数 | 33 | sh.000817 中证兴证海西主题指数、sz.399110 农林牧渔指数 |
| 4 | 可转债/债券 | 838 | sh.100001 南化转债、sh.110001 邯钢转债 |

## 附录 B：待清理表清单速查

```text
[K线]     all_stock_daily / all_stock_weekly / all_stock_monthly
[财务]    profit_data / operation_data / growth_data /
          balance_data / cash_flow_data / dupont_data
[报告]    forecast_report / performance_express
[分红]    dividend / adjust_factor
[行业]    stock_industry
[主数据]  stock_basic
```
