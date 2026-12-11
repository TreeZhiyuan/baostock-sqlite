"""ETF 复权能力判定工具。

BaoStock 对证券类型 type=5(ETF/基金) 的 K 线复权支持并不一致：

- 有真实 adjust_factor 记录的 ETF(如 sh.510050)：adjustflag=1/2 会返回真正的
  后复权/前复权价格，响应中的 adjustflag 字段也分别为 '1'/'2'。
- 只有 '9999-01-01' 探测占位的 ETF(如 sh.510010)：无论请求 adjustflag=1/2/3，
  返回的都是不复权价格，且响应字段恒为 '3'。

下载端、完整性检查端、容量估算端必须用同一口径判断，否则会出现
「反复请求 adj=1/2 却永远写不进 adj=1/2」或「期望值虚高」的问题。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

# 真实复权因子条件：排除空结果探测占位，并要求至少有一个非空因子值。
REAL_FACTOR_CONDITION = """
    af.divid_operate_date <> '9999-01-01'
    AND (
        af.fore_adjust_factor IS NOT NULL
        OR af.back_adjust_factor IS NOT NULL
        OR af.adjust_factor IS NOT NULL
    )
"""


def _code_filter(codes: Iterable[str] | None, alias: str) -> tuple[str, tuple[str, ...]]:
    if codes is None:
        return "", ()
    code_list = tuple(codes)
    if not code_list:
        return "AND 1 = 0", ()
    placeholders = ",".join("?" for _ in code_list)
    return f"AND {alias}.code IN ({placeholders})", code_list


def get_etf_codes(
    conn: sqlite3.Connection, codes: Iterable[str] | None = None
) -> set[str]:
    """返回 ETF/基金(type=5) 代码集合；codes 非空时仅返回其中的 ETF。"""
    extra, params = _code_filter(codes, "s")
    try:
        rows = conn.execute(
            f"SELECT DISTINCT s.code FROM stock_basic s "
            f"WHERE CAST(s.type AS INTEGER) = 5 {extra}",
            params,
        ).fetchall()
    except sqlite3.OperationalError:
        return set()
    return {row[0] for row in rows}


def get_etf_with_factor_codes(
    conn: sqlite3.Connection, codes: Iterable[str] | None = None
) -> set[str]:
    """返回有真实复权因子、支持 adj=1/2 的 ETF 代码集合。"""
    extra, params = _code_filter(codes, "s")
    try:
        rows = conn.execute(
            f"SELECT DISTINCT s.code FROM stock_basic s "
            f"JOIN adjust_factor af ON af.code = s.code "
            f"WHERE CAST(s.type AS INTEGER) = 5 "
            f"AND {REAL_FACTOR_CONDITION} {extra}",
            params,
        ).fetchall()
    except sqlite3.OperationalError:
        # 旧库可能还没有 adjust_factor 表：此时按「无因子」处理。
        return set()
    return {row[0] for row in rows}


def get_etf_without_factor_codes(
    conn: sqlite3.Connection, codes: Iterable[str] | None = None
) -> set[str]:
    """返回无真实复权因子的 ETF 代码集合（BaoStock 只返回不复权数据）。"""
    return get_etf_codes(conn, codes) - get_etf_with_factor_codes(conn, codes)
