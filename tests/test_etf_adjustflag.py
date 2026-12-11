"""回归测试：无真实复权因子的 ETF 只应下载/校验 adjustflag=3。

BaoStock 对部分 ETF（如 sh.510010）在 adjustflag=1/2 时仍返回不复权数据，
响应字段 adjustflag 恒为 '3'。旧逻辑反复请求 adj=1/2，最终都 REPLACE 到
(code,date,3) 主键，既写不进 adj=1/2，又浪费配额。

有真实复权因子的 ETF（如 sh.510050）必须保持 adj=1/2/3 三种请求不变。
"""

import logging
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from src.db_manager import DBManager
from src.downloaders.kline_downloader import KlineDownloader
import src.downloaders.kline_downloader as kline_mod
from src.utils.adjust import (
    get_etf_codes,
    get_etf_with_factor_codes,
    get_etf_without_factor_codes,
)
import check_data_integrity as cdi


FIELDS = "date,code,open"


def _make_dl(tmp_path):
    dl = object.__new__(KlineDownloader)
    dl.db_path = tmp_path / "dl.db"
    dl._conn = None
    dl._limit_exceeded = True
    dl._interrupted = False
    dl.logger = logging.getLogger("test_etf_adjustflag")
    dl.new_rows = 0
    DBManager(str(dl.db_path)).init_all_tables()
    return dl


def _seed_securities(conn):
    conn.executemany(
        "INSERT INTO stock_basic (code, code_name, ipo_date, out_date, type, status) "
        "VALUES (?, ?, ?, NULL, ?, 1)",
        [
            ("sh.600000", "股票", "2024-01-01", 1),
            ("sh.510010", "无因子ETF", "2024-01-01", 5),
            ("sh.510050", "有因子ETF", "2024-01-01", 5),
        ],
    )
    # 只有 sh.510050 有真实因子；sh.510010 仅查询占位。
    conn.executemany(
        "INSERT INTO adjust_factor "
        "(code, divid_operate_date, fore_adjust_factor, back_adjust_factor, adjust_factor) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            ("sh.510010", "9999-01-01", None, None, None),
            ("sh.510050", "2020-01-01", 1.0, 1.1, 1.1),
        ],
    )
    conn.commit()


def test_etf_factor_helpers(tmp_path):
    path = tmp_path / "helper.db"
    conn = sqlite3.connect(path)
    DBManager(str(path)).init_all_tables()
    _seed_securities(conn)

    assert get_etf_codes(conn) == {"sh.510010", "sh.510050"}
    assert get_etf_with_factor_codes(conn) == {"sh.510050"}
    assert get_etf_without_factor_codes(conn) == {"sh.510010"}
    assert get_etf_without_factor_codes(conn, ["sh.510050"]) == set()
    conn.close()


def test_batch_skips_adjust_1_2_for_unadjustable_etf(monkeypatch, tmp_path):
    dl = _make_dl(tmp_path)
    _seed_securities(dl.conn)

    queries = []
    saved = []

    def fake_query(func, **kwargs):
        queries.append(kwargs["code"])
        return object()

    monkeypatch.setattr(dl, "query_with_retry", fake_query)
    monkeypatch.setattr(dl, "save_df", lambda df, table, if_exists: saved.append(table))
    monkeypatch.setattr(dl, "get_last_downloaded", lambda *a, **k: None)
    monkeypatch.setattr(kline_mod, "fetch_all_rows", lambda rs: [])
    monkeypatch.setattr(kline_mod, "get_batch_size", lambda: 100)
    monkeypatch.setattr(kline_mod, "get_batch_sleep", lambda: 0)

    unadjustable = dl.get_etf_without_factor_codes(
        ["sh.510010", "sh.510050"]
    )
    assert unadjustable == {"sh.510010"}

    dl._download_kline_batch(
        ["sh.510010", "sh.510050"],
        "2024-01-01", "2024-01-03", "d", FIELDS, "all_stock_daily", 1, None,
        unadjustable_etf_codes=unadjustable,
    )

    # 无因子 ETF 不发请求；有因子 ETF 仍按 adj=1 下载。
    assert queries == ["sh.510050"]
    assert dl._checkpoint_data == {
        "table": "all_stock_daily",
        "adjustflag": 1,
        "last_code": "sh.510050",
    }


def test_batch_adjust_3_keeps_unadjustable_etf(monkeypatch, tmp_path):
    dl = _make_dl(tmp_path)
    _seed_securities(dl.conn)

    queries = []
    monkeypatch.setattr(
        dl, "query_with_retry",
        lambda func, **kwargs: queries.append(kwargs["code"]) or object(),
    )
    monkeypatch.setattr(dl, "save_df", lambda *a, **k: None)
    monkeypatch.setattr(dl, "get_last_downloaded", lambda *a, **k: None)
    monkeypatch.setattr(kline_mod, "fetch_all_rows", lambda rs: [])
    monkeypatch.setattr(kline_mod, "get_batch_size", lambda: 100)
    monkeypatch.setattr(kline_mod, "get_batch_sleep", lambda: 0)

    dl._download_kline_batch(
        ["sh.510010"],
        "2024-01-01", "2024-01-03", "d", FIELDS, "all_stock_daily", 3, None,
        unadjustable_etf_codes={"sh.510010"},
    )
    assert queries == ["sh.510010"]


def test_integrity_checker_expects_only_adj3_for_unadjustable_etf(tmp_path):
    path = tmp_path / "check.db"
    conn = sqlite3.connect(path)
    DBManager(str(path)).init_all_tables()
    conn.executemany(
        "INSERT INTO trade_dates (calendar_date, is_trading_day) VALUES (?, 1)",
        [("2024-01-02",), ("2024-01-03",)],
    )
    _seed_securities(conn)
    conn.executemany(
        "INSERT INTO all_stock_daily (code, date, adjustflag) VALUES (?, ?, ?)",
        [
            (code, day, flag)
            for code in ("sh.600000", "sh.510010", "sh.510050")
            for day in ("2024-01-02", "2024-01-03")
            for flag in (
                (1, 2, 3)
                if code != "sh.510010"
                else (3,)
            )
        ],
    )
    conn.commit()
    conn.close()

    checker = cdi.DataIntegrityChecker(path)
    assert checker.equity_codes == {"sh.600000"}
    assert checker.etf_codes == {"sh.510010", "sh.510050"}
    assert checker.etf_with_factor_codes == {"sh.510050"}

    daily = checker.check_L2_kline_coverage()["daily"]
    assert daily["adjustflag_3"]["fully_covered"] == 3
    assert daily["adjustflag_1"]["fully_covered"] == 2
    assert daily["adjustflag_2"]["fully_covered"] == 2
    assert not [
        rec for rec in checker.check_L2_kline_coverage()["low_coverage_stocks"]
        if rec["code"] == "sh.510010" and rec["freq"] == "daily"
    ]
