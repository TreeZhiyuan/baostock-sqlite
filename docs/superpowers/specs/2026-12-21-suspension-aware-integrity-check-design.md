# 停牌感知的数据完整度精准排查重构设计

> 对应：`TODO.md`【待办 7：停牌/清算标的完全未被识别，产生永久假缺口】
> 涉及接口：BaoStock `query_all_stock()`（证券代码查询）
> 日期：2026-12-21（修订：2026-12-24）
> 状态：待评审（仅设计，未实施）

---

## 修订记录

| 日期 | 变更 |
|---|---|
| 2026-12-21 | 初版：两张新表 + 双信号识别 |
| 2026-12-24 | **确认 `query_all_stock` 对 type=1（股票）与 type=5（ETF）均返回停牌状态**。据此取消 ETF 特殊降级分支，统一 type=1/5 的停牌识别主路径；`presence_tracked_types` 固定为 `[1, 5]`；`stock_trade_state` 增加 `type` 列。 |

---

## 0. 结论先行

1. **不要直接改 `stock_basic` 打补丁**：`MetaDownloader.download_stock_basic()` 每天整表 `replace`（`meta_downloader.py:39`），任何写进 `stock_basic` 的 `status=0` / `out_date` 都会被次日重建冲掉；且把"疑似停牌/清算"混同于交易所退市，会污染主数据语义。
2. **新增两张持久化小表**，独立于元数据重建：
   - `all_stock_snapshot`：`query_all_stock(day=D)` 的**有效性台账**，回答"某天全市场名单是否可信"。
   - `stock_trade_state`：标的处于 `SUSPENDED` / `NO_DATA` / `TERMINATED` 的**状态结论**，回答"某标的从哪天起不该再被期望有数据"。
   - 复用已存在的 `all_stock`（逐日名单明细），**不改其结构**，只补写入路径。
3. **两条互补识别信号**（type=1 与 type=5 完全一致，无 ETF 特殊分支）：
   - **信号 A（盘中快照，主信号）**：每个已完成交易日调用一次 `query_all_stock(day=D)`，落库 `all_stock` + `all_stock_snapshot`。名单内 `tradeStatus` 直接区分"正常交易(1)/停牌(0)"，名单缺席用于标记"清算/摘牌/数据源不再覆盖"候选。每天 1 次请求。
   - **信号 B（零行探测，交叉确认）**：对"名单缺席延伸到尾部"的候选，向 BaoStock 强制查询 `[最后数据日+1, 已完成交易日]`，所有应查 `adjustflag` 均返回 0 行且 `error_code='0'`，才认定"数据源确认无数据"。按标的最多 3 次请求。
4. **检查端（L2/L3）**：以"有效快照覆盖日 + 状态表截断"计算预期集合，尾部假缺口被排除并单独成节列出；保留安全不变量——库内出现晚于 `data_end_date` 的真实数据、或快照显示标的恢复 `tradeStatus=1`，状态立即失效，绝不掩盖真实缺口。
5. **补洞端（fix_data_gaps + KlineDownloader）**：不再对状态有效标的的尾部空窗反复请求；历史中间空洞照常补。
6. **为什么不做"按缺口实时反查 query_all_stock"**（见 §7）：接口只按 `day` 返回全市场名单、无停牌历史、无法区分停牌/清算、逐缺口反查会配额爆炸。正确做法是"先铺底（快照落库），再离线对账，跨日累积成状态"。

---

## 1. 现状问题（为什么需要重构）

### 1.1 当前链路与根因

```
stock_basic.status 仍是 1（元数据滞后，每天 replace 冲不掉）
        │
        ├─ 下载名单 config.yaml stocks.filter = "type in ('1','5') AND status='1'"
        │      → 停牌/清算标的每天照旧进名单、白耗请求（adj=3 每次返回 0 行）
        │
        ├─ KlineDownloader._download_kline_batch 退市跳过依赖 out_date
        │      → out_date 为空 → 不生效
        │
        ├─ 完整性检查 DataIntegrityChecker._effective_end() 仅对 status=0 截断
        │      → 在市标的把 expected 算到 expected_cutoff，恒产生假缺口
        │
        └─ daily_probe_memo（scope='zero_new'）仅当日内有效，是配额备忘，不是状态
```

