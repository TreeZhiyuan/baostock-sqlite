import baostock as bs
import pandas as pd
import logging
import sqlite3
import time
from tqdm import tqdm

from src.downloaders.base import BaseDownloader
from src.config import (
    DAILY_KLINE_FIELDS,
    WEEKLY_MONTHLY_KLINE_FIELDS,
    MINUTE_KLINE_FIELDS,
    RENAME_KLINE,
)
from src.config_loader import (
    get_batch_size,
    get_batch_sleep,
    get_kline_start_date,
    get_kline_adjustflags,
)
from src.utils.helpers import fetch_all_rows, batch_iterable, convert_turn_field


class KlineDownloader(BaseDownloader):
    def _download_kline_batch(
        self,
        codes: list[str],
        start_date: str,
        end_date: str | None,
        frequency: str,
        fields: str,
        table: str,
        adjustflag: int = 3,
        resume_from: str | None = None,
        ipo_dates: dict | None = None,
        unadjustable_etf_codes: set[str] | None = None,
    ) -> int:
        total_rows = 0
        desc = f"{table} (adj={adjustflag})"
        skipping = bool(resume_from)
        failed_codes: list[str] = []
        batch_size = get_batch_size()
        batch_sleep = get_batch_sleep()
        date_idx = fields.split(",").index("date")
        # 停牌/无数据/清算状态:data_end_date 之后不再请求(消除永久假缺口)
        state_ends = self._load_trade_state_ends()

        for batch in batch_iterable(codes, batch_size):
            all_rows = []
            for code in tqdm(batch, desc=desc, leave=False):
                if self._interrupted:
                    return total_rows

                if skipping:
                    if code == resume_from:
                        skipping = False
                    continue

                # BaoStock 对无真实复权因子的 ETF（如 sh.510010）在 adj=1/2 时
                # 仍只返回 adj=3 的不复权数据；继续请求只会反复 REPLACE 同一批
                # (code,date,3) 记录，既写不进 adj=1/2 又白耗配额。
                if adjustflag != 3 and code in (unadjustable_etf_codes or ()):
                    self._checkpoint_data = {
                        "table": table,
                        "adjustflag": adjustflag,
                        "last_code": code,
                    }
                    continue

                probe_key = f"{table}|{code}|{adjustflag}"
                if self.is_probed_today("zero_new", probe_key):
                    self._checkpoint_data = {
                        "table": table,
                        "adjustflag": adjustflag,
                        "last_code": code,
                    }
                    continue

                last = self.get_last_downloaded(table, code, adjustflag=adjustflag)

                stock_ipo = None
                stock_out = None
                if ipo_dates and code in ipo_dates:
                    stock_ipo = ipo_dates[code][0]
                    stock_out = ipo_dates[code][1]

                effective_end = end_date or "9999-99-99"
                # 状态截断:停牌/无数据/清算标的 data_end_date 之后不再请求
                state_end = state_ends.get(code)
                if state_end and state_end < effective_end:
                    effective_end = state_end
                effective_start = max(start_date, stock_ipo) if stock_ipo else start_date
                # 新上市标的边界:挂牌/IPO 日晚于本阶段终点(典型如月线「完整性保护」把
                # end_date 压到上月末),该标的在此区间无任何 K 线可拉,直接跳过,
                # 避免向 BaoStock 发出 start_date > end_date 的非法请求(服务端返回 10004009)。
                if stock_ipo and stock_ipo > effective_end:
                    self._checkpoint_data = {
                        "table": table,
                        "adjustflag": adjustflag,
                        "last_code": code,
                    }
                    continue
                if stock_out and stock_out < effective_start:
                    continue
                if stock_out and stock_out <= effective_end and last and last >= stock_out:
                    self._checkpoint_data = {
                        "table": table,
                        "adjustflag": adjustflag,
                        "last_code": code,
                    }
                    continue

                actual_start = max(effective_start, last) if last else effective_start
                if last and last >= effective_end:
                    self._checkpoint_data = {
                        "table": table,
                        "adjustflag": adjustflag,
                        "last_code": code,
                    }
                    continue
                # 兜底:无论何种原因,起点晚于终点都不发起请求(防御 start>end 非法请求)
                if actual_start > effective_end:
                    self._checkpoint_data = {
                        "table": table,
                        "adjustflag": adjustflag,
                        "last_code": code,
                    }
                    continue

                try:
                    rs = self.query_with_retry(
                        bs.query_history_k_data_plus,
                        code=code,
                        fields=fields,
                        start_date=actual_start,
                        end_date=end_date,
                        frequency=frequency,
                        adjustflag=str(adjustflag),
                    )
                except RuntimeError as e:
                    # 单只标的查询失败（服务端抖动/超时）不得掀翻整趟下载。
                    # 跳过该标的继续；不推进 checkpoint，下一趟会从它之前的位置重试。
                    failed_codes.append(code)
                    self.logger.warning(f"跳过 {code}（查询失败，下趟重试）: {e}")
                    continue
                rows = fetch_all_rows(rs)
                new = self.count_new_by_date(rows, date_idx, last)
                self.new_rows += new
                if new == 0:
                    self.mark_probed("zero_new", probe_key)
                all_rows.extend(rows)

                self._checkpoint_data = {
                    "table": table,
                    "adjustflag": adjustflag,
                    "last_code": code,
                }

            if all_rows:
                df = pd.DataFrame(all_rows, columns=fields.split(","))
                df = df.rename(
                    columns={k: v for k, v in RENAME_KLINE.items() if k in df.columns}
                )

                for col in ["open", "high", "low", "close", "volume", "amount", "preclose"]:
                    if col in df.columns:
                        df[col] = pd.to_numeric(df[col], errors="coerce")
                if "turn" in df.columns:
                    df["turn"] = df["turn"].apply(convert_turn_field)
                for col in ["tradestatus", "is_st"]:
                    if col in df.columns:
                        df[col] = pd.to_numeric(df[col], errors="coerce").astype("Int64")

                self.save_df(df, table, if_exists="upsert")
                total_rows += len(df)
            # 缺口 G:空批也必须执行批间睡眠,否则 200 个重查询背靠背发出
            time.sleep(batch_sleep)

        if failed_codes:
            self.logger.warning(
                f"{table} (adj={adjustflag}): {len(failed_codes)} 只标的查询失败已跳过，"
                f"下趟重试: {failed_codes[:20]}"
                + (" ..." if len(failed_codes) > 20 else "")
            )

        return total_rows

    def download_daily_kline(
        self,
        codes: list[str],
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> int:
        if start_date is None:
            start_date = get_kline_start_date("daily")
        total_rows = 0
        ipo_dates = self.get_stock_ipo_dates()
        unadjustable = self.get_etf_without_factor_codes(codes)
        if unadjustable:
            self.logger.info(
                f"日线跳过 {len(unadjustable)} 只无真实复权因子的 ETF 的 adj=1/2 请求"
                "（BaoStock 只返回不复权数据）"
            )
        for adjustflag in get_kline_adjustflags("daily"):
            self.logger.info(f"Downloading daily K-line (adjustflag={adjustflag})...")
            resume = self._get_resume_code("all_stock_daily", adjustflag, codes)
            count = self._download_kline_batch(
                codes,
                start_date,
                end_date,
                "d",
                DAILY_KLINE_FIELDS,
                "all_stock_daily",
                adjustflag,
                resume,
                ipo_dates=ipo_dates,
                unadjustable_etf_codes=unadjustable,
            )
            if self._interrupted:
                break
            self.logger.info(f"Daily K-line (adj={adjustflag}): {count} rows")
            total_rows += count
        return total_rows

    def download_weekly_kline(
        self,
        codes: list[str],
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> int:
        if start_date is None:
            start_date = get_kline_start_date("weekly")
        total_rows = 0
        ipo_dates = self.get_stock_ipo_dates()
        unadjustable = self.get_etf_without_factor_codes(codes)
        if unadjustable:
            self.logger.info(
                f"周线跳过 {len(unadjustable)} 只无真实复权因子的 ETF 的 adj=1/2 请求"
                "（BaoStock 只返回不复权数据）"
            )
        for adjustflag in get_kline_adjustflags("weekly"):
            self.logger.info(f"Downloading weekly K-line (adjustflag={adjustflag})...")
            resume = self._get_resume_code("all_stock_weekly", adjustflag, codes)
            count = self._download_kline_batch(
                codes,
                start_date,
                end_date,
                "w",
                WEEKLY_MONTHLY_KLINE_FIELDS,
                "all_stock_weekly",
                adjustflag,
                resume,
                ipo_dates=ipo_dates,
                unadjustable_etf_codes=unadjustable,
            )
            if self._interrupted:
                break
            self.logger.info(f"Weekly K-line (adj={adjustflag}): {count} rows")
            total_rows += count
        return total_rows

    def download_monthly_kline(
        self,
        codes: list[str],
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> int:
        if start_date is None:
            start_date = get_kline_start_date("monthly")
        total_rows = 0
        ipo_dates = self.get_stock_ipo_dates()
        unadjustable = self.get_etf_without_factor_codes(codes)
        if unadjustable:
            self.logger.info(
                f"月线跳过 {len(unadjustable)} 只无真实复权因子的 ETF 的 adj=1/2 请求"
                "（BaoStock 只返回不复权数据）"
            )
        for adjustflag in get_kline_adjustflags("monthly"):
            self.logger.info(f"Downloading monthly K-line (adjustflag={adjustflag})...")
            resume = self._get_resume_code("all_stock_monthly", adjustflag, codes)
            count = self._download_kline_batch(
                codes,
                start_date,
                end_date,
                "m",
                WEEKLY_MONTHLY_KLINE_FIELDS,
                "all_stock_monthly",
                adjustflag,
                resume,
                ipo_dates=ipo_dates,
                unadjustable_etf_codes=unadjustable,
            )
            if self._interrupted:
                break
            self.logger.info(f"Monthly K-line (adj={adjustflag}): {count} rows")
            total_rows += count
        return total_rows

    def download_minute_kline(
        self,
        codes: list[str],
        frequency: str = "5",
        start_date: str | None = None,
    ) -> int:
        if start_date is None:
            start_date = get_kline_start_date("minute")
        table_name = f"all_stock_{frequency}min"
        total_rows = 0
        ipo_dates = self.get_stock_ipo_dates()
        # BaoStock minute data only supports adjustflag=3 (no adjustment)
        adjustflags = get_kline_adjustflags("minute")
        for adjustflag in adjustflags:
            self.logger.info(
                f"Downloading {frequency}min K-line (adjustflag={adjustflag})..."
            )
            count = self._download_kline_batch(
                codes,
                start_date,
                None,
                frequency,
                MINUTE_KLINE_FIELDS,
                table_name,
                adjustflag,
                ipo_dates=ipo_dates,
            )
            self.logger.info(f"{frequency}min K-line (adj={adjustflag}): {count} rows")
            total_rows += count
        return total_rows

    def download_all_kline(
        self,
        codes: list[str],
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, int]:
        results: dict[str, int] = {}
        self.logger.info("=== Starting all K-line data download ===")

        results["all_stock_daily"] = self.download_daily_kline(
            codes, start_date, end_date
        )
        results["all_stock_weekly"] = self.download_weekly_kline(codes, start_date, end_date)
        results["all_stock_monthly"] = self.download_monthly_kline(codes, start_date, end_date)

        for freq in ["5", "15", "30", "60"]:
            results[f"all_stock_{freq}min"] = self.download_minute_kline(
                codes, frequency=freq, start_date=start_date
            )

        self.logger.info(f"=== All K-line data download complete: {results} ===")
        return results

    def _load_trade_state_ends(self) -> dict[str, str]:
        """返回 {code: data_end_date} 的停牌/无数据/清算状态截断映射。

        仅返回已确认(confirmations >= min_confirmations)的状态;
        表不存在时返回空 dict,下载逻辑退化为现状(不截断)。
        """
        from src.config_loader import get_min_confirmations

        try:
            rows = self.conn.execute(
                "SELECT code, data_end_date FROM stock_trade_state "
                "WHERE confirmations >= ?",
                (get_min_confirmations(),),
            ).fetchall()
        except sqlite3.OperationalError:
            return {}
        return {r[0]: r[1] for r in rows}

    def _get_resume_code(
        self, table: str, adjustflag: int, codes: list[str]
    ) -> str | None:
        cp = getattr(self, "_checkpoint_data", {})
        if cp.get("table") == table and cp.get("adjustflag") == adjustflag:
            last = cp.get("last_code")
            if last and last in codes:
                idx = codes.index(last)
                if idx + 1 < len(codes):
                    self.logger.info(
                        f"Resuming from {codes[idx + 1]} (after checkpoint {last})"
                    )
                    return last
        return None
