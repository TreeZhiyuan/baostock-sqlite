import baostock as bs
import pandas as pd
import logging
import time
from tqdm import tqdm

from src.downloaders.base import BaseDownloader
from src.config import (
    INDEX_CODES,
    INDEX_DAILY_FIELDS,
    INDEX_WEEKLY_MONTHLY_FIELDS,
    RENAME_KLINE,
)
from src.config_loader import get_index_kline_start_date, get_batch_sleep
from src.utils.helpers import fetch_all_rows


class IndexDownloader(BaseDownloader):
    def download_index_daily(
        self,
        codes: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> int:
        if codes is None:
            codes = INDEX_CODES
        if start_date is None:
            start_date = get_index_kline_start_date()

        date_idx = INDEX_DAILY_FIELDS.split(",").index("date")
        total_rows = 0
        batch_sleep = get_batch_sleep()
        failed_codes: list[str] = []
        for code in tqdm(codes, desc="Index daily"):
            if self._interrupted:
                break
            probe_key = f"index_daily|{code}"
            if self.is_probed_today("zero_new", probe_key):
                continue
            last = self.get_last_downloaded("index_daily", code)
            if end_date is not None and last and last >= end_date:
                continue
            actual_start = max(start_date, last) if last else start_date
            try:
                rs = self.query_with_retry(
                    bs.query_history_k_data_plus,
                    code=code,
                    fields=INDEX_DAILY_FIELDS,
                    start_date=actual_start,
                    end_date=end_date,
                    frequency="d",
                )
            except RuntimeError as e:
                # 单只指数查询失败（服务端抖动/超时）不得掀翻整趟下载：跳过继续，
                # 不 mark_probed，下一趟仍会重试。
                failed_codes.append(code)
                self.logger.warning(f"跳过指数 {code}（日线查询失败，下趟重试）: {e}")
                continue
            rows = fetch_all_rows(rs)
            new = self.count_new_by_date(rows, date_idx, last)
            self.new_rows += new
            if new == 0:
                self.mark_probed("zero_new", probe_key)
            if not rows:
                continue
            df = pd.DataFrame(rows, columns=INDEX_DAILY_FIELDS.split(","))
            df = df.rename(columns=RENAME_KLINE)
            self.save_df(df, "index_daily", if_exists="upsert")
            total_rows += len(df)
            time.sleep(batch_sleep)
        if failed_codes:
            self.logger.warning(
                f"index_daily: {len(failed_codes)} 只指数查询失败已跳过，下趟重试: {failed_codes}"
            )
        return total_rows

    def download_index_weekly(
        self,
        codes: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> int:
        if codes is None:
            codes = INDEX_CODES
        if start_date is None:
            start_date = get_index_kline_start_date()

        date_idx = INDEX_WEEKLY_MONTHLY_FIELDS.split(",").index("date")
        total_rows = 0
        batch_sleep = get_batch_sleep()
        failed_codes: list[str] = []
        for code in tqdm(codes, desc="Index weekly"):
            if self._interrupted:
                break
            probe_key = f"index_weekly|{code}"
            if self.is_probed_today("zero_new", probe_key):
                continue
            last = self.get_last_downloaded("index_weekly", code)
            if end_date is not None and last and last >= end_date:
                continue
            actual_start = max(start_date, last) if last else start_date
            try:
                rs = self.query_with_retry(
                    bs.query_history_k_data_plus,
                    code=code,
                    fields=INDEX_WEEKLY_MONTHLY_FIELDS,
                    start_date=actual_start,
                    end_date=end_date,
                    frequency="w",
                )
            except RuntimeError as e:
                failed_codes.append(code)
                self.logger.warning(f"跳过指数 {code}（周线查询失败，下趟重试）: {e}")
                continue
            rows = fetch_all_rows(rs)
            new = self.count_new_by_date(rows, date_idx, last)
            self.new_rows += new
            if new == 0:
                self.mark_probed("zero_new", probe_key)
            if not rows:
                continue
            df = pd.DataFrame(rows, columns=INDEX_WEEKLY_MONTHLY_FIELDS.split(","))
            df = df.rename(columns=RENAME_KLINE)
            self.save_df(df, "index_weekly", if_exists="upsert")
            total_rows += len(df)
            time.sleep(batch_sleep)
        if failed_codes:
            self.logger.warning(
                f"index_weekly: {len(failed_codes)} 只指数查询失败已跳过，下趟重试: {failed_codes}"
            )
        return total_rows

    def download_index_monthly(
        self,
        codes: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> int:
        if codes is None:
            codes = INDEX_CODES
        if start_date is None:
            start_date = get_index_kline_start_date()

        date_idx = INDEX_WEEKLY_MONTHLY_FIELDS.split(",").index("date")
        total_rows = 0
        batch_sleep = get_batch_sleep()
        failed_codes: list[str] = []
        for code in tqdm(codes, desc="Index monthly"):
            if self._interrupted:
                break
            probe_key = f"index_monthly|{code}"
            if self.is_probed_today("zero_new", probe_key):
                continue
            last = self.get_last_downloaded("index_monthly", code)
            if end_date is not None and last and last >= end_date:
                continue
            actual_start = max(start_date, last) if last else start_date
            try:
                rs = self.query_with_retry(
                    bs.query_history_k_data_plus,
                    code=code,
                    fields=INDEX_WEEKLY_MONTHLY_FIELDS,
                    start_date=actual_start,
                    end_date=end_date,
                    frequency="m",
                )
            except RuntimeError as e:
                failed_codes.append(code)
                self.logger.warning(f"跳过指数 {code}（月线查询失败，下趟重试）: {e}")
                continue
            rows = fetch_all_rows(rs)
            new = self.count_new_by_date(rows, date_idx, last)
            self.new_rows += new
            if new == 0:
                self.mark_probed("zero_new", probe_key)
            if not rows:
                continue
            df = pd.DataFrame(rows, columns=INDEX_WEEKLY_MONTHLY_FIELDS.split(","))
            df = df.rename(columns=RENAME_KLINE)
            self.save_df(df, "index_monthly", if_exists="upsert")
            total_rows += len(df)
            time.sleep(batch_sleep)
        if failed_codes:
            self.logger.warning(
                f"index_monthly: {len(failed_codes)} 只指数查询失败已跳过，下趟重试: {failed_codes}"
            )
        return total_rows

    def download_all_index(
        self,
        codes: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, int]:
        return {
            "index_daily": self.download_index_daily(codes, start_date, end_date),
            "index_weekly": self.download_index_weekly(codes, start_date, end_date),
            "index_monthly": self.download_index_monthly(codes, start_date, end_date),
        }
