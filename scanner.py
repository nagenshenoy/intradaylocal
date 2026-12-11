"""
Scanning engine for the Intraday Bollinger-Band Breakout scanner.

This module contains everything that used to live inside the Tkinter app,
minus the GUI: indicator maths, the breakout conditions, result filtering,
and the background scan loop. It has no Flask dependency, so it can be unit
tested (or reused from a CLI) on its own.
"""
from __future__ import annotations

import datetime as dt
import logging
import math
import threading
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf
from ta.momentum import RSIIndicator
from ta.trend import EMAIndicator
from ta.volatility import BollingerBands

log = logging.getLogger("scanner")

ACTION_TYPES = ["New Signal"] + [f"Continue {i}" for i in range(1, 11)]

IST = ZoneInfo("Asia/Kolkata")
AUTO_STOP_TIME = dt.time(15, 25)  # NSE market closes 3:30 PM IST; scanner auto-stops 5 min before

# Per-timeframe settings (identical to the values hard-coded in the Tk app).
# intervals_per_day is also the candle count used for Rel Vol's "previous day"
# average: 375 minutes of NSE trading (9:15 AM - 3:30 PM) / interval minutes.
TAB_DEFS = {
    # yfinance serves at most 7 calendar days (~5 trading days) of 1-minute data, so
    # lookback windows longer than that are simply capped at the data available.
    "1m": dict(name="1 Minute", interval="1m", period="7d",
               intervals_per_day=375, tv_interval="1"),
    "5m": dict(name="5 Minute", interval="5m", period="10d",
               intervals_per_day=75, tv_interval="5"),
    "60m": dict(name="60 Minute", interval="60m", period="60d",
                intervals_per_day=7, tv_interval="60"),
}


# --------------------------------------------------------------------------- #
# Data access
# --------------------------------------------------------------------------- #
def fetch_history(symbol: str, period: str, interval: str, **kwargs) -> pd.DataFrame:
    """Thin wrapper over yfinance so tests can swap in fake data."""
    return yf.Ticker(symbol).history(period=period, interval=interval, **kwargs)


