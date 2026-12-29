"""停牌感知完整度排查的单元测试。

覆盖:
- 检查端:停牌(名单内 tradeStatus=0)仍期望有行、名单缺席不期望有行、
  状态 data_end_date 截断尾部、历史中间空洞不掩盖。
- 状态层:候选识别、复牌迁移、零行探测确认、安全失效。

全部在 tmp_path 小库上进行,绝不接触 data/baostock.db。
"""

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from src.db_manager import DBManager
from src.utils.trade_state import (
    TradeStateStore,
    StockStateDetector,
    run_daily_state_detection,
    STATE_SUSPENDED,
    STATE_NO_DATA,
    STATE_TERMINATED,
)
import check_data_integrity as ci


TRADING_DAYS = [
    "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08",
    "2026-01-09", "2026-01-12", "2026-01-13", "2026-01-14",
]
NOW = "2026-01-01 00:00:00"


# ---------------------------------------------------------------------------
# 建库辅助
# ---------------------------------------------------------------------------
def _make_db(path: Path) -> None:
    db = DBManager(str(path))
    db.init_all_tables()
    conn = db.get_connection()
    for d in TRADING_DAYS:
        conn.execute(
            "INSERT INTO trade_dates (calendar_date, is_trading_day) VALUES (?, 1)",
            (d,),
        )
    conn.commit()
    db.close()


def _add_stock(conn: sqlite3.Connection, code: str, ipo: str, type_: int = 1) -> None:
    conn.execute(
        "INSERT INTO stock_basic (code, code_name, ipo_date, out_date, type, status) "
        "VALUES (?, ?, ?, '', ?, 1)",
        (code, code, ipo, type_),
    )


def _add_daily(conn: sqlite3.Connection, code: str, dates: list[str]) -> None:
    for d in dates:
        conn.execute(
            "INSERT INTO all_stock_daily (code, date, adjustflag) VALUES (?, ?, 3)",
            (code, d),
        )


def _add_snapshot(conn: sqlite3.Connection, day: str, present: dict) -> None:
    """present: {code: trade_status}。写入 all_stock_snapshot + all_stock。"""
    normal = sum(1 for v in present.values() if v == 1)
    suspended = sum(1 for v in present.values() if v == 0)
    conn.execute(
        "INSERT INTO all_stock_snapshot "
        "(day, fetched_at, row_count, normal_count, suspended_count, is_valid, error_msg) "
        "VALUES (?, ?, ?, ?, ?, 1, NULL)",
        (day, NOW, len(present), normal, suspended),
    )
    for code, ts in present.items():
        conn.execute(
            "INSERT INTO all_stock (code, trade_status, code_name, day, update_time) "
            "VALUES (?, ?, ?, ?, ?)",
            (code, ts, code, day, NOW),
        )


def _build_scenario(path: Path) -> None:
    """构造:1 只正常股、1 只停牌股、1 只清算/无数据股 + 1 只中间空洞股。"""
    _make_db(path)
    conn = sqlite3.connect(str(path))
    _add_stock(conn, "sh.000001", "2026-01-05")
    _add_stock(conn, "sh.600000", "2026-01-05")  # 停牌
    _add_stock(conn, "sh.600001", "2026-01-05")  # 清算/无数据
    _add_stock(conn, "sh.600002", "2026-01-05")  # 中间空洞
    conn.commit()

    # K 线
    _add_daily(conn, "sh.000001", TRADING_DAYS)
    _add_daily(conn, "sh.600000", TRADING_DAYS[:3])          # 停牌后无数据(截断)
    _add_daily(conn, "sh.600001", TRADING_DAYS[:2])          # 清算后无数据
    _add_daily(conn, "sh.600002", TRADING_DAYS[:1] + TRADING_DAYS[2:])  # 缺 01-06
    conn.commit()

    # 快照:8 个有效快照日
    for i, d in enumerate(TRADING_DAYS):
        present = {"sh.000001": 1, "sh.600002": 1}
        if i < 3:
            present["sh.600000"] = 1
        else:
            present["sh.600000"] = 0  # 停牌
        if i < 2:
            present["sh.600001"] = 1
        # 否则 sh.600001 缺席名单(清算)
        _add_snapshot(conn, d, present)
    conn.commit()

    # 状态表
    store = TradeStateStore(str(path))
    store.upsert_state(
        "sh.600000", 1, STATE_SUSPENDED, TRADING_DAYS[2],
        first_missing_day=TRADING_DAYS[3], confirmations=2,
        source="snapshot",
    )
    store.upsert_state(
        "sh.600001", 1, STATE_NO_DATA, TRADING_DAYS[1],
        first_missing_day=TRADING_DAYS[2], confirmations=2,
        source="probe",
    )
    store.close()
    conn.close()