### 1.2 两类误判（type=1 与 type=5 同样适用）

| 场景 | 现状 | 应如何 |
|---|---|---|
| **正常停牌（有 K 线行）** | 停牌日被当缺行（其实 `all_stock_daily` 有 `tradestatus=0`、`volume/amount=NULL` 的行） | 算"有数据"，不算缺口 |
| **清算/摘牌但元数据未同步（尾部空窗）** | 被当在市标的算到 `expected_cutoff`，永久假缺口 | 截断到 `data_end_date`，单独列"疑似停牌/清算" |

> 实测：`all_stock_daily` 中 `tradestatus=0` 的行约 **175 万+ 条**，当前检查逻辑**零消费**。`sh.512390` 日线停在 2026-09-08、`stock_basic.status` 仍为 1。
>
> 本设计针对的停牌/清算识别对 **type=1 与 type=5 无区别**——`query_all_stock` 对二者均返回 `tradeStatus`，识别路径完全统一。

### 1.3 设计目标与验收

| 目标 | 验收标准 |
|---|---|
| 不再产生尾部假缺口 | `sh.512390` / `sh.512970` 及同类标的（含 ETF）不进入 L3 真实缺口，完整度不被拉低；另列"停牌/无数据/清算"清单可审计 |
| 不掩盖真实缺口 | 历史中间空洞（≤ 最后有效数据日）仍被 L2/L3 检出并可补；标的恢复交易或库内出现新数据，状态自动失效 |
| 停止无谓请求 | 状态有效标的尾部不再每天被下载/补洞反复请求；到期自动重探，可恢复 |
| 不破坏现有链路 | `stock_basic` 原样；仅新增表与状态消费点；报告字段向后兼容（新增字段） |
| 配额可控 | 快照 1 请求/交易日；探测按候选 × 应查复权口径 ≤ 3 请求；支持单趟探测上限 |
| 类型无差别 | type=1 与 type=5 的停牌/清算识别走同一套代码路径，不出现 ETF 单独降级分支 |

---

## 2. 数据模型（两张新表 + 一张复用表）

### 2.1 复用 `all_stock`（已存在，不改结构）

```sql
-- 已存在：src/db_manager.py::_create_all_stock()
-- code, trade_status, code_name, day, update_time, PRIMARY KEY(code, day)
-- 已有 idx_all_stock_day(day)
```

写入**禁止** `save_df(..., if_exists="replace")`（`to_sql(replace)` 会重建整表、冲掉历史日）。按日事务写入（§3.2）。

### 2.2 新增 `all_stock_snapshot`（快照有效性台账）

```sql
CREATE TABLE IF NOT EXISTS all_stock_snapshot (
    day             TEXT PRIMARY KEY,   -- query_all_stock(day=D) 的 D
    fetched_at      TEXT NOT NULL,      -- 拉取时间 YYYY-MM-DD HH:MM:SS
    row_count       INTEGER NOT NULL,   -- 总行数
    normal_count    INTEGER NOT NULL,   -- tradeStatus=1 行数
    suspended_count INTEGER NOT NULL,   -- tradeStatus=0 行数
    is_valid        INTEGER NOT NULL,   -- 1 完整有效；0 无效（不参与任何推断）
    error_msg       TEXT                -- 无效原因（空集/行数不足/基准缺失/非交易日等）
);
```

- 只有 `is_valid=1` 的 `day` 才被检查端视为"快照覆盖日"；`all_stock` 里历史遗留行（如冒烟测试写入的单日）因无有效台账不生效。
- **有效性判定**（全部满足才 `is_valid=1`）：
  1. `D` 在 `trade_dates` 中 `is_trading_day=1`，且 `D <= 已完成的最近交易日`；
  2. 接口 `error_code == "0"`；
  3. `row_count >= snapshot_min_rows`（预检后定为约 3000，按全市场数量 ~60% 留余量）；
  4. 基准代码全部在结果中（预检后配置，如 `sh.000001`、`sz.000001`，以实际覆盖为准）；
  5. 与上一有效快照行数比 `>= snapshot_min_ratio`（默认 0.8，防半页/截断）。