def _num(x, default: float = 0.0) -> float:
    """float() that never returns NaN/inf (they are not valid JSON)."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return default
    return x if math.isfinite(x) else default


# --------------------------------------------------------------------------- #
# Config + per-tab state
# --------------------------------------------------------------------------- #
@dataclass
class ScanConfig:
    scan_1m: bool = False
    scan_5m: bool = True
    scan_60m: bool = False
    lookback_days: int = 2
    scan_interval: int = 60
    workers: int = 1
    change_vs_prev_close: bool = True   # True: Change% vs previous day's close; False: vs today's open
    rsi_period: int = 14
    level_buffer: float = 0.0           # % LTP must be above PDH / PWH to count as having cleared it (0 = just above)
    level_confirm: bool = False         # only show a cleared level once it held on two consecutive scans
    flag_setups: bool = False           # also look for PDH/PWH-above-EMA(5)-High setups (listed separately)
    setup_proximity: float = 1.0        # max % the nearer of PDH/PWH may sit above EMA(5) High

    @property
    def any_timeframe(self) -> bool:
        return self.scan_1m or self.scan_5m or self.scan_60m

    @classmethod
    def from_dict(cls, d: dict) -> "ScanConfig":
        def clamp(v, lo, hi, default):
            try:
                return max(lo, min(hi, int(float(v))))
            except (TypeError, ValueError):
                return default

        def num(v, lo, hi, default):
            try:
                x = float(v)
            except (TypeError, ValueError):
                return default
            return max(lo, min(hi, x)) if x == x else default          # NaN -> default

        return cls(
            scan_1m=bool(d.get("scan_1m", False)),
            scan_5m=bool(d.get("scan_5m", True)),
            scan_60m=bool(d.get("scan_60m", False)),
            lookback_days=clamp(d.get("lookback_days"), 0, 10, 2),  # 0 = Bollinger band only, no lookback comparison
            scan_interval=clamp(d.get("scan_interval"), 5, 3600, 60),
            workers=clamp(d.get("workers"), 1, 8, 1),
            change_vs_prev_close=bool(d.get("change_vs_prev_close", True)),
            rsi_period=clamp(d.get("rsi_period"), 2, 100, 14),
            level_buffer=num(d.get("level_buffer"), 0.0, 10.0, 0.0),
            level_confirm=bool(d.get("level_confirm", False)),
            flag_setups=bool(d.get("flag_setups", False)),
            setup_proximity=num(d.get("setup_proximity"), 0.0, 20.0, 1.0),
        )


class ScanTab:
    """State for one timeframe (1m / 5m / 60m): counters, results, signal tracker."""

    def __init__(self, key: str):
        d = TAB_DEFS[key]
        self.key = key
        self.name = d["name"]
        self.interval = d["interval"]
        self.period = d["period"]
        self.intervals_per_day = d["intervals_per_day"]
        self.tv_interval = d["tv_interval"]
        self.version = 0          # bumped whenever results change (UI polls this)
        self.clear()

    def clear(self):
        self.scan_count = 0
        self.all_results: list[dict] = []
        self.signal_tracker: dict[str, int] = {}
        self.level_streak: dict[str, int] = {}   # symbol -> consecutive completed passes with a cleared level
        self.both_seen: set[str] = set()         # symbols already shown clearing PDH+PWH (the first time blinks)
        # Kept up to date as rows arrive, so the screens never have to re-scan the whole list to count things:
        self.epoch = getattr(self, "epoch", 0) + 1   # bumped on clear: any cached view of the old list is void
        self.scan_stats: dict[int, dict] = {}        # Scan# -> {scan_no, time, count}
        self.n_breakout = 0                          # rows that are Bollinger breakouts
        self.n_setup = 0                             # rows that are PDH/PWH setups
        self.both_syms: set[str] = set()             # symbols that have cleared both PDH and PWH
        self.setup_syms: set[str] = set()            # symbols that have a setup row
        self.version += 1


# --------------------------------------------------------------------------- #
# Indicators + breakout conditions
# --------------------------------------------------------------------------- #
def calculate_indicators(data: pd.DataFrame, rsi_period: int = 14) -> pd.DataFrame | None:
    try:
        bb = BollingerBands(close=data["Close"], window=20, window_dev=2)
        data["BB_Upper"] = bb.bollinger_hband()
        data["BB_Lower"] = bb.bollinger_lband()
        data["RSI"] = RSIIndicator(close=data["Close"], window=rsi_period).rsi()
        data["EMA5_High"] = EMAIndicator(close=data["High"], window=5).ema_indicator()   # 5-period EMA of the highs
        return data
    except Exception:  # noqa: BLE001 - mirrors the original "skip bad data"
        return None


def _prev_day_high(data: pd.DataFrame) -> float | None:
    """High of the trading day before the latest session in the data (the highest candle high of that
    day), or None if the data holds no earlier session."""
    dates = data.index.date
    earlier = data[dates < dates[-1]]
    if earlier.empty:
        return None
    prev_date = earlier.index[-1].date()
    return _num(earlier[earlier.index.date == prev_date]["High"].max())


def _rel_vol(data: pd.DataFrame, tab: ScanTab) -> float:
    """
    Rel Vol = (average volume of today's candles, 9:15 AM through the current
    candle) / (average volume of the full previous trading day's candles,
    capped at `tab.intervals_per_day` candles - 75 for 5m, 7 for 60m).
    0.0 if there isn't a previous day of data to compare against.
    """
    if "Volume" not in data.columns or data.empty:
        return 0.0
    dates = data.index.normalize()
    last_date = dates[-1]
    today = data.loc[dates == last_date, "Volume"]
    if today.empty:
        return 0.0
    today_avg = today.mean()

    prior_dates = dates[dates < last_date]
    if prior_dates.empty:
        return 0.0
    prev_date = prior_dates[-1]
    prev_day = data.loc[dates == prev_date, "Volume"].iloc[-tab.intervals_per_day:]
    if prev_day.empty:
        return 0.0
    prev_avg = prev_day.mean()
    if not prev_avg or prev_avg <= 0:
        return 0.0
    return float(today_avg / prev_avg)


def _change_pct(data: pd.DataFrame, current_close: float, vs_prev_close: bool) -> tuple[float, str]:
    """Change% of the latest close, and the basis actually used ("prev_close" or "open").

    prev_close: (close - last close of the previous trading day in the data) / that close.
    open:       (close - first open of the latest session) / that open.
    If the data holds no earlier session to take a previous close from, the move since
    today's open is used instead (and reported as basis "open")."""
    dates = data.index.date
    last_date = dates[-1]
    if vs_prev_close:
        earlier = data[dates < last_date]
        if not earlier.empty:
            prev_close = float(earlier["Close"].iloc[-1])
            if prev_close:
                return (current_close - prev_close) / prev_close * 100, "prev_close"
    session = data[dates == last_date]
    if not session.empty:
        day_open = float(session["Open"].iloc[0])
        if day_open:
            return (current_close - day_open) / day_open * 100, "open"
    return 0.0, "open"


def _week_high(daily: pd.DataFrame | None, session_date: dt.date) -> float | None:
    """Highest high of the last COMPLETED Monday-Friday week before the week of `session_date`, from daily
    candles. None if the daily data has no earlier week."""
    if daily is None or daily.empty or "High" not in daily:
        return None
    iso = daily.index.isocalendar()
    weeks = [(int(y), int(w)) for y, w in zip(iso["year"], iso["week"])]
    this_week = tuple(session_date.isocalendar()[:2])
    prior = [(k, h) for k, h in zip(weeks, daily["High"]) if k < this_week and pd.notna(h)]
    if not prior:
        return None
    last_week = max(k for k, _ in prior)
    return _num(max(h for k, h in prior if k == last_week))


