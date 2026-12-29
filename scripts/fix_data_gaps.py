#!/usr/bin/env python3
"""修复数据完整性报告中的空洞

读取 data/integrity_report.json，自动补齐：
- L3: K线日期空洞（日/周/月，含历史中间空洞）
- L5: 复权因子缺失记录
- L6: 指数K线空洞

用法：
    python scripts/fix_data_gaps.py                       # 修复 L3/L5/L6 全部（仅末端缺口走增量补）
    python scripts/fix_data_gaps.py --level 3             # 仅修复 L3 日线末端缺口
    python scripts/fix_data_gaps.py --level 3 --freq weekly monthly --full
                                                          # 强制重下全部周线/月线历史（修历史空洞）
    python scripts/fix_data_gaps.py --level 5 6           # 修复 L5 和 L6

说明：
  --freq  指定要修复的K线频率 (daily/weekly/monthly)，可多次指定，默认 daily。
  --full  强制整段重下指定频率的全部历史并以 upsert 写回，用于修复历史中间空洞
          （ETF 周线整段缺失、个股早期月份缺失等增量下载补不到的缺口）。
          该模式不走下载器的 last>=end 增量跳过逻辑，请求量大，按需使用。
"""

import argparse
import json
import logging
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import baostock as bs
import pandas as pd

from src.config import DB_PATH, DAILY_KLINE_FIELDS, WEEKLY_MONTHLY_KLINE_FIELDS, RENAME_KLINE
from src.config_loader import get_kline_adjustflags
from src.utils.helpers import fetch_all_rows, convert_turn_field
from src.downloaders.kline_downloader import KlineDownloader
from src.downloaders.index_downloader import IndexDownloader
from src.downloaders.dividend_downloader import DividendDownloader

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

REPORT_PATH = Path("data/integrity_report.json")


def _load_trade_state_ends() -> dict[str, str]:
    """返回 {code: data_end_date} 的停牌/无数据/清算状态截断映射(仅已确认)。

    表缺失或状态未达确认阈值时返回空,补洞退化为现状。
    """
    from src.config_loader import get_min_confirmations

    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        rows = conn.execute(
            "SELECT code, data_end_date FROM stock_trade_state "
            "WHERE confirmations >= ?",
            (get_min_confirmations(),),
        ).fetchall()
        conn.close()
        return {r[0]: r[1] for r in rows}
    except sqlite3.OperationalError:
        return {}


def _confirm_no_data_after_empty(
    dl: KlineDownloader, code: str, missing_dates: list[str], db_path=DB_PATH
) -> bool:
    """补洞重下仍 0 行 → 累计确认,达阈值写 NO_DATA(设计 §5.2,打破检查-补洞死循环)。

    尾部缺口(所有缺失日都晚于库内最后数据日)时,`download_daily_kline` 的 0 行就是
    BaoStock 对尾部区间的真实空结果,直接复用为探测证据(already_probed=True),不再
    重复发 len(adjustflags) 次探测请求。中间缺口(数据末段之后仍有数据)仍走完整
    探测,防止把「仍交易标的的历史中间空洞」误写成 NO_DATA。
    """
    from src.utils.trade_state import StockStateDetector, make_probe_fn
    from src.config_loader import get_kline_adjustflags

    detector = StockStateDetector(str(db_path))
    try:
        data_end = detector.last_data_date(code)
        is_tail = bool(data_end and missing_dates and min(missing_dates) > data_end)
        flags = get_kline_adjustflags("daily")
        if is_tail:
            ok = detector.confirm_no_data(
                code, flags, None, None, already_probed=True
            )
        else:
            ok = detector.confirm_no_data(code, flags, make_probe_fn(dl), None)
    finally:
        detector.close()
    if ok:
        logger.info(f"  {code}: 重下仍 0 行,已确认 NO_DATA(尾部不再期望有数据)")
    return ok


def fix_l3_kline_gaps(report: dict) -> int:
    gaps = report.get("L3_kline_gaps", {}).get("daily", [])
    if not gaps:
        logger.info("L3: 无空洞需要修复")
        return 0

    # 状态截断:缺口完全落在 data_end_date 之后(尾部假缺口)的不再请求
    state_ends = _load_trade_state_ends()
    skipped = 0
    actionable: list[dict] = []
    for gap in gaps:
        code = gap["code"]
        data_end = state_ends.get(code)
        missing_dates = gap["missing_dates"]
        if data_end and missing_dates and min(missing_dates) > data_end:
            skipped += 1
            logger.info(f"  {code}: 尾部假缺口(状态截断 {data_end})，跳过")
            continue
        actionable.append(gap)
    if skipped:
        logger.info(f"L3: 跳过 {skipped} 只停牌/无数据/清算标的的尾部缺口")

    if not actionable:
        logger.info("L3: 无真实空洞需要修复")
        return 0

    logger.info(f"L3: 修复 {len(actionable)} 只股票的K线空洞...")
    total = 0
    dl = KlineDownloader(DB_PATH, logger)
    try:
        for gap in actionable:
            code = gap["code"]
            missing_dates = gap["missing_dates"]
            if not missing_dates:
                continue
            start = min(missing_dates)
            end = max(missing_dates)
            logger.info(f"  {code} ({gap['code_name']}): 补齐 {start} ~ {end}")
            rows = dl.download_daily_kline([code], start_date=start, end_date=end)
            total += rows
            if rows == 0:
                # 设计 §5.2:重下仍 0 行 → 累计确认,达阈值写 NO_DATA,打破检查-补洞死循环
                _confirm_no_data_after_empty(dl, code, missing_dates)
            time.sleep(0.3)
    finally:
        dl.close()
    logger.info(f"L3: 共补齐 {total} 行")
    return total


