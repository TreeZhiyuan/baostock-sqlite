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
from pathlib import Path

from src.downloaders.base import BaseDownloader
from src.config_loader import (
    get_snapshot_min_rows,
    get_snapshot_min_ratio,
    get_benchmark_codes,
)

# query_all_stock 响应字段(顺序固定)
ALL_STOCK_FIELDS = ["code", "tradeStatus", "code_name"]


def snapshot_marker_path(db_path: str | Path, day: str) -> Path:
    """快照每日 marker(与 `.meta_fetched_*` 同约定):按快照对应交易日去重。

    同一交易日只需拉一次全市场名单(信号 A),key 用交易日而非自然日——
    update_daily 与 download_all 计算出的 kline_end_date 相同,跨脚本共用。
    """
    return Path(db_path).parent / f".snapshot_fetched_{day}"


def should_fetch_snapshot(db_path: str | Path, day: str) -> bool:
    """是否需拉取 day 的全市场快照(同一交易日只拉一次,跨趟/跨脚本去重)。

    download_all 的 loop 调度会多次调用 main(),靠此 marker 避免重复请求
    同一天快照、白耗配额。
    """
    return not snapshot_marker_path(db_path, day).exists()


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

    def backfill_all_stock(self, day: str, prev_row_count: int | None = None) -> bool:
        """历史快照回填:拉取 day=D 的全市场名单并落库(信号 A 的历史回填)。

        与 download_all_stock 的区别在第 4 条校验:回填沿时间升序进行,
        "上一有效快照"应是回填方向上前一个交易日的行数(prev_row_count),
        而非库内全局最新的未来快照(否则历史日行数天然更少会被 0.8 阈值误杀)。

        Returns:
            True 当快照有效并被写入;False 表示无效(原因已写入 all_stock_snapshot)。
        """
        rs = self._api_call(bs.query_all_stock, day)
        if rs.error_code != "0":
            self._write_invalid_snapshot(day, f"error_code={rs.error_code}")
            return False

        rows = self.fetch_all_rows(rs)
        valid, reason = self._validate_snapshot(day, rows, prev_row_count=prev_row_count)
        if not valid:
            self._write_invalid_snapshot(day, reason)
            return False

        self._write_valid_snapshot(day, rows)
        self.logger.info(
            f"[SNAPSHOT-BACKFILL] day={day} rows={len(rows)} valid=1"
        )
        return True

    def _validate_snapshot(
        self, day: str, rows: list[list], prev_row_count: int | None = None
    ) -> tuple[bool, str]:
        """§2.2 有效性判定:全部满足才 is_valid=1。

        1. D 是已完成交易日;
        2. 行数 >= snapshot_min_rows;
        3. 基准代码全部在结果中;
        4. 与上一有效快照行数比 >= snapshot_min_ratio。

        prev_row_count 默认 None(走库内全局最新快照,增量场景);回填场景由调用方
        传入"回填方向上前一个交易日"的行数,避免历史日(行数天然更少)被未来
        快照的 0.8 阈值误杀。
        """
        # 1. D 须为已完成交易日(交易日历已过滤未来)
        row = self.conn.execute(
            "SELECT is_trading_day FROM trade_dates WHERE calendar_date = ?",
            (day,),
        ).fetchone()
        # is_trading_day 列在真实库为 TEXT("1"/"0")(pandas 首建),测试库为 INTEGER;
        # 用 str() 归一,避免 Python 侧 "1" != 1 恒真导致每天都被误判为非交易日。
        if not row or str(row[0]) != "1":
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
        if prev_row_count is None:
            prev = self.conn.execute(
                "SELECT row_count FROM all_stock_snapshot "
                "WHERE is_valid = 1 ORDER BY day DESC LIMIT 1"
            ).fetchone()
            prev_count = prev[0] if prev and prev[0] else None
        else:
            prev_count = prev_row_count
        ratio = get_snapshot_min_ratio()
        if prev_count and len(rows) < prev_count * ratio:
            return False, (
                f"行数 {len(rows)} 低于上一有效快照 {prev_count} 的 {ratio:.0%}"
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
