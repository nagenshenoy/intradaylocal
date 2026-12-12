import os
import sqlite3
from typing import Any

COMPARE_SQL = {
    ">": ">",
    ">=": ">=",
    "<": "<",
    "<=": "<=",
    "=": "=",
}


def resolve_db_path(signal_store: Any = None) -> str:
    if signal_store is not None:
        for attr in ("db_path", "path", "_db_path", "_path"):
            val = getattr(signal_store, attr, None)
            if isinstance(val, (str, os.PathLike)):
                return os.fspath(val)
    return os.environ.get("SCANNER_DB", os.path.join("data", "scanner.db"))


def row_to_dict(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "Date": r["Date"],
        "Time": r["Time"],
        "Timeframe": r["Timeframe"],
        "Scan#": r["Scan_No"],
        "Symbol": r["Symbol"],
        "LTP": r["LTP"],
        "Change%": r["Change_Pct"],
        "ChangeBasis": r["Change_Basis"],
        "RSI(14)": r["RSI"],
        "RSIPeriod": r["RSI_Period"],
        "Band Status": r["Band_Status"],
        "ActionType": r["ActionType"],
        "RelVol": r["RelVol"],
        "PrevDayHigh": r["PrevDayHigh"],
        "PrevWeekHigh": r["PrevWeekHigh"],
        "Level": r["Level"] or "",
        "LevelNew": bool(r["LevelNew"]),
        "OpenLow": bool(r["Open_Low"]),
        "EMA5High": r["EMA5High"],
        "SetupHeadroom": r["Setup_Headroom"],
    }


def get_signal_dates(db_path: str) -> list[dict[str, Any]]:
    if not os.path.exists(db_path):
        return []
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        found = conn.execute(
            """
            SELECT Date, Timeframe, COUNT(*) AS cnt
            FROM signals
            GROUP BY Date, Timeframe
            ORDER BY Date ASC
            """
        ).fetchall()

    by_date: dict[str, dict[str, Any]] = {}
    for r in found:
        d = r["Date"]
        if d not in by_date:
            by_date[d] = {"date": d, "counts": {}, "total": 0}
        by_date[d]["counts"][r["Timeframe"]] = r["cnt"]
        by_date[d]["total"] += r["cnt"]
    return list(by_date.values())


def run_cross_date_change_query(
    db_path: str,
    timeframe: str,
    window_a: dict[str, Any],
    window_b: dict[str, Any],
) -> dict[str, Any]:
    if not os.path.exists(db_path):
        return {"rows": [], "matching_symbols": [], "window_a_symbols_count": 0}

    op_a = COMPARE_SQL[window_a["op"]]
    op_b = COMPARE_SQL[window_b["op"]]

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row

        win_a_rows = conn.execute(
            f"""
            SELECT DISTINCT Symbol
            FROM signals
            WHERE Timeframe = ?
              AND Date = ?
              AND Time >= ?
              AND Time <= ?
              AND Change_Pct {op_a} ?
            """,
            (
                timeframe,
                window_a["date"],
                window_a["time_from"],
                window_a["time_to"],
                window_a["pct"],
            ),
        ).fetchall()

        win_a_symbols = [r["Symbol"] for r in win_a_rows]
        if not win_a_symbols:
            return {
                "rows": [],
                "matching_symbols": [],
                "window_a_symbols_count": 0,
            }

        placeholders = ",".join("?" for _ in win_a_symbols)
        win_b_rows = conn.execute(
            f"""
            SELECT *
            FROM signals
            WHERE Timeframe = ?
              AND Date = ?
              AND Time >= ?
              AND Time <= ?
              AND Change_Pct {op_b} ?
              AND Symbol IN ({placeholders})
            ORDER BY id ASC
            """,
            (
                timeframe,
                window_b["date"],
                window_b["time_from"],
                window_b["time_to"],
                window_b["pct"],
                *win_a_symbols,
            ),
        ).fetchall()

    rows = [row_to_dict(r) for r in win_b_rows]
    matching_symbols = list(dict.fromkeys(r["Symbol"] for r in rows))
    return {
        "rows": rows,
        "matching_symbols": matching_symbols,
        "window_a_symbols_count": len(win_a_symbols),
    }


def cross_date_counts_across_timeframes(
    db_path: str,
    window_a: dict[str, Any],
    window_b: dict[str, Any],
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for tf in ("1m", "5m", "60m"):
        res = run_cross_date_change_query(db_path, tf, window_a, window_b)
        if res["rows"]:
            counts[tf] = len(res["rows"])
    return counts