def _force_redownload_kline(
    dl: KlineDownloader,
    code: str,
    freq: str,
    start_date: str,
    end_date: str,
) -> int:
    """强制按指定区间从 BaoStock 重下某只标的的 K 线并 upsert 写回。

    与常规增量下载的区别：不读取库内 last 日期、不受 last>=end 跳过逻辑影响，
    因此能补齐历史中间的空洞。upsert（INSERT OR REPLACE）保证重复区间幂等。

    Args:
        dl: 已登录的 KlineDownloader 实例
        code: 证券代码
        freq: daily/weekly/monthly
        start_date: 起始日期 YYYY-MM-DD
        end_date: 结束日期 YYYY-MM-DD

    Returns:
        写入的行数（跨所有 adjustflag 之和）
    """
    frequency = {"daily": "d", "weekly": "w", "monthly": "m"}[freq]
    table = f"all_stock_{freq}"
    fields = DAILY_KLINE_FIELDS if freq == "daily" else WEEKLY_MONTHLY_KLINE_FIELDS
    cols = fields.split(",")

    # 无真实复权因子的 ETF：BaoStock 对 adj=1/2 只返回不复权数据，跳过以免白耗配额
    unadjustable = dl.get_etf_without_factor_codes([code])

    total = 0
    for adjustflag in get_kline_adjustflags(freq):
        if adjustflag != 3 and code in unadjustable:
            continue
        rs = dl.query_with_retry(
            bs.query_history_k_data_plus,
            code=code,
            fields=fields,
            start_date=start_date,
            end_date=end_date,
            frequency=frequency,
            adjustflag=str(adjustflag),
        )
        rows = fetch_all_rows(rs)
        if not rows:
            continue
        df = pd.DataFrame(rows, columns=cols)
        rename = {k: v for k, v in RENAME_KLINE.items() if k in df.columns}
        df = df.rename(columns=rename)
        for col in ["open", "high", "low", "close", "volume", "amount", "preclose"]:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        if "turn" in df.columns:
            df["turn"] = df["turn"].apply(convert_turn_field)
        for col in ["tradestatus", "is_st"]:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce").astype("Int64")
        dl.save_df(df, table, if_exists="upsert")
        total += len(df)
    return total


def fix_l3_history_gaps(report: dict, freqs: list[str], full: bool) -> dict[str, dict]:
    """修复 L3 周线/月线的历史空洞（含中间空洞与整段缺失）。

    默认按报告里每只股票的缺失区间（min~max）重下；--full 时忽略缺失区间，
    从 ipo_date 到 expected_cutoff 整段重下，用于根治"整段从未下载"的情况。

    Args:
        report: integrity_report.json 解析后的字典
        freqs: 要修复的频率列表，如 ["weekly", "monthly"]
        full: 是否整段重下

    Returns:
        {freq: {"stocks": 处理股票数, "rows": 写入行数}}
    """
    results: dict[str, dict] = {}
    cutoff = report.get("expected_cutoff") or report.get("check_date")
    if not cutoff:
        logger.error("报告中缺少 expected_cutoff/check_date，无法确定重下终点")
        return results

    state_ends = _load_trade_state_ends()

    dl = KlineDownloader(DB_PATH, logger)
    try:
        for freq in freqs:
            gaps = report.get("L3_kline_gaps", {}).get(freq, [])
            if not gaps:
                logger.info(f"L3-{freq}: 无空洞需要修复")
                continue
            mode = "全历史" if full else "缺失区间"
            logger.info(f"L3-{freq}: 以{mode}模式修复 {len(gaps)} 只标的...")
            stocks_done = 0
            rows_total = 0
            for gap in gaps:
                code = gap["code"]
                data_end = state_ends.get(code)
                if full:
                    start = gap.get("ipo_date") or "2000-01-01"
                    end = cutoff
                    # 状态截断:整段重下终点压到 data_end_date
                    if data_end and data_end < end:
                        end = data_end
                    if start > end:
                        logger.info(f"  {code}: 状态截断,尾部无期望,跳过")
                        continue
                else:
                    periods = gap.get("missing_periods") or []
                    if not periods:
                        continue
                    # 周期键形如 "2009-W51" / "2026-12"，转成可比较的日期边界
                    start = _period_to_date(min(periods), is_start=True)
                    end = _period_to_date(max(periods), is_start=False)
                    if not start or not end:
                        continue
                    if data_end and start > data_end:
                        logger.info(f"  {code}: 尾部假缺口(状态截断 {data_end}),跳过")
                        continue
                rows = _force_redownload_kline(dl, code, freq, start, end)
                rows_total += rows
                stocks_done += 1
                time.sleep(0.3)
            results[freq] = {"stocks": stocks_done, "rows": rows_total}
            logger.info(f"L3-{freq}: 处理 {stocks_done} 只，写入 {rows_total:,} 行")
    finally:
        dl.close()
    return results


