"""停牌 / 无数据 / 清算 状态探测与固化 (信号 B 的落点)。

本模块是停牌感知完整度排查的核心状态层,职责分两块:

1. `TradeStateStore` — 纯 DB 读写:读写 `stock_trade_state`、读取
   `all_stock_snapshot` / `all_stock` / `all_stock_daily`。**无网络**,
   供检查端、下载端、补洞端直接复用。

2. `StockStateDetector` — 状态机:快照即时迁移(复牌清状态)、候选识别、
   零行探测交叉确认、TTL 重探。零行探测通过注入的 `probe_fn` 完成,
   本模块不直接依赖 baostock,便于测试。

关键不变量(§4.5):
- 库内出现晚于 data_end_date 的真实 K 线行 → 状态立即失效;
- 有效快照内 tradeStatus=1 → 状态立即失效(复牌);
- 历史中间空洞(<= data_end_date)永不因状态表被掩盖。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

from src.config_loader import (
    get_presence_tracked_types,
    get_min_confirmations,
    get_suspend_ttl_days,
    get_no_data_ttl_days,
)

STATE_SUSPENDED = "SUSPENDED"
STATE_NO_DATA = "NO_DATA"
STATE_TERMINATED = "TERMINATED"
STATE_SOURCE_SNAPSHOT = "snapshot"
STATE_SOURCE_PROBE = "probe"
STATE_SOURCE_MANUAL = "manual"

logger = logging.getLogger("baostock")


def _next_day(date_str: str) -> str:
    """返回 date_str 的次日 YYYY-MM-DD。"""
    return (date.fromisoformat(date_str) + timedelta(days=1)).isoformat()


class TradeStateStore:
    """`stock_trade_state` / `all_stock_snapshot` 的读写与查询助手。"""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self._conn: sqlite3.Connection | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(str(self.db_path))
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "TradeStateStore":
        return self

    def __exit__(self, *args) -> None:
        self.close()

    # ------------------------------------------------------------------
    # 快照读取
    # ------------------------------------------------------------------
    def valid_snapshot_days(self) -> list[str]:
        """返回所有 is_valid=1 的快照日,升序。"""
        try:
            rows = self.conn.execute(
                "SELECT day FROM all_stock_snapshot WHERE is_valid = 1 "
                "ORDER BY day ASC"
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [r[0] for r in rows]

    def presence_by_day(self, days: Iterable[str]) -> dict[str, dict[str, int]]:
        """返回 {day: {code: trade_status}} 的名单对照。"""
        result: dict[str, dict[str, int]] = {}
        day_list = list(days)
        if not day_list:
            return result
        placeholders = ",".join("?" for _ in day_list)
        rows = self.conn.execute(
            f"SELECT day, code, trade_status FROM all_stock "
            f"WHERE day IN ({placeholders})",
            day_list,
        ).fetchall()
        for day, code, ts in rows:
            result.setdefault(day, {})[code] = ts
        return result

    def latest_valid_snapshot_day(self) -> str | None:
        days = self.valid_snapshot_days()
        return days[-1] if days else None

    # ------------------------------------------------------------------
    # 状态读写
    # ------------------------------------------------------------------
    def get_state(self, code: str) -> dict | None:
        row = self.conn.execute(
            "SELECT code, type, state, data_end_date, first_missing_day, "
            "last_evidence_day, confirmations, next_probe_date, source, "
            "updated_at, note FROM stock_trade_state WHERE code = ?",
            (code,),
        ).fetchone()
        if not row:
            return None
        keys = (
            "code", "type", "state", "data_end_date", "first_missing_day",
            "last_evidence_day", "confirmations", "next_probe_date",
            "source", "updated_at", "note",
        )
        return dict(zip(keys, row))

    def all_states(self) -> dict[str, dict]:
        """返回 {code: {state, data_end_date, type}} 精简映射(含 pending)。"""
        try:
            rows = self.conn.execute(
                "SELECT code, state, data_end_date, type FROM stock_trade_state"
            ).fetchall()
        except sqlite3.OperationalError:
            return {}
        return {
            r[0]: {"state": r[1], "data_end_date": r[2], "type": r[3]}
            for r in rows
        }

    def confirmed_states(self) -> dict[str, dict]:
        """返回已确认(confirmations >= min_confirmations)的状态映射。

        供检查端/下载端/补洞端消费——pending(未达阈值)不生效。
        """
        from src.config_loader import get_min_confirmations

        try:
            rows = self.conn.execute(
                "SELECT code, state, data_end_date, type FROM stock_trade_state "
                "WHERE confirmations >= ?",
                (get_min_confirmations(),),
            ).fetchall()
        except sqlite3.OperationalError:
            return {}
        return {
            r[0]: {"state": r[1], "data_end_date": r[2], "type": r[3]}
            for r in rows
        }

    def upsert_state(
        self,
        code: str,
        type_: int,
        state: str,
        data_end_date: str,
        first_missing_day: str | None = None,
        last_evidence_day: str | None = None,
        confirmations: int = 0,
        next_probe_date: str | None = None,
        source: str = STATE_SOURCE_SNAPSHOT,
        note: str | None = None,
    ) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            "INSERT OR REPLACE INTO stock_trade_state "
            "(code, type, state, data_end_date, first_missing_day, "
            "last_evidence_day, confirmations, next_probe_date, source, "
            "updated_at, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (code, type_, state, data_end_date, first_missing_day,
             last_evidence_day, confirmations, next_probe_date, source,
             now, note),
        )
        self.conn.commit()

    def delete_state(self, code: str) -> bool:
        cur = self.conn.execute(
            "DELETE FROM stock_trade_state WHERE code = ?", (code,)
        )
        self.conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------
    # K 线实际数据辅助
    # ------------------------------------------------------------------
    def last_data_date(self, code: str) -> str | None:
        """该 code 在 all_stock_daily(adj=3) 的最后有效数据日。"""
        row = self.conn.execute(
            "SELECT MAX(date) FROM all_stock_daily "
            "WHERE code = ? AND adjustflag = 3",
            (code,),
        ).fetchone()
        return row[0] if row and row[0] else None

    def has_data_after(self, code: str, data_end_date: str) -> bool:
        """库内是否存在晚于 data_end_date 的真实行(安全不变量 1)。"""
        row = self.conn.execute(
            "SELECT 1 FROM all_stock_daily "
            "WHERE code = ? AND adjustflag = 3 AND date > ? LIMIT 1",
            (code, data_end_date),
        ).fetchone()
        return row is not None


class StockStateDetector(TradeStateStore):
    """停牌/无数据/清算状态的跨日累积判定(信号 B)。"""

    def __init__(self, db_path: str | Path):
        super().__init__(db_path)

    # ------------------------------------------------------------------
    # 快照即时迁移(复牌清状态)
    # ------------------------------------------------------------------
    def migrate_resumed(self) -> int:
        """最新有效快照内 tradeStatus=1 的 code 若在状态表中,立即删除(复牌)。"""
        day = self.latest_valid_snapshot_day()
        if not day:
            return 0
        codes = self.conn.execute(
            "SELECT code FROM all_stock WHERE day = ? AND trade_status = 1",
            (day,),
        ).fetchall()
        removed = 0
        for (code,) in codes:
            if self.get_state(code):
                self.delete_state(code)
                removed += 1
        if removed:
            logger.info(f"[state] 复牌迁移:清除 {removed} 条状态")
        return removed

    # ------------------------------------------------------------------
    # 候选识别
    # ------------------------------------------------------------------
    def detect_candidates(self) -> list[dict]:
        """基于最近有效快照日,识别停牌/缺席候选。

        停牌候选(tradeStatus=0)由快照直接给出,**单日即可判定**——消除原来
        「需累积 min_confirmations 个有效快照日才启动」的冷启动门槛(上线首日、
        回填后首个交易日即能识别停牌标的)。

        缺席候选(名单中消失)单日可能是数据延迟,仍需最近 min_confirmations 个
        有效快照日交叉确认,避免把单日缺席误判为清算。

        Returns:
            [{code, kind, data_end_date, first_missing_day, days}]
            kind ∈ {'suspended', 'absent'}。
        """
        min_conf = get_min_confirmations()
        days = self.valid_snapshot_days()
        if not days:
            return []
        tracked = self._tracked_codes()
        candidates: list[dict] = []

        # 1. 停牌候选:最新有效快照日 tradeStatus=0(名单内且停牌),单日判定
        latest = days[-1]
        latest_presence = self.presence_by_day([latest]).get(latest, {})
        for code in tracked:
            if latest_presence.get(code) == 0:
                candidates.append({
                    "code": code,
                    "kind": "suspended",
                    "data_end_date": self.last_data_date(code),
                    "first_missing_day": latest,
                    "days": [latest],
                })

        # 2. 缺席候选:最近 min_conf 个有效快照日连续缺席
        if len(days) < min_conf:
            return candidates
        recent = days[-min_conf:]
        presence = self.presence_by_day(recent)
        for code in tracked:
            if all(code not in presence.get(d, {}) for d in recent):
                candidates.append({
                    "code": code,
                    "kind": "absent",
                    "data_end_date": self.last_data_date(code),
                    "first_missing_day": recent[0],
                    "days": recent,
                })

        return candidates

    def _tracked_codes(self) -> list[str]:
        """上市中且 type ∈ presence_tracked_types 的代码列表。"""
        types = get_presence_tracked_types()
        placeholders = ",".join("?" for _ in types)
        rows = self.conn.execute(
            f"SELECT code FROM stock_basic "
            f"WHERE CAST(type AS INTEGER) IN ({placeholders}) "
            f"AND CAST(status AS INTEGER) = 1",
            types,
        ).fetchall()
        return [r[0] for r in rows]

    def _stock_type(self, code: str) -> int:
        row = self.conn.execute(
            "SELECT type FROM stock_basic WHERE code = ?", (code,)
        ).fetchone()
        if row and row[0] is not None:
            try:
                return int(row[0])
            except (TypeError, ValueError):
                pass
        return 1

    # ------------------------------------------------------------------
    # 状态确认与 TTL
    # ------------------------------------------------------------------
    def confirm_suspended(self, code: str, first_missing_day: str) -> str | None:
        """停牌候选直接写状态(名单已给 tradeStatus=0,无需零行探测)。"""
        data_end = self.last_data_date(code)
        if not data_end:
            return None
        next_probe = self._ttl_next_probe(STATE_SUSPENDED)
        self.upsert_state(
            code, self._stock_type(code), STATE_SUSPENDED, data_end,
            first_missing_day=first_missing_day,
            last_evidence_day=self.latest_valid_snapshot_day(),
            confirmations=get_min_confirmations(),
            next_probe_date=next_probe,
            source=STATE_SOURCE_SNAPSHOT,
        )
        return data_end

    def confirm_no_data(
        self,
        code: str,
        adjustflags: list[int],
        probe_fn: Callable[[str, str, str, int], list[list]],
        first_missing_day: str,
        *,
        already_probed: bool = False,
    ) -> bool:
        """对"缺席"候选做零行探测交叉确认。

        probe_fn(code, start_date, end_date, adjustflag) -> rows。
        所有应查 adjustflag 都返回 0 行才确认;确认后 confirmations 累加,
        达到 min_confirmations 才正式置 NO_DATA 状态。

        already_probed=True 时跳过零行探测:调用方(如 fix_data_gaps 补洞重下)已用
        download_daily_kline 对尾部区间实查且 0 行,无需再发 len(adjustflags) 次
        探测请求,直接复用该证据累计确认(仅尾部缺口场景,中间缺口不可传 True)。
        """
        data_end = self.last_data_date(code)
        if not data_end:
            return False
        latest = self.latest_valid_snapshot_day() or date.today().isoformat()
        if latest <= data_end:
            return False
        start = _next_day(data_end)

        if not already_probed:
            for flag in adjustflags:
                try:
                    rows = probe_fn(code, start, latest, flag)
                except Exception as e:  # noqa: BLE001 - 探测失败视为未确认
                    logger.warning(f"[state] 探测 {code} adj={flag} 异常: {e}")
                    return False
                if rows:
                    return False

        existing = self.get_state(code)
        conf = (existing["confirmations"] if existing else 0) + 1
        confirmed = conf >= get_min_confirmations()
        if confirmed:
            self.upsert_state(
                code, self._stock_type(code), STATE_NO_DATA, data_end,
                first_missing_day=first_missing_day,
                last_evidence_day=latest,
                confirmations=conf,
                next_probe_date=self._ttl_next_probe(STATE_NO_DATA),
                source=STATE_SOURCE_PROBE,
            )
        else:
            # 未达标:仅记 confirmations + 重探日期(次日),不生效
            self.upsert_state(
                code, self._stock_type(code), STATE_NO_DATA, data_end,
                first_missing_day=first_missing_day,
                last_evidence_day=latest,
                confirmations=conf,
                next_probe_date=(date.today() + timedelta(days=1)).isoformat(),
                source=STATE_SOURCE_PROBE,
                note="pending confirmation",
            )
        return confirmed

    def _ttl_next_probe(self, state: str) -> str:
        if state == STATE_SUSPENDED:
            # SUSPENDED 短 TTL(交易日):近似用自然日推进
            return (date.today() + timedelta(days=get_suspend_ttl_days())).isoformat()
        return (date.today() + timedelta(days=get_no_data_ttl_days())).isoformat()

    # ------------------------------------------------------------------
    # 到期重探与安全失效
    # ------------------------------------------------------------------
    def expired_states(self) -> list[str]:
        """返回 next_probe_date <= 今天 的既有状态 code(应重探)。"""
        today = date.today().isoformat()
        rows = self.conn.execute(
            "SELECT code FROM stock_trade_state "
            "WHERE next_probe_date IS NOT NULL AND next_probe_date <= ?",
            (today,),
        ).fetchall()
        return [r[0] for r in rows]

    def invalidate_if_data_after_end(self) -> list[str]:
        """安全不变量 1:库内出现晚于 data_end_date 的数据 → 状态失效。"""
        rows = self.conn.execute(
            "SELECT code, data_end_date FROM stock_trade_state"
        ).fetchall()
        invalidated: list[str] = []
        for code, data_end in rows:
            if self.has_data_after(code, data_end):
                self.delete_state(code)
                invalidated.append(code)
        if invalidated:
            logger.info(f"[state] 安全失效(库内新数据): {len(invalidated)} 条")
        return invalidated


def make_probe_fn(downloader: Any) -> Callable[[str, str, str, int], list[list]]:
    """基于已登录的 BaseDownloader 构造零行探测函数(信号 B)。

    复用 downloader.query_with_retry:自动计配额、限流、熔断、重试。探测失败
    (接口 error_code != "0" 重试耗尽)会抛异常,由 confirm_no_data 捕获并视为
    "未确认",避免把接口错误误判为"0 行确认无数据"。
    """
    import baostock as bs

    def probe(code: str, start: str, end: str, adjustflag: int) -> list[list]:
        rs = downloader.query_with_retry(
            bs.query_history_k_data_plus,
            code=code,
            fields="date,code,open,high,low,close,volume,amount,adjustflag",
            start_date=start,
            end_date=end,
            frequency="d",
            adjustflag=str(adjustflag),
        )
        return downloader.fetch_all_rows(rs)

    return probe


def run_daily_state_detection(
    db_path: str | Path,
    probe_fn: Callable[[str, str, str, int], list[list]] | None = None,
    budget: int | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, int]:
    """每日自动状态探测编排(信号 B),供 update_daily / download_all 在快照落库后调用。

    顺序(设计 §3.1 / §3.3 / §4.5):
      1. 复牌迁移 + 库内新数据失效(安全不变量,绝不掩盖真实缺口);
      2. 候选识别(连续停牌 tradeStatus=0 / 连续缺席名单);
      3. 确认:停牌候选直接写(名单已给状态,无需零行探测);
              缺席候选走零行探测交叉确认,受 budget 限制;
      4. TTL 到期重探:由"detect_candidates 每天重跑"天然覆盖——到期状态若仍
         停牌/缺席会被重新识别并刷新 TTL,若复牌/有新数据已被第 1 步清理。

    已确认且未到期(next_probe_date > 今天)的状态跳过重复确认,避免每天对同一
    清算/停牌标的白耗探测请求。

    probe_fn 为 None 时仅做迁移/失效/停牌确认,跳过零行探测(便于无网络调用)。

    返回 {migrated, invalidated, suspended, no_data, pending, requests}。
    """
    from src.config_loader import (
        get_min_confirmations,
        get_probe_budget_per_run,
        get_kline_adjustflags,
    )

    log = logger or logging.getLogger("baostock")
    detector = StockStateDetector(str(db_path))
    stats = {
        "migrated": 0,
        "invalidated": 0,
        "suspended": 0,
        "no_data": 0,
        "pending": 0,
        "requests": 0,
    }
    try:
        # 1. 安全不变量:复牌迁移 + 库内新数据失效
        stats["migrated"] = detector.migrate_resumed()
        stats["invalidated"] = len(detector.invalidate_if_data_after_end())

        # 2. 候选识别
        candidates = detector.detect_candidates()
        budget_left = budget if budget is not None else get_probe_budget_per_run()
        min_conf = get_min_confirmations()
        today = date.today().isoformat()

        # 3. 确认(跳过已确认且未到期的状态,避免重复探测/重写)
        for c in candidates:
            existing = detector.get_state(c["code"])
            if (
                existing
                and existing.get("confirmations", 0) >= min_conf
                and existing.get("next_probe_date")
                and existing["next_probe_date"] > today
            ):
                continue  # 未到期,不重复确认

            if c["kind"] == "suspended":
                if detector.confirm_suspended(c["code"], c["first_missing_day"]):
                    stats["suspended"] += 1
                continue

            # absent:零行探测交叉确认
            if probe_fn is None:
                continue
            flags = get_kline_adjustflags("daily")
            if budget_left < len(flags):
                continue
            ok = detector.confirm_no_data(
                c["code"], flags, probe_fn, c["first_missing_day"]
            )
            budget_left -= len(flags)
            stats["requests"] += len(flags)
            if ok:
                stats["no_data"] += 1
            else:
                stats["pending"] += 1
    except sqlite3.OperationalError:
        # 快照/状态表未就绪(如首次运行、库未迁移):退化为现状,静默跳过探测,
        # 不打断下载主流程。下次运行建表后再自动补上。
        log.debug("状态探测所需表未就绪,跳过(退化为现状)")
    finally:
        detector.close()

    if any(stats[k] for k in ("migrated", "invalidated", "suspended", "no_data", "pending")):
        log.info(
            "[state] 每日探测: 迁移 %d 失效 %d 停牌 %d 无数据 %d 待确认 %d 探测请求 %d",
            stats["migrated"], stats["invalidated"], stats["suspended"],
            stats["no_data"], stats["pending"], stats["requests"],
        )
    return stats
