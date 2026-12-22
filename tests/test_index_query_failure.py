"""指数 K 线单只查询失败不得掀翻整趟下载（与 test_kline_query_failure.py 同源问题）。

`index_downloader.py` 的三处 `query_with_retry` 原本裸调，服务端抖动时
RuntimeError 直接冲出 `main()`。修复后：跳过该指数继续、不 mark_probed
（下趟重试）、批次结束汇总失败清单。
"""

import logging

import pytest

import src.downloaders.index_downloader as index_mod
from src.config import INDEX_DAILY_FIELDS, INDEX_WEEKLY_MONTHLY_FIELDS
from src.db_manager import DBManager
from src.downloaders.index_downloader import IndexDownloader


METHODS = {
    "daily": ("download_index_daily", "index_daily", INDEX_DAILY_FIELDS),
    "weekly": ("download_index_weekly", "index_weekly", INDEX_WEEKLY_MONTHLY_FIELDS),
    "monthly": ("download_index_monthly", "index_monthly", INDEX_WEEKLY_MONTHLY_FIELDS),
}


def _make_dl(tmp_path):
    dl = object.__new__(IndexDownloader)
    dl.db_path = tmp_path / "dl.db"
    DBManager(str(dl.db_path)).init_all_tables()
    dl._conn = None
    dl._limit_exceeded = True
    dl._interrupted = False
    dl.logger = logging.getLogger("test_index_query_failure")
    dl.new_rows = 0
    return dl


class _Rs:
    def __init__(self, code):
        self.code = code


def _row(date, code, ncols):
    return [date, code] + [""] * (ncols - 2)


def _run(dl, monkeypatch, method, *, codes, failing, rows_by_code=None):
    rows_by_code = rows_by_code or {}
    queried = []
    saved = []

    def fake_query(func, **kwargs):
        code = kwargs["code"]
        queried.append(code)
        if code in failing:
            raise RuntimeError(f"Query failed after 5 attempts: {kwargs}")
        return _Rs(code)

    monkeypatch.setattr(dl, "query_with_retry", fake_query)
    monkeypatch.setattr(dl, "save_df", lambda df, table, if_exists="append": saved.append(table))
    monkeypatch.setattr(
        dl, "get_last_downloaded",
        lambda table, code, date_column="date", adjustflag=None: None,
    )
    monkeypatch.setattr(index_mod, "fetch_all_rows",
                        lambda rs: rows_by_code.get(rs.code, []))
    monkeypatch.setattr(index_mod, "get_batch_sleep", lambda: 0)

    method_name, _, _ = METHODS[method]
    total = getattr(dl, method_name)(codes, "2006-01-01", "2026-12-04")
    return queried, saved, total


@pytest.mark.parametrize("method", ["daily", "weekly", "monthly"])
def test_single_index_failure_does_not_abort(monkeypatch, tmp_path, method):
    dl = _make_dl(tmp_path)
    ncols = len(METHODS[method][2].split(","))
    queried, saved, total = _run(
        dl, monkeypatch, method,
        codes=["A", "B", "C"],
        failing={"B"},
        rows_by_code={
            "A": [_row("2026-12-04", "A", ncols)],
            "C": [_row("2026-12-04", "C", ncols)],
        },
    )

    assert queried == ["A", "B", "C"]  # 失败不中断后续
    assert total == 2
    # 指数是逐只落库（不攒批），A 与 C 各存一次
    assert saved == [METHODS[method][1], METHODS[method][1]]


@pytest.mark.parametrize("method", ["daily", "weekly", "monthly"])
def test_failed_index_not_marked_probed(monkeypatch, tmp_path, method):
    dl = _make_dl(tmp_path)
    table = METHODS[method][1]
    _run(dl, monkeypatch, method, codes=["A"], failing={"A"})

    # 失败标的不得标记"今日已探"，否则下趟永久跳过
    assert dl.is_probed_today("zero_new", f"{table}|A") is False


@pytest.mark.parametrize("method", ["daily", "weekly", "monthly"])
def test_all_index_failing_returns_zero_without_raising(monkeypatch, tmp_path, method):
    dl = _make_dl(tmp_path)
    queried, saved, total = _run(
        dl, monkeypatch, method, codes=["A", "B"], failing={"A", "B"}
    )

    assert queried == ["A", "B"]
    assert total == 0
    assert saved == []