def _period_to_date(period: str, is_start: bool) -> str:
    """把 ISO 周键(YYYY-Www)或月键(YYYY-MM)转成日期边界。

    起点取该周/月第一天，终点取最后一天，确保整段覆盖。
    """
    from datetime import date, timedelta

    try:
        if "-W" in period:
            year, week = period.split("-W")
            monday = date.fromisocalendar(int(year), int(week), 1)
            return monday.isoformat() if is_start else (monday + timedelta(days=6)).isoformat()
        if len(period) == 7 and period[4] == "-":
            year, month = int(period[:4]), int(period[5:7])
            first = date(year, month, 1)
            if is_start:
                return first.isoformat()
            if month == 12:
                last = date(year + 1, 1, 1) - timedelta(days=1)
            else:
                last = date(year, month + 1, 1) - timedelta(days=1)
            return last.isoformat()
    except (ValueError, IndexError):
        return ""
    return period if "T" in period or len(period) == 10 else ""


def fix_l5_adjust_factor(report: dict) -> int:
    missing = report.get("L5_dividend", {}).get("missing_adjust_factor", [])
    if not missing:
        logger.info("L5: 无复权因子缺失")
        return 0

    codes = sorted(set(m["code"] for m in missing))
    logger.info(f"L5: 修复 {len(codes)} 只股票的复权因子 (共 {len(missing)} 条缺失)...")

    years = [int(m["divid_operate_date"][:4]) for m in missing]
    start_year = min(years)
    start_date = f"{start_year}-01-01"

    dl = DividendDownloader(DB_PATH, logger)
    try:
        total = dl.download_adjust_factor(codes, start_date=start_date)
    finally:
        dl.close()
    logger.info(f"L5: 共补齐 {total} 行")
    return total


def fix_l6_index_gaps(report: dict) -> int:
    gaps = report.get("L6_index", {}).get("daily_gaps", [])
    if not gaps:
        logger.info("L6: 无指数空洞需要修复")
        return 0

    total = 0
    dl = IndexDownloader(DB_PATH, logger)
    try:
        for gap in gaps:
            code = gap["code"]
            missing_dates = gap["missing_dates"]
            if not missing_dates:
                continue
            start = min(missing_dates)
            end = max(missing_dates)
            logger.info(f"  {code}: 补齐 {start} ~ {end} ({len(missing_dates)} 天)")
            rows = dl.download_index_daily(
                [code], start_date=start, end_date=end,
            )
            total += rows
            time.sleep(0.5)
    finally:
        dl.close()
    logger.info(f"L6: 共补齐 {total} 行")
    return total


def main():
    parser = argparse.ArgumentParser(description="修复数据完整性报告中的空洞")
    parser.add_argument(
        "--level", type=int, action="append",
        help="仅修复特定层级 (3/5/6)，可多次指定",
    )
    parser.add_argument(
        "--report", type=str, default=str(REPORT_PATH),
        help="报告文件路径 (默认: data/integrity_report.json)",
    )
    parser.add_argument(
        "--freq", type=str, action="append", choices=["daily", "weekly", "monthly"],
        help="L3 要修复的K线频率，可多次指定 (默认: daily)",
    )
    parser.add_argument(
        "--full", action="store_true",
        help="L3 周/月线强制整段重下历史（修复历史中间空洞/整段缺失），请求量大",
    )
    args = parser.parse_args()

    report_path = Path(args.report)
    if not report_path.exists():
        logger.error(f"报告文件不存在: {report_path}")
        logger.error("请先运行: ./start.sh check")
        sys.exit(1)

    with open(report_path, encoding="utf-8") as f:
        report = json.load(f)

    levels = args.level
    print(f"读取报告: {report_path}")
    print(f"报告时间: {report.get('report_time')}")
    print(f"校验基准日: {report.get('check_date')}")
    print()

    freqs = args.freq or ["daily"]

    results: dict[str, int] = {}
    if not levels or 3 in levels:
        # 日线末端缺口走原有增量下载；周/月线历史空洞走强制重下
        if "daily" in freqs:
            results["L3-daily"] = fix_l3_kline_gaps(report)
        history_freqs = [f for f in freqs if f in ("weekly", "monthly")]
        if history_freqs:
            hist = fix_l3_history_gaps(report, history_freqs, args.full)
            for freq, stat in hist.items():
                results[f"L3-{freq}"] = stat["rows"]
    if not levels or 5 in levels:
        results["L5"] = fix_l5_adjust_factor(report)
    if not levels or 6 in levels:
        results["L6"] = fix_l6_index_gaps(report)

    print()
    print("=" * 60)
    print("修复完成")
    print("=" * 60)
    for level, rows in results.items():
        print(f"  {level}: {rows:,} 行")


if __name__ == "__main__":
    main()
