"""历史快照回填的单元测试。

覆盖:
- compute_backfill_days:区间过滤 + 排除已有有效快照日。
- default_end_exclusive:有/无已有快照时的默认回填上界。
- _validate_snapshot 的 prev_row_count 分支:回填用相邻交易日行数比,
  而非库内全局最新快照(历史日行数天然更少,应能通过)。

全部在 tmp_path 小库上进行,绝不接触 data/baostock.db。
"""

import logging
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import backfill_all_stock_snapshot as bf
from src.db_manager import DBManager
from src.downloaders import all_stock_downloader as adl


# ---------------------------------------------------------------------------
# 纯函数:回填区间计算
# ---------------------------------------------------------------------------
def test_compute_backfill_days_filters_range_and_excludes_existing():
    trading = ["2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04"]
    existing = {"2026-09-02"}
    # end_inclusive 含上界:09-04 也算
    days = bf.compute_backfill_days(trading, existing, "2026-09-01", "2026-09-04")
    assert days == ["2026-09-01", "2026-09-03", "2026-09-04"]


def test_compute_backfill_days_start_and_end_both_inclusive():
    trading = ["2026-09-01", "2026-09-02", "2026-09-03"]
    assert bf.compute_backfill_days(trading, set(), "2026-09-02", "2026-09-03") == [
        "2026-09-02",
        "2026-09-03",
    ]


def test_default_end_inclusive_latest_trading_day_on_or_before_today():
    trading = ["2026-12-28", "2026-12-29"]
    assert bf.default_end_inclusive(trading, "2026-12-29") == "2026-12-29"


def test_default_end_inclusive_ignores_future_trading_days():
    trading = ["2026-12-28", "2026-12-29", "2026-12-31"]
    assert bf.default_end_inclusive(trading, "2026-12-29") == "2026-12-29"


def test_default_end_inclusive_no_days_returns_today():
    assert bf.default_end_inclusive([], "2026-12-29") == "2026-12-29"


# ---------------------------------------------------------------------------
# 校验:prev_row_count 分支
# ---------------------------------------------------------------------------
def _make_downloader(tmp_path: Path) -> adl.AllStockDownloader:
    db = DBManager(str(tmp_path / "t.db"))
    db.init_all_tables()
    conn = db.get_connection()
    conn.execute(
        "INSERT INTO trade_dates (calendar_date, is_trading_day) "
        "VALUES ('2026-09-01', 1)"
    )
    conn.commit()

    dl = object.__new__(adl.AllStockDownloader)
    dl.db_path = tmp_path / "t.db"
    dl._conn = conn  # 绕过 __init__ 的 login,直接复用已建好的连接
    dl.logger = logging.getLogger("test")
    return dl


def test_validate_prev_row_count_branch(monkeypatch, tmp_path):
    # 模块级 from-import,须打模块命名空间;绕过 min_rows=3000 门槛
    monkeypatch.setattr(adl, "get_snapshot_min_rows", lambda: 1)
    dl = _make_downloader(tmp_path)

    rows = [["sh.000001", 1, "上证"], ["sz.000001", 1, "深证"], ["sh.600000", 1, "浦发"]]

    # 回填方向上前一交易日行数远大于当前 → 半页/截断嫌疑,判无效
    valid, reason = dl._validate_snapshot("2026-09-01", rows, prev_row_count=100)
    assert valid is False
    assert "低于上一有效快照" in reason

    # 相邻交易日行数接近 → 有效
    valid, _ = dl._validate_snapshot("2026-09-01", rows, prev_row_count=3)
    assert valid is True

    dl.conn.close()


def test_validate_default_uses_db_latest_snapshot(monkeypatch, tmp_path):
    monkeypatch.setattr(adl, "get_snapshot_min_rows", lambda: 1)
    dl = _make_downloader(tmp_path)
    # 库内已有一条行数很大的最新快照 → 默认分支取它做比较
    dl.conn.execute(
        "INSERT INTO all_stock_snapshot "
        "(day, fetched_at, row_count, normal_count, suspended_count, is_valid, error_msg) "
        "VALUES ('2026-12-20', 'now', 100, 100, 0, 1, NULL)"
    )
    dl.conn.commit()

    rows = [["sh.000001", 1, "上证"], ["sz.000001", 1, "深证"]]
    valid, reason = dl._validate_snapshot("2026-09-01", rows)
    assert valid is False
    assert "低于上一有效快照" in reason

    dl.conn.close()


# ---------------------------------------------------------------------------
# 快照每日 marker:跨趟/跨脚本去重(修复 download_all 多趟重复拉快照)
# ---------------------------------------------------------------------------
def test_snapshot_marker_dedup_by_trading_day(tmp_path):
    db = tmp_path / "t.db"
    assert adl.should_fetch_snapshot(db, "2026-01-05") is True
    adl.snapshot_marker_path(db, "2026-01-05").touch()
    assert adl.should_fetch_snapshot(db, "2026-01-05") is False
    # 不同交易日仍应拉取
    assert adl.should_fetch_snapshot(db, "2026-01-06") is True