# ---------------------------------------------------------------------------
# 检查端测试
# ---------------------------------------------------------------------------
def test_effective_end_truncates_by_state(tmp_path):
    _build_scenario(tmp_path / "s.db")
    checker = ci.DataIntegrityChecker(tmp_path / "s.db", check_date="2026-01-14")
    try:
        assert checker._effective_end(checker.stocks["sh.000001"]) == "2026-01-14"
        assert checker._effective_end(checker.stocks["sh.600000"]) == "2026-01-07"
        assert checker._effective_end(checker.stocks["sh.600001"]) == "2026-01-06"
    finally:
        checker.close()


def test_excluded_dates_only_for_absent(tmp_path):
    _build_scenario(tmp_path / "s.db")
    checker = ci.DataIntegrityChecker(tmp_path / "s.db", check_date="2026-01-14")
    try:
        # 正常股与停牌股(名单内 tradeStatus=0)都不排除
        assert checker._excluded_dates("sh.000001") == set()
        assert checker._excluded_dates("sh.600000") == set()
        # 清算股从 01-07 起缺席名单 → 排除
        assert checker._excluded_dates("sh.600001") == set(TRADING_DAYS[2:])
    finally:
        checker.close()


def test_expected_periods_truncated(tmp_path):
    _build_scenario(tmp_path / "s.db")
    checker = ci.DataIntegrityChecker(tmp_path / "s.db", check_date="2026-01-14")
    try:
        assert checker._expected_periods("sh.000001", "daily") == 8
        assert checker._expected_periods("sh.600000", "daily") == 3  # 截断到 01-07
        assert checker._expected_periods("sh.600001", "daily") == 2  # 截断+缺席排除
    finally:
        checker.close()


def test_l3_no_tail_gap_for_suspended_and_no_data(tmp_path):
    _build_scenario(tmp_path / "s.db")
    checker = ci.DataIntegrityChecker(tmp_path / "s.db", check_date="2026-01-14")
    try:
        l3 = checker.check_L3_kline_gaps()
        gap_codes = {g["code"] for g in l3["daily"]}
        # 停牌/清算股不产生尾部假缺口
        assert "sh.600000" not in gap_codes
        assert "sh.600001" not in gap_codes
        # 进入排除清单
        assert "sh.600000" in {e["code"] for e in l3["excluded_suspended"]}
        assert "sh.600001" in {e["code"] for e in l3["excluded_no_data"]}
    finally:
        checker.close()


def test_l3_middle_gap_still_reported(tmp_path):
    _build_scenario(tmp_path / "s.db")
    checker = ci.DataIntegrityChecker(tmp_path / "s.db", check_date="2026-01-14")
    try:
        l3 = checker.check_L3_kline_gaps()
        gap_by_code = {g["code"]: g for g in l3["daily"]}
        # 历史中间空洞(<= 数据末段)必须照常报
        assert "sh.600002" in gap_by_code
        assert "2026-01-06" in gap_by_code["sh.600002"]["missing_dates"]
    finally:
        checker.close()


def test_empty_state_tables_degrades_to_status_quo(tmp_path):
    """状态表/快照表为空时,检查端退化为现状(不截断、不排除)。"""
    _make_db(tmp_path / "s.db")
    conn = sqlite3.connect(str(tmp_path / "s.db"))
    _add_stock(conn, "sh.000001", "2026-01-05")
    _add_daily(conn, "sh.000001", TRADING_DAYS[:5])
    conn.commit()
    conn.close()
    checker = ci.DataIntegrityChecker(tmp_path / "s.db", check_date="2026-01-14")
    try:
        assert checker.valid_snapshot_days == set()
        assert checker.trade_states == {}
        # 无状态表 → expected 仍按 expected_cutoff 计算
        assert checker._effective_end(checker.stocks["sh.000001"]) == "2026-01-14"
    finally:
        checker.close()


# ---------------------------------------------------------------------------
# 状态层测试
# ---------------------------------------------------------------------------
def test_store_upsert_and_delete(tmp_path):
    _make_db(tmp_path / "s.db")
    store = TradeStateStore(str(tmp_path / "s.db"))
    try:
        store.upsert_state("sh.000001", 1, STATE_SUSPENDED, "2026-01-07")
        st = store.get_state("sh.000001")
        assert st["state"] == STATE_SUSPENDED
        assert st["data_end_date"] == "2026-01-07"
        assert store.delete_state("sh.000001") is True
        assert store.get_state("sh.000001") is None
    finally:
        store.close()


