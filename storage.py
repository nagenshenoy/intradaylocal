"""
SQLite persistence for scan signals.

Every signal the scanner records is also written to a `signals` table, one row per
signal, with all the output columns plus a `Date` (IST, YYYY-MM-DD) and the
`Timeframe` (1m / 5m / 60m) it came from. The database file is created lazily on
the first write, so importing the app never touches the disk.

Clearing a tab in the UI does NOT delete saved rows - the database is the history.
"""
from __future__ import annotations

import logging
from collections import OrderedDict
import os
import sqlite3
import threading
from pathlib import Path

log = logging.getLogger("scanner.storage")

# (SQLite column, signal-dict key, SQL type). Column names mirror the CSV export headers.
SIGNAL_COLUMNS = [
    ("Date", "Date", "TEXT NOT NULL"),
    ("Time", "Time", "TEXT NOT NULL"),
    ("Timeframe", "Timeframe", "TEXT NOT NULL"),
    ("Scan_No", "Scan#", "INTEGER NOT NULL"),
    ("Symbol", "Symbol", "TEXT NOT NULL"),
    ("LTP", "LTP", "REAL"),
    ("Change_Pct", "Change%", "REAL"),
    ("Change_Basis", "ChangeBasis", "TEXT"),      # 'prev_close' (vs previous day's close) or 'open' (vs today's open)
    ("RSI", "RSI(14)", "REAL"),                   # RSI at the period below (14 by default)
    ("RSI_Period", "RSIPeriod", "INTEGER"),
    ("Band_Status", "Band Status", "TEXT"),
    ("ActionType", "ActionType", "TEXT"),
    ("RelVol", "RelVol", "REAL"),
    ("PrevDayHigh", "PrevDayHigh", "REAL"),       # previous trading day's high (NULL if unknown)
    ("PrevWeekHigh", "PrevWeekHigh", "REAL"),     # last completed week's high (NULL if unknown)
    ("Level", "Level", "TEXT"),                   # 'PDH+PWH' / 'PDH' / 'PWH' / '' - which of those LTP had cleared
    ("LevelNew", "LevelNew", "INTEGER"),          # 1 = the first time this symbol was shown clearing both
    ("Open_Low", "OpenLow", "INTEGER"),           # 1 = today's open was also the session low when the row was saved
    ("EMA5High", "EMA5High", "REAL"),             # setup rows: 5-period EMA of the highs
    ("Setup_Headroom", "SetupHeadroom", "REAL"),  # setup rows: % the nearer of PDH/PWH is above EMA5High
]

_CREATE_SQL = (
    "CREATE TABLE IF NOT EXISTS signals (\n"
    "  id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
    + ",\n".join(f"  {col} {typ}" for col, _, typ in SIGNAL_COLUMNS)
    + "\n)"
)
_INDEX_SQL = "CREATE INDEX IF NOT EXISTS idx_signals_date ON signals (Date, Timeframe, Scan_No)"
_INSERT_SQL = (
    f"INSERT INTO signals ({', '.join(c for c, _, _ in SIGNAL_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in SIGNAL_COLUMNS)})"
)


