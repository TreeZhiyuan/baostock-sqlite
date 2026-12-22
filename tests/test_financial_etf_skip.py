"""Unit tests for FinancialDownloader.exclude_etf_codes.

ETFs (stock_basic.type=5) have no quarterly financial statements (dupont /
cash flow / balance / profit / operation / growth). Downloading them wastes
daily API quota and returns empty rows, so download_all_financial filters
them out before issuing any query.
"""

import logging
import sqlite3

from src.db_manager import DBManager
from src.downloaders.financial_downloader import FinancialDownloader


def _make_dl(db_path):
    """Build a FinancialDownloader without a live baostock login."""
    db = DBManager(str(db_path))
    db.init_all_tables()
    db.close()

    conn = sqlite3.connect(str(db_path))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_basic (
            code TEXT PRIMARY KEY,
            ipo_date TEXT,
            out_date TEXT,
            type INTEGER,
            status INTEGER
        )
    """)
    conn.commit()

    dl = object.__new__(FinancialDownloader)
    dl.db_path = db_path
    dl._conn = conn
    dl.logger = logging.getLogger("test_financial_etf_skip")
    return dl, conn


def test_etf_excluded_stock_kept_order_preserved(tmp_path):
    dl, conn = _make_dl(tmp_path / "dl.db")
    try:
        # type stored as TEXT (pandas-first-build reality) and INTEGER both handled
        conn.executemany(
            "INSERT INTO stock_basic (code, ipo_date, out_date, type, status) VALUES (?, ?, ?, ?, ?)",
            [
                ("sh.600000", "2000-01-01", None, 1, 1),       # stock
                ("sh.510050", "2005-02-23", None, "5", 1),     # ETF (TEXT)
                ("sz.159915", "2011-09-22", None, 5, 1),       # ETF (INTEGER)
                ("sh.601318", "2007-03-01", None, 1, 1),       # stock
            ],
        )
        conn.commit()

        codes = ["sh.600000", "sh.510050", "sz.159915", "sh.601318"]
        result = dl.exclude_etf_codes(codes)

        assert result == ["sh.600000", "sh.601318"]
    finally:
        conn.close()


def test_no_etf_returns_all(tmp_path):
    dl, conn = _make_dl(tmp_path / "dl.db")
    try:
        conn.executemany(
            "INSERT INTO stock_basic (code, ipo_date, out_date, type, status) VALUES (?, ?, ?, ?, ?)",
            [
                ("sh.600000", "2000-01-01", None, 1, 1),
                ("sh.601318", "2007-03-01", None, 1, 1),
            ],
        )
        conn.commit()

        codes = ["sh.600000", "sh.601318"]
        assert dl.exclude_etf_codes(codes) == codes
    finally:
        conn.close()


def test_empty_codes(tmp_path):
    dl, conn = _make_dl(tmp_path / "dl.db")
    try:
        assert dl.exclude_etf_codes([]) == []
    finally:
        conn.close()


def test_code_absent_from_stock_basic_kept(tmp_path):
    """A code not present in stock_basic cannot be typed, so keep it
    (its type is unknown, not known-ETF)."""
    dl, conn = _make_dl(tmp_path / "dl.db")
    try:
        conn.execute(
            "INSERT INTO stock_basic (code, ipo_date, out_date, type, status) VALUES ('sh.510050', '2005-02-23', NULL, 5, 1)"
        )
        conn.commit()

        result = dl.exclude_etf_codes(["sh.600000", "sh.510050"])
        assert result == ["sh.600000"]
    finally:
        conn.close()