- 无效时只记 `is_valid=0` 和原因，**不改动任何状态**，下次运行重试拉取。

### 2.3 新增 `stock_trade_state`（核心状态表）

```sql
CREATE TABLE IF NOT EXISTS stock_trade_state (
    code              TEXT PRIMARY KEY,  -- 证券代码
    type              INTEGER NOT NULL,  -- 1 股票 / 5 ETF（状态创建时从 stock_basic 快照，防元数据滞后）
    state             TEXT NOT NULL,     -- SUSPENDED / NO_DATA / TERMINATED
    data_end_date     TEXT NOT NULL,     -- 最后有效数据日；此日之后不再算预期
    first_missing_day TEXT,              -- 首个连续缺席的可信快照日
    last_evidence_day TEXT,              -- 最近一次证据日
    confirmations     INTEGER NOT NULL DEFAULT 0,  -- 确认次数（跨日计数）
    next_probe_date   TEXT,              -- TTL 重探日期；NULL 表示不重探
    source            TEXT NOT NULL,     -- snapshot / probe / manual
    updated_at        TEXT NOT NULL,
    note              TEXT
);
```

> `type` 列在状态创建时从 `stock_basic` 固化，避免日后 `stock_basic` 整表重建/元数据滞后导致无法回查标的是股票还是 ETF。复权口径（`_expected_adjustflags`）与 TTL 均依赖 `type`。

状态语义（type=1 与 type=5 判定逻辑一致）：

| state | 含义 | 判定信号 |
|---|---|---|
| `SUSPENDED` | 临时停牌（预期会复牌） | 有效快照内 `tradeStatus=0` 连续 N 日 |
| `NO_DATA` | 数据源确认无数据（原因未明） | 名单缺席 + 零行探测全部 0 行 |
| `TERMINATED` | 清算/摘牌 | 名单缺席多日 + 零行探测 + （可选）人工确认 |

> `SUSPENDED` 与 `NO_DATA` / `TERMINATED` 的区别在于**是否允许自动重探**：停牌标的应设较短 TTL 频繁重探，清算/无数据标的 TTL 较长或需人工确认。

---

## 3. 数据流与写入路径

### 3.1 数据流总览

```
每个已完成交易日 D（update_daily / download_all）
        │
        ▼
① query_all_stock(day=D) —— 1 次请求（覆盖 type=1 + type=5）
        │ 校验有效后事务写入
        ├─ all_stock（逐日名单明细，含 tradeStatus）
        └─ all_stock_snapshot（快照元信息）
        │
        ▼
② StockStateDetector（有配额、可探测）
        - 快照即时迁移（tradeStatus=1 复牌清状态）
        - 候选集合：连续缺席 / 停牌 / 状态到期 / 补洞候选
        - query_history_k_data_plus 强制零行探测（全应查 flag，交叉确认）
        - 确认后写 stock_trade_state（含 type 与 TTL）
        │
        ├──────────────┬──────────────┐
        ▼              ▼              ▼
③ 下载端过滤/守卫   ④ 完整性检查 L2/L3  ⑤ 补洞 fix_data_gaps
  - 代码清单剔除     - 预期集合按状态截断  - 尾部无期望不再补
  - Kline 截断到     - 有效快照覆盖日     - 历史空洞照常补
    data_end_date     按名单对照         - 全零累计确认后写状态
                    - 真实缺口照常报
                    - 单独输出清单
```

### 3.2 快照写入（新增 `AllStockDownloader`）

建议新建 `src/downloaders/all_stock_downloader.py`，继承 `BaseDownloader`，复用 `_api_call`（自动计配额、限流、黑名单熔断）：

