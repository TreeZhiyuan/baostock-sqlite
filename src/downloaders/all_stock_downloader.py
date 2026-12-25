"""Downloader for BaoStock query_all_stock daily full-market snapshot.

`query_all_stock(day=D)` returns the whole-market security list
(code / tradeStatus / code_name) for a given day — one request covers
type=1 (股票) and type=5 (ETF). The snapshot is the primary signal
(信号 A) for distinguishing "正常交易 / 停牌 / 名单缺席(候选清算)".

Key gotcha: the API returns error_code="0" with 0 rows on non-trading
days, days not yet updated, or future dates. So we must NOT treat an
empty result as "whole market has no securities" — instead we write a
validity ledger (all_stock_snapshot) and only days with is_valid=1 are
consumed downstream.
"""

import baostock as bs
import logging
from datetime import date, datetime

from src.downloaders.base import BaseDownloader
from src.config_loader import (
    get_snapshot_min_rows,
    get_snapshot_min_ratio,
    get_benchmark_codes,
)

# query_all_stock 响应字段(顺序固定)
ALL_STOCK_FIELDS = ["code", "tradeStatus", "code_name"]


class AllStockDownloader(BaseDownloader):
    """Downloads and validates the daily full-market security list snapshot."""

    def download_all_stock(self, day: str) -> bool:
        """拉取 day=D 的全市场名单快照并落库。

        Returns:
            True 当快照有效并被写入(可被检查端消费);False 表示无效。
        """
        rs = self._api_call(bs.query_all_stock, day)
        if rs.error_code != "0":
            self._write_invalid_snapshot(day, f"error_code={rs.error_code}")
            return False

        rows = self.fetch_all_rows(rs)
        valid, reason = self._validate_snapshot(day, rows)
        if not valid:
            self._write_invalid_snapshot(day, reason)
            return False

        self._write_valid_snapshot(day, rows)
        self.logger.info(
            f"[SNAPSHOT] day={day} rows={len(rows)} valid=1"
        )
        return True

    def _validate_snapshot(self, day: str, rows: list[list]) -> tuple[bool, str]:
        """§2.2 有效性判定:全部满足才 is_valid=1。

        1. D 是已完成交易日;
        2. 行数 >= snapshot_min_rows;
        3. 基准代码全部在结果中;
        4. 与上一有效快照行数比 >= snapshot_min_ratio。
        """
        # 1. D 须为已完成交易日(交易日历已过滤未来)
        row = self.conn.execute(
            "SELECT is_trading_day FROM trade_dates WHERE calendar_date = ?",
            (day,),
        ).fetchone()
        if not row or row[0] != 1:
            return False, f"{day} 不是交易日"

        latest = self.conn.execute(
            "SELECT MAX(calendar_date) FROM trade_dates "
            "WHERE is_trading_day = 1 AND calendar_date <= ?",
            (date.today().isoformat(),),
        ).fetchone()[0]
        if latest and day > latest:
            return False, f"{day} 晚于最近已完成交易日 {latest}"

        # 2. 行数下限
        min_rows = get_snapshot_min_rows()
        if len(rows) < min_rows:
            return False, f"行数不足 {len(rows)} < {min_rows}"

        # 3. 基准代码存在性
        codes = {r[0] for r in rows}
        missing = [c for c in get_benchmark_codes() if c not in codes]
        if missing:
            return False, f"基准代码缺失 {missing[:5]}"

        # 4. 与上一有效快照行数比
        prev = self.conn.execute(
            "SELECT row_count FROM all_stock_snapshot "
            "WHERE is_valid = 1 ORDER BY day DESC LIMIT 1"
        ).fetchone()
        ratio = get_snapshot_min_ratio()
        if prev and prev[0] and len(rows) < prev[0] * ratio:
            return False, (
                f"行数 {len(rows)} 低于上一有效快照 {prev[0]} 的 {ratio:.0%}"
            )

        return True, ""

    def _write_valid_snapshot(self, day: str, rows: list[list]) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        normal = suspended = 0
        parsed: list[tuple] = []
        for r in rows:
            code = r[0]
            try:
                ts = int(r[1])
            except (TypeError, ValueError, IndexError):
                ts = None
            name = r[2] if len(r) > 2 else None
            parsed.append((code, ts, name))
            if ts == 1:
                normal += 1
            elif ts == 0:
                suspended += 1

        # 禁止 replace:按日事务写入,保留历史日名单
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("DELETE FROM all_stock WHERE day = ?", (day,))
            self.conn.executemany(
                "INSERT OR REPLACE INTO all_stock "
                "(code, trade_status, code_name, day, update_time) "
                "VALUES (?, ?, ?, ?, ?)",
                [(c, t, n, day, now) for c, t, n in parsed],
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO all_stock_snapshot "
                "(day, fetched_at, row_count, normal_count, suspended_count, "
                "is_valid, error_msg) VALUES (?, ?, ?, ?, ?, 1, NULL)",
                (day, now, len(rows), normal, suspended),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def _write_invalid_snapshot(self, day: str, reason: str) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            "INSERT OR REPLACE INTO all_stock_snapshot "
            "(day, fetched_at, row_count, normal_count, suspended_count, "
            "is_valid, error_msg) VALUES (?, ?, 0, 0, 0, 0, ?)",
            (day, now, reason),
        )
        self.conn.commit()
        self.logger.warning(f"[SNAPSHOT] day={day} invalid: {reason}")