def _open_low(data: pd.DataFrame) -> bool:
    """Open = Low: today's open (the latest session's first candle) is also the lowest price of the session so far,
    i.e. nothing has traded below the opening price. Compared to the paisa (2 decimals) so float noise can't hide it."""
    session = data[data.index.date == data.index[-1].date()]
    if session.empty or "Open" not in session or "Low" not in session:
        return False
    day_open, day_low = session["Open"].iloc[0], session["Low"].min()
    if pd.isna(day_open) or pd.isna(day_low):
        return False
    return round(float(day_open), 2) == round(float(day_low), 2)


def _level(ltp: float, pdh: float | None, pwh: float | None, buffer_pct: float = 0.0) -> str:
    """Which of the previous day's high / previous week's high LTP has cleared: "PDH+PWH", "PDH", "PWH" or
    "". `buffer_pct` demands LTP be that % above the level (0 = simply above it)."""
    f = 1 + buffer_pct / 100
    above_day = pdh is not None and ltp > pdh * f
    above_week = pwh is not None and ltp > pwh * f
    if above_day and above_week:
        return "PDH+PWH"
    return "PDH" if above_day else "PWH" if above_week else ""


def check_conditions(data: pd.DataFrame, symbol: str, tab: ScanTab,
                     cfg: ScanConfig, week_high_fn=None) -> dict | None:
    """
    Breakout rule:
      Above Band: close > upper Bollinger band AND close > highest high of the
                  previous `lookback_days` of candles.
      Below Band: close < lower band AND close < lowest low of that window.
    With `lookback_days == 0` no lookback comparison is made at all: the signal is
    purely the Bollinger band test (close > upper band, or close < lower band).
    On a hit, enrich with change %, RSI, relative volume, the previous day's / previous week's high
    and which of those levels LTP has cleared. `week_high_fn(symbol, session_date)` supplies the previous
    week's high (it is only called for symbols that actually hit, so it costs nothing for the rest).
    """
    if data is None or len(data) < 2:
        return None

    current_close = float(data["Close"].iloc[-1])
    current_rsi = data["RSI"].iloc[-1]
    bb_upper = data["BB_Upper"].iloc[-1]
    bb_lower = data["BB_Lower"].iloc[-1]

    band_status = None
    if cfg.lookback_days == 0:
        # Band-only mode: nothing to compare against beyond the bands themselves.
        if current_close > bb_upper:
            band_status = "Above Band"
        elif current_close < bb_lower:
            band_status = "Below Band"
    else:
        lookback_intervals = tab.intervals_per_day * cfg.lookback_days
        lookback_data = data.iloc[max(0, len(data) - lookback_intervals - 1):-1]
        if lookback_data.empty:
            return None
        lookback_high = lookback_data["High"].max()
        lookback_low = lookback_data["Low"].min()
        if current_close > bb_upper and current_close > lookback_high:
            band_status = "Above Band"
        elif current_close < bb_lower and current_close < lookback_low:
            band_status = "Below Band"
    if band_status is None:
        return None

    change_pct, change_basis = _change_pct(data, current_close, cfg.change_vs_prev_close)
    pdh = _prev_day_high(data)                  # None when the data has no earlier session
    pwh = week_high_fn(symbol, data.index[-1].date()) if week_high_fn else None

    return {
        "Symbol": symbol,
        "LTP": _num(current_close),
        "Change%": _num(change_pct),
        "ChangeBasis": change_basis,
        "RSI(14)": _num(current_rsi) if pd.notna(current_rsi) else 0.0,   # RSI at cfg.rsi_period (14 by default)
        "RSIPeriod": cfg.rsi_period,
        "Band Status": band_status,
        "RelVol": _num(_rel_vol(data, tab)),
        "PrevDayHigh": pdh,
        "PrevWeekHigh": pwh,
        "Level": _level(current_close, pdh, pwh, cfg.level_buffer),
        "OpenLow": _open_low(data),
        "LevelNew": False,                      # set by the engine: first time this symbol clears both
        "EMA5High": None,
        "SetupHeadroom": None,
    }


