"""一次性补拉 ETF 复权因子。

背景：ETF 复权因子此前因 update_daily.py 增量路径用"最近交易日+1"作 start_date，
历史复权因子从未被拉取，库里 ETF 复权因子缺失。本脚本用全量起点 2007-01-01
对全部在市 ETF(type=5) 调用 download_adjust_factor 补回。

用法：
    python scripts/backfill_etf_adjust_factor.py
"""
import sys
import sqlite3
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.config import DB_PATH
from src.config_loader import get_financial_start_year
from src.utils.helpers import setup_logging
from src.downloaders.dividend_downloader import DividendDownloader


def main():
    logger = setup_logging("baostock")
    logger.info("=== Backfill ETF adjust_factor ===")

    conn = sqlite3.connect(str(DB_PATH))
    etf_codes = [
        row[0]
        for row in conn.execute(
            "SELECT code FROM stock_basic WHERE CAST(type AS INTEGER)=5 AND status='1'"
        ).fetchall()
    ]
    conn.close()
    logger.info(f"在市 ETF 总数: {len(etf_codes)}")

    start_date = f"{get_financial_start_year()}-01-01"
    with DividendDownloader(str(DB_PATH), logger) as dl:
        n = dl.download_adjust_factor(etf_codes, start_date=start_date)

    logger.info(f"补拉完成，新增复权因子行数: {n}")

    # 复核覆盖：'9999-01-01' 是「查询过但无因子」的占位，不算真实覆盖。
    conn = sqlite3.connect(str(DB_PATH))
    etf_has = set(
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT d.code FROM adjust_factor d "
            "JOIN stock_basic s ON s.code=d.code "
            "WHERE CAST(s.type AS INTEGER)=5 "
            "AND d.divid_operate_date <> '9999-01-01' "
            "AND (d.fore_adjust_factor IS NOT NULL "
            "     OR d.back_adjust_factor IS NOT NULL "
            "     OR d.adjust_factor IS NOT NULL)"
        ).fetchall()
    )
    conn.close()
    logger.info(f"补拉后已有真实复权因子的 ETF: {len(etf_has)} / {len(etf_codes)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