```python
class AllStockDownloader(BaseDownloader):
    def download_all_stock(self, day: str) -> bool:
        rs = self._api_call(bs.query_all_stock, day)   # 自动计配额
        if rs.error_code != "0":
            self._write_invalid_snapshot(day, f"error_code={rs.error_code}")
            return False
        rows = self.fetch_all_rows(rs)   # rs.fields = ["code","tradeStatus","code_name"]
        # 有效性校验（§2.2 五条）
        ...
        if not valid:
            self._write_invalid_snapshot(day, reason)
            return False
        # 事务写入（禁止 replace）
        self.conn.execute("BEGIN IMMEDIATE")
        self.conn.execute("DELETE FROM all_stock WHERE day = ?", (day,))
        for code, ts, name in rows:
            self.conn.execute(
                "INSERT OR REPLACE INTO all_stock(code, trade_status, code_name, day, update_time) "
                "VALUES (?,?,?,?,?)", (code, ts, name, day, now))
        self.conn.execute("INSERT OR REPLACE INTO all_stock_snapshot(...) VALUES(...)")
        self.conn.commit()
        return True
```

> 快照名单**天然覆盖 type=1 与 type=5**，写入无需按类型过滤；`tradeStatus` 原样落库。

### 3.3 状态探测（新增 `StockStateDetector`）

建议 `src/utils/trade_state.py`，供下载/检查/补洞三方复用：

- **快照即时迁移**：某标的当日出现在有效快照且 `tradeStatus=1` → 若它在 `stock_trade_state` 中，立即删除该状态（复牌）。
- **候选集合**（type=1/5 同路径）：
  - 连续 N 个有效快照日**缺席名单**（→ 候选 `NO_DATA`/`TERMINATED`）；
  - 有效快照内 `tradeStatus=0` 连续 N 日（→ 候选 `SUSPENDED`）；
  - `next_probe_date` 到期的既有状态；
  - `fix_data_gaps` 补洞后仍 0 行的标的。
- **零行探测（交叉确认）**：对"缺席"候选，用 `query_history_k_data_plus` 强制查询 `[data_end_date+1, D]`，应查的所有 `adjustflag`（普通股票 1/2/3，无因子 ETF 仅 3）都 0 行且 `error_code='0'`，才确认"数据源无数据"。每次确认 `confirmations += 1`。**停牌候选（名单内有 `tradeStatus=0`）不需要零行探测**——名单已给出状态。
- **阈值**：`confirmations >= min_confirmations`（默认 2，跨 2 个交易日）才正式置状态；未达标只记 `next_probe_date`。
- **TTL**：`SUSPENDED` 短 TTL（默认 5 交易日）、`NO_DATA`/`TERMINATED` 长 TTL（默认 30 自然日）到期重探，防止误杀复牌标的。
- **type 固化**：写状态时从 `stock_basic` 取 `type` 存入 `stock_trade_state.type`，供复权口径与 TTL 判断。

---

## 4. 完整度检查端改造（`check_data_integrity.py`）

### 4.1 加载快照与状态

在 `__init__` / 新方法中加载：

```python
self.valid_snapshot_days = {
    r[0] for r in conn.execute(
        "SELECT day FROM all_stock_snapshot WHERE is_valid=1")
}
self.trade_states = {
    r[0]: {"state": r[1], "data_end_date": r[2], "type": r[3]}
    for r in conn.execute(
        "SELECT code, state, data_end_date, type FROM stock_trade_state")
}
```

### 4.2 `_effective_end()` 叠加状态截断

```python
def _effective_end(self, stock) -> str:
    code = stock["code"]
    base_end = self.expected_cutoff  # status=0 已在上游剔除
    st = self.trade_states.get(code)
    if st and st["data_end_date"] < base_end:
        return st["data_end_date"]
    return base_end
```

### 4.3 停牌"有行"与"无行"的区分（type=1/5 一致）

对 `[effective_start, effective_end]` 内每个交易日 `d`，判定该日"是否应期望有 K 线行"：

