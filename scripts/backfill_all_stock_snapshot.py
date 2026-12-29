#!/usr/bin/env python3
"""历史快照回填:一次性补齐 query_all_stock 的日级全市场名单快照。

背景:检查端 `_excluded_dates` 只能排除"有效快照覆盖日"里缺席名单的标的,
而每日快照(信号 A)只从上线日开始累积——上线前的历史尾部空窗(例如某 ETF
在快照上线前就已清算、日线停在一个历史日期)无法被排除,会被误报成假缺口。

本脚本按交易日补齐 [start, 最近交易日] 内所有缺失的历史名单快照,使检查端
能覆盖历史缺席日,消除这类历史假缺口。受 --budget 控制单次请求数,幂等可续传
(已有 is_valid=1 快照的日期自动跳过)。

用法:
    python scripts/backfill_all_stock_snapshot.py                 # 回填最近一年
    python scripts/backfill_all_stock_snapshot.py --start 2025-01-01
    python scripts/backfill_all_stock_snapshot.py --budget 100    # 单次最多 100 个交易日
    python scripts/backfill_all_stock_snapshot.py --dry-run       # 只看待回填区间,不发请求
"""

import argparse
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.config import DB_PATH
from src.downloaders.all_stock_downloader import AllStockDownloader

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("baostock")


def compute_backfill_days(
    trading_days: list[str],
    existing_valid: set[str],
    start: str,
    end_inclusive: str,
) -> list[str]:
    """返回待回填的交易日(升序):[start, end_inclusive] 内、且尚无有效快照。"""
    return [
        d for d in trading_days
        if start <= d <= end_inclusive and d not in existing_valid
    ]


def default_end_inclusive(trading_days: list[str], today: str) -> str:
    """默认回填上界(含):最近一个 <= today 的交易日;无则返回 today。"""
    past = [d for d in trading_days if d <= today]
    return past[-1] if past else today


def _load_days(dl: AllStockDownloader, today: str) -> tuple[list[str], set[str], dict[str, int]]:
    trading_days = [
        r[0] for r in dl.conn.execute(
            "SELECT calendar_date FROM trade_dates "
            "WHERE is_trading_day = 1 AND calendar_date <= ? ORDER BY calendar_date ASC",
            (today,),
        ).fetchall()
    ]
    known = {
        r[0]: r[1] for r in dl.conn.execute(
            "SELECT day, row_count FROM all_stock_snapshot WHERE is_valid = 1"
        ).fetchall()
    }
    return trading_days, set(known), known


def main() -> int:
    parser = argparse.ArgumentParser(description="历史全市场名单快照回填")
    parser.add_argument(
        "--start",
        help="回填起点日期 YYYY-MM-DD(默认:今天往前 366 天)",
    )
    parser.add_argument(
        "--end",
        help="回填上界日期 YYYY-MM-DD(含;默认:最近一个交易日)",
    )
    parser.add_argument(
        "--budget",
        type=int,
        default=None,
        help="单次最多回填的交易日数(默认无上限)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印待回填区间,不发请求",
    )
    args = parser.parse_args()

    today = date.today().isoformat()
    start = args.start or (date.today() - timedelta(days=366)).isoformat()

    with AllStockDownloader(str(DB_PATH), logger) as dl:
        trading_days, existing, known = _load_days(dl, today)
        end_inclusive = args.end or default_end_inclusive(trading_days, today)
        days = compute_backfill_days(trading_days, existing, start, end_inclusive)
        if args.budget:
            days = days[: args.budget]

        if not days:
            logger.info("无待回填交易日")
            return 0

        logger.info(
            "待回填 %d 个交易日: %s .. %s (上界含 %s)",
            len(days), days[0], days[-1], end_inclusive,
        )
        if args.dry_run:
            return 0

        # 续传起点:start 之前最近的已有有效快照行数(首次回填则为 None)
        prev_row_count: int | None = None
        earlier = [dd for dd in known if dd < days[0]]
        if earlier:
            prev_row_count = known[max(earlier)]

        ok = invalid = 0
        for i, d in enumerate(days, 1):
            if dl.backfill_all_stock(d, prev_row_count=prev_row_count):
                ok += 1
                row = dl.conn.execute(
                    "SELECT row_count FROM all_stock_snapshot WHERE day = ?", (d,)
                ).fetchone()
                prev_row_count = row[0] if row else prev_row_count
            else:
                invalid += 1
            if i % 50 == 0:
                logger.info("进度 %d/%d 有效 %d 无效 %d", i, len(days), ok, invalid)

        logger.info("回填完成: 有效 %d 无效 %d 请求 %d", ok, invalid, ok + invalid)
    return 0


if __name__ == "__main__":
    sys.exit(main())