def check_setup(data: pd.DataFrame, symbol: str, tab: ScanTab, cfg: ScanConfig, week_high_fn) -> dict | None:
    """PDH/PWH "setup": the previous day's high AND the previous week's high are both above EMA(5) High, the
    nearer of the two is within `cfg.setup_proximity` % of it, and LTP is still below that nearer level -
    price pressing up underneath resistance, not yet through it.

    EMA(5) High = 5-period EMA of the candle highs on this scan's own timeframe (latest candle). The
    previous week's high needs a daily download, so the cheap tests (EMA, PDH, LTP) run first."""
    if data is None or len(data) < 2 or "EMA5_High" not in data:
        return None
    ltp = float(data["Close"].iloc[-1])
    ema = data["EMA5_High"].iloc[-1]
    pdh = _prev_day_high(data)
    if pd.isna(ema) or ema <= 0 or pdh is None or not pdh > ema or not ltp < pdh:
        return None
    pwh = week_high_fn(symbol, data.index[-1].date())
    if pwh is None or not pwh > ema:
        return None
    nearer = min(pdh, pwh)
    if not ltp < nearer:
        return None                             # already through the nearer level: that is a breakout, not a setup
    headroom = (nearer - float(ema)) / float(ema) * 100
    if headroom > cfg.setup_proximity:
        return None
    change_pct, change_basis = _change_pct(data, ltp, cfg.change_vs_prev_close)
    current_rsi = data["RSI"].iloc[-1]
    return {
        "Symbol": symbol,
        "LTP": _num(ltp),
        "Change%": _num(change_pct),
        "ChangeBasis": change_basis,
        "RSI(14)": _num(current_rsi) if pd.notna(current_rsi) else 0.0,
        "RSIPeriod": cfg.rsi_period,
        "Band Status": "Setup",
        "RelVol": _num(_rel_vol(data, tab)),
        "PrevDayHigh": pdh,
        "PrevWeekHigh": pwh,
        "Level": "",
        "OpenLow": _open_low(data),
        "LevelNew": False,
        "EMA5High": _num(ema),
        "SetupHeadroom": _num(headroom),
    }


# --------------------------------------------------------------------------- #
# Filtering (server-side; mirrors the Tk "Apply Filters" logic)
# --------------------------------------------------------------------------- #
CHANGE_OPS = {
    "=": lambda a, b: a == b, ">": lambda a, b: a > b, "<": lambda a, b: a < b,
    ">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b,
}
RELVOL_OPS = CHANGE_OPS


def parse_filters(args) -> dict:
    """Turn query-string args into a validated filter dict. Raises ValueError."""
    def fnum(name, default=None):
        raw = (args.get(name) or "").strip()
        if raw == "":
            return default
        try:
            return float(raw)
        except ValueError:
            raise ValueError("Please enter valid numbers for RSI, Change%, Rel Vol, or Scan# range.")

    f = {
        "symbol": (args.get("symbol") or "").strip().upper(),
        "band": args.get("band") or "All",
        "change_op": args.get("change_op") or "none",
        "change_val": fnum("change_val", 0.0),
        "rsi_op": args.get("rsi_op") or "none",
        "rsi_val": fnum("rsi_val", 50.0),
        "relvol_op": args.get("relvol_op") or "none",
        "relvol_val": fnum("relvol_val", 1.0),
        "scan_from": fnum("scan_from"),
        "scan_to": fnum("scan_to"),
        "action_types": None,
        "level": args.get("level") or "All",
        "kind": (args.get("kind") or "all").lower(),
        "openlow": args.get("openlow") or "All",
    }
    if f["openlow"] not in ("All", "Yes", "No"):
        raise ValueError("Unknown Open = Low filter: use All, Yes or No.")
    if f["level"] not in ("All", "Any", "Both", "PDH", "PWH"):
        raise ValueError("Unknown Level filter.")
    if f["kind"] not in ("all", "breakout", "setup"):
        raise ValueError("Unknown view: use breakout, setup or all.")
    if "action_types" in args:
        sel = [s for s in (args.get("action_types") or "").split(",") if s]
        f["action_types"] = sel or None  # empty selection == no restriction (as in the Tk app)
    if f["scan_from"] is not None and f["scan_to"] is not None and f["scan_from"] > f["scan_to"]:
        raise ValueError("Scan# 'From' value cannot be greater than 'To'.")
    return f


