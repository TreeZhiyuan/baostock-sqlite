#!/usr/bin/env python3
"""停牌/无数据/清算状态的人工干预与管理 CLI。

命令：
    python scripts/manage_stock_state.py list                 # 列出全部状态
    python scripts/manage_stock_state.py confirm <code> <state> [--data-end DATE]
                                                              # 人工确认状态
    python scripts/manage_stock_state.py revoke <code>        # 撤销某标的的状态
    python scripts/manage_stock_state.py migrate              # 复牌迁移(清 tradeStatus=1 的状态)
    python scripts/manage_stock_state.py detect               # 识别候选(只读,不改库)
    python scripts/manage_stock_state.py probe [--budget N]   # 零行探测确认缺席候选
    python scripts/manage_stock_state.py preflight            # 上线前预检(P1~P4)

state 取值: SUSPENDED / NO_DATA / TERMINATED
"""

import argparse
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.config import DB_PATH
from src.config_loader import (
    get_kline_adjustflags,
    get_min_confirmations,
    get_presence_tracked_types,
)
from src.utils.trade_state import (
    TradeStateStore,
    StockStateDetector,
    STATE_SUSPENDED,
    STATE_NO_DATA,
    STATE_TERMINATED,
    STATE_SOURCE_MANUAL,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

VALID_STATES = {STATE_SUSPENDED, STATE_NO_DATA, STATE_TERMINATED}


def cmd_list(store: TradeStateStore) -> int:
    states = store.all_states()
    if not states:
        print("(无状态记录)")
        return 0
    print(f"{'code':<12} {'state':<12} {'data_end_date':<14} {'type':<5}")
    print("-" * 48)
    for code in sorted(states):
        s = states[code]
        print(f"{code:<12} {s['state']:<12} {s['data_end_date']:<14} {s['type']}")
    print(f"\n共 {len(states)} 条")
    return 0


def cmd_confirm(store: TradeStateStore, code: str, state: str, data_end: str | None) -> int:
    if state not in VALID_STATES:
        print(f"非法 state: {state} (可选 {sorted(VALID_STATES)})")
        return 2
    last = store.last_data_date(code)
    end = data_end or last
    if not end:
        print(f"{code} 在 all_stock_daily 中无数据,无法推断 data_end_date;"
              f"请用 --data-end 指定")
        return 2
    detector = StockStateDetector(str(DB_PATH))
    type_ = detector._stock_type(code)
    store.upsert_state(
        code, type_, state, end,
        first_missing_day=end,
        last_evidence_day=date.today().isoformat(),
        confirmations=get_min_confirmations(),
        next_probe_date=None,
        source=STATE_SOURCE_MANUAL,
        note="manual confirm",
    )
    print(f"已确认 {code} -> {state} (data_end_date={end})")
    return 0


def cmd_revoke(store: TradeStateStore, code: str) -> int:
    ok = store.delete_state(code)
    print(f"{code}: {'已撤销' if ok else '无状态记录'}")
    return 0


def cmd_migrate(detector: StockStateDetector) -> int:
    n = detector.migrate_resumed()
    print(f"复牌迁移: 清除 {n} 条状态")
    return 0


def cmd_detect(detector: StockStateDetector) -> int:
    candidates = detector.detect_candidates()
    if not candidates:
        print("(无候选; 需至少 %d 个连续有效快照日)" % get_min_confirmations())
        return 0
    for c in candidates:
        print(f"{c['code']:<12} {c['kind']:<10} data_end={c['data_end_date']} "
              f"first_missing={c['first_missing_day']}")
    print(f"\n共 {len(candidates)} 个候选")
    return 0


def cmd_probe(detector: StockStateDetector, budget: int) -> int:
    import baostock as bs
    from src.utils.helpers import fetch_all_rows

    def _probe(code, start, end, adjustflag):
        rs = bs.query_history_k_data_plus(
            code=code,
            fields="date,code,open,high,low,close,volume,amount,adjustflag",
            start_date=start, end_date=end,
            frequency="d", adjustflag=str(adjustflag),
        )
        return fetch_all_rows(rs)

    candidates = [c for c in detector.detect_candidates() if c["kind"] == "absent"]
    if not candidates:
        print("(无缺席候选)")
        return 0

    bs.login()
    confirmed = 0
    try:
        for c in candidates[:budget]:
            flags = get_kline_adjustflags("daily")
            ok = detector.confirm_no_data(
                c["code"], flags, _probe, c["first_missing_day"]
            )
            print(f"{c['code']}: {'确认 NO_DATA' if ok else '未确认(有数据或探测失败)'}")
            if ok:
                confirmed += 1
    finally:
        bs.logout()
    print(f"\n确认 {confirmed} 只")
    return 0


def cmd_preflight(store: TradeStateStore) -> int:
    """上线前预检(§8):只读,打印结论。"""
    import baostock as bs
    from src.utils.helpers import fetch_all_rows
    from src.config import INDEX_CODES

    print("=== 预检 P1~P4 (只读) ===")
    days = store.valid_snapshot_days()
    print(f"P0: 当前有效快照日 {len(days)} 天; 名单覆盖类型 {get_presence_tracked_types()}")

    bs.login()
    try:
        # P1: 90 个交易日前是否可取
        from datetime import date as _date
        target = _date.today() - timedelta(days=90)
        rs = bs.query_all_stock(target.isoformat())
        rows = fetch_all_rows(rs)
        print(f"P1 历史(90日前)可取: rows={len(rows)} -> {'通过' if rows else '不通过(只能从上线日积累)'}")

        # P2: 基准代码与 ETF 抽样 tradeStatus
        codes_present = {r[0] for r in rows}
        bench = ["sh.000001", "sz.000001"]
        print(f"P2 基准代码存在: {[c for c in bench if c in codes_present]}")
    finally:
        bs.logout()
    print("提示: P2(ETF tradeStatus 正确性)/P3(目标标的名单消失起点)/P4(tradeStatus=0 当日是否有 K 线行)")
    print("      需对照实际库抽样验证;preflight 仅给出 P1 与基准代码检查。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="停牌/无数据/清算状态管理")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="列出全部状态")
    p_confirm = sub.add_parser("confirm", help="人工确认状态")
    p_confirm.add_argument("code")
    p_confirm.add_argument("state", help="SUSPENDED/NO_DATA/TERMINATED")
    p_confirm.add_argument("--data-end", help="最后有效数据日(默认取库内 MAX(date))")
    p_revoke = sub.add_parser("revoke", help="撤销状态")
    p_revoke.add_argument("code")
    sub.add_parser("migrate", help="复牌迁移")
    sub.add_parser("detect", help="识别候选(只读)")
    p_probe = sub.add_parser("probe", help="零行探测确认缺席候选")
    p_probe.add_argument("--budget", type=int, default=None)
    sub.add_parser("preflight", help="上线前预检")

    args = parser.parse_args()

    store = TradeStateStore(str(DB_PATH))
    try:
        if args.cmd == "list":
            return cmd_list(store)
        if args.cmd == "confirm":
            return cmd_confirm(store, args.code, args.state, args.data_end)
        if args.cmd == "revoke":
            return cmd_revoke(store, args.code)
        if args.cmd == "migrate":
            return cmd_migrate(StockStateDetector(str(DB_PATH)))
        if args.cmd == "detect":
            return cmd_detect(StockStateDetector(str(DB_PATH)))
        if args.cmd == "probe":
            budget = args.budget or 50
            return cmd_probe(StockStateDetector(str(DB_PATH)), budget)
        if args.cmd == "preflight":
            return cmd_preflight(store)
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