def test_migrate_resumed_clears_state(tmp_path):
    _make_db(tmp_path / "s.db")
    conn = sqlite3.connect(str(tmp_path / "s.db"))
    _add_stock(conn, "sh.000001", "2026-01-05")
    _add_snapshot(conn, TRADING_DAYS[0], {"sh.000001": 1})
    conn.commit()
    conn.close()

    store = TradeStateStore(str(tmp_path / "s.db"))
    store.upsert_state("sh.000001", 1, STATE_SUSPENDED, "2026-01-07")
    store.close()

    detector = StockStateDetector(str(tmp_path / "s.db"))
    try:
        assert detector.migrate_resumed() == 1
        assert detector.get_state("sh.000001") is None
    finally:
        detector.close()


def test_detect_candidates_suspended_and_absent(tmp_path):
    _make_db(tmp_path / "s.db")
    conn = sqlite3.connect(str(tmp_path / "s.db"))
    _add_stock(conn, "sh.600000", "2026-01-05")  # 停牌
    _add_stock(conn, "sh.600001", "2026-01-05")  # 缺席
    _add_stock(conn, "sh.000001", "2026-01-05")  # 正常
    _add_daily(conn, "sh.600000", TRADING_DAYS[:1])
    _add_daily(conn, "sh.600001", TRADING_DAYS[:1])
    # 最近 2 个有效快照日:sh.600000 tradeStatus=0;sh.600001 缺席;sh.000001 正常
    for d in TRADING_DAYS[-2:]:
        _add_snapshot(conn, d, {"sh.600000": 0, "sh.000001": 1})
    conn.commit()
    conn.close()

    detector = StockStateDetector(str(tmp_path / "s.db"))
    try:
        candidates = detector.detect_candidates()
        by_code = {c["code"]: c for c in candidates}
        assert by_code["sh.600000"]["kind"] == "suspended"
        assert by_code["sh.600001"]["kind"] == "absent"
        assert "sh.000001" not in by_code
    finally:
        detector.close()


def test_confirm_no_data_with_probe(tmp_path):
    _make_db(tmp_path / "s.db")
    conn = sqlite3.connect(str(tmp_path / "s.db"))
    _add_stock(conn, "sh.600001", "2026-01-05")
    _add_daily(conn, "sh.600001", TRADING_DAYS[:1])  # 数据止于 01-05
    # 有效快照:01-08、01-09 均缺席(触发 last_valid_snapshot_day)
    _add_snapshot(conn, TRADING_DAYS[3], {"sh.999999": 1})
    _add_snapshot(conn, TRADING_DAYS[4], {"sh.999999": 1})
    conn.commit()
    conn.close()

    detector = StockStateDetector(str(tmp_path / "s.db"))
    try:
        # 第一次探测:confirmations=1,未达标(pending)
        ok1 = detector.confirm_no_data(
            "sh.600001", [1, 2, 3],
            lambda code, s, e, f: [], "2026-01-08",
        )
        assert ok1 is False  # 未达 min_confirmations
        assert detector.confirmed_states() == {}  # pending 不生效

        # 第二次探测:confirmations=2,确认生效
        ok2 = detector.confirm_no_data(
            "sh.600001", [1, 2, 3],
            lambda code, s, e, f: [], "2026-01-08",
        )
        assert ok2 is True
        st = detector.get_state("sh.600001")
        assert st["state"] == STATE_NO_DATA
        assert st["confirmations"] == get_min_conf()
        assert "sh.600001" in detector.confirmed_states()
    finally:
        detector.close()


def test_confirm_no_data_aborts_when_rows_returned(tmp_path):
    _make_db(tmp_path / "s.db")
    conn = sqlite3.connect(str(tmp_path / "s.db"))
    _add_stock(conn, "sh.600001", "2026-01-05")
    _add_daily(conn, "sh.600001", TRADING_DAYS[:1])
    _add_snapshot(conn, TRADING_DAYS[3], {"sh.999999": 1})
    _add_snapshot(conn, TRADING_DAYS[4], {"sh.999999": 1})
    conn.commit()
    conn.close()

    detector = StockStateDetector(str(tmp_path / "s.db"))
    try:
        # probe 返回 1 行 → 不确认
        ok = detector.confirm_no_data(
            "sh.600001", [3],
            lambda code, s, e, f: [["2026-01-08", code]], "2026-01-08",
        )
        assert ok is False
        assert detector.get_state("sh.600001") is None
    finally:
        detector.close()