| 情况 | 判定 |
|---|---|
| `d` 不是有效快照覆盖日 | 沿用 `trade_dates` 口径（期望有行） |
| `d` 是有效快照日，`tradeStatus=1` 在名单中 | 期望有行（正常交易） |
| `d` 是有效快照日，`tradeStatus=0` 在名单中 | 期望有行（停牌也有 `tradestatus=0` 的行，见 §8 P4 预检确认） |
| `d` 是有效快照日，代码缺席名单 | **不期望有行**（候选"无数据/清算"，需零行探测确认） |

> 关键：**停牌（`tradeStatus=0`）≠ 缺行**。BaoStock 对停牌日仍返回 `tradestatus=0` 的行（`volume/amount=NULL`），所以"名单里有、状态为 0"应算"有数据"，不能剔除，否则会漏检真实缺行。只有"名单里没有 + 零行探测确认"才算"无数据"。

### 4.4 L2 / L3 预期集合修正

- L3 `expected_dates` 计算改为：`[effective_start, min(effective_end, data_end_date)]` 区间内的交易日，减去"有效快照日且代码缺席名单"的日期。
- L3 新增输出字段 `excluded_suspended` / `excluded_no_data`：把被截断/排除的尾部空窗单独列出，供审计。
- L2 覆盖率同理：`expected_periods` 用修正后的预期集合。

### 4.5 安全不变量（绝不掩盖真实缺口）

状态在下述任一情况**立即失效**（删除 `stock_trade_state` 记录）：

1. 库内出现晚于 `data_end_date` 的该 code 真实 K 线行；
2. 任一有效快照日该 code 的 `tradeStatus=1`；
3. 人工 CLI 撤销。

历史中间空洞（`≤ data_end_date` 的缺口）**永远照常报**，不受状态表影响。

---

## 5. 下载端与补洞端改造

### 5.1 KlineDownloader 截断

`_download_kline_batch()` 在退市跳过（依赖 `out_date`）之外，增加状态表截断：若 `code in trade_states` 且状态有效，请求范围截到 `data_end_date`，`data_end_date` 之后的日期不再发请求。

### 5.2 fix_data_gaps

- 补洞前查 `stock_trade_state`：状态有效且缺口在 `data_end_date` 之后 → 跳过。
- `--force` 整段重下仍 0 行 → 累计 `confirmations`，达阈值写 `NO_DATA` / `TERMINATED`。

---

## 6. 配置项（`config.yaml` 新增 `snapshot:` 段）

```yaml
snapshot:
  enabled: true
  snapshot_min_rows: 3000        # 有效快照最小行数
  snapshot_min_ratio: 0.8        # 与上一有效快照行数比下限
  benchmark_codes: ["sh.000001", "sz.000001"]  # 有效性基准代码
  presence_tracked_types: [1, 5] # 名单对照跟踪的证券类型（已确认二者均被接口覆盖）
  min_confirmations: 2           # 跨日确认次数阈值
  suspend_ttl_days: 5            # SUSPENDED 重探 TTL
  no_data_ttl_days: 30           # NO_DATA/TERMINATED 重探 TTL
  probe_budget_per_run: 50       # 单趟探测上限
```

> `presence_tracked_types` 现固定为 `[1, 5]`，仅作声明用途；不再存在"ETF 不覆盖"的降级分支。

---

## 7. 为什么不按缺口实时反查 `query_all_stock`（关键设计决策）

| 维度 | 逐缺口实时反查 | 快照铺底 + 状态表 |
|---|---|---|
| 请求量 | 缺口数 × 全市场名单，配额爆炸 | 1 次/天 + 少量探测 |
| 查历史停牌 | ❌ 数据范围与日 K 同步，历史名单拿不到 | ✅ 只对上线后有效快照日启用 |
| 区分停牌/清算 | ❌ `tradeStatus∈{0,1}` 无退市字段，名单缺席无法定性 | ✅ 缺席 + 零行探测 + 跨日确认组合 |
| 状态沉淀 | 无，每次现查 | `stock_trade_state` 固化，跨日累积 |

