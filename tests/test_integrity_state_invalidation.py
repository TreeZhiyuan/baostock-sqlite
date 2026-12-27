"""测试 check_data_integrity.py 的设计 §4.5 安全不变量失效检查。"""

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from scripts.check_data_integrity import DataIntegrityChecker


def _make_db(tmp_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(tmp_path / "test.db"))
    conn.executescript(
        """
        CREATE TABLE all_stock_daily (code TEXT, date TEXT, adjustflag INTEGER);
        CREATE TABLE all_stock_snapshot (day TEXT PRIMARY KEY, is_valid INTEGER);
        CREATE TABLE all_stock (code TEXT, trade_status INTEGER, day TEXT);
        CREATE TABLE stock_trade_state (
            code TEXT PRIMARY KEY,
            type INTEGER,
            state TEXT,
            data_end_date TEXT,
            confirmations INTEGER DEFAULT 2
        );
        """
    )
    conn.commit()
    return conn


def _checker(conn: sqlite3.Connection) -> DataIntegrityChecker:
    c = DataIntegrityChecker.__new__(DataIntegrityChecker)
    c.conn = conn
    c.valid_snapshot_days = set()
    c.trade_states = {}
    c.snapshot_presence = {}
    c.invalidated_states = []
    return c


def test_new_kline_after_data_end_invalidates_state(tmp_path):
    """库内出现晚于 data_end_date 的真实日线行 → 状态立即失效。"""
    conn = _make_db(tmp_path)
    conn.executemany(
        "INSERT INTO stock_trade_state (code, type, state, data_end_date, confirmations) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            ("sh.600000", 1, "NO_DATA", "2026-12-01", 2),
            ("sh.600001", 1, "SUSPENDED", "2026-12-05", 2),
        ],
    )
    conn.execute(
        "INSERT INTO all_stock_daily VALUES ('sh.600000', '2026-12-02', 3)"
    )
    # 同为 2026-12-02 但 adjustflag=1 不算安全不变量触发(检查口径为 adj=3)
    conn.execute(
        "INSERT INTO all_stock_daily VALUES ('sh.600001', '2026-12-02', 1)"
    )
    conn.commit()

    checker = _checker(conn)
    checker._load_trade_state()

    assert checker.invalidated_states == ["sh.600000"]
    assert "sh.600000" not in checker.trade_states
    assert "sh.600001" in checker.trade_states
    assert conn.execute(
        "SELECT COUNT(*) FROM stock_trade_state WHERE code='sh.600000'"
    ).fetchone()[0] == 0
    conn.close()


def test_resumed_in_valid_snapshot_invalidates_state(tmp_path):
    """有效快照(晚于 data_end_date)内 tradeStatus=1 → 复牌失效；历史/无效快照不触发。"""
    conn = _make_db(tmp_path)
    conn.executemany(
        "INSERT INTO stock_trade_state (code, type, state, data_end_date, confirmations) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            ("sh.600000", 1, "SUSPENDED", "2026-12-01", 2),  # 复牌 → 失效
            ("sh.600001", 1, "NO_DATA", "2026-12-05", 2),    # 早于 end 的 1 → 保留
            ("sh.600002", 5, "TERMINATED", "2026-12-01", 2), # 无效快照的 1 → 保留
            ("sh.600003", 1, "SUSPENDED", "2026-12-01", 2),  # 快照 0 → 保留
        ],
    )
    conn.executemany(
        "INSERT INTO all_stock_snapshot VALUES (?, ?)",
        [("2026-12-02", 1), ("2026-12-03", 0)],
    )
    conn.executemany(
        "INSERT INTO all_stock VALUES (?, ?, ?)",
        [
            ("sh.600000", 1, "2026-12-02"),
            ("sh.600001", 1, "2026-12-02"),
            ("sh.600002", 1, "2026-12-03"),
            ("sh.600003", 0, "2026-12-02"),
        ],
    )
    conn.commit()

    checker = _checker(conn)
    checker._load_trade_state()

    assert checker.invalidated_states == ["sh.600000"]
    assert set(checker.trade_states) == {"sh.600001", "sh.600002", "sh.600003"}
    conn.close()


def test_missing_tables_degrade_silently(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "empty.db"))
    checker = _checker(conn)
    checker._load_trade_state()
    assert checker.valid_snapshot_days == set()
    assert checker.trade_states == {}
    assert checker.invalidated_states == []
    conn.close()