def test_etf_type5_treated_same_as_equity(tmp_path):
    """ETF(type=5)与股票(type=1)停牌/缺席识别走同一路径(类型无差别)。"""
    _make_db(tmp_path / "s.db")
    conn = sqlite3.connect(str(tmp_path / "s.db"))
    _add_stock(conn, "sh.510300", "2026-01-05", type_=5)  # ETF
    _add_daily(conn, "sh.510300", TRADING_DAYS[:3])
    # 前 3 日 tradeStatus=1,后 5 日 tradeStatus=0(停牌,仍期望有行)
    for i, d in enumerate(TRADING_DAYS):
        ts = 1 if i < 3 else 0
        _add_snapshot(conn, d, {"sh.510300": ts})
    conn.commit()
    conn.close()
    checker = ci.DataIntegrityChecker(tmp_path / "s.db", check_date="2026-01-14")
    try:
        assert "sh.510300" in checker.etf_codes
        # 停牌(名单内 tradeStatus=0)不排除 → 仍期望有行
        assert checker._excluded_dates("sh.510300") == set()
        assert checker._expected_periods("sh.510300", "daily") == 8
    finally:
        checker.close()


def get_min_conf() -> int:
    from src.config_loader import get_min_confirmations
    return get_min_confirmations()


# ---------------------------------------------------------------------------
# 每日自动编排 run_daily_state_detection 测试
# ---------------------------------------------------------------------------
def test_run_daily_detection_confirms_suspended(tmp_path):
    """编排:停牌候选直接写 SUSPENDED(名单已给 tradeStatus=0,无需零行探测)。"""
    _make_db(tmp_path / "s.db")
    conn = sqlite3.connect(str(tmp_path / "s.db"))
    _add_stock(conn, "sh.600000", "2026-01-05")
    _add_daily(conn, "sh.600000", TRADING_DAYS[:1])  # 数据止于 01-05
    for d in TRADING_DAYS[-2:]:  # 最近 2 个有效快照日停牌
        _add_snapshot(conn, d, {"sh.600000": 0})
    conn.commit()
    conn.close()

    stats = run_daily_state_detection(tmp_path / "s.db", probe_fn=None)
    assert stats["suspended"] == 1
    store = TradeStateStore(str(tmp_path / "s.db"))
    try:
        assert store.get_state("sh.600000")["state"] == STATE_SUSPENDED
    finally:
        store.close()


def test_run_daily_detection_confirms_no_data(tmp_path):
    """编排:缺席候选零行探测,跨日累计到 min_confirmations 才确认。"""
    _make_db(tmp_path / "s.db")
    conn = sqlite3.connect(str(tmp_path / "s.db"))
    _add_stock(conn, "sh.600001", "2026-01-05")
    _add_daily(conn, "sh.600001", TRADING_DAYS[:1])  # 数据止于 01-05
    for d in TRADING_DAYS[-2:]:  # 最近 2 个有效快照日均缺席(仅 sh.999999 在名单)
        _add_snapshot(conn, d, {"sh.999999": 1})
    conn.commit()
    conn.close()

    probe = lambda code, s, e, f: []  # noqa: E731
    stats1 = run_daily_state_detection(tmp_path / "s.db", probe_fn=probe)
    assert stats1["no_data"] == 0
    assert stats1["pending"] == 1  # 第一次仅 pending

    stats2 = run_daily_state_detection(tmp_path / "s.db", probe_fn=probe)
    assert stats2["no_data"] == 1  # 第二次达标确认
    store = TradeStateStore(str(tmp_path / "s.db"))
    try:
        assert store.get_state("sh.600001")["state"] == STATE_NO_DATA
    finally:
        store.close()


def test_run_daily_detection_skips_unexpired(tmp_path):
    """编排:已确认且未到期的状态不重复探测(requests=0)。"""
    from datetime import date, timedelta

    _make_db(tmp_path / "s.db")
    conn = sqlite3.connect(str(tmp_path / "s.db"))
    _add_stock(conn, "sh.600001", "2026-01-05")
    _add_daily(conn, "sh.600001", TRADING_DAYS[:1])
    for d in TRADING_DAYS[-2:]:
        _add_snapshot(conn, d, {"sh.999999": 1})
    conn.commit()
    conn.close()

    store = TradeStateStore(str(tmp_path / "s.db"))
    store.upsert_state(
        "sh.600001", 1, STATE_NO_DATA, TRADING_DAYS[0],
        confirmations=2,
        next_probe_date=(date.today() + timedelta(days=10)).isoformat(),
        source="probe",
    )
    store.close()

    calls = []

    def probe(code, s, e, f):
        calls.append(code)
        return []

    stats = run_daily_state_detection(tmp_path / "s.db", probe_fn=probe)
    assert calls == []  # 未到期,不重复探测
    assert stats["requests"] == 0