核心原因：`query_all_stock(day=D)` 的入参只有 `day`，返回**全市场名单**，既不能按 `code` 查某日状态，也不保留历史停牌日，更无法区分临时停牌与清算摘牌。因此正确形态是**先把每日全市场名单落成可信快照，再离线对账、跨日累积成状态**，而不是在发现缺口时临时实时反查。

---

## 8. 上线前必须实测（预检，4 件事）

> 相对 v1，原 P2「`query_all_stock` 是否覆盖 ETF」已确认成立，不再列为预检项，改为抽样核验正确性。

| 编号 | 验证内容 | 方法 | 若不成立的后果与对策 |
|---|---|---|---|
| P1 | 历史交易日是否可取 | 取 90 个交易日前某日调用，`rows>0` | 不可取则快照只能从上线日开始积累，历史维持日历口径 |
| P2 | ETF（type=5）`tradeStatus` 返回正确性抽样 | 取停牌 ETF 与正常 ETF 各若干，比对 `query_all_stock` 的 `tradeStatus` 与交易所公告/`all_stock_daily.tradestatus` | 若 ETF 的 `tradeStatus` 恒为 1 或不返回，则 ETF 的停牌识别降级依赖零行探测（`presence_tracked_types` 仅 `[1]`，回退 v1 方案） |
| P3 | 目标标的是否在名单/何时消失 | 查 `sh.512390`/`sh.512970` 停牌/清算日前后名单 | 明确"缺失起点"能否由名单缺失给出 |
| P4 | `tradeStatus=0` 当日是否仍有 K 线行（type=1/5 各验） | 停牌股/停牌 ETF 比对 `query_all_stock` 与 `query_history_k_data_plus` | 决定 `suspended_days_expected`：有行=true，无行=false |

> 预检命令（只读、各 1~N 次请求）建议实现为 `scripts/manage_stock_state.py preflight`，输出结论并打印建议写入 `config.yaml` 的值。预检通过前**不要开启按名单缺失排除预期日**。

---

## 9. 落地顺序与任务拆分

| 阶段 | 内容 | 产出 |
|---|---|---|
| 1 | `db_manager.py` 新增 `all_stock_snapshot`、`stock_trade_state`（含 `type` 列）两张表 | DDL + `smoke_test` 表清单更新 |
| 2 | 新增 `AllStockDownloader`，接入 `update_daily.py`（`kline_end_date` 确定后、K 线下载前跑快照） | 下载器 + 接线 |
| 3 | 新增 `StockStateDetector`（`src/utils/trade_state.py`），type=1/5 统一路径 | 状态探测/迁移/失效逻辑 |
| 4 | `check_data_integrity.py` 加载快照 + 状态，修正 L2/L3 预期集合，新增排除清单输出 | 检查端改造 |
| 5 | `KlineDownloader` / `fix_data_gaps` 消费状态表 | 下载/补洞端改造 |
| 6 | 测试：停牌有行不算缺口、停牌无行算缺口、尾部零行截断、复牌恢复、历史空洞不掩盖、ETF 与股票同路径 | 单元 + 集成测试 |
| 7 | `scripts/manage_stock_state.py`：preflight / confirm / revoke / probe / list | 人工干预 CLI |

---

## 10. 风险与回滚

- **误杀复牌标的**：靠 TTL 重探 + 安全不变量（库内出现新数据/快照恢复 `tradeStatus=1` 即失效）兜底。
- **快照空集误判**：靠 `all_stock_snapshot.is_valid` 五条校验，空集/截断一律不生效。
- **ETF `tradeStatus` 异常**：若 P2 抽样发现 ETF 的 `tradeStatus` 不可靠，则回退 v1——`presence_tracked_types` 仅 `[1]`，ETF 仅靠零行探测 + TTL + 人工确认（改动面小，仅配置 + 探测候选分支）。
- **回滚**：两张新表可随时 `DROP`；检查端/下载端/补洞端改动均以"状态表为空即退化回现状"为原则（空表时 `_effective_end` 退化为 `expected_cutoff`），向后兼容。
- **不动 15GB 大表**：仅新增小表，无 `ALTER`、无 `DROP`、无大表重建。
