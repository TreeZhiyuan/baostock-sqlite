"""K 线阶段单只标的查询失败不得掀翻整趟下载。

2026-12-06 20:35 实测：服务端瞬时故障（连续返回「网络异常，请稍后再试」+
socket 超时+乱码字节），`query_with_retry` 三次重试后抛 RuntimeError，
`_download_kline_batch` 裸调无兜底，异常冲出 `main()`，整趟 download_all 崩溃
（设计文档 docs/superpowers/specs/2026-10-28-blacklist-guard-design.md 缺口 F）。

修复后的契约：
- 单只标的 RuntimeError → 记 warning、跳过、继续下一只；
- 失败标的不推进 checkpoint，下一趟会重试（不会永久漏采）；
- 失败清单在批次跑完后汇总告警。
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
    dl.logger = logging.getLogger("test_kline_query_failure")
    dl.new_rows = 0
    return dl


class _Rs:
    def __init__(self, code):
        self.code = code


def _run(dl, monkeypatch, *, codes, failing, rows_by_code=None):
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
    monkeypatch.setattr(dl, "save_df", lambda df, table, if_exists="append": saved.append(df))
    monkeypatch.setattr(dl, "get_last_downloaded", lambda table, code, adjustflag=None: None)
    monkeypatch.setattr(
        kline_mod, "fetch_all_rows", lambda rs: rows_by_code.get(rs.code, [])
    )
    monkeypatch.setattr(kline_mod, "get_batch_size", lambda: 100)
    monkeypatch.setattr(kline_mod, "get_batch_sleep", lambda: 0)

    total = dl._download_kline_batch(
        codes,
        "2020-01-01",
        "2026-12-04",
        "d",
        FIELDS,
        "all_stock_daily",
        1,
        None,
        ipo_dates={c: (None, None) for c in codes},
    )
    return queried, saved, total


def test_single_code_failure_does_not_abort_batch(monkeypatch, tmp_path):
    dl = _make_dl(tmp_path)
    queried, saved, total = _run(
        dl,
        monkeypatch,
        codes=["A", "B", "C"],
        failing={"B"},
        rows_by_code={
            "A": [["2026-12-04", "A", "1.0"]],
            "C": [["2026-12-04", "C", "3.0"]],
        },
    )

    # 失败标的不中断后续标的
    assert queried == ["A", "B", "C"]
    # 成功标的的数据照常落库
    assert total == 2
    assert len(saved) == 1
    assert sorted(saved[0]["code"].tolist()) == ["A", "C"]


def test_failed_code_does_not_advance_checkpoint(monkeypatch, tmp_path):
    dl = _make_dl(tmp_path)
    _run(dl, monkeypatch, codes=["A", "B"], failing={"B"})

    # checkpoint 停在最后一只成功标的；B 下趟仍会被重试
    assert dl._checkpoint_data == {
        "table": "all_stock_daily",
        "adjustflag": 1,
        "last_code": "A",
    }


def test_all_codes_failing_returns_zero_without_raising(monkeypatch, tmp_path):
    dl = _make_dl(tmp_path)
    queried, saved, total = _run(dl, monkeypatch, codes=["A", "B"], failing={"A", "B"})

    assert queried == ["A", "B"]
    assert total == 0
    assert saved == []