class SignalStore:
    """Thread-safe, lazily-opened SQLite store for scan signals."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._version = 0                               # bumped by every write: tells cached reads they are stale
        self._query_cache: "OrderedDict[tuple, list]" = OrderedDict()

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(_CREATE_SQL)
            self._migrate(conn)
            conn.execute(_INDEX_SQL)
            conn.commit()
            self._conn = conn
        return self._conn

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Bring a database file created by an older version up to the current columns. Nothing is
        dropped: the retired weekly-level columns of older files are simply left in place (NULL for new rows)."""
        cols = {r[1] for r in conn.execute("PRAGMA table_info(signals)")}
        if "RSI_14" in cols and "RSI" not in cols:
            conn.execute("ALTER TABLE signals RENAME COLUMN RSI_14 TO RSI")
        # Rows saved before these columns existed were RSI(14) and Change% vs today's open.
        if "RSI_Period" not in cols:
            conn.execute("ALTER TABLE signals ADD COLUMN RSI_Period INTEGER DEFAULT 14")
        if "Change_Basis" not in cols:
            conn.execute("ALTER TABLE signals ADD COLUMN Change_Basis TEXT DEFAULT 'open'")
        if "PrevDayHigh" not in cols:
            conn.execute("ALTER TABLE signals ADD COLUMN PrevDayHigh REAL")
        # PDH/PWH levels + setups. (Older files may already hold a PrevWeekHigh column from the retired weekly
        # feature - it meant the same thing, so it is simply kept.)
        for name, typ in (("PrevWeekHigh", "REAL"), ("Level", "TEXT"), ("LevelNew", "INTEGER"),
                          ("EMA5High", "REAL"), ("Setup_Headroom", "REAL"), ("Open_Low", "INTEGER")):
            if name not in cols:
                conn.execute(f"ALTER TABLE signals ADD COLUMN {name} {typ}")

    def save_signal(self, row: dict) -> None:
        """Insert one signal. `row` uses the in-memory keys (Scan#, Change%, ...) and must
        already carry Date and Timeframe. Raises sqlite3.Error on failure - the caller
        decides how to report it so a bad disk never stops a scan."""
        values = [row.get(key) for _, key, _ in SIGNAL_COLUMNS]
        with self._lock:
            conn = self._connect()
            conn.execute(_INSERT_SQL, values)
            conn.commit()
            self._version += 1

    # ---- read side (used by the BackData page) ------------------------------ #
    def _reader(self) -> sqlite3.Connection | None:
        """Connection for reads, or None if nothing has ever been saved (never creates the file)."""
        if self._conn is None and not self.path.exists():
            return None
        return self._connect()

    def dates(self) -> list[dict]:
        """Every date that has saved signals, oldest first, with the signal count per timeframe:
        [{"date": "2026-01-05", "counts": {"1m": 0, "5m": 12, "60m": 3}, "total": 15}, ...]"""
        with self._lock:
            conn = self._reader()
            if conn is None:
                return []
            found = conn.execute(
                "SELECT Date, Timeframe, COUNT(*) FROM signals GROUP BY Date, Timeframe ORDER BY Date").fetchall()
        out: dict[str, dict] = {}
        for date, tf, n in found:
            e = out.setdefault(date, {"date": date, "counts": {}, "total": 0})
            e["counts"][tf] = n
            e["total"] += n
        return list(out.values())

    def scans(self, date: str, timeframe: str) -> list[dict]:
        """Scan numbers saved for one date + timeframe (newest first) with time and signal count."""
        with self._lock:
            conn = self._reader()
            if conn is None:
                return []
            found = conn.execute(
                "SELECT Scan_No, MIN(Time), COUNT(*) FROM signals WHERE Date = ? AND Timeframe = ? "
                "GROUP BY Scan_No ORDER BY Scan_No DESC", (date, timeframe)).fetchall()
        return [{"scan_no": n, "time": t, "count": c} for n, t, c in found]

    def counts_for_date(self, date: str) -> dict:
        """Signals saved on one date, per timeframe: {"1m": 0, "5m": 12, ...} (only timeframes with data)."""
        with self._lock:
            conn = self._reader()
            if conn is None:
                return {}
            found = conn.execute(
                "SELECT Timeframe, COUNT(*) FROM signals WHERE Date = ? GROUP BY Timeframe", (date,)).fetchall()
        return {tf: n for tf, n in found}

    def query(self, date: str, timeframe: str, scan_no: int | None = None) -> list[dict]:
        """Saved signals for a date + timeframe (optionally one Scan#), oldest first, shaped exactly
        like the live in-memory rows (Scan#, Change%, ...) so the normal filters and CSV export work on them."""
        sql = f"SELECT id, {', '.join(c for c, _, _ in SIGNAL_COLUMNS)} FROM signals WHERE Date = ? AND Timeframe = ?"
        args: list = [date, timeframe]
        if scan_no is not None:
            sql += " AND Scan_No = ?"
            args.append(scan_no)
        with self._lock:
            ck = (date, timeframe, scan_no, self._version)
            hit = self._query_cache.get(ck)
            if hit is not None:
                self._query_cache.move_to_end(ck)
                return hit                                # callers only read the rows; unchanged data isn't re-read
            conn = self._reader()
            if conn is None:
                return []
            found = conn.execute(sql + " ORDER BY id", args).fetchall()
            keys = ["id"] + [key for _, key, _ in SIGNAL_COLUMNS]
            rows = [dict(zip(keys, row)) for row in found]
            self._query_cache[ck] = rows
            while len(self._query_cache) > 4:
                self._query_cache.popitem(last=False)
            return rows

    def count(self) -> int:
        with self._lock:
            return self._connect().execute("SELECT COUNT(*) FROM signals").fetchone()[0]

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


