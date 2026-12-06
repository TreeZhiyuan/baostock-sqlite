"""Unit tests for newly-listed stock skip in KlineDownloader.

Regression for: a stock/ETF whose IPO (listing) date is later than the phase's
end_date (e.g. monthly K-line's "completeness guard" caps end_date to the last
day of the previous month) used to emit a query with start_date > end_date,
which BaoStock rejects with error 10004009, and query_with_retry then raised
RuntimeError after 3 attempts.

The fix skips such symbols (no K-line exists in that window) and adds a
defensive guard for any inverted start > end range.
"""

import logging

from src.db_manager import DBManager
from src.downloaders.kline_downloader import KlineDownloader
import src.downloaders.kline_downloader as kline_mod


FIELDS = "date,code,open"


def _make_dl(tmp_path):
    dl = object.__new__(KlineDownloader)
    dl.db_path = tmp_path / "dl.db"
    DBManager(str(dl.db_path)).init_all_tables()
    dl._conn = None
    dl._limit_exceeded = True
    dl._interrupted = False
    dl.logger = logging.getLogger("test_newly_listed_skip")
    dl.new_rows = 0
    return dl


class _Rs:
    def __init__(self, code):
        self.code = code


def _run(dl, monkeypatch, *, codes, start_date, end_date, ipo_dates, last):
    queries = []

    def fake_query(func, **kwargs):
        queries.append((kwargs["code"], kwargs["start_date"], kwargs["end_date"]))
        return _Rs(kwargs["code"])

    monkeypatch.setattr(dl, "query_with_retry", fake_query)
    monkeypatch.setattr(dl, "save_df", lambda df, table, if_exists="append": None)
    monkeypatch.setattr(
        dl, "get_last_downloaded",
        lambda table, code, adjustflag=None: last.get(code),
    )
    monkeypatch.setattr(kline_mod, "fetch_all_rows", lambda rs: [])
    monkeypatch.setattr(kline_mod, "get_batch_size", lambda: 100)
    monkeypatch.setattr(kline_mod, "get_batch_sleep", lambda: 0)

    total = dl._download_kline_batch(
        codes, start_date, end_date, "m", FIELDS, "all_stock_monthly",
        1, None, ipo_dates=ipo_dates,
    )
    return queries, total


def test_newly_listed_after_end_date_skips_query(monkeypatch, tmp_path):
    """IPO 日晚于终点(月线压到上月末)时,不发请求、直接跳过。"""
    dl = _make_dl(tmp_path)
    queries, total = _run(
        dl, monkeypatch,
        codes=["A"],
        start_date="2000-01-01",
        end_date="2026-11-30",
        ipo_dates={"A": ("2026-12-04", None)},
        last={"A": None},
    )
    assert queries == []
    assert total == 0
    assert dl._checkpoint_data == {
        "table": "all_stock_monthly",
        "adjustflag": 1,
        "last_code": "A",
    }


def test_newly_listed_on_end_date_still_fetches(monkeypatch, tmp_path):
    """IPO 日恰为终点(区间边界)时,仍正常发起请求。"""
    dl = _make_dl(tmp_path)
    queries, total = _run(
        dl, monkeypatch,
        codes=["A"],
        start_date="2000-01-01",
        end_date="2026-11-30",
        ipo_dates={"A": ("2026-11-30", None)},
        last={"A": None},
    )
    assert [q[0] for q in queries] == ["A"]


def test_newly_listed_before_end_date_fetches_with_ipo_floor(monkeypatch, tmp_path):
    """IPO 日早于终点时,正常发起请求且起点取 max(config_start, ipo)。"""
    dl = _make_dl(tmp_path)
    queries, total = _run(
        dl, monkeypatch,
        codes=["A"],
        start_date="2000-01-01",
        end_date="2026-11-30",
        ipo_dates={"A": ("2026-11-20", None)},
        last={"A": None},
    )
    assert len(queries) == 1
    assert queries[0][1] == "2026-11-20"  # start_date = ipo


def test_start_after_end_skips_query_defensive(monkeypatch, tmp_path):
    """兜底:即使无 IPO 信息,起点晚于终点也不发请求(防御配置/调用错误)。"""
    dl = _make_dl(tmp_path)
    queries, total = _run(
        dl, monkeypatch,
        codes=["A"],
        start_date="2026-12-04",
        end_date="2026-11-30",
        ipo_dates={},
        last={"A": None},
    )
    assert queries == []
    assert total == 0
