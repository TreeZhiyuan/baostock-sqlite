import sys
import argparse
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.config import DB_PATH, DAILY_SHUTDOWN_TIME
from src.config_loader import (
    is_download_enabled,
    get_stock_filter,
    get_kline_start_date,
    get_financial_start_year,
    is_snapshot_enabled,
)
from src.db_manager import DBManager
from src.utils import blacklist
from src.utils.helpers import run_main_with_report, setup_logging
from src.downloaders.base import is_past_shutdown_time
from src.downloaders.meta_downloader import MetaDownloader
from src.downloaders.all_stock_downloader import (
    AllStockDownloader,
    should_fetch_snapshot,
    snapshot_marker_path,
)
from src.utils.trade_state import run_daily_state_detection, make_probe_fn
from src.downloaders.component_downloader import ComponentDownloader
from src.downloaders.index_downloader import IndexDownloader
from src.downloaders.kline_downloader import KlineDownloader
from src.downloaders.financial_downloader import FinancialDownloader
from src.downloaders.dividend_downloader import DividendDownloader
from src.utils.helpers import get_current_quarter


def main():
    parser = argparse.ArgumentParser(description="BaoStock daily incremental update")
    parser.add_argument("--log-file", default=None, help="Path to log file")
    parser.add_argument(
        "--ignore-blacklist",
        action="store_true",
        help="跳过封禁退避闸(确认已解封时使用;等价环境变量 BAOSTOCK_IGNORE_BLACKLIST=1)",
    )
    args = parser.parse_args()
    if args.ignore_blacklist:
        blacklist.set_bypass(True)

    logger = setup_logging("baostock", args.log_file)
    logger.info("=== BaoStock Daily Incremental Update ===")

    db = DBManager(str(DB_PATH))
    db.migrate_schema()

    last_daily = db.get_max_date("all_stock_daily") or "1990-12-19"
    last_index = db.get_max_date("index_daily") or "2006-01-01"

    start_date = (
        datetime.strptime(last_daily, "%Y-%m-%d") + timedelta(days=1)
    ).strftime("%Y-%m-%d")
    index_start = (
        datetime.strptime(last_index, "%Y-%m-%d") + timedelta(days=1)
    ).strftime("%Y-%m-%d")

    # 程序在凌晨运行，目标是更新截止到前一天的数据
    target_date = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    kline_end_date = db.get_latest_trading_day_on_or_before(target_date)

    logger.info(f"DB max date (daily): {last_daily}")
    logger.info(f"DB max date (index):  {last_index}")
    logger.info(f"K-line query range:   {start_date} → {kline_end_date} (target: {target_date})")
    logger.info(f"Index query range:    {index_start} → {kline_end_date}")

    if kline_end_date and kline_end_date >= start_date:
        logger.info(f"Proceeding with K-line update.")

        conn = sqlite3.connect(str(DB_PATH))
        stock_filter = get_stock_filter()
        rows = conn.execute(
            f"SELECT code FROM stock_basic WHERE {stock_filter}"
        ).fetchall()
        codes = sorted(row[0] for row in rows)
        conn.close()
        if not codes:
            logger.error("No stock codes found. Run full download first.")
            return

        logger.info(f"Updating {len(codes)} stocks...")

        with MetaDownloader(str(DB_PATH), logger) as dl:
            dl.download_trade_dates()
            dl.download_stock_industry()

        # 全市场快照(query_all_stock):停牌感知完整度排查的信号 A,1 次请求/交易日。
        # 在 K 线下载前拉取,本趟下载端与下一趟检查端都能消费当天名单。
        # 同一交易日只拉一次(marker 跨脚本去重),避免与 download_all 重复请求。
        if is_snapshot_enabled() and should_fetch_snapshot(DB_PATH, kline_end_date):
            with AllStockDownloader(str(DB_PATH), logger) as dl:
                ok = dl.download_all_stock(kline_end_date)
                if ok:
                    # 信号 B:停牌/无数据/清算状态自动探测(复牌迁移→失效→候选→确认)。
                    # 复用快照下载器的网络会话与配额计数;状态落库后本趟 K 线下载端
                    # 即能按 data_end_date 截断尾部,停止对清算标的的无谓请求。
                    run_daily_state_detection(
                        str(DB_PATH), probe_fn=make_probe_fn(dl), logger=logger
                    )
                    snapshot_marker_path(DB_PATH, kline_end_date).touch()
                else:
                    logger.warning(
                        f"快照 {kline_end_date} 无效,不写每日 marker,次日重试"
                    )

        # 周一更新指数成分股（基于 target_date 判断）
        if datetime.strptime(target_date, "%Y-%m-%d").weekday() == 0:
            if is_download_enabled("components"):
                with ComponentDownloader(str(DB_PATH), logger) as dl:
                    dl.download_all_components()
            else:
                logger.info("Components download is disabled in config. Skipping.")

        if is_download_enabled("index_kline"):
            logger.info("Updating index K-line...")
            with IndexDownloader(str(DB_PATH), logger) as dl:
                dl.download_index_daily(start_date=index_start, end_date=kline_end_date)
                dl.download_index_weekly(start_date=index_start, end_date=kline_end_date)
                dl.download_index_monthly(start_date=index_start, end_date=kline_end_date)
        else:
            logger.info("Index K-line is disabled in config. Skipping.")

        if is_past_shutdown_time():
            logger.warning(f"已达到每日停止时间 ({DAILY_SHUTDOWN_TIME})，跳过后续阶段，程序退出。")
            db.close()
            return

        if (
            is_download_enabled("kline", "daily")
            or is_download_enabled("kline", "weekly")
            or is_download_enabled("kline", "monthly")
        ):
            logger.info("Updating stock K-line (daily/weekly/monthly)...")
            target_dt = datetime.strptime(target_date, "%Y-%m-%d")
            with KlineDownloader(str(DB_PATH), logger) as dl:
                # 日线：仅更新到最近交易日
                if is_download_enabled("kline", "daily"):
                    if kline_end_date and kline_end_date >= start_date:
                        logger.info(f"Updating daily K-line: {start_date} → {kline_end_date}")
                        dl.download_daily_kline(codes, start_date=start_date, end_date=kline_end_date)
                    else:
                        logger.info(f"No new trading day found. Skipping daily K-line update.")
                else:
                    logger.info("Daily K-line is disabled in config. Skipping.")

                # 周线：起点用 config 下限，底层按单股 max(config_start, last, ipo) 增量；
                # 周五 guard 保证只在本自然周完成后才拉取。
                if is_download_enabled("kline", "weekly"):
                    # Week-completion guard: BaoStock only returns weekly data for completed
                    # calendar weeks (Mon-Fri). If the Friday of target_date's week hasn't
                    # arrived yet, the week is incomplete and all requests return rows=0.
                    friday_of_target_week = target_dt + timedelta(days=(4 - target_dt.weekday()))
                    if friday_of_target_week.date() > target_dt.date():
                        logger.info(
                            f"Skipping weekly K-line: target {target_date} "
                            f"({target_dt.strftime('%A')}) is before the Friday of its week "
                            f"({friday_of_target_week.strftime('%Y-%m-%d')}), week not yet complete."
                        )
                    else:
                        weekly_start = get_kline_start_date("weekly")
                        logger.info(f"Updating weekly K-line (per-stock floor {weekly_start}) → {kline_end_date}")
                        dl.download_weekly_kline(codes, start_date=weekly_start, end_date=kline_end_date)
                else:
                    logger.info("Weekly K-line is disabled in config. Skipping.")

                # 月线：起点用 config 下限，底层按单股 max(config_start, last, ipo) 增量；
                # 月完成 guard 保证只下载到上一个完整自然月（空表时也能自举全量）。
                if is_download_enabled("kline", "monthly"):
                    # Month-completion guard: BaoStock only returns monthly data for
                    # completed months. If target_date is still in the current month,
                    # we can only download up to the last day of the previous month.
                    first_day_of_target_month = target_dt.replace(day=1)
                    last_day_of_prev_month = first_day_of_target_month - timedelta(days=1)
                    monthly_end_date = last_day_of_prev_month.strftime("%Y-%m-%d")

                    monthly_start = get_kline_start_date("monthly")
                    if monthly_end_date < monthly_start:
                        logger.info(
                            f"Monthly K-line is up to date (config start {monthly_start} later than last complete month {monthly_end_date}). Skipping."
                        )
                    else:
                        logger.info(f"Updating monthly K-line (per-stock floor {monthly_start}) → {monthly_end_date} (previous complete month)")
                        dl.download_monthly_kline(codes, start_date=monthly_start, end_date=monthly_end_date)
                else:
                    logger.info("Monthly K-line is disabled in config. Skipping.")
        else:
            logger.info("Stock K-line (daily/weekly/monthly) is disabled in config. Skipping.")
    else:
        logger.info(f"No new trading data found on or before {target_date}. Skipping K-line update.")

    if is_past_shutdown_time():
        logger.warning(f"已达到每日停止时间 ({DAILY_SHUTDOWN_TIME})，跳过后续阶段，程序退出。")
        db.close()
        return

    current_year, current_quarter = get_current_quarter()

    if is_download_enabled("financial"):
        logger.info(f"Updating financial data for {current_year} Q{current_quarter}...")

        if current_quarter == 1:
            start_quarter = 1
            end_quarter = 1
        else:
            start_quarter = current_quarter - 1
            end_quarter = current_quarter

        with FinancialDownloader(str(DB_PATH), logger) as dl:
            dl.download_all_financial(
                codes,
                start_year=current_year,
                end_year=current_year,
                start_quarter=start_quarter,
                end_quarter=end_quarter,
            )
    else:
        logger.info("Financial data is disabled in config. Skipping.")

    if is_download_enabled("dividend"):
        logger.info(f"Updating dividend data for {current_year}...")
        with DividendDownloader(str(DB_PATH), logger) as dl:
            dl.download_dividend(codes, start_year=current_year, end_year=current_year)
            # 复权因子不能用 K 线的"最近交易日"增量起点：除权事件发生在历史任意
            # 日期，用 start_date(最近交易日+1) 会永远漏掉历史复权因子(尤其 ETF)。
            # 这里改为全量起点，_find_stale_adjust_factor 会按 update_time 判 stale，
            # 只有未刷新/有新除权事件的 code 才真正发请求，不会浪费配额。
            af_start = f"{get_financial_start_year()}-01-01"
            dl.download_adjust_factor(codes, start_date=af_start)
    else:
        logger.info("Dividend data is disabled in config. Skipping.")

    db.close()
    logger.info("=== Daily Update Complete ===")


if __name__ == "__main__":
    run_main_with_report(main)