# --------------------------------------------------------------------------- #
# Saved settings (Scan setup, Filters, Export cards) - a small JSON file
# --------------------------------------------------------------------------- #
import json  # noqa: E402
import math  # noqa: E402

_FILTER_KEYS = {"symbol", "band", "change_op", "change_val", "rsi_op", "rsi_val", "relvol_op", "relvol_val",
                "scan_from", "scan_to", "action_types", "level", "openlow"}
_EXPORT_KEYS = {"scope", "symbol_format"}
# section name -> the keys it may hold. Anything else is dropped, so the file can't fill up with junk.
SETTINGS_SECTIONS: dict[str, set[str]] = {
    "scan_setup": {"scan_1m", "scan_5m", "scan_60m", "lookback_days", "scan_interval", "workers",
                   "change_vs_prev_close", "rsi_period", "level_buffer", "level_confirm",
                   "flag_setups", "setup_proximity"},
    "filters": _FILTER_KEYS,
    "export": _EXPORT_KEYS,
    "backdata_filters": _FILTER_KEYS,
    "backdata_export": _EXPORT_KEYS,
    "queries_filters": _FILTER_KEYS,
    "queries_export": _EXPORT_KEYS,
}


def _clean_value(v):
    """A setting is a short string, bool, finite number, or a short list of short strings; else None."""
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v[:200]
    if isinstance(v, (int, float)):
        return v if math.isfinite(v) else None
    if isinstance(v, list) and len(v) <= 30 and all(isinstance(x, str) and len(x) <= 60 for x in v):
        return list(v)
    return None


class SettingsStore:
    """Remembers the values chosen in the Scan setup / Filters / Export cards between runs.

    Stored as JSON (default data/settings.json), written atomically and created on the first save.
    A missing or unreadable file just means 'no saved settings' - it never stops the app."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            log.warning("ignoring unreadable settings file %s: %s", self.path, e)
            return {}

    def load(self) -> dict:
        with self._lock:
            data = self._read()
        return {name: {k: v for k, v in (data.get(name) or {}).items() if k in keys}
                for name, keys in SETTINGS_SECTIONS.items() if isinstance(data.get(name), dict)}

    def get(self, section: str) -> dict:
        return self.load().get(section, {})

    def save(self, section: str, values: dict) -> dict:
        """Replace one section with the cleaned `values` and return what was stored."""
        if section not in SETTINGS_SECTIONS:
            raise ValueError(f"Unknown settings section: {section}")
        if not isinstance(values, dict):
            raise ValueError("Settings must be a JSON object.")
        clean = {}
        for k, v in values.items():
            if k in SETTINGS_SECTIONS[section]:
                cv = _clean_value(v)
                if cv is not None:
                    clean[k] = cv
        with self._lock:
            data = self._read()
            data[section] = clean
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self.path)
        return clean
