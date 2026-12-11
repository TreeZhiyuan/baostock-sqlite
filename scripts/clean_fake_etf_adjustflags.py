#!/usr/bin/env python3
"""清理无真实复权因子 ETF 的假复权 K 线数据（历史 bug 残留）。

背景
----
BaoStock 对只有 '9999-01-01' 探测占位的 ETF（如 sh.510010），无论请求
adjustflag=1/2/3，返回的都是不复权价格，且响应里的 adjustflag 字段恒为 '3'。
历史下载把这些「标签造假」的行按请求参数写成了 adj=1/2，与 adj=3 数据完全
重复，既浪费空间又误导下游。

删除条件（必须同时满足）
------------------------
1. code 属于 ETF(type=5) 且无真实复权因子；
2. adjustflag IN (1, 2)；
3. 同 code + date 存在 adjustflag=3 行，且 open/high/low/close/preclose
   全部完全一致。

第 3 条保证「价格确实不同」的行（如 sh.551900 的 adj=1）会被保留，
不会误删真正有复权效果的记录。

用法
----
    python scripts/clean_fake_etf_adjustflags.py --dry-run
    python scripts/clean_fake_etf_adjustflags.py --yes            # 备份 + 清理 + VACUUM
    python scripts/clean_fake_etf_adjustflags.py --yes --no-vacuum
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.config import DB_PATH  # noqa: E402
from src.utils.adjust import REAL_FACTOR_CONDITION  # noqa: E402

TABLES = ("all_stock_daily", "all_stock_weekly", "all_stock_monthly")
PRICE_COLS = ("open", "high", "low", "close", "preclose")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("clean_fake_etf")


def setup_temp_tables(conn: sqlite3.Connection) -> None:
    """创建无因子 ETF 临时表（一次建立，三张表复用）。"""
    conn.execute("DROP TABLE IF EXISTS temp.no_factor_etf")
    conn.execute("CREATE TEMP TABLE no_factor_etf(code TEXT PRIMARY KEY)")
    conn.execute(
        f"""
        INSERT INTO no_factor_etf(code)
        SELECT DISTINCT s.code
        FROM stock_basic s
        WHERE CAST(s.type AS INTEGER) = 5
          AND NOT EXISTS (
              SELECT 1 FROM adjust_factor af
              WHERE af.code = s.code AND ({REAL_FACTOR_CONDITION})
          )
        """
    )
    n = conn.execute("SELECT COUNT(*) FROM no_factor_etf").fetchone()[0]
    logger.info(f"无真实复权因子的 ETF: {n} 只")


def table_price_cols(conn: sqlite3.Connection, table: str) -> list[str]:
    """返回该表实际存在的价格列（日线含 preclose，周/月线无此列）。"""
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    return [col for col in PRICE_COLS if col in cols]


def scan_table(conn: sqlite3.Connection, table: str, dry_run: bool) -> int:
    """统计/删除单张表的假复权行，返回处理行数。

    采用「候选行与 adj=3 参考行在内存中比对」的方式，避免在千万级表上
    做多表自连接（那会触发全表扫描并被 OOM/超时中断）。
    """
    price_cols = table_price_cols(conn, table)
    logger.info(f"  {table} 价格比对列: {', '.join(price_cols)}")
    sel = ", ".join(f"d.{col}" for col in price_cols)

    # 1) 无因子 ETF 的 adj=1/2 候选行
    candidates = conn.execute(
        f"""
        SELECT d.code, d.date, d.adjustflag, {sel}
        FROM {table} d
        JOIN no_factor_etf e ON e.code = d.code
        WHERE d.adjustflag IN (1, 2)
        """
    ).fetchall()

    # 2) 同 code+date 的 adj=3 参考价格（按候选键过滤，走主键索引）
    conn.execute("DROP TABLE IF EXISTS temp.cand_keys")
    conn.execute("CREATE TEMP TABLE cand_keys(code TEXT, date TEXT)")
    conn.executemany(
        "INSERT INTO cand_keys VALUES (?, ?)",
        sorted({(row[0], row[1]) for row in candidates}),
    )
    ref: dict[tuple[str, str], tuple] = {}
    for row in conn.execute(
        f"""
        SELECT d.code, d.date, {sel}
        FROM {table} d
        JOIN cand_keys k ON k.code = d.code AND k.date = d.date
        WHERE d.adjustflag = 3
        """
    ):
        ref[(row[0], row[1])] = tuple(row[2:])

    # 3) 逐行比对：价格字段全部一致才判定为假复权
    del_keys: list[tuple[str, str, int]] = []
    kept = 0
    for row in candidates:
        code, date, adjflag, *values = row
        if ref.get((code, date)) == tuple(values):
            del_keys.append((code, date, adjflag))
        else:
            kept += 1

    n = len(del_keys)
    if dry_run:
        logger.info(f"[DRY-RUN] {table}: 待删 {n:,} 行，安全保留 {kept:,} 行")
        return n

    conn.execute("DROP TABLE IF EXISTS temp.del_keys")
    conn.execute(
        "CREATE TEMP TABLE del_keys(code TEXT, date TEXT, adjustflag INTEGER)"
    )
    conn.executemany("INSERT INTO del_keys VALUES (?, ?, ?)", del_keys)
    conn.execute(
        f"""
        DELETE FROM {table}
        WHERE (code, date, adjustflag) IN
              (SELECT code, date, adjustflag FROM del_keys)
        """
    )
    logger.info(f"[DELETE] {table}: 已删 {n:,} 行，安全保留 {kept:,} 行")
    return n


def backup_db(conn: sqlite3.Connection, backup_path: Path) -> None:
    """用 SQLite backup API 做一致性备份（WAL 模式下直接复制文件不安全）。"""
    if backup_path.exists():
        logger.warning(f"备份已存在，将覆盖: {backup_path}")
        backup_path.unlink()
    logger.info(f"备份数据库到 {backup_path} ...")
    t0 = time.time()
    with sqlite3.connect(str(backup_path)) as dst:
        conn.backup(dst)
    logger.info(f"备份完成，耗时 {time.time() - t0:.1f}s")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DB_PATH, help="数据库路径")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不删除")
    parser.add_argument("--yes", action="store_true", help="确认执行清理")
    parser.add_argument("--no-backup", action="store_true", help="跳过备份（不推荐）")
    parser.add_argument("--no-vacuum", action="store_true", help="跳过 VACUUM")
    parser.add_argument(
        "--backup",
        type=Path,
        default=None,
        help="备份路径，默认 <db>.bak",
    )
    args = parser.parse_args()

    if not args.dry_run and not args.yes:
        logger.error("请显式指定 --yes 确认清理，或用 --dry-run 先预览")
        return 1

    db_path = args.db.resolve()
    if not db_path.exists():
        logger.error(f"数据库不存在: {db_path}")
        return 1

    logger.info(f"数据库: {db_path} ({db_path.stat().st_size / 1024**2:.1f} MB)")
    conn = sqlite3.connect(str(db_path), timeout=60)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")

    try:
        if not args.dry_run and not args.no_backup:
            backup_path = args.backup or db_path.with_suffix(db_path.suffix + ".bak")
            backup_db(conn, backup_path)

        setup_temp_tables(conn)

        total = 0
        t0 = time.time()
        for table in TABLES:
            total += scan_table(conn, table, args.dry_run)

        if args.dry_run:
            logger.info(f"[DRY-RUN] 合计待删 {total:,} 行，未做任何修改")
            conn.rollback()
        else:
            conn.commit()
            logger.info(f"清理完成，共删除 {total:,} 行，耗时 {time.time() - t0:.1f}s")

            if not args.no_vacuum:
                logger.info("执行 VACUUM 释放磁盘空间（可能需要数分钟）...")
                t1 = time.time()
                # VACUUM 需要约等于库大小的临时空间。默认写到系统 TEMP(C 盘)，
                # 空间常不足；改到数据库所在盘，并确保无 WAL 残留。
                vacuum_tmp = db_path.parent / ".vacuum_tmp"
                vacuum_tmp.mkdir(exist_ok=True)
                journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
                if str(journal).lower() == "wal":
                    conn.execute("PRAGMA journal_mode = DELETE")
                conn.execute(f"PRAGMA temp_store_directory = '{vacuum_tmp.as_posix()}'")
                try:
                    conn.execute("VACUUM")
                finally:
                    # VACUUM 后恢复原有 journal_mode（本库默认 WAL）
                    if str(journal).lower() == "wal":
                        conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute("PRAGMA temp_store_directory = ''")
                    try:
                        vacuum_tmp.rmdir()
                    except OSError:
                        pass
                logger.info(f"VACUUM 完成，耗时 {time.time() - t1:.1f}s")

        new_size = db_path.stat().st_size

        new_size = db_path.stat().st_size
        logger.info(f"当前数据库大小: {new_size / 1024**2:.1f} MB")
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        logger.exception(f"清理失败: {exc}")
        return 2
    finally:
        conn.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