def compile_filter(f: dict):
    """One predicate row -> bool for the whole filter, built once so that only the conditions that are actually
    switched on get tested per row (a default filter tests nothing). Same rules as always, including `kind`
    (Breakouts / Setups). Returns None when nothing is filtered.

    Every check binds its own values as default arguments: the closures must not share variables, or a later
    condition would silently change an earlier one."""
    checks = []
    if f["symbol"]:
        checks.append(lambda r, sym=f["symbol"]: sym in r["Symbol"])
    if f["band"] != "All":
        checks.append(lambda r, band=f["band"]: r["Band Status"] == band)
    if f.get("kind") == "breakout":
        checks.append(lambda r: r["Band Status"] != "Setup")
    if f.get("kind") == "setup":
        checks.append(lambda r: r["Band Status"] == "Setup")
    if f.get("openlow") == "Yes":
        checks.append(lambda r: bool(r.get("OpenLow")))
    elif f.get("openlow") == "No":
        checks.append(lambda r: not r.get("OpenLow"))
    lv = f.get("level", "All")
    if lv != "All":
        want = {"Any": lambda x: bool(x), "Both": lambda x: x == "PDH+PWH",
                "PDH": lambda x: x == "PDH", "PWH": lambda x: x == "PWH"}[lv]
        checks.append(lambda r, want=want: want(r.get("Level")))
    if f["action_types"]:
        checks.append(lambda r, acts=frozenset(f["action_types"]): r.get("ActionType") in acts)
    if f["relvol_op"] in RELVOL_OPS:
        checks.append(lambda r, cmp=RELVOL_OPS[f["relvol_op"]], v=f["relvol_val"]: cmp(r.get("RelVol", 0.0), v))
    if f["scan_from"] is not None:
        checks.append(lambda r, lo=f["scan_from"]: r["Scan#"] >= lo)
    if f["scan_to"] is not None:
        checks.append(lambda r, hi=f["scan_to"]: r["Scan#"] <= hi)
    if f["rsi_op"] == "gt":
        checks.append(lambda r, v=f["rsi_val"]: r["RSI(14)"] > v)
    if f["rsi_op"] == "lt":
        checks.append(lambda r, v=f["rsi_val"]: r["RSI(14)"] < v)
    if f["change_op"] in CHANGE_OPS:
        checks.append(lambda r, cmp=CHANGE_OPS[f["change_op"]], v=f["change_val"]: cmp(r["Change%"], v))
    if not checks:
        return None
    if len(checks) == 1:
        return checks[0]

    def predicate(r):
        for c in checks:
            if not c(r):
                return False
        return True
    return predicate


def filter_results(results: list[dict], f: dict) -> list[dict]:
    pred = compile_filter(f)
    return list(results) if pred is None else [r for r in results if pred(r)]


EXPORT_COLUMNS = [
    ("Scan#", "Scan#"), ("Date", "Date"), ("Time", "Time"), ("Symbol", "Symbol"), ("LTP", "LTP"),
    ("Change%", "Change%"), ("RSI(14)", "RSI"), ("Band Status", "Band Status"),
    ("ActionType", "ActionType"), ("RelVol", "RelVol"),
    ("PrevDayHigh", "PrevDayHigh"), ("PrevWeekHigh", "PrevWeekHigh"), ("Level", "Level"),
    ("EMA5High", "EMA5High"), ("SetupHeadroom", "Headroom%"), ("OpenLow", "OpenLow"),
]

# Export-time symbol formats. Symbols are stored internally as Yahoo Finance
# tickers (e.g. "RELIANCE.NS"); these just reshape that string for CSV export.
SYMBOL_FORMATS = ("ns", "plain", "nse")


def format_symbol(symbol: str, fmt: str = "ns") -> str:
    """Reshape one symbol for export: 'ns' -> RELIANCE.NS (as stored), 'plain'
    -> RELIANCE, 'nse' -> NSE:RELIANCE. Unrecognized formats fall back to 'ns'."""
    s = str(symbol).strip()
    plain = s[:-3] if s.upper().endswith(".NS") else s
    if fmt == "plain":
        return plain
    if fmt == "nse":
        return f"NSE:{plain}"
    return f"{plain}.NS"


def results_to_csv(rows: list[dict], symbol_format: str = "ns") -> str:
    df = pd.DataFrame(rows)
    df = df.reindex(columns=[k for k, _ in EXPORT_COLUMNS])
    if "Symbol" in df.columns and not df.empty:
        df["Symbol"] = df["Symbol"].apply(lambda s: format_symbol(s, symbol_format))
    df.columns = [label for _, label in EXPORT_COLUMNS]
    for col in ("LTP", "Change%", "RSI", "RelVol", "PrevDayHigh", "PrevWeekHigh", "EMA5High", "Headroom%"):
        df[col] = df[col].astype(float).round(2)
    df["OpenLow"] = df["OpenLow"].map(lambda v: "OpenLow" if (v is True or v == 1) else "")   # the word, or blank
    return df.to_csv(index=False)


# --------------------------------------------------------------------------- #
# Engine: owns the symbol list, tabs and the background scan thread
# --------------------------------------------------------------------------- #
def _idle_progress() -> dict:
    return {"phase": "idle", "tab": None, "tab_name": None, "scan_no": 0, "symbol": "",
            "started": 0, "done": 0, "total": 0, "found": 0, "wait_total": 0, "wait_left": 0}