class _FakeDl:
    """fake downloader:query_with_retry 记录 kwargs,fetch_all_rows 按 adjustflag 返回。"""

    def __init__(self, rows_by_flag=None):
        self.rows_by_flag = rows_by_flag or {}
        self._last_kwargs = {}

    def query_with_retry(self, func, **kwargs):
        self._last_kwargs = kwargs
        return object()

    def fetch_all_rows(self, rs):
        flag = int(self._last_kwargs.get("adjustflag", "3"))
        return self.rows_by_flag.get(flag, [])


def test_fix_gaps_confirm_no_data_after_empty(tmp_path):
    """fix_data_gaps 反哺:重下 0 行 → 跨日累计到阈值写 NO_DATA(尾部缺口,复用证据不重复探测)。"""
    import fix_data_gaps as fg

    _make_db(tmp_path / "s.db")
    conn = sqlite3.connect(str(tmp_path / "s.db"))
    _add_stock(conn, "sh.600001", "2026-01-05")
    _add_daily(conn, "sh.600001", TRADING_DAYS[:1])
    for d in TRADING_DAYS[-2:]:
        _add_snapshot(conn, d, {"sh.999999": 1})
    conn.commit()
    conn.close()

    dl = _FakeDl({1: [], 2: [], 3: []})
    # 尾部缺口:缺失日(01-06, 01-07)均晚于库内最后数据日(01-05)
    missing_dates = ["2026-01-06", "2026-01-07"]
    assert fg._confirm_no_data_after_empty(
        dl, "sh.600001", missing_dates, db_path=tmp_path / "s.db"
    ) is False  # 第一次 pending
    assert fg._confirm_no_data_after_empty(
        dl, "sh.600001", missing_dates, db_path=tmp_path / "s.db"
    ) is True  # 第二次确认
    store = TradeStateStore(str(tmp_path / "s.db"))
    try:
        assert store.get_state("sh.600001")["state"] == STATE_NO_DATA
    finally:
        store.close()


def test_confirm_no_data_already_probed_skips_probe(tmp_path):
    """尾部缺口 already_probed=True 跳过重复零行探测(配额节省),仅累计确认。"""
    _make_db(tmp_path / "s.db")
    conn = sqlite3.connect(str(tmp_path / "s.db"))
    _add_stock(conn, "sh.600001", "2026-01-05")
    _add_daily(conn, "sh.600001", TRADING_DAYS[:1])
    _add_snapshot(conn, TRADING_DAYS[3], {"sh.999999": 1})
    _add_snapshot(conn, TRADING_DAYS[4], {"sh.999999": 1})
    conn.commit()
    conn.close()

    detector = StockStateDetector(str(tmp_path / "s.db"))
    try:
        calls = []

        def probe(code, s, e, f):
            calls.append(code)
            return []

        ok = detector.confirm_no_data(
            "sh.600001", [1, 2, 3], probe, "2026-01-08", already_probed=True
        )
        assert calls == []  # 未发任何探测请求
        assert ok is False  # 第一次仅 pending
    finally:
        detector.close()


def test_detect_candidates_single_day_suspended(tmp_path):
    """冷启动:仅 1 个有效快照日即可识别停牌候选(单日 tradeStatus=0)。"""
    _make_db(tmp_path / "s.db")
    conn = sqlite3.connect(str(tmp_path / "s.db"))
    _add_stock(conn, "sh.600000", "2026-01-05")  # 停牌
    _add_daily(conn, "sh.600000", TRADING_DAYS[:1])
    _add_snapshot(conn, TRADING_DAYS[0], {"sh.600000": 0})  # 仅 1 天
    conn.commit()
    conn.close()

    detector = StockStateDetector(str(tmp_path / "s.db"))
    try:
        candidates = detector.detect_candidates()
        by_code = {c["code"]: c for c in candidates}
        assert by_code["sh.600000"]["kind"] == "suspended"
    finally:
        detector.close()