class ScannerEngine:
    def __init__(self, fetcher=fetch_history, now_fn=lambda: dt.datetime.now(IST), store=None):
        self.fetcher = fetcher
        self.store = store            # optional SignalStore: every recorded signal is also saved to SQLite
        self._store_error_reported = False
        self._pwh_cache: dict[tuple, float | None] = {}   # (symbol, session date) -> previous week's high
        self._pwh_lock = threading.Lock()
        self._views: "OrderedDict[tuple, dict]" = OrderedDict()   # (tab, filters) -> incrementally maintained result view
        self._view_lock = threading.Lock()
        self.now_fn = now_fn          # injectable clock, so tests can simulate 3:25 PM IST
        self.lock = threading.RLock()
        self.stock_list: list[str] = []
        self.file_name: str | None = None
        self.tabs = {k: ScanTab(k) for k in TAB_DEFS}
        self.config = ScanConfig()
        self.scanning = False
        self.status = "Ready"
        self.progress = _idle_progress()
        self.auto_stopped = False
        self._auto_stop_armed = False   # see _cutoff_reached()
        self.errors: deque = deque(maxlen=50)
        self.error_count = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._seq = 0

    def _past_auto_stop(self) -> bool:
        """True at/after 3:25 PM IST - 5 minutes before the NSE close."""
        return self.now_fn().time() >= AUTO_STOP_TIME

    def _cutoff_reached(self) -> bool:
        """True when the running scan must be cut off right now: it is 3:25 PM IST or later AND the
        scan was already running before that time.

        Starting a scan is allowed at any time of day - one started after 3:25 PM simply runs. It
        arms itself the first time the clock is seen before 3:25 PM (e.g. the next morning, if it was
        left running overnight), so if it is still running at the next 3:25 PM it is stopped then."""
        if not self._past_auto_stop():
            self._auto_stop_armed = True
            return False
        return self._auto_stop_armed

    # ---- symbol list ---------------------------------------------------- #
    def set_symbols(self, symbols: list[str], file_name: str | None = None):
        """Replace the list. A running scan keeps its snapshot; the new list applies next scan."""
        with self.lock:
            self.stock_list = list(symbols)
            self.file_name = file_name

    # ---- control -------------------------------------------------------- #
    def start(self, cfg_dict: dict) -> tuple[bool, str]:
        with self.lock:
            if self.scanning:
                return False, "A scan is already running."
            if not self.stock_list:
                return False, "Please load a stock list first."
            cfg = ScanConfig.from_dict(cfg_dict)
            if not cfg.any_timeframe:
                return False, "Please select at least one scan type (1m, 5m or 60m)."
            self.config = cfg
            self.scanning = True
            self.status = "Starting..."
            self.progress = _idle_progress()
            self.auto_stopped = False
            # Starting is always allowed. The cutoff only applies to a scan that was running
            # before 3:25 PM, so it is armed now if we're starting before it (see _cutoff_reached).
            self._auto_stop_armed = False
            self._cutoff_reached()
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, daemon=True, name="scan-loop")
            self._thread.start()
        return True, "Scan started."

    def set_idle_config(self, cfg_dict: dict) -> bool:
        """Remember Scan setup values while no scan is running (so a page reload shows them). A running
        scan keeps being controlled by start()/update_config(); returns False if one is running."""
        with self.lock:
            if self.scanning:
                return False
            self.config = ScanConfig.from_dict(cfg_dict)
            return True

    def update_config(self, cfg_dict: dict) -> tuple[bool, str]:
        """
        Change scan setup parameters (timeframes, lookback, interval, workers) at any
        time, including while a scan is running. A scan pass already in progress keeps
        using the settings it started with; the new settings take effect starting with
        the next scan pass (checked between passes, in the usual 1m, 5m, 60m order).
        """
        cfg = ScanConfig.from_dict(cfg_dict)
        if not cfg.any_timeframe:
            return False, "Please select at least one scan type (1m, 5m or 60m)."
        with self.lock:
            self.config = cfg
        return True, "Scan settings updated. They apply from the next scan."

    def stop(self):
        self._stop.set()
        with self.lock:
            if self.scanning:
                self.status = "Stopping..."

    def clear(self, tab_key: str):
        with self.lock:
            self.tabs[tab_key].clear()

    # ---- scan loop ------------------------------------------------------ #
    def _loop(self):
        """
        Runs 1m/5m/60m scan passes back-to-back, then waits `scan_interval` seconds,
        repeating until stopped. At 3:25 PM IST (5 min before NSE close) a scan that is
        still running is cut off: the cutoff is checked before every symbol and every
        second of the wait between passes, so it stops within moments of 3:25 (a symbol
        whose download is already in flight still completes). See `_cutoff_reached`.
        """
        auto_stopped = False
        try:
            while not self._stop.is_set():
                if self._cutoff_reached():
                    auto_stopped = True
                    break
                cfg = self.config
                for key, enabled in (("1m", cfg.scan_1m), ("5m", cfg.scan_5m), ("60m", cfg.scan_60m)):
                    if not enabled:
                        continue
                    self._scan_tab(self.tabs[key], cfg)
                    if self._stop.is_set():
                        break
                    if self._cutoff_reached():
                        auto_stopped = True
                        break
                if self._stop.is_set() or auto_stopped:
                    break
                for i in range(cfg.scan_interval):
                    left = cfg.scan_interval - i
                    with self.lock:
                        self.status = f"Next scan in {left}s..."
                        self.progress = {**_idle_progress(), "phase": "waiting",
                                         "wait_total": cfg.scan_interval, "wait_left": left}
                    if self._stop.wait(1) or self._cutoff_reached():
                        break
        except Exception as e:  # noqa: BLE001
            log.exception("scan loop crashed")
            self._record_error("-", "-", f"scan loop crashed: {e}")
        finally:
            with self.lock:
                self.scanning = False
                self.auto_stopped = auto_stopped
                self.status = "Stopped: market close (3:25 PM IST) reached" if auto_stopped else "Stopped"
                self.progress = _idle_progress()

    def _record_error(self, symbol: str, tab: str, msg: str):
        with self.lock:
            self.error_count += 1
            self.errors.append({"time": self.now_fn().strftime("%H:%M:%S"),
                                "symbol": symbol, "tab": tab, "error": msg})

    def _prev_week_high(self, symbol: str, session_date) -> float | None:
        """Previous week's high for `symbol`, from daily candles. Downloaded once per symbol per session
        date and cached, so it costs one extra request per symbol per day - not one per signal. A failed
        download is reported and NOT cached, so the next scan tries again."""
        key = (symbol, session_date)
        with self._pwh_lock:
            if key in self._pwh_cache:
                return self._pwh_cache[key]
        try:
            daily = self.fetcher(symbol, period="1mo", interval="1d")
        except Exception as e:  # noqa: BLE001
            self._record_error(symbol, "1d", f"previous week high: {str(e)[:150]}")
            return None
        value = _week_high(daily, session_date)
        with self._pwh_lock:
            self._pwh_cache[key] = value
        return value

    def _record_match(self, tab: ScanTab, scan_no: int, scan_time: str, stock: dict,
                      scan_date: str | None = None):
        """Publish one signal immediately so the UI can show it while the scan is still running."""
        if scan_date is None:
            scan_date = self.now_fn().strftime("%Y-%m-%d")
        with self.lock:
            key = f"{stock['Symbol']}_{stock['Band Status']}"
            action = "New Signal"
            if key in tab.signal_tracker:
                tab.signal_tracker[key] += 1
                action = f"Continue {tab.signal_tracker[key] - 1}"
            else:
                tab.signal_tracker[key] = 1
            level_new = False
            if stock.get("Level") == "PDH+PWH" and stock["Symbol"] not in tab.both_seen:
                tab.both_seen.add(stock["Symbol"])
                level_new = True                      # the crossing moment: the UI blinks this tag once
            self._seq += 1
            row = {**stock, "id": self._seq, "Scan#": scan_no, "Date": scan_date,
                   "Time": scan_time, "ActionType": action, "LevelNew": level_new}
            tab.all_results.append(row)
            st = tab.scan_stats.get(scan_no)
            if st is None:
                tab.scan_stats[scan_no] = {"scan_no": scan_no, "time": scan_time, "count": 1}
            else:
                st["count"] += 1
            if row["Band Status"] == "Setup":
                tab.n_setup += 1
                tab.setup_syms.add(row["Symbol"])
            else:
                tab.n_breakout += 1
            if row.get("Level") == "PDH+PWH":
                tab.both_syms.add(row["Symbol"])
            # The Scan# is only "used up" once a pass actually produces output, so passes
            # with no signals never leave a gap in the sequence.
            tab.scan_count = max(tab.scan_count, scan_no)
            tab.version += 1
            self.progress["found"] += 1
        self._save_signal(tab, row)

    def _save_signal(self, tab: ScanTab, row: dict):
        """Write one signal to SQLite (outside the engine lock). A database problem must never
        stop a scan, so failures are logged and surfaced once in the errors list."""
        if self.store is None:
            return
        try:
            self.store.save_signal({**row, "Timeframe": tab.key})
        except Exception as e:  # noqa: BLE001
            log.warning("could not save signal to SQLite: %s", e)
            if not self._store_error_reported:
                self._store_error_reported = True
                self._record_error(row["Symbol"], tab.key, f"Could not save to SQLite: {str(e)[:150]}")

    def _scan_tab(self, tab: ScanTab, cfg: ScanConfig):
        with self.lock:
            # Provisional number: the next unused Scan#. tab.scan_count only advances when
            # this pass records a signal (see _record_match), so an empty pass hands the
            # same number to the next pass instead of skipping it.
            scan_no = tab.scan_count + 1
            prev_streak = dict(tab.level_streak)   # who had a cleared level on the previous completed pass
            symbols = list(self.stock_list)  # snapshot: a list change mid-scan applies next scan
            total = len(symbols)
            self.progress = {**_idle_progress(), "phase": "scanning", "tab": tab.key,
                             "tab_name": tab.name, "scan_no": scan_no, "total": total}
        scan_now = self.now_fn()            # one clock read: Date and Time always agree
        scan_time = scan_now.strftime("%H:%M:%S")
        scan_date = scan_now.strftime("%Y-%m-%d")
        cleared_now: set[str] = set()

        def work(symbol: str):
            if self._stop.is_set() or self._cutoff_reached():
                return
            with self.lock:
                self.progress["started"] += 1
                self.progress["symbol"] = symbol
                self.status = f"[{tab.name}] Scanning {symbol} ({self.progress['started']}/{total})"
            try:
                data = self.fetcher(symbol, period=tab.period, interval=tab.interval)
                if data is None or data.empty:
                    return
                data = calculate_indicators(data, cfg.rsi_period)
                if data is None:
                    return
                result = check_conditions(data, symbol, tab, cfg, self._prev_week_high)
                if result:
                    if result["Level"]:
                        with self.lock:
                            cleared_now.add(symbol)
                        if cfg.level_confirm and prev_streak.get(symbol, 0) < 1:
                            result["Level"] = ""      # first pass above the level: show it once it has held a second pass
                    self._record_match(tab, scan_no, scan_time, result, scan_date)
                if cfg.flag_setups:
                    setup = check_setup(data, symbol, tab, cfg, self._prev_week_high)
                    if setup:
                        self._record_match(tab, scan_no, scan_time, setup, scan_date)
            except Exception as e:  # noqa: BLE001
                self._record_error(symbol, tab.key, str(e)[:200])
            finally:
                with self.lock:
                    self.progress["done"] += 1

        if cfg.workers > 1:
            with ThreadPoolExecutor(max_workers=cfg.workers) as ex:
                list(ex.map(work, symbols))
        else:
            for sym in symbols:
                if self._stop.is_set() or self._cutoff_reached():
                    break
                work(sym)
        if not (self._stop.is_set() or self._cutoff_reached()):      # only a COMPLETED pass moves the streaks on
            with self.lock:
                tab.level_streak = {s: prev_streak.get(s, 0) + 1 for s in cleared_now}

    # ---- read side ------------------------------------------------------ #
    def snapshot(self) -> dict:
        with self.lock:
            return {
                "scanning": self.scanning,
                "status": self.status,
                "auto_stopped": self.auto_stopped,
                "progress": dict(self.progress),
                "symbols": len(self.stock_list),
                "file_name": self.file_name,
                "config": self.config.__dict__.copy(),
                "error_count": self.error_count,
                "errors": list(self.errors)[-10:],
                "tabs": {k: {"name": t.name, "scan_count": t.scan_count,
                             "total_results": len(t.all_results), "version": t.version}
                         for k, t in self.tabs.items()},
            }

    def query(self, tab_key: str, f: dict) -> list[dict]:
        with self.lock:
            rows = list(self.tabs[tab_key].all_results)
        return filter_results(rows, f)

    def scan_list(self, tab_key: str) -> list[dict]:
        """Distinct Scan# values that actually have signals in this tab (for the
        export dropdown), newest first, each with its scan time and signal count."""
        with self.lock:
            stats = [dict(e) for e in self.tabs[tab_key].scan_stats.values()]
        return sorted(stats, key=lambda e: e["scan_no"], reverse=True)

    def results_view(self, tab_key: str, f: dict, limit: int) -> dict:
        """What the results table needs for one tab + filter: the newest `limit` matching rows (newest first) and the
        counts. Rows are only ever appended (until the tab is cleared), so each distinct filter keeps a running view
        and a refresh only looks at the rows that arrived since the last one - the cost no longer grows with the
        amount of output collected. The answer is identical to filtering the whole list."""
        tab = self.tabs[tab_key]
        kind = f.get("kind", "all")
        key = (tab_key, limit) + tuple((k, tuple(v) if isinstance(v, list) else v) for k, v in sorted(f.items()))
        pred = compile_filter(f)
        with self._view_lock:
            v = self._views.pop(key, None)
            with self.lock:
                epoch, upto = tab.epoch, len(tab.all_results)
                if v is None or v["epoch"] != epoch:
                    v = {"epoch": epoch, "done": 0, "matched": 0, "above": 0, "below": 0, "recent": deque(maxlen=limit)}
                fresh = tab.all_results[v["done"]:upto]
                in_view = upto if kind == "all" else (tab.n_breakout if kind == "breakout" else tab.n_setup)
                both, setups = len(tab.both_syms), len(tab.setup_syms)
            matched = v["matched"]
            above = v["above"]
            below = v["below"]
            recent = v["recent"]
            for r in fresh:
                if pred is None or pred(r):
                    matched += 1
                    band = r["Band Status"]
                    if band == "Above Band":
                        above += 1
                    elif band == "Below Band":
                        below += 1
                    recent.append(r)
            v.update(done=upto, matched=matched, above=above, below=below)
            self._views[key] = v                       # most recently used goes last
            while len(self._views) > 16:
                self._views.popitem(last=False)
            rows = list(recent)
        rows.reverse()
        return {"total_all": in_view, "total_filtered": matched, "above": above, "below": below,
                "both": both, "setups": setups, "rows": rows}
