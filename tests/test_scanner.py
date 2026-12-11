"""Tests use a fake fetcher, so no network is needed."""
import datetime as dt
import io
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app                      # noqa: E402
from storage import SignalStore                 # noqa: E402
from scanner import (IST, ScanConfig, ScanTab, ScannerEngine, _rel_vol,  # noqa: E402
                     calculate_indicators, check_conditions, filter_results, parse_filters)

_TODAY = pd.Timestamp("2026-01-08", tz="Asia/Kolkata")  # fixed weekday anchor; keeps data generators
                                                         # deterministic regardless of the real date


def intraday(n_days=6, per_day=75, last_move=0.0, freq="5min", today_vol_mult=1.0, base_vol=1000.0):
    """
    Flat-ish random walk on NSE hours; `last_move` is a % jump on the final candle.
    Volume is a deterministic `base_vol` for every candle except the last (today's)
    trading day, which is scaled by `today_vol_mult` - so Rel Vol comes out to exactly
    `today_vol_mult` when there are >= 2 days of data.
    Anchored to a fixed weekday (not the real wall-clock date), so tests don't flake
    out over a weekend.
    """
    rng = np.random.default_rng(1)
    days = pd.bdate_range(end=_TODAY, periods=n_days)
    idx = []
    for d in days:
        idx += list(pd.date_range(d + pd.Timedelta(hours=9, minutes=15), periods=per_day,
                                  freq=freq, tz="Asia/Kolkata"))
    close = 100 + np.cumsum(rng.normal(0, 0.05, len(idx)))
    close[-1] = close[-2] * (1 + last_move / 100)
    volume = np.full(len(idx), float(base_vol))
    volume[-per_day:] *= today_vol_mult
    df = pd.DataFrame({"Open": np.r_[close[0], close[:-1]], "High": close + 0.05,
                       "Low": close - 0.05, "Close": close, "Volume": volume},
                      index=pd.DatetimeIndex(idx))
    df.iloc[-1, df.columns.get_loc("High")] = max(close[-1], close[-2]) + 0.05
    df.iloc[-1, df.columns.get_loc("Low")] = min(close[-1], close[-2]) - 0.05
    return df


def daily(n=40, drift=0.0):
    idx = pd.bdate_range(end=_TODAY, periods=n, tz="Asia/Kolkata")
    close = 100 + np.cumsum(np.full(n, drift)) + np.random.default_rng(2).normal(0, 0.3, n)
    return pd.DataFrame({"Open": close, "High": close + 1, "Low": close - 1, "Close": close, "Volume": 1e5}, index=idx)


def make_fetcher(moves, vol_mults=None):
    """moves: symbol -> % jump on the last candle. vol_mults: symbol -> today's Rel Vol multiplier."""
    vol_mults = vol_mults or {}

    def fetch(symbol, period, interval, **kw):
        if symbol == "BROKEN.NS":
            raise RuntimeError("yahoo said no")
        mult = vol_mults.get(symbol, 1.0)
        if interval == "1m":
            return intraday(per_day=375, freq="1min", last_move=moves.get(symbol, 0.0), today_vol_mult=mult)
        if interval == "5m":
            return intraday(last_move=moves.get(symbol, 0.0), today_vol_mult=mult)
        if interval == "60m":
            return intraday(n_days=20, per_day=7, freq="60min", last_move=moves.get(symbol, 0.0), today_vol_mult=mult)
        if interval == "1d":
            return daily()
        raise AssertionError(interval)
    return fetch


CFG = ScanConfig()


def test_above_and_below_breakouts_detected():
    tab = ScanTab("5m")
    up = calculate_indicators(intraday(last_move=+2.0, today_vol_mult=2.0))
    r = check_conditions(up, "UP.NS", tab, CFG)
    assert r and r["Band Status"] == "Above Band"
    assert r["Change%"] != 0 and r["LTP"] > 100
    assert r["RelVol"] == pytest.approx(2.0, rel=1e-6)

    down = calculate_indicators(intraday(last_move=-2.0, today_vol_mult=0.4))
    r = check_conditions(down, "DN.NS", tab, CFG)
    assert r and r["Band Status"] == "Below Band"
    assert r["RelVol"] == pytest.approx(0.4, rel=1e-6)


def test_rel_vol_calculation_and_edge_cases():
    tab5 = ScanTab("5m")
    tab60 = ScanTab("60m")

    # today's average / full previous day's average, capped at intervals_per_day candles
    df = calculate_indicators(intraday(n_days=3, today_vol_mult=1.5))
    assert _rel_vol(df, tab5) == pytest.approx(1.5, rel=1e-6)

    df60 = calculate_indicators(intraday(n_days=3, per_day=7, freq="60min", today_vol_mult=0.75))
    assert _rel_vol(df60, tab60) == pytest.approx(0.75, rel=1e-6)

    # only one trading day of data -> nothing to compare against -> 0.0, no crash
    assert _rel_vol(calculate_indicators(intraday(n_days=1)), tab5) == 0.0

    # previous day present but with zero volume -> 0.0 rather than a ZeroDivisionError
    df0 = calculate_indicators(intraday(n_days=2))
    df0.loc[df0.index.normalize() == df0.index.normalize()[0], "Volume"] = 0.0
    assert _rel_vol(df0, tab5) == 0.0

    assert _rel_vol(pd.DataFrame(), tab5) == 0.0


def test_no_breakout_returns_none():
    tab = ScanTab("5m")
    flat = calculate_indicators(intraday(last_move=0.0))
    assert check_conditions(flat, "FLAT.NS", tab, CFG) is None


def test_prev_day_high_and_json_safe():
    import json
    tab = ScanTab("5m")
    df = calculate_indicators(intraday(last_move=+3.0))
    r = check_conditions(df, "UP.NS", tab, CFG)
    dates = df.index.date
    prev_date = dates[dates < dates[-1]][-1]
    expected = float(df[dates == prev_date]["High"].max())          # highest candle high of the previous session
    assert abs(r["PrevDayHigh"] - expected) < 0.005
    assert r["PrevDayHigh"] < r["LTP"]                               # the +3% breakout cleared yesterday's high
    json.dumps(r, allow_nan=False)  # no NaN/inf anywhere
    assert not any(k in r for k in ("WeekHL_Color", "Week1Pct", "PrevWeekLow"))       # old weekly status is gone
    assert r["PrevWeekHigh"] is None and r["Level"] == "PDH"                         # no week-high provider: only PDH can be judged


def test_prev_day_high_is_none_without_an_earlier_session():
    from scanner import _prev_day_high
    one_day = intraday(n_days=1)
    assert _prev_day_high(one_day) is None
    two = intraday(n_days=2)
    assert _prev_day_high(two) == float(two[two.index.date == two.index.date[0]]["High"].max())


def test_filters():
    rows = [
        {"id": 1, "Symbol": "AAA.NS", "Band Status": "Above Band", "RSI(14)": 82.0, "Change%": 2.0,
         "Scan#": 1, "ActionType": "New Signal", "RelVol": 2.5},
        {"id": 2, "Symbol": "BBB.NS", "Band Status": "Below Band", "RSI(14)": 20.0, "Change%": -3.0,
         "Scan#": 2, "ActionType": "Continue 1", "RelVol": 0.6},
    ]
    f = lambda **kw: filter_results(rows, parse_filters(kw))  # noqa: E731
    assert len(f()) == 2
    assert [r["id"] for r in f(symbol="aaa")] == [1]
    assert [r["id"] for r in f(band="Below Band")] == [2]
    assert [r["id"] for r in f(rsi_op="gt", rsi_val="50")] == [1]
    assert [r["id"] for r in f(rsi_op="lt", rsi_val="50")] == [2]
    assert [r["id"] for r in f(change_op="<", change_val="0")] == [2]
    assert [r["id"] for r in f(relvol_op=">=", relvol_val="1")] == [1]
    assert [r["id"] for r in f(relvol_op="<", relvol_val="1")] == [2]
    assert [r["id"] for r in f(relvol_op="=", relvol_val="2.5")] == [1]
    assert len(f(week1="Red")) == 2                      # the removed Week H/L filter is ignored if still sent
    assert [r["id"] for r in f(scan_from="2")] == [2]
    assert [r["id"] for r in f(action_types="New Signal")] == [1]
    assert len(f(action_types="")) == 2            # nothing selected == no restriction
    with pytest.raises(ValueError):
        parse_filters({"scan_from": "5", "scan_to": "2"})
    with pytest.raises(ValueError):
        parse_filters({"rsi_val": "abc"})


def wait_until(pred, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.1)
    return False


def test_engine_tracks_new_and_continue_and_errors():
    eng = ScannerEngine(fetcher=make_fetcher({"UP.NS": 2.0}))
    eng.set_symbols(["UP.NS", "FLAT.NS", "BROKEN.NS"])
    ok, _ = eng.start({"scan_5m": True, "scan_60m": False, "scan_interval": 5})
    assert ok
    tab = eng.tabs["5m"]
    assert wait_until(lambda: tab.scan_count >= 1 and len(tab.all_results) >= 1)
    eng.stop()
    assert wait_until(lambda: not eng.scanning)
    assert tab.all_results[0]["ActionType"] == "New Signal"
    assert eng.error_count >= 1 and eng.errors[-1]["symbol"] == "BROKEN.NS"
    # a second scan of the same symbol+band must be a "Continue 1"
    eng._stop.clear()                       # start() normally does this
    n = len(tab.all_results)
    eng._scan_tab(tab, ScanConfig())
    assert len(tab.all_results) == n + 1
    assert tab.all_results[-1]["ActionType"] == "Continue 1"
    assert eng.status  # never empty


def test_engine_parallel_workers():
    eng = ScannerEngine(fetcher=make_fetcher({"A.NS": 2.0, "B.NS": -2.0}))
    eng.set_symbols(["A.NS", "B.NS", "C.NS", "D.NS"])
    eng._scan_tab(eng.tabs["5m"], ScanConfig(workers=4))
    assert {r["Symbol"] for r in eng.tabs["5m"].all_results} == {"A.NS", "B.NS"}


def _clock(*times):
    """Returns each given IST datetime once, then repeats the last one forever."""
    it = iter(times)
    last = times[-1]

    def now():
        nonlocal last
        last = next(it, last)
        return last
    return now


class _Clock:
    """A settable IST clock for the cutoff tests."""
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


BEFORE_CUTOFF = dt.datetime(2026, 1, 5, 15, 20, tzinfo=IST)
AFTER_CUTOFF = dt.datetime(2026, 1, 5, 15, 26, tzinfo=IST)


def test_cutoff_stops_a_scan_in_the_middle_of_a_pass():
    """At 3:25 PM IST a scan that is still working through its symbols is cut off right there
    (not after the whole pass), and the passes after it never start."""
    clk = _Clock(BEFORE_CUTOFF)
    symbols = [f"S{i}.NS" for i in range(6)]
    base = make_fetcher({sym: 2.0 for sym in symbols})
    downloads = {"n": 0}

    def fetch(symbol, period, interval, **kw):
        if interval != "1d":                        # count intraday downloads only (not the daily one for the week's high)
            downloads["n"] += 1
            if downloads["n"] == 2:
                clk.t = AFTER_CUTOFF                # 3:25 PM strikes while the 2nd symbol downloads
        return base(symbol, period, interval, **kw)

    eng = ScannerEngine(fetcher=fetch, now_fn=clk)
    eng.set_symbols(symbols)
    ok, _ = eng.start({"scan_5m": True, "scan_60m": True, "scan_interval": 5})
    assert ok and wait_until(lambda: not eng.scanning)
    snap = eng.snapshot()
    assert snap["auto_stopped"] is True and "3:25" in snap["status"]
    assert {r["Symbol"] for r in eng.tabs["5m"].all_results} == {"S0.NS", "S1.NS"}   # S2..S5 never scanned
    assert downloads["n"] == 2
    assert eng.tabs["60m"].scan_count == 0                                            # next pass never started


def test_cutoff_also_stops_a_scan_that_is_waiting_between_passes():
    """The wait between passes (up to an hour) must not run past 3:25 PM."""
    clk = _Clock(BEFORE_CUTOFF)
    eng = ScannerEngine(fetcher=make_fetcher({"AAA.NS": 2.0}), now_fn=clk)
    eng.set_symbols(["AAA.NS"])
    eng.start({"scan_5m": True, "scan_interval": 3600})
    assert wait_until(lambda: eng.snapshot()["progress"]["phase"] == "waiting")
    assert eng.scanning
    clk.t = AFTER_CUTOFF
    assert wait_until(lambda: not eng.scanning, timeout=5)        # within a couple of seconds, not an hour
    assert eng.snapshot()["auto_stopped"] is True


def test_scan_started_after_cutoff_runs_but_is_still_cut_off_at_the_next_3_25():
    """Start is allowed at any time. A scan started after 3:25 PM just runs; if it is still running
    when 3:25 PM comes round again, it is stopped then."""
    clk = _Clock(dt.datetime(2026, 1, 5, 21, 30, tzinfo=IST))     # 9:30 PM
    eng = ScannerEngine(fetcher=make_fetcher({"AAA.NS": 2.0}), now_fn=clk)
    eng.set_symbols(["AAA.NS"])
    ok, _ = eng.start({"scan_5m": True, "scan_interval": 5})
    assert ok
    assert wait_until(lambda: eng.tabs["5m"].scan_count >= 1)     # it really scanned
    time.sleep(1.5)
    assert eng.scanning and not eng.snapshot()["auto_stopped"]    # not cut off at 9:30 PM
    clk.t = dt.datetime(2026, 1, 6, 10, 0, tzinfo=IST)            # next morning, still running
    time.sleep(1.5)
    assert eng.scanning
    clk.t = dt.datetime(2026, 1, 6, 15, 25, tzinfo=IST)           # 3:25 PM: cut off
    assert wait_until(lambda: not eng.scanning, timeout=5)
    assert eng.snapshot()["auto_stopped"] is True


def test_no_auto_stop_before_cutoff():
    before = dt.datetime(2026, 1, 5, 11, 0, tzinfo=IST)
    eng = ScannerEngine(fetcher=make_fetcher({"AAA.NS": 2.0}), now_fn=_clock(before))
    eng.set_symbols(["AAA.NS"])
    eng.start({"scan_5m": True, "scan_interval": 5})
    assert wait_until(lambda: eng.tabs["5m"].scan_count >= 1)
    assert eng.scanning and not eng.snapshot()["auto_stopped"]
    eng.stop()
    assert wait_until(lambda: not eng.scanning)
    assert eng.snapshot()["auto_stopped"] is False


def test_starting_after_cutoff_scans_normally_and_never_auto_stops():
    """
    Regression test: starting a scan when the clock is already past 3:25 PM IST
    (e.g. evening testing, or a browser reload late in the day) must scan exactly
    like any other time of day - not stop itself before the first pass ever runs.
    The auto-stop only applies to a scan that was already running before the cutoff.
    """
    after = dt.datetime(2026, 1, 5, 21, 26, tzinfo=IST)
    eng = ScannerEngine(fetcher=make_fetcher({"AAA.NS": 2.0, "BBB.NS": 2.0}), now_fn=_clock(after))
    eng.set_symbols(["AAA.NS", "BBB.NS"])
    ok, _ = eng.start({"scan_5m": True, "scan_60m": True, "scan_interval": 5})
    assert ok
    assert wait_until(lambda: eng.tabs["5m"].scan_count >= 1 and eng.tabs["60m"].scan_count >= 1)
    assert eng.scanning and not eng.snapshot()["auto_stopped"]   # never armed, never stops itself
    eng.stop()
    assert wait_until(lambda: not eng.scanning)
    assert eng.snapshot()["auto_stopped"] is False


def test_update_config_applies_from_the_next_scan_pass():
    """
    Live setup changes must not disturb a pass already in progress: while the 5m
    scan of a slow symbol is in flight, flipping to 60m-only must have no effect
    until that pass finishes, after which the *next* pass (checked right after the
    wait interval) picks up the new settings and scans 60m instead of 5m.
    """
    gate = threading.Event()
    base = make_fetcher({"SLOW.NS": 2.0})

    def fetch(symbol, period, interval, **kw):
        if symbol == "SLOW.NS" and interval == "5m":
            gate.wait(10)
        return base(symbol, period, interval, **kw)

    eng = ScannerEngine(fetcher=fetch)
    eng.set_symbols(["SLOW.NS"])
    assert eng.start({"scan_5m": True, "scan_60m": False, "scan_interval": 5})[0]
    try:
        assert wait_until(lambda: eng.snapshot()["progress"]["symbol"] == "SLOW.NS")
        assert eng.snapshot()["progress"]["tab"] == "5m"   # the in-flight pass has already started
        ok, msg = eng.update_config({"scan_5m": False, "scan_60m": True, "scan_interval": 5})
        assert ok and "next scan" in msg
        assert eng.tabs["60m"].scan_count == 0        # next pass hasn't started yet - unaffected so far
    finally:
        gate.set()
    assert wait_until(lambda: eng.tabs["60m"].scan_count >= 1)  # next pass switched to 60m
    assert eng.tabs["5m"].scan_count == 1                       # 5m was not scanned again
    eng.stop()
    assert wait_until(lambda: not eng.scanning)


def test_update_config_rejects_no_timeframe():
    eng = ScannerEngine(fetcher=make_fetcher({}))
    ok, msg = eng.update_config({"scan_5m": False, "scan_60m": False})
    assert not ok and "at least one" in msg


BUNDLED = Path(__file__).resolve().parent.parent / "data" / "ScannerData.xlsx"


@pytest.fixture
def client():
    eng = ScannerEngine(fetcher=make_fetcher({"UP.NS": 2.0, "DN.NS": -2.0}))
    app = create_app(eng)
    return app.test_client(), eng


def test_api_end_to_end(client):
    c, eng = client
    assert c.get("/").status_code == 200
    assert c.get("/static/js/app.js").status_code == 200

    # start without symbols -> 409
    assert c.post("/api/scan/start", json={}).status_code == 409

    # bad file type
    r = c.post("/api/import", data={"file": (io.BytesIO(b"x"), "a.txt")}, content_type="multipart/form-data")
    assert r.status_code == 400

    csv = b"Symbol\nup.ns\n DN.NS \nFLAT.NS\nup.ns\n"
    r = c.post("/api/import", data={"file": (io.BytesIO(csv), "list.csv")}, content_type="multipart/form-data")
    assert r.get_json()["count"] == 3        # header dropped, trimmed, upper-cased, de-duplicated

    # xlsx import
    buf = io.BytesIO()
    pd.DataFrame({"Symbol": ["UP.NS", "DN.NS", "FLAT.NS"]}).to_excel(buf, index=False)
    buf.seek(0)
    r = c.post("/api/import", data={"file": (buf, "list.xlsx")}, content_type="multipart/form-data")
    assert r.get_json()["count"] == 3

    assert c.post("/api/scan/start", json={"scan_5m": False, "scan_60m": False}).status_code == 409
    assert c.post("/api/scan/start", json={"scan_5m": True, "scan_interval": 5}).get_json()["ok"]
    assert c.post("/api/scan/start", json={}).status_code == 409   # already running
    tab = eng.tabs["5m"]
    assert wait_until(lambda: len(tab.all_results) >= 2)

    # live scan-setup update while running
    assert c.post("/api/scan/config", json={"scan_5m": False, "scan_60m": False}).status_code == 400
    r = c.post("/api/scan/config", json={"scan_5m": True, "scan_60m": True, "scan_interval": 5}).get_json()
    assert r["ok"] and eng.config.scan_60m is True

    st = c.get("/api/state").get_json()
    assert st["scanning"] and st["symbols"] == 3 and st["tabs"]["5m"]["total_results"] >= 2

    res = c.get("/api/results?tab=5m&band=Above Band").get_json()
    assert res["total_filtered"] >= 1 and all(r["Band Status"] == "Above Band" for r in res["rows"])
    assert c.get("/api/results?tab=5m&scan_from=9&scan_to=1").status_code == 400
    assert c.get("/api/results?tab=nope").status_code == 400

    exp = c.get("/api/export?tab=5m")
    assert exp.status_code == 200 and exp.mimetype == "text/csv"
    header = exp.get_data(as_text=True).splitlines()[0]
    assert header.startswith("Scan#,Date,Time,Symbol,LTP") and header.endswith("PrevDayHigh,PrevWeekHigh,Level,EMA5High,Headroom%,OpenLow") and "Week1" not in header

    c.post("/api/scan/stop")
    assert wait_until(lambda: not eng.scanning)
    assert c.post("/api/clear", json={"tab": "5m"}).get_json()["ok"]
    assert c.get("/api/results?tab=5m").get_json()["total_all"] == 0
    assert c.get("/api/export?tab=5m").status_code == 404


# ------------------------------------------------------------------ v2 ----
import threading                                     # noqa: E402

import sources                                       # noqa: E402


def test_header_detection():
    frame = lambda rows: pd.DataFrame(rows, dtype=str)   # noqa: E731
    # headerless: the first row is a real symbol and must NOT be dropped
    assert sources.symbols_from_frame(frame([["icicibank.ns"], ["INFY.NS"]])) == ["ICICIBANK.NS", "INFY.NS"]
    # headered
    assert sources.symbols_from_frame(frame([["Symbol"], ["tcs.ns"], [" tcs.ns "], [None]])) == ["TCS.NS"]
    # picks the Symbol column, not column A
    assert sources.symbols_from_frame(frame([["Company", "Ticker"], ["Infosys", "INFY.NS"]])) == ["INFY.NS"]
    assert sources.symbols_from_frame(frame([])) == []


@pytest.mark.skipif(not BUNDLED.exists(), reason="bundled workbook missing")
def test_bundled_workbook_sheets():
    sheets = sources.BundledWorkbook(BUNDLED).sheets()
    assert list(sheets) == ["Nifty50", "Nifty500", "Smallcap500", "NiftyTotalMarket"]
    assert len(sheets["Nifty50"]) == 50 and sheets["Nifty50"][0] == "ICICIBANK.NS"   # first row kept
    assert len(sheets["Smallcap500"]) == 420                                          # 1 duplicate removed
    assert all(s.endswith(".NS") for v in sheets.values() for s in v)


def test_quick_load_and_multisheet_upload(client):
    c, eng = client
    src = c.get("/api/sources").get_json()
    assert [s["name"] for s in src["bundled"]["sheets"]] == ["Nifty50", "Nifty500", "Smallcap500", "NiftyTotalMarket"]
    assert src["upload"] is None

    r = c.post("/api/load", json={"source": "bundled", "sheet": "Nifty50"}).get_json()
    assert r["count"] == 50 and "Nifty50" in r["file_name"] and len(eng.stock_list) == 50
    assert c.post("/api/load", json={"source": "bundled", "sheet": "Nope"}).status_code == 404
    assert c.post("/api/load", json={"source": "deadbeef", "sheet": "x"}).status_code == 404

    # multi-sheet, headerless upload -> needs a sheet choice, no symbols loaded yet
    buf = io.BytesIO()
    with pd.ExcelWriter(buf) as xw:
        pd.DataFrame(["AAA.NS", "BBB.NS", "CCC.NS"]).to_excel(xw, sheet_name="Alpha", index=False, header=False)
        pd.DataFrame(["Symbol", "ZZZ.NS"]).to_excel(xw, sheet_name="Beta", index=False, header=False)
        pd.DataFrame([[None]]).to_excel(xw, sheet_name="Empty", index=False, header=False)
    buf.seek(0)
    up = c.post("/api/import", data={"file": (buf, "mine.xlsx")}, content_type="multipart/form-data").get_json()
    assert up["needs_sheet"] and [s["name"] for s in up["sheets"]] == ["Alpha", "Beta"]   # empty sheet dropped
    assert len(eng.stock_list) == 50                                                      # unchanged so far
    assert c.get("/api/sources").get_json()["upload"]["token"] == up["token"]             # survives page reload

    assert c.post("/api/load", json={"source": up["token"], "sheet": "Alpha"}).get_json()["count"] == 3
    assert eng.stock_list == ["AAA.NS", "BBB.NS", "CCC.NS"]
    assert c.post("/api/load", json={"source": up["token"], "sheet": "Beta"}).get_json()["count"] == 1  # header skipped
    assert eng.stock_list == ["ZZZ.NS"]


def test_headerless_csv_upload_keeps_first_symbol(client):
    c, eng = client
    r = c.post("/api/import", data={"file": (io.BytesIO(b"ICICIBANK.NS\nINFY.NS\n"), "x.csv")},
               content_type="multipart/form-data").get_json()
    assert r["count"] == 2 and eng.stock_list[0] == "ICICIBANK.NS"


def test_progress_and_results_appear_while_scanning():
    gate = threading.Event()
    base = make_fetcher({"UP.NS": 2.0})

    def fetch(symbol, period, interval, **kw):
        if symbol == "GATE.NS":
            gate.wait(10)                      # hold the scan open mid-way
        return base(symbol, period, interval, **kw)

    eng = ScannerEngine(fetcher=fetch)
    eng.set_symbols(["UP.NS", "GATE.NS", "LAST.NS"])
    assert eng.start({"scan_5m": True, "scan_interval": 5})[0]
    try:
        # UP.NS is finished, the scan is blocked on GATE.NS -> the signal is already published
        assert wait_until(lambda: len(eng.tabs["5m"].all_results) == 1)
        p = eng.snapshot()["progress"]
        assert p["phase"] == "scanning" and p["symbol"] == "GATE.NS"
        assert (p["started"], p["total"], p["found"]) == (2, 3, 1)
        assert eng.snapshot()["scanning"]
    finally:
        gate.set()
    assert wait_until(lambda: eng.snapshot()["progress"]["phase"] == "waiting")
    assert eng.snapshot()["progress"]["wait_total"] == 5
    eng.stop()
    assert wait_until(lambda: not eng.scanning)
    assert eng.snapshot()["progress"]["phase"] == "idle"


# ------------------------------------------------- lookback = 0 (bands only) ----
CFG0 = ScanConfig(lookback_days=0)


def test_lookback_zero_is_accepted_and_not_clamped():
    assert ScanConfig.from_dict({"lookback_days": 0}).lookback_days == 0
    assert ScanConfig.from_dict({"lookback_days": "0"}).lookback_days == 0   # the UI sends strings
    assert ScanConfig.from_dict({"lookback_days": -3}).lookback_days == 0    # below range -> 0
    assert ScanConfig.from_dict({"lookback_days": 99}).lookback_days == 10
    assert ScanConfig.from_dict({}).lookback_days == 2                       # default unchanged
    eng = ScannerEngine(fetcher=make_fetcher({}))
    ok, _ = eng.update_config({"lookback_days": 0})
    assert ok and eng.config.lookback_days == 0


@pytest.mark.parametrize("key,kw", [
    ("5m", dict()),
    ("60m", dict(n_days=20, per_day=7, freq="60min")),
])
def test_lookback_zero_is_pure_band_check(key, kw):
    tab = ScanTab(key)
    col = lambda df, c: df.columns.get_loc(c)  # noqa: E731

    # A huge earlier high (today or before) blocks lookback >= 1 but is irrelevant at 0.
    up = intraday(last_move=+2.0, **kw)
    up.iloc[-2, col(up, "High")] = 500.0
    up = calculate_indicators(up)
    assert check_conditions(up, "UP.NS", tab, ScanConfig(lookback_days=1)) is None
    r = check_conditions(up, "UP.NS", tab, CFG0)
    assert r and r["Band Status"] == "Above Band"

    dn = intraday(last_move=-2.0, **kw)
    dn.iloc[-2, col(dn, "Low")] = 1.0
    dn = calculate_indicators(dn)
    assert check_conditions(dn, "DN.NS", tab, ScanConfig(lookback_days=1)) is None
    r = check_conditions(dn, "DN.NS", tab, CFG0)
    assert r and r["Band Status"] == "Below Band"

    # Exactly the band rule: signal iff close is beyond the band.
    for df in (up, dn, calculate_indicators(intraday(**kw))):
        close, hi, lo = df["Close"].iloc[-1], df["BB_Upper"].iloc[-1], df["BB_Lower"].iloc[-1]
        expected = "Above Band" if close > hi else "Below Band" if close < lo else None
        r = check_conditions(df, "X.NS", tab, CFG0)
        assert (r["Band Status"] if r else None) == expected

    # No move -> no signal.
    assert check_conditions(calculate_indicators(intraday(**kw)), "FLAT.NS", tab, CFG0) is None


def test_lookback_zero_can_signal_on_first_candle_of_session():
    tab = ScanTab("5m")
    df = calculate_indicators(intraday(last_move=+2.0).iloc[:-74])   # latest candle = first of its day
    assert df.index[-1].date() != df.index[-2].date()
    r = check_conditions(df, "UP.NS", tab, CFG0)
    assert (r is not None) == bool(df["Close"].iloc[-1] > df["BB_Upper"].iloc[-1])


def test_lookback_zero_engine_filters_and_export(client):
    c, eng = client
    c.post("/api/import", data={"file": (io.BytesIO(b"Symbol\nUP.NS\nDN.NS\nFLAT.NS\n"), "l.csv")},
           content_type="multipart/form-data")
    for key in ("5m", "60m"):
        eng._scan_tab(eng.tabs[key], ScanConfig(lookback_days=0))
        res = c.get(f"/api/results?tab={key}").get_json()
        assert {r["Symbol"] for r in res["rows"]} == {"UP.NS", "DN.NS"}
        assert res["above"] == 1 and res["below"] == 1
        # filters work on band-only signals like any other
        up = c.get(f"/api/results?tab={key}&band=Above Band&rsi_op=gt&rsi_val=50&change_op=>&change_val=0").get_json()
        assert [r["Symbol"] for r in up["rows"]] == ["UP.NS"]
        # a second pass records Continue rows; Scan# filter/export still work
        eng._scan_tab(eng.tabs[key], ScanConfig(lookback_days=0))
        cont = c.get(f"/api/results?tab={key}&action_types=Continue 1&scan_from=2&scan_to=2").get_json()
        assert cont["total_filtered"] == 2
        exp = c.get(f"/api/export?tab={key}&scan_from=1&scan_to=1&symbol_format=nse")
        lines = exp.get_data(as_text=True).splitlines()
        assert exp.status_code == 200 and len(lines) == 3 and "NSE:UP" in exp.get_data(as_text=True)
        assert [s["scan_no"] for s in c.get(f"/api/scans?tab={key}").get_json()["scans"]] == [2, 1]


# ------------------------------------------------------- 1 minute timeframe ----
def test_one_minute_tab_is_defined():
    from scanner import TAB_DEFS
    d = TAB_DEFS["1m"]
    assert (d["interval"], d["intervals_per_day"], d["tv_interval"]) == ("1m", 375, "1")
    assert d["period"] == "7d"                       # yfinance's maximum for 1-minute data
    t = ScanTab("1m")
    assert t.name == "1 Minute" and t.intervals_per_day == 375
    assert ScanConfig.from_dict({"scan_1m": True}).scan_1m is True
    assert ScanConfig.from_dict({}).scan_1m is False  # off unless asked for
    eng = ScannerEngine(fetcher=make_fetcher({}))
    assert eng.update_config({"scan_1m": True, "scan_5m": False, "scan_60m": False})[0]   # 1m alone is valid
    assert not eng.update_config({"scan_1m": False, "scan_5m": False, "scan_60m": False})[0]


TF_KW = {"1m": dict(per_day=375, freq="1min"), "5m": dict(), "60m": dict(n_days=20, per_day=7, freq="60min")}


@pytest.mark.parametrize("key", ["1m", "5m", "60m"])
def test_lookback_window_matches_days_for_every_timeframe(key):
    """Lookback 0 = bands only; lookback N = highest high / lowest low of the previous N
    days of candles (N x intervals_per_day). A spike at the oldest candle inside the
    N-day window blocks lookback N but not N-1, for 1m exactly like 5m and 60m."""
    tab = ScanTab(key)
    kw = TF_KW[key]
    per_day = kw.get("per_day", 75)
    assert tab.intervals_per_day == per_day
    for n in (1, 2, 3):
        for side, col, spike, move in (("Above Band", "High", 500.0, +8.0), ("Below Band", "Low", 1.0, -8.0)):
            df = intraday(last_move=move, **kw)
            df.iloc[-(n * per_day + 1), df.columns.get_loc(col)] = spike
            df = calculate_indicators(df)
            assert check_conditions(df, "X.NS", tab, ScanConfig(lookback_days=n)) is None
            r = check_conditions(df, "X.NS", tab, ScanConfig(lookback_days=n - 1))   # n-1 == 0 -> bands only
            assert r and r["Band Status"] == side


def test_one_minute_scan_end_to_end_filters_and_export():
    # +/-8% jumps: clear the multi-day high/low windows of a 1-minute random walk
    app = create_app(ScannerEngine(fetcher=make_fetcher({"UP.NS": 8.0, "DN.NS": -8.0})), bundled_path=Path("/nonexistent"))
    c = app.test_client()
    eng = app.extensions["scanner"]
    eng.set_symbols(["UP.NS", "DN.NS", "FLAT.NS"])
    for lookback in (0, 1, 2):
        eng.tabs["1m"].clear()
        eng._scan_tab(eng.tabs["1m"], ScanConfig(scan_1m=True, lookback_days=lookback))
        res = c.get("/api/results?tab=1m").get_json()
        assert {r["Symbol"] for r in res["rows"]} == {"UP.NS", "DN.NS"}
        up = c.get("/api/results?tab=1m&band=Above Band&rsi_op=gt&rsi_val=50&change_op=>&change_val=0").get_json()
        assert [r["Symbol"] for r in up["rows"]] == ["UP.NS"]
        eng._scan_tab(eng.tabs["1m"], ScanConfig(scan_1m=True, lookback_days=lookback))
        cont = c.get("/api/results?tab=1m&action_types=Continue 1&scan_from=2&scan_to=2").get_json()
        assert cont["total_filtered"] == 2
        exp = c.get("/api/export?tab=1m&scan_from=1&scan_to=1&symbol_format=nse")
        txt = exp.get_data(as_text=True)
        assert exp.status_code == 200 and len(txt.splitlines()) == 3 and "NSE:UP" in txt
        assert [x["scan_no"] for x in c.get("/api/scans?tab=1m").get_json()["scans"]] == [2, 1]
    assert c.get("/api/state").get_json()["tabs"]["1m"]["name"] == "1 Minute"
    assert c.post("/api/clear", json={"tab": "1m"}).get_json()["ok"]


def test_engine_runs_1m_5m_60m_passes_in_order():
    eng = ScannerEngine(fetcher=make_fetcher({"UP.NS": 2.0}))
    eng.set_symbols(["UP.NS"])
    assert eng.start({"scan_1m": True, "scan_5m": True, "scan_60m": True, "scan_interval": 5})[0]
    assert wait_until(lambda: all(t.scan_count >= 1 for t in eng.tabs.values()))
    eng.stop()
    assert wait_until(lambda: not eng.scanning)
    assert {k: len(t.all_results) for k, t in eng.tabs.items()}.keys() == {"1m", "5m", "60m"}
    assert all(t.all_results[0]["Scan#"] == 1 and t.all_results[0]["ActionType"] == "New Signal"
               for t in eng.tabs.values())


# ------------------------------------------------ Scan# has no gaps ----
@pytest.mark.parametrize("key", ["1m", "5m", "60m"])
def test_scan_numbers_do_not_skip_when_a_scan_has_no_output(key):
    moves = {"UP.NS": 2.0}
    eng = ScannerEngine(fetcher=lambda *a, **k: make_fetcher(moves)(*a, **k))
    eng.set_symbols(["UP.NS"])
    tab = eng.tabs[key]
    cfg = ScanConfig(lookback_days=0)

    for _ in range(3):                       # scans 1..3 produce output
        eng._scan_tab(tab, cfg)
    assert tab.scan_count == 3

    moves.clear()                            # next several passes find nothing
    for _ in range(4):
        eng._scan_tab(tab, cfg)
        assert tab.scan_count == 3           # number 4 is NOT consumed by empty passes
        assert eng.snapshot()["progress"]["scan_no"] == 4   # ...and is what the next pass is called

    moves["UP.NS"] = 2.0                     # output again -> it gets #4, not #8
    eng._scan_tab(tab, cfg)
    assert tab.scan_count == 4
    assert [e["scan_no"] for e in eng.scan_list(key)] == [4, 3, 2, 1]    # contiguous, no gaps
    assert sorted({r["Scan#"] for r in tab.all_results}) == [1, 2, 3, 4]
    assert tab.all_results[-1]["ActionType"] == "Continue 3"


def test_scan_numbers_do_not_skip_with_parallel_workers_and_clear_restarts_at_one():
    moves = {"A.NS": 2.0, "B.NS": -2.0}
    eng = ScannerEngine(fetcher=lambda *a, **k: make_fetcher(moves)(*a, **k))
    eng.set_symbols(["A.NS", "B.NS", "C.NS", "D.NS"])
    tab = eng.tabs["5m"]
    cfg = ScanConfig(workers=4)
    eng._scan_tab(tab, cfg)
    saved = dict(moves); moves.clear()
    eng._scan_tab(tab, cfg); eng._scan_tab(tab, cfg)                 # two empty passes
    moves.update(saved)
    eng._scan_tab(tab, cfg)
    assert sorted({r["Scan#"] for r in tab.all_results}) == [1, 2]   # was [1, 4] before the fix
    eng.clear("5m")
    assert tab.scan_count == 0
    eng._scan_tab(tab, cfg)
    assert {r["Scan#"] for r in tab.all_results} == {1}


# ----------------------------------------------------------------------------- SQLite + Date column
def test_signals_get_an_ist_date_and_are_saved_to_sqlite(tmp_path):
    import sqlite3
    # 23:50 IST on 5 Jan is still 5 Jan in IST (it would already be 6 Jan in e.g. Sydney, 5 Jan in UTC)
    now = dt.datetime(2026, 1, 5, 23, 50, 7, tzinfo=IST)
    db = tmp_path / "sub" / "scanner.db"                 # parent folder is created on demand
    store = SignalStore(db)
    eng = ScannerEngine(fetcher=make_fetcher({"UP.NS": 2.0, "DOWN.NS": -2.0}),
                        now_fn=lambda: now, store=store)
    eng.set_symbols(["UP.NS", "DOWN.NS", "FLAT.NS"])
    eng._scan_tab(eng.tabs["5m"], CFG)
    eng._scan_tab(eng.tabs["5m"], CFG)

    mem = eng.tabs["5m"].all_results
    assert len(mem) == 4 and {r["Date"] for r in mem} == {"2026-01-05"} and {r["Time"] for r in mem} == {"23:50:07"}

    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT * FROM signals ORDER BY id").fetchall()
    assert len(rows) == 4 == store.count()
    first = rows[0]
    assert (first["Date"], first["Time"], first["Timeframe"], first["Scan_No"]) == ("2026-01-05", "23:50:07", "5m", 1)
    assert first["Symbol"] in ("UP.NS", "DOWN.NS") and first["ActionType"] == "New Signal"
    assert rows[-1]["ActionType"].startswith("Continue") and rows[-1]["Scan_No"] == 2
    # every output column made it into the table, with real numbers (not text)
    assert {"LTP", "Change_Pct", "Change_Basis", "RSI", "RSI_Period", "Band_Status", "RelVol",
            "PrevDayHigh"} <= set(first.keys())
    assert not {"Week1_Status", "Week1_Pct", "PrevWeekLow", "Week2_Status", "Week2_Pct",
                "Prev2WeekHigh", "Prev2WeekLow"} & set(first.keys())          # the old weekly status columns are gone
    assert {"PrevWeekHigh", "Level", "LevelNew", "EMA5High", "Setup_Headroom"} <= set(first.keys())   # PDH/PWH levels + setups
    assert first["PrevDayHigh"] is None or first["PrevDayHigh"] > 0
    assert first["RSI_Period"] == 14 and first["Change_Basis"] in ("prev_close", "open")
    assert isinstance(first["LTP"], float) and isinstance(first["RelVol"], float)
    up = next(r for r in rows if r["Symbol"] == "UP.NS")
    assert up["Band_Status"] == "Above Band" and up["Change_Pct"] > 0
    con.close(); store.close()


def test_timeframe_is_saved_and_clear_tab_keeps_history(tmp_path):
    import sqlite3
    store = SignalStore(tmp_path / "s.db")
    eng = ScannerEngine(fetcher=make_fetcher({"UP.NS": 2.0}), store=store)
    eng.set_symbols(["UP.NS"])
    eng._scan_tab(eng.tabs["1m"], CFG)
    eng._scan_tab(eng.tabs["60m"], CFG)
    eng.clear("1m")                                       # clears the on-screen tab only
    assert eng.tabs["1m"].all_results == []
    con = sqlite3.connect(tmp_path / "s.db")
    assert sorted(r[0] for r in con.execute("SELECT Timeframe FROM signals")) == ["1m", "60m"]
    con.close(); store.close()


def test_database_failure_never_stops_the_scan():
    class BrokenStore:
        def save_signal(self, row):
            raise RuntimeError("disk full")

    eng = ScannerEngine(fetcher=make_fetcher({"A.NS": 2.0, "B.NS": -2.0}), store=BrokenStore())
    eng.set_symbols(["A.NS", "B.NS"])
    eng._scan_tab(eng.tabs["5m"], CFG)
    assert len(eng.tabs["5m"].all_results) == 2           # results still shown in the UI
    errs = [e for e in eng.errors if "SQLite" in e["error"]]
    assert len(errs) == 1                                 # reported once, not once per signal


def test_database_file_is_only_created_on_first_signal(tmp_path):
    db = tmp_path / "lazy.db"
    store = SignalStore(db)
    assert not db.exists()
    eng = ScannerEngine(fetcher=make_fetcher({}), store=store)    # nothing breaks out -> no signals
    eng.set_symbols(["FLAT.NS"])
    eng._scan_tab(eng.tabs["5m"], CFG)
    assert not db.exists()
    store.close()


def test_date_is_in_api_results_and_csv_export():
    eng = ScannerEngine(fetcher=make_fetcher({"UP.NS": 2.0}),
                        now_fn=lambda: dt.datetime(2026, 1, 5, 10, 0, tzinfo=IST))
    eng.set_symbols(["UP.NS"])
    eng._scan_tab(eng.tabs["5m"], CFG)
    c = create_app(engine=eng).test_client()
    assert c.get("/api/results?tab=5m").get_json()["rows"][0]["Date"] == "2026-01-05"
    lines = c.get("/api/export?tab=5m").get_data(as_text=True).splitlines()
    assert lines[0].startswith("Scan#,Date,Time,Symbol")
    assert lines[1].startswith("1,2026-01-05,10:00:00,UP.NS")


# ----------------------------------------------------------------------------- BackData
def _backdata_client(tmp_path):
    """An app whose engine saved signals on two different days / timeframes into a temp SQLite file."""
    store = SignalStore(tmp_path / "bd.db")
    day = {"d": dt.datetime(2026, 1, 5, 9, 30, tzinfo=IST)}
    moves = {"UP.NS": 2.0, "DOWN.NS": -2.0}
    eng = ScannerEngine(fetcher=lambda *a, **k: make_fetcher(moves)(*a, **k), now_fn=lambda: day["d"], store=store)
    eng.set_symbols(["UP.NS", "DOWN.NS", "FLAT.NS"])
    eng._scan_tab(eng.tabs["5m"], CFG)                       # 5 Jan, 5m, scan 1 (2 signals)
    day["d"] = dt.datetime(2026, 1, 5, 9, 35, tzinfo=IST)
    eng._scan_tab(eng.tabs["5m"], CFG)                       # 5 Jan, 5m, scan 2 (2 signals)
    eng._scan_tab(eng.tabs["60m"], CFG)                      # 5 Jan, 60m, scan 1
    day["d"] = dt.datetime(2026, 1, 7, 10, 0, tzinfo=IST)
    eng.tabs["5m"].clear()
    eng._scan_tab(eng.tabs["5m"], CFG)                       # 7 Jan, 5m, scan 1 again after a clear
    return create_app(engine=eng).test_client(), store


def test_backdata_dates_lists_only_days_with_data(tmp_path):
    c, store = _backdata_client(tmp_path)
    d = c.get("/api/backdata/dates").get_json()
    assert [x["date"] for x in d["dates"]] == ["2026-01-05", "2026-01-07"]
    assert d["dates"][0]["counts"] == {"5m": 4, "60m": 2} and d["dates"][0]["total"] == 6
    assert d["dates"][1]["counts"] == {"5m": 2}
    store.close()


def test_backdata_scans_for_a_date_and_all_option_data(tmp_path):
    c, store = _backdata_client(tmp_path)
    r = c.get("/api/backdata/scans?tab=5m&date=2026-01-05").get_json()
    assert [(s["scan_no"], s["count"], s["time"]) for s in r["scans"]] == [(2, 2, "09:35:00"), (1, 2, "09:30:00")]
    assert r["counts"] == {"5m": 4, "60m": 2}
    assert c.get("/api/backdata/scans?tab=1m&date=2026-01-05").get_json()["scans"] == []
    assert c.get("/api/backdata/scans?tab=5m&date=not-a-date").status_code == 400
    assert c.get("/api/backdata/scans?tab=nope&date=2026-01-05").status_code == 400
    store.close()


def test_backdata_results_all_or_one_scan_with_every_column(tmp_path):
    c, store = _backdata_client(tmp_path)
    everything = c.get("/api/backdata/results?tab=5m&date=2026-01-05&scan_no=all").get_json()
    assert everything["total_all"] == 4 and everything["scan_no"] == "all"
    assert {r["Scan#"] for r in everything["rows"]} == {1, 2}
    row = everything["rows"][0]
    for col in ("Scan#", "Date", "Time", "Symbol", "LTP", "Change%", "RSI(14)", "Band Status", "ActionType",
                "RelVol", "PrevDayHigh"):
        assert col in row
    assert row["Date"] == "2026-01-05"
    one = c.get("/api/backdata/results?tab=5m&date=2026-01-05&scan_no=2").get_json()
    assert one["total_all"] == 2 and {r["Scan#"] for r in one["rows"]} == {2}
    assert {r["ActionType"] for r in one["rows"]} == {"Continue 1"}
    other_day = c.get("/api/backdata/results?tab=5m&date=2026-01-07").get_json()      # scan_no omitted = ALL
    assert other_day["total_all"] == 2 and {r["Date"] for r in other_day["rows"]} == {"2026-01-07"}
    empty = c.get("/api/backdata/results?tab=1m&date=2026-01-05").get_json()
    assert empty["total_all"] == 0 and empty["rows"] == []
    assert c.get("/api/backdata/results?tab=5m&date=2026-01-05&scan_no=abc").status_code == 400
    assert c.get("/api/backdata/results?tab=5m&date=").status_code == 400
    store.close()


def test_backdata_applies_the_same_filters_as_the_live_view(tmp_path):
    c, store = _backdata_client(tmp_path)
    base = "/api/backdata/results?tab=5m&date=2026-01-05&scan_no=all"
    above = c.get(base + "&band=Above Band").get_json()
    assert above["total_all"] == 4 and above["total_filtered"] == 2
    assert {r["Band Status"] for r in above["rows"]} == {"Above Band"} and above["above"] == 2 and above["below"] == 0
    assert c.get(base + "&symbol=down").get_json()["total_filtered"] == 2
    assert c.get(base + "&action_types=New Signal").get_json()["total_filtered"] == 2
    assert c.get(base + "&scan_from=2&scan_to=2").get_json()["total_filtered"] == 2
    assert c.get(base + "&change_op=>&change_val=0").get_json()["total_filtered"] == 2
    assert c.get(base + "&scan_from=3&scan_to=1").status_code == 400
    store.close()


def test_backdata_page_and_header_link_and_empty_database(tmp_path):
    eng = ScannerEngine(fetcher=make_fetcher({}), store=SignalStore(tmp_path / "none.db"))
    c = create_app(engine=eng).test_client()
    home = c.get("/").get_data(as_text=True)
    assert 'href="/backdata"' in home                                     # link in the scanner header
    page = c.get("/backdata").get_data(as_text=True)
    for needle in ('id="date-dd"', 'id="scan-select"', 'id="fetch-btn"', 'id="clear-btn"',
                   'id="f-symbol"', 'id="thead-row"', 'js/backdata.js'):
        assert needle in page
    assert c.get("/api/backdata/dates").get_json()["dates"] == []         # no file yet, and none is created
    assert not (tmp_path / "none.db").exists()
    assert c.get("/api/backdata/results?tab=5m&date=2026-01-05").get_json()["total_all"] == 0
    assert not (tmp_path / "none.db").exists()
    no_store = create_app(engine=ScannerEngine(fetcher=make_fetcher({}))).test_client()   # engine without a database
    assert no_store.get("/api/backdata/dates").get_json()["dates"] == []


# ----------------------------------------------------------------------------- Change% basis, RSI period, -2Wk removal
def _two_sessions():
    """Day 1 closes at 100.0; day 2 opens at 102.0 (a gap up) and its latest candle closes at 105.0."""
    d1 = pd.date_range("2026-01-05 09:15", periods=3, freq="5min", tz="Asia/Kolkata")
    d2 = pd.date_range("2026-01-06 09:15", periods=3, freq="5min", tz="Asia/Kolkata")
    return pd.DataFrame({"Open": [99, 99.5, 99.8, 102.0, 103.0, 104.0],
                         "Close": [99.5, 99.8, 100.0, 103.0, 104.0, 105.0]}, index=d1.append(d2))


def test_change_pct_is_vs_previous_close_by_default_or_vs_todays_open_when_chosen():
    from scanner import _change_pct
    df = _two_sessions()
    pct, basis = _change_pct(df, 105.0, True)
    assert basis == "prev_close" and round(pct, 4) == 5.0                  # (105-100)/100
    pct, basis = _change_pct(df, 105.0, False)
    assert basis == "open" and round(pct, 4) == round((105 - 102) / 102 * 100, 4)
    assert ScanConfig().change_vs_prev_close is True                       # default: previous day's close
    assert ScanConfig.from_dict({}).change_vs_prev_close is True
    assert ScanConfig.from_dict({"change_vs_prev_close": False}).change_vs_prev_close is False


def test_change_pct_falls_back_to_todays_open_without_a_previous_session():
    from scanner import _change_pct
    one_day = _two_sessions().iloc[3:]
    pct, basis = _change_pct(one_day, 105.0, True)
    assert basis == "open" and round(pct, 4) == round((105 - 102) / 102 * 100, 4)


def test_scan_rows_carry_the_chosen_change_basis_and_value():
    tab = ScanTab("5m")
    df = calculate_indicators(intraday(last_move=+2.0))
    prev_close = float(df[df.index.date < df.index[-1].date()]["Close"].iloc[-1])
    day_open = float(df[df.index.date == df.index[-1].date()]["Open"].iloc[0])
    last = float(df["Close"].iloc[-1])
    a = check_conditions(df, "UP.NS", tab, ScanConfig())
    b = check_conditions(df, "UP.NS", tab, ScanConfig(change_vs_prev_close=False))
    assert a["ChangeBasis"] == "prev_close" and abs(a["Change%"] - (last - prev_close) / prev_close * 100) < 0.01
    assert b["ChangeBasis"] == "open" and abs(b["Change%"] - (last - day_open) / day_open * 100) < 0.01


def test_rsi_period_is_configurable_with_default_14_and_sane_limits():
    assert ScanConfig().rsi_period == 14 and ScanConfig.from_dict({}).rsi_period == 14
    assert ScanConfig.from_dict({"rsi_period": "9"}).rsi_period == 9          # the UI sends strings
    assert ScanConfig.from_dict({"rsi_period": 0}).rsi_period == 2
    assert ScanConfig.from_dict({"rsi_period": 500}).rsi_period == 100
    assert ScanConfig.from_dict({"rsi_period": "abc"}).rsi_period == 14
    base = intraday(last_move=+2.0)
    r14 = calculate_indicators(base.copy())["RSI"].iloc[-1]
    assert r14 == calculate_indicators(base.copy(), 14)["RSI"].iloc[-1]       # 14 is the default
    r5 = calculate_indicators(base.copy(), 5)["RSI"].iloc[-1]
    assert r5 != r14
    tab = ScanTab("5m")
    row = check_conditions(calculate_indicators(base.copy(), 5), "UP.NS", tab, ScanConfig(rsi_period=5))
    assert row["RSIPeriod"] == 5 and abs(row["RSI(14)"] - r5) < 0.01


def test_engine_uses_the_configured_rsi_period_and_change_basis_for_scans():
    eng = ScannerEngine(fetcher=make_fetcher({"UP.NS": 2.0}))
    eng.set_symbols(["UP.NS"])
    eng._scan_tab(eng.tabs["5m"], ScanConfig(rsi_period=7, change_vs_prev_close=False))
    row = eng.tabs["5m"].all_results[0]
    assert row["RSIPeriod"] == 7 and row["ChangeBasis"] == "open"


def test_scan_setup_api_accepts_and_reports_the_new_options():
    c = create_app(engine=ScannerEngine(fetcher=make_fetcher({}))).test_client()
    cfg = c.get("/api/state").get_json()["config"]
    assert cfg["change_vs_prev_close"] is True and cfg["rsi_period"] == 14
    assert c.post("/api/scan/config", json={"scan_5m": True, "change_vs_prev_close": False, "rsi_period": "9"}).get_json()["ok"]
    cfg = c.get("/api/state").get_json()["config"]
    assert cfg["change_vs_prev_close"] is False and cfg["rsi_period"] == 9


def test_two_week_high_low_column_is_gone_everywhere():
    eng = ScannerEngine(fetcher=make_fetcher({"UP.NS": 2.0}))
    eng.set_symbols(["UP.NS"])
    eng._scan_tab(eng.tabs["5m"], CFG)
    assert not any(k in eng.tabs["5m"].all_results[0] for k in ("Week2HL_Color", "Week2Pct", "Prev2WeekHigh", "Prev2WeekLow"))
    c = create_app(engine=eng).test_client()
    header = c.get("/api/export?tab=5m").get_data(as_text=True).splitlines()[0]
    assert "Week2" not in header and "Prev2" not in header and ",RSI," in header and "RSI(14)" not in header
    assert c.get("/api/results?tab=5m&week2=Green").get_json()["total_filtered"] == 1       # stale param is ignored
    for page in ("/", "/backdata"):
        html = c.get(page).get_data(as_text=True)
        assert "f-week2" not in html and "-2 Week" not in html
    home = c.get("/").get_data(as_text=True)
    assert 'id="cfg-prevclose" checked' in home and 'id="cfg-rsi" value="14"' in home


def test_older_database_files_are_upgraded_without_losing_rows(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)                 # the schema written by the previous version
    con.execute("""CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, Date TEXT NOT NULL, Time TEXT NOT NULL,
        Timeframe TEXT NOT NULL, Scan_No INTEGER NOT NULL, Symbol TEXT NOT NULL, LTP REAL, Change_Pct REAL, RSI_14 REAL,
        Band_Status TEXT, ActionType TEXT, RelVol REAL, Week1_Status TEXT, Week1_Pct REAL, PrevWeekHigh REAL,
        PrevWeekLow REAL, Week2_Status TEXT, Week2_Pct REAL, Prev2WeekHigh REAL, Prev2WeekLow REAL)""")
    con.execute("""INSERT INTO signals (Date, Time, Timeframe, Scan_No, Symbol, LTP, Change_Pct, RSI_14, Band_Status,
        ActionType, RelVol) VALUES ('2026-01-02', '10:00:00', '5m', 1, 'OLD.NS', 100, 1.5, 61.2, 'Above Band', 'New Signal', 1.1)""")
    con.commit(); con.close()

    store = SignalStore(db)
    old = store.query("2026-01-02", "5m")[0]
    assert old["RSI(14)"] == 61.2 and old["RSIPeriod"] == 14 and old["ChangeBasis"] == "open"   # what it really was
    assert old["PrevDayHigh"] is None                                                         # unknown for old rows
    store.save_signal({"Date": "2026-01-03", "Time": "10:00:00", "Timeframe": "5m", "Scan#": 1, "Symbol": "NEW.NS",
                       "LTP": 50.0, "Change%": 2.0, "ChangeBasis": "prev_close", "RSI(14)": 70.0, "RSIPeriod": 9,
                       "Band Status": "Above Band", "ActionType": "New Signal", "RelVol": 1.0, "PrevDayHigh": 49.5})
    new = store.query("2026-01-03", "5m")[0]
    assert (new["RSIPeriod"], new["ChangeBasis"], new["RSI(14)"], new["PrevDayHigh"]) == (9, "prev_close", 70.0, 49.5)
    assert store.count() == 2
    store.close()
    store2 = SignalStore(db)                  # opening an already-upgraded file again is a no-op
    assert store2.count() == 2
    store2.close()


def test_backdata_matching_rows_oldest_or_newest_with_a_row_number(tmp_path):
    c, store = _backdata_client(tmp_path)
    base = "/api/backdata/results?tab=5m&date=2026-01-05&scan_no=all"
    default = c.get(base).get_json()                                  # default: Oldest, 1000
    assert default["row_order"] == "oldest" and default["row_limit"] == 1000 and len(default["rows"]) == 4

    oldest3 = c.get(base + "&row_order=oldest&row_limit=3").get_json()
    assert oldest3["total_filtered"] == 4 and len(oldest3["rows"]) == 3
    assert sorted(r["Scan#"] for r in oldest3["rows"]) == [1, 1, 2]    # both scan-1 rows + one of scan 2
    newest3 = c.get(base + "&row_order=newest&row_limit=3").get_json()
    assert newest3["total_filtered"] == 4 and len(newest3["rows"]) == 3
    assert sorted(r["Scan#"] for r in newest3["rows"]) == [1, 2, 2]    # both scan-2 rows + one of scan 1

    first = c.get(base + "&row_order=oldest&row_limit=1").get_json()["rows"][0]
    last = c.get(base + "&row_order=newest&row_limit=1").get_json()["rows"][0]
    assert (first["Scan#"], first["Time"]) == (1, "09:30:00") and (last["Scan#"], last["Time"]) == (2, "09:35:00")
    assert [r["id"] for r in oldest3["rows"]] == sorted((r["id"] for r in oldest3["rows"]), reverse=True)  # shown newest first

    one_filtered = c.get(base + "&band=Above Band&row_limit=1").get_json()      # limit applies after the filters
    assert one_filtered["total_filtered"] == 2 and len(one_filtered["rows"]) == 1 and one_filtered["above"] == 2
    assert c.get(base + "&row_limit=99999999").get_json()["row_limit"] == 20000   # capped
    assert c.get(base + "&row_limit=").get_json()["row_limit"] == 1000            # blank = default
    for bad_q in ("&row_limit=0", "&row_limit=-5", "&row_limit=abc", "&row_limit=2.5", "&row_order=sideways"):
        assert c.get(base + bad_q).status_code == 400, bad_q
    store.close()


def test_backdata_page_has_matching_rows_controls_with_defaults(tmp_path):
    c = create_app(engine=ScannerEngine(fetcher=make_fetcher({}), store=SignalStore(tmp_path / "x.db"))).test_client()
    page = c.get("/backdata").get_data(as_text=True)
    assert 'id="row-order"' in page and '<option value="oldest" selected>Oldest</option>' in page and 'value="newest"' in page
    assert 'id="row-limit" value="1000"' in page and "Matching row number" in page and "Matching rows" in page


# ----------------------------------------------------------------------------- NEW blink
def test_new_action_pill_blinks_and_fades_on_both_pages():
    root = Path(__file__).resolve().parent.parent
    css = (root / "static/css/app.css").read_text()
    assert "@keyframes new-blink" in css and ".tag-pill.fresh { animation: new-blink" in css
    assert "prefers-reduced-motion" in css                                           # can be turned off by OS setting
    for js in ("app.js", "backdata.js"):
        text = (root / "static/js" / js).read_text()
        assert 'class="tag-pill fresh' in text and ">NEW</span>" in text


# ----------------------------------------------------------------------------- remembered settings
def _settings_client(tmp_path, engine=None):
    eng = engine or ScannerEngine(fetcher=make_fetcher({}))
    return create_app(engine=eng, settings_path=tmp_path / "settings.json").test_client(), eng


def test_settings_are_saved_and_come_back(tmp_path):
    c, _ = _settings_client(tmp_path)
    assert c.get("/api/settings").get_json()["settings"] == {}                 # nothing saved yet
    assert not (tmp_path / "settings.json").exists()                           # and no file until the first save
    filt = {"symbol": "tcs", "band": "Above Band", "change_op": ">", "change_val": "1.5",
            "action_types": ["New Signal", "Continue 1"]}
    assert c.put("/api/settings/filters", json=filt).get_json()["saved"] == filt
    assert c.put("/api/settings/export", json={"scope": "all", "symbol_format": "nse"}).get_json()["ok"]
    assert c.put("/api/settings/backdata_filters", json={"band": "Below Band"}).get_json()["ok"]
    assert c.put("/api/settings/backdata_export", json={"scope": "scan", "symbol_format": "plain"}).get_json()["ok"]
    got = c.get("/api/settings").get_json()["settings"]
    assert got["filters"] == filt and got["export"] == {"scope": "all", "symbol_format": "nse"}
    assert got["backdata_filters"] == {"band": "Below Band"} and got["backdata_export"]["symbol_format"] == "plain"
    # a brand-new app instance (= the app restarted) reads the same file
    c2, _ = _settings_client(tmp_path)
    assert c2.get("/api/settings").get_json()["settings"] == got
    # saving a section replaces it, it does not merge
    c2.put("/api/settings/filters", json={"band": "All"})
    assert c2.get("/api/settings").get_json()["settings"]["filters"] == {"band": "All"}


def test_settings_reject_unknown_sections_and_junk(tmp_path):
    c, _ = _settings_client(tmp_path)
    assert c.put("/api/settings/nope", json={"a": 1}).status_code == 404
    assert c.put("/api/settings/filters", data="not json", content_type="application/json").status_code == 400
    assert c.put("/api/settings/filters", json=[1, 2]).status_code == 400
    saved = c.put("/api/settings/filters", json={"band": "All", "evil": "x", "symbol": {"a": 1},
                                                 "change_val": 3}).get_json()["saved"]
    assert saved == {"band": "All", "change_val": 3}                           # unknown key + non-scalar value dropped
    (tmp_path / "settings.json").write_text("{ this is not json")              # a damaged file must not break the app
    assert c.get("/api/settings").get_json()["settings"] == {}
    assert c.put("/api/settings/export", json={"scope": "all"}).get_json()["ok"]   # and saving repairs it


def test_saved_scan_setup_is_what_the_page_shows_after_a_restart(tmp_path):
    c, eng = _settings_client(tmp_path)
    setup = {"scan_1m": True, "scan_5m": False, "scan_60m": True, "lookback_days": "3", "scan_interval": "120",
             "workers": "4", "change_vs_prev_close": False, "rsi_period": "9"}
    assert c.put("/api/settings/scan_setup", json=setup).get_json()["ok"]
    cfg = c.get("/api/state").get_json()["config"]                             # same app, page reload
    assert (cfg["scan_1m"], cfg["scan_5m"], cfg["scan_60m"], cfg["lookback_days"], cfg["scan_interval"],
            cfg["workers"], cfg["change_vs_prev_close"], cfg["rsi_period"]) == (True, False, True, 3, 120, 4, False, 9)
    c2, _ = _settings_client(tmp_path)                                         # restarted app, fresh engine
    cfg2 = c2.get("/api/state").get_json()["config"]
    assert cfg2["rsi_period"] == 9 and cfg2["change_vs_prev_close"] is False and cfg2["scan_60m"] is True


def test_saving_scan_setup_never_disturbs_a_running_scan(tmp_path):
    c, eng = _settings_client(tmp_path, ScannerEngine(fetcher=make_fetcher({"A.NS": 2.0})))
    eng.set_symbols(["A.NS"])
    assert eng.start({"scan_5m": True, "scan_interval": 5, "rsi_period": 14})[0]
    try:
        c.put("/api/settings/scan_setup", json={"scan_5m": True, "rsi_period": "7"})
        assert eng.config.rsi_period == 14                                      # live config only changes via /api/scan/config
        assert c.get("/api/settings").get_json()["settings"]["scan_setup"]["rsi_period"] == "7"   # but it is remembered
    finally:
        eng.stop()
        wait_until(lambda: not eng.scanning)


def test_page_scripts_restore_and_save_every_card():
    root = Path(__file__).resolve().parent.parent
    app_js = (root / "static/js/app.js").read_text()
    bd_js = (root / "static/js/backdata.js").read_text()
    for name in ("scan_setup", "filters", "export"):
        assert f"saveSection('{name}'" in app_js
    assert "settings.filters" in app_js and "settings.export" in app_js
    for name in ("backdata_filters", "backdata_export"):
        assert f"saveSection('{name}'" in bd_js and f"settings.{name}" in bd_js


# ----------------------------------------------------------------------------- BackData export card
def test_backdata_export_scopes_and_symbol_formats(tmp_path):
    c, store = _backdata_client(tmp_path)
    base = "/api/backdata/export?tab=5m&date=2026-01-05"
    r = c.get(base)                                                              # all scans, default .NS format
    assert r.status_code == 200 and r.mimetype == "text/csv"
    assert "backdata_5m_2026-01-05_all_" in r.headers["Content-Disposition"]
    lines = r.get_data(as_text=True).splitlines()
    assert lines[0].startswith("Scan#,Date,Time,Symbol,LTP,Change%,RSI,Band Status,ActionType,RelVol,PrevDayHigh")
    assert len(lines) == 1 + 4 and lines[1].split(",")[3] in ("UP.NS", "DOWN.NS")      # chronological, .NS as stored
    plain = c.get(base + "&symbol_format=plain").get_data(as_text=True).splitlines()
    assert {l.split(",")[3] for l in plain[1:]} == {"UP", "DOWN"}
    nse = c.get(base + "&symbol_format=nse").get_data(as_text=True).splitlines()
    assert {l.split(",")[3] for l in nse[1:]} == {"NSE:UP", "NSE:DOWN"}
    one = c.get(base + "&scan_no=2")                                             # only one scan
    assert "scan2_" in one.headers["Content-Disposition"]
    rows = one.get_data(as_text=True).splitlines()[1:]
    assert len(rows) == 2 and {l.split(",")[0] for l in rows} == {"2"}
    filt = c.get(base + "&band=Above Band").get_data(as_text=True).splitlines()   # filtered scope = filters in the query
    assert len(filt) == 1 + 2 and all("Above Band" in l for l in filt[1:])
    assert c.get("/api/backdata/export?tab=60m&date=2026-01-05").get_data(as_text=True).count("\n") == 3   # other timeframe
    assert c.get("/api/backdata/export?tab=1m&date=2026-01-05").status_code == 404                        # nothing saved
    assert c.get(base + "&symbol_format=bogus").status_code == 400
    assert c.get(base + "&scan_no=abc").status_code == 400
    assert c.get("/api/backdata/export?tab=5m&date=garbage").status_code == 400
    store.close()


def test_backdata_page_has_the_export_card_with_the_same_options(tmp_path):
    c = create_app(engine=ScannerEngine(fetcher=make_fetcher({}), store=SignalStore(tmp_path / "e.db")),
                   settings_path=tmp_path / "s.json").test_client()
    page = c.get("/backdata").get_data(as_text=True)
    for needle in ('id="panel-export"', 'id="exp-scope"', 'value="filtered"', 'value="all"', 'value="scan"',
                   'id="exp-scanno"', 'id="exp-format"', 'value="ns"', 'value="plain"', 'value="nse"',
                   'id="export-btn"', "(ITC.NS)", "(ITC)", "(NSE:ITC)", 'data-key="bd-export"'):
        assert needle in page, needle


# ----------------------------------------------------------------------------- Prev Day High column
def test_prev_day_high_replaces_week_high_low_in_the_ui():
    root = Path(__file__).resolve().parent.parent
    for js in ("app.js", "backdata.js"):
        text = (root / "static/js" / js).read_text()
        assert "'PrevDayHigh': { label: 'Prev Day High'" in text and "Wk H/L" not in text
        assert "h > ltp" in text and "pdh-blink" in text                          # blinks while above LTP (Breakouts view)
    css = (root / "static/css/app.css").read_text()
    assert "@keyframes pdh-blink" in css and ".pdh-blink { animation: pdh-blink" in css
    c = create_app(engine=ScannerEngine(fetcher=make_fetcher({}))).test_client()
    for page in ("/", "/backdata"):
        assert "f-week1" not in c.get(page).get_data(as_text=True)


# ============================================================================= PDH / PWH levels + EMA5 High setups
def _fetcher_with_daily(moves, daily_high=None, calls=None):
    """make_fetcher, but the daily download (used for the previous week's high) can be pinned to a constant
    high and/or counted."""
    base = make_fetcher(moves)

    def fetch(symbol, period, interval, **kw):
        if interval == "1d":
            if calls is not None:
                calls.append(symbol)
            if daily_high is not None:
                d = daily()
                d["High"] = daily_high
                return d
        return base(symbol, period, interval, **kw)
    return fetch


def _daily_frame(rows):
    idx = pd.DatetimeIndex([pd.Timestamp(d, tz="Asia/Kolkata") for d, _ in rows])
    return pd.DataFrame({"High": [h for _, h in rows]}, index=idx)


def test_week_high_is_the_last_completed_monday_to_friday_week():
    from scanner import _week_high
    d = dt.date
    rows = [("2026-01-05", 10), ("2026-01-06", 20), ("2026-01-07", 15), ("2026-01-08", 12), ("2026-01-09", 11),
            ("2026-01-12", 30), ("2026-01-13", 25), ("2026-01-14", 28), ("2026-01-15", 26), ("2026-01-16", 27),
            ("2026-01-19", 99), ("2026-01-20", 98)]
    f = _daily_frame(rows)
    assert _week_high(f, d(2026, 1, 21)) == 30          # Wednesday of the 19th's week -> the week of the 12th
    assert _week_high(f, d(2026, 1, 19)) == 30          # Monday: still last week, not the week just starting
    assert _week_high(f, d(2026, 1, 14)) == 20          # mid-week of the 12th -> the week of the 5th
    assert _week_high(f, d(2026, 1, 9)) is None         # nothing earlier than the first week in the data
    assert _week_high(f, d(2026, 1, 18)) == 20          # a Sunday is still in the week of the 12th -> previous = the 5th's
    # year boundary: ISO week 1 of 2026 starts on 29 Dec 2025
    g = _daily_frame([("2025-12-22", 40), ("2025-12-26", 50), ("2025-12-29", 60), ("2026-01-02", 55), ("2026-01-05", 70)])
    assert _week_high(g, d(2026, 1, 7)) == 60           # previous week = 29 Dec - 2 Jan
    assert _week_high(g, d(2026, 1, 2)) == 50           # 2 Jan is in that same week -> previous is 22-26 Dec
    # NaN highs are ignored, bad input never raises
    h = _daily_frame([("2026-01-05", float("nan")), ("2026-01-06", 7), ("2026-01-12", 1)])
    assert _week_high(h, d(2026, 1, 13)) == 7
    assert _week_high(None, d(2026, 1, 13)) is None
    assert _week_high(pd.DataFrame(), d(2026, 1, 13)) is None
    assert _week_high(pd.DataFrame({"Close": [1]}, index=pd.DatetimeIndex(["2026-01-05"])), d(2026, 1, 13)) is None


def test_level_states_and_the_buffer():
    from scanner import _level
    assert _level(105, 100, 102) == "PDH+PWH"
    assert _level(101, 100, 102) == "PDH"                      # above the day's high only
    assert _level(101, 102, 100) == "PWH"                      # above the week's high only
    assert _level(99, 100, 102) == ""
    assert _level(100, 100, 50) == "PWH"                       # strictly above: equal to PDH is not a clearance
    assert _level(101, None, 100) == "PWH" and _level(101, 100, None) == "PDH" and _level(101, None, None) == ""
    assert _level(100.4, 100, None, 0.5) == "" and _level(100.6, 100, None, 0.5) == "PDH"   # 0.5% buffer


def test_conditions_report_the_level_and_look_up_the_week_high_only_for_signals():
    tab = ScanTab("5m")
    up = calculate_indicators(intraday(last_move=+3.0))
    calls = []

    def week_high(sym, session):
        calls.append((sym, session))
        return 90.0

    r = check_conditions(up, "UP.NS", tab, CFG, week_high)
    assert (r["Level"], r["PrevWeekHigh"], r["LevelNew"]) == ("PDH+PWH", 90.0, False)
    assert calls == [("UP.NS", up.index[-1].date())]
    assert check_conditions(up, "UP.NS", tab, CFG, lambda s, d: 500.0)["Level"] == "PDH"     # week's high out of reach
    assert check_conditions(up, "UP.NS", tab, CFG)["PrevWeekHigh"] is None                    # no provider
    assert check_conditions(up, "UP.NS", tab, ScanConfig(level_buffer=5.0), lambda s, d: 100.0)["Level"] == ""   # not 5% clear of either
    flat = calculate_indicators(intraday(last_move=0.0))
    calls.clear()
    assert check_conditions(flat, "FLAT.NS", tab, CFG, week_high) is None and calls == []    # no signal -> no lookup


def test_ema5_high_is_a_five_period_ema_of_the_candle_highs():
    df = calculate_indicators(intraday(last_move=0.0))
    assert abs(df["EMA5_High"].iloc[-1] - df["High"].ewm(span=5, adjust=False).mean().iloc[-1]) < 1e-9
    assert df["EMA5_High"].iloc[:4].isna().all() and df["EMA5_High"].iloc[4:].notna().all()


def test_setup_needs_both_levels_above_ema5_high_nearer_one_close_and_price_underneath():
    from scanner import _prev_day_high, check_setup
    tab = ScanTab("5m")
    df = calculate_indicators(intraday(last_move=0.0))
    ema = float(df["EMA5_High"].iloc[-1])
    ltp = float(df["Close"].iloc[-1])
    pdh = _prev_day_high(df)
    assert ltp < ema < pdh                                     # the shape of this fixture: price under EMA(5) High under PDH
    pwh = ema * 1.004
    r = check_setup(df, "S.NS", tab, CFG, lambda s, d: pwh)
    nearer = min(pdh, pwh)
    assert r["Band Status"] == "Setup" and r["Symbol"] == "S.NS" and r["Level"] == "" and r["LevelNew"] is False
    assert abs(r["EMA5High"] - ema) < 0.005 and abs(r["PrevDayHigh"] - pdh) < 0.005 and abs(r["PrevWeekHigh"] - pwh) < 0.005
    assert abs(r["SetupHeadroom"] - (nearer - ema) / ema * 100) < 0.005 and 0 < r["SetupHeadroom"] <= 1.0
    import json
    json.dumps(r, allow_nan=False)

    assert check_setup(df, "S.NS", tab, CFG, lambda s, d: ema * 0.99) is None          # week's high below EMA(5) High
    assert check_setup(df, "S.NS", tab, CFG, lambda s, d: None) is None                  # week's high unknown
    assert check_setup(df, "S.NS", tab, ScanConfig(setup_proximity=0.01), lambda s, d: pwh) is None    # nearer level not that close
    assert check_setup(df, "S.NS", tab, ScanConfig(setup_proximity=5.0), lambda s, d: pwh) is not None
    near_week = check_setup(df, "S.NS", tab, CFG, lambda s, d: ema * 1.0002)            # PWH is the nearer level this time
    assert abs(near_week["SetupHeadroom"] - 0.02) < 0.005

    up = calculate_indicators(intraday(last_move=+3.0))
    calls = []
    assert check_setup(up, "UP.NS", tab, CFG, lambda s, d: calls.append(1) or 200.0) is None   # already through PDH: a breakout
    assert calls == []                                                                         # ... found without a daily download
    assert check_setup(df.iloc[:1], "S.NS", tab, CFG, lambda s, d: pwh) is None                # not enough data


def test_week_high_is_downloaded_once_per_symbol_per_day_and_failures_are_retried():
    d = dt.date
    calls = []
    eng = ScannerEngine(fetcher=_fetcher_with_daily({}, calls=calls))
    v = eng._prev_week_high("A.NS", d(2026, 1, 8))
    assert v is not None and eng._prev_week_high("A.NS", d(2026, 1, 8)) == v and calls == ["A.NS"]   # cached
    eng._prev_week_high("B.NS", d(2026, 1, 8))
    assert calls == ["A.NS", "B.NS"]                                                                 # per symbol
    eng._prev_week_high("A.NS", d(2026, 1, 9))
    assert calls == ["A.NS", "B.NS", "A.NS"]                                                         # per session date

    state = {"n": 0}

    def flaky(symbol, period, interval, **kw):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("yahoo said no")
        return daily()

    eng2 = ScannerEngine(fetcher=flaky)
    assert eng2._prev_week_high("A.NS", d(2026, 1, 8)) is None
    assert any("previous week high" in e["error"] and e["tab"] == "1d" for e in eng2.errors)         # reported ...
    assert eng2._prev_week_high("A.NS", d(2026, 1, 8)) is not None and state["n"] == 2              # ... and not cached
    empty = ScannerEngine(fetcher=lambda *a, **k: pd.DataFrame())
    assert empty._prev_week_high("A.NS", d(2026, 1, 8)) is None


def test_scan_passes_tag_levels_and_blink_only_the_first_time_both_are_cleared():
    calls = []
    eng = ScannerEngine(fetcher=_fetcher_with_daily({"UP.NS": 3.0}, calls=calls))
    eng.set_symbols(["UP.NS"])
    tab = eng.tabs["5m"]
    eng._scan_tab(tab, ScanConfig())
    eng._scan_tab(tab, ScanConfig())
    first, second = tab.all_results
    assert (first["Level"], first["LevelNew"], first["ActionType"]) == ("PDH+PWH", True, "New Signal")   # the crossing moment
    assert (second["Level"], second["LevelNew"], second["ActionType"]) == ("PDH+PWH", False, "Continue 1")  # steady afterwards
    assert calls == ["UP.NS"]                                                                           # one daily download for both passes
    tab.clear()                                                                                         # a cleared tab forgets it
    eng._scan_tab(tab, ScanConfig())
    assert tab.all_results[0]["LevelNew"] is True


def test_only_the_day_high_cleared_is_a_steady_tag_not_a_blink():
    eng = ScannerEngine(fetcher=_fetcher_with_daily({"UP.NS": 3.0}, daily_high=500.0))
    eng.set_symbols(["UP.NS"])
    eng._scan_tab(eng.tabs["5m"], ScanConfig())
    row = eng.tabs["5m"].all_results[0]
    assert (row["Level"], row["PrevWeekHigh"], row["LevelNew"]) == ("PDH", 500.0, False)


def test_confirm_over_two_scans_shows_a_level_only_once_it_has_held():
    moves = {"UP.NS": 3.0}
    eng = ScannerEngine(fetcher=_fetcher_with_daily(moves))
    eng.set_symbols(["UP.NS"])
    tab = eng.tabs["5m"]
    cfg = ScanConfig(level_confirm=True)
    levels = lambda: [(r["Level"], r["LevelNew"]) for r in tab.all_results]
    eng._scan_tab(tab, cfg)
    assert levels() == [("", False)]                                   # first pass above the levels: not shown yet
    eng._scan_tab(tab, cfg)
    assert levels()[-1] == ("PDH+PWH", True)                           # held a second pass: shown, and it is the first time
    eng._scan_tab(tab, cfg)
    assert levels()[-1] == ("PDH+PWH", False)
    moves["UP.NS"] = 0.0                                               # falls out of signal for a pass ...
    eng._scan_tab(tab, cfg)
    assert len(tab.all_results) == 3
    moves["UP.NS"] = 3.0                                               # ... so it has to hold two passes again
    eng._scan_tab(tab, cfg)
    assert levels()[-1] == ("", False)
    eng._scan_tab(tab, cfg)
    assert levels()[-1] == ("PDH+PWH", False)                          # already announced earlier: steady
    plain = ScannerEngine(fetcher=_fetcher_with_daily({"UP.NS": 3.0}))     # without the option the very first pass shows it
    plain.set_symbols(["UP.NS"])
    plain._scan_tab(plain.tabs["5m"], ScanConfig())
    assert plain.tabs["5m"].all_results[0]["Level"] == "PDH+PWH"


def test_an_aborted_pass_does_not_reset_the_confirmation_streak():
    eng = ScannerEngine(fetcher=_fetcher_with_daily({"UP.NS": 3.0}))
    eng.set_symbols(["UP.NS"])
    tab = eng.tabs["5m"]
    cfg = ScanConfig(level_confirm=True)
    eng._scan_tab(tab, cfg)
    assert tab.level_streak == {"UP.NS": 1}
    eng._stop.set()                                                    # a stopped pass scans nothing ...
    eng._scan_tab(tab, cfg)
    assert tab.level_streak == {"UP.NS": 1}                            # ... and must not forget the streak
    eng._stop.clear()
    eng._scan_tab(tab, cfg)
    assert tab.all_results[-1]["Level"] == "PDH+PWH"


def test_setups_are_found_only_when_asked_and_listed_apart_from_breakouts():
    eng = ScannerEngine(fetcher=_fetcher_with_daily({"UP.NS": 3.0}))
    eng.set_symbols(["UP.NS", "FLAT.NS"])
    tab = eng.tabs["5m"]
    eng._scan_tab(tab, ScanConfig())                                   # option off: breakouts only
    assert [r["Band Status"] for r in tab.all_results] == ["Above Band"]
    eng._scan_tab(tab, ScanConfig(flag_setups=True))
    rows = tab.all_results
    setups = [r for r in rows if r["Band Status"] == "Setup"]
    assert [r["Symbol"] for r in setups] == ["FLAT.NS"]                # UP.NS is through its levels: a breakout, not a setup
    s = setups[0]
    assert s["Scan#"] == rows[-1]["Scan#"] == 2 and s["ActionType"] == "New Signal" and s["Level"] == ""
    assert s["EMA5High"] is not None and 0 < s["SetupHeadroom"] <= 1.0 and s["PrevWeekHigh"] > s["EMA5High"]
    eng._scan_tab(tab, ScanConfig(flag_setups=True))
    assert [r["ActionType"] for r in tab.all_results if r["Band Status"] == "Setup"] == ["New Signal", "Continue 1"]
    from scanner import filter_results, parse_filters
    view = lambda **kw: [r["Band Status"] for r in filter_results(tab.all_results, parse_filters(kw))]
    assert set(view(kind="breakout")) == {"Above Band"} and set(view(kind="setup")) == {"Setup"}
    assert len(view()) == len(view(kind="breakout")) + len(view(kind="setup"))


def test_level_and_view_filters():
    from scanner import filter_results, parse_filters
    rows = [{"Symbol": s, "Band Status": b, "Level": lv, "ActionType": "New Signal", "RelVol": 1.0, "Scan#": 1,
             "RSI(14)": 50.0, "Change%": 1.0}
            for s, b, lv in (("A", "Above Band", "PDH+PWH"), ("B", "Above Band", "PDH"), ("C", "Above Band", "PWH"),
                             ("D", "Above Band", ""), ("E", "Below Band", ""), ("F", "Setup", ""))]
    f = lambda **kw: [r["Symbol"] for r in filter_results(rows, parse_filters(kw))]
    assert f() == list("ABCDEF") and f(level="All") == list("ABCDEF")
    assert f(level="Any") == ["A", "B", "C"] and f(level="Both") == ["A"] and f(level="PDH") == ["B"] and f(level="PWH") == ["C"]
    assert f(kind="breakout") == list("ABCDE") and f(kind="setup") == ["F"] and f(kind="ALL") == list("ABCDEF")
    assert f(kind="breakout", level="Any") == ["A", "B", "C"]
    with pytest.raises(ValueError):
        parse_filters({"level": "nonsense"})
    with pytest.raises(ValueError):
        parse_filters({"kind": "nonsense"})
    assert filter_results([{"Symbol": "X", "Band Status": "Above Band", "ActionType": "New Signal", "RelVol": 1.0,
                            "Scan#": 1, "RSI(14)": 1.0, "Change%": 1.0}], parse_filters({"level": "Both"})) == []   # old rows: no Level


def test_scan_config_new_options_have_defaults_and_limits():
    d = ScanConfig()
    assert (d.level_buffer, d.level_confirm, d.flag_setups, d.setup_proximity) == (0.0, False, False, 1.0)
    c = ScanConfig.from_dict({"level_buffer": "0.25", "level_confirm": True, "flag_setups": True, "setup_proximity": "2.5"})
    assert (c.level_buffer, c.level_confirm, c.flag_setups, c.setup_proximity) == (0.25, True, True, 2.5)
    assert ScanConfig.from_dict({"level_buffer": 99}).level_buffer == 10.0
    assert ScanConfig.from_dict({"level_buffer": -1}).level_buffer == 0.0
    assert ScanConfig.from_dict({"setup_proximity": 500}).setup_proximity == 20.0
    assert ScanConfig.from_dict({"setup_proximity": "abc"}).setup_proximity == 1.0
    assert ScanConfig.from_dict({"setup_proximity": float("nan")}).setup_proximity == 1.0
    assert ScanConfig.from_dict({}).flag_setups is False


def _levels_client(tmp_path):
    eng = ScannerEngine(fetcher=_fetcher_with_daily({"UP.NS": 3.0}))
    eng.set_symbols(["UP.NS", "FLAT.NS"])
    eng._scan_tab(eng.tabs["5m"], ScanConfig(flag_setups=True))
    return create_app(engine=eng, settings_path=tmp_path / "s.json").test_client(), eng


def test_results_api_separates_breakouts_and_setups_and_counts_symbols(tmp_path):
    c, _ = _levels_client(tmp_path)
    b = c.get("/api/results?tab=5m&kind=breakout").get_json()
    assert (b["total_all"], b["total_filtered"], len(b["rows"]), b["both"], b["setups"]) == (1, 1, 1, 1, 1)
    assert b["rows"][0]["Level"] == "PDH+PWH" and b["rows"][0]["LevelNew"] is True
    s = c.get("/api/results?tab=5m&kind=setup").get_json()
    assert (s["total_all"], len(s["rows"]), s["above"], s["below"]) == (1, 1, 0, 0)
    assert s["rows"][0]["Band Status"] == "Setup" and s["rows"][0]["EMA5High"] > 0
    both = c.get("/api/results?tab=5m").get_json()                       # no view given: everything
    assert both["total_all"] == 2 and len(both["rows"]) == 2
    assert c.get("/api/results?tab=5m&kind=breakout&level=Both").get_json()["total_filtered"] == 1
    assert c.get("/api/results?tab=5m&kind=breakout&level=PDH").get_json()["total_filtered"] == 0
    assert c.get("/api/results?tab=5m&kind=breakout&level=PDH").get_json()["both"] == 1      # KPI ignores the filters
    assert c.get("/api/results?tab=5m&level=bogus").status_code == 400
    assert c.get("/api/results?tab=5m&kind=bogus").status_code == 400


def test_csv_export_has_the_new_columns_and_respects_the_view(tmp_path):
    c, _ = _levels_client(tmp_path)
    allrows = c.get("/api/export?tab=5m").get_data(as_text=True).splitlines()
    assert allrows[0].endswith("PrevDayHigh,PrevWeekHigh,Level,EMA5High,Headroom%,OpenLow") and len(allrows) == 3
    br = [l for l in allrows[1:] if "Above Band" in l][0].split(",")
    assert br[-4] == "PDH+PWH" and br[-3] == "" and br[-2] == ""                # breakout row: a level, no setup fields
    st = [l for l in allrows[1:] if ",Setup," in l][0].split(",")
    assert st[-4] == "" and float(st[-3]) > 0 and 0 < float(st[-2]) <= 1.0 and float(st[-5]) > 0   # setup row: EMA5 High + headroom
    only = c.get("/api/export?tab=5m&kind=setup").get_data(as_text=True).splitlines()
    assert len(only) == 2 and ",Setup," in only[1]


def test_new_options_travel_through_settings_and_state(tmp_path):
    c, eng = _levels_client(tmp_path)
    setup = {"scan_5m": True, "level_buffer": "0.2", "level_confirm": True, "flag_setups": True, "setup_proximity": "1.5"}
    assert c.put("/api/settings/scan_setup", json=setup).get_json()["saved"] == setup
    cfg = c.get("/api/state").get_json()["config"]
    assert (cfg["level_buffer"], cfg["level_confirm"], cfg["flag_setups"], cfg["setup_proximity"]) == (0.2, True, True, 1.5)
    assert c.put("/api/settings/filters", json={"level": "Both", "band": "All"}).get_json()["saved"]["level"] == "Both"
    assert c.put("/api/settings/backdata_filters", json={"level": "PWH"}).get_json()["saved"]["level"] == "PWH"
    st = c.get("/api/state").get_json()
    assert st["config"]["flag_setups"] is True
    c.post("/api/scan/config", json={**setup, "flag_setups": False})            # live change while idle is rejected or ignored, never crashes
    assert c.get("/api/state").status_code == 200


def test_database_keeps_levels_and_setups_and_upgrades_older_files(tmp_path):
    import sqlite3
    store = SignalStore(tmp_path / "n.db")
    base = {"Date": "2026-01-05", "Time": "09:30:00", "Timeframe": "5m", "Scan#": 1, "Symbol": "A.NS", "LTP": 101.0,
            "Change%": 1.0, "ChangeBasis": "prev_close", "RSI(14)": 60.0, "RSIPeriod": 14, "Band Status": "Above Band",
            "ActionType": "New Signal", "RelVol": 1.2, "PrevDayHigh": 99.0, "PrevWeekHigh": 100.0, "Level": "PDH+PWH",
            "LevelNew": True, "EMA5High": None, "SetupHeadroom": None}
    store.save_signal(base)
    store.save_signal({**base, "Scan#": 2, "Symbol": "B.NS", "Band Status": "Setup", "Level": "", "LevelNew": False,
                       "PrevWeekHigh": 103.0, "EMA5High": 100.5, "SetupHeadroom": 0.4})
    a, b = store.query("2026-01-05", "5m")
    assert (a["Level"], a["LevelNew"], a["PrevWeekHigh"], a["EMA5High"]) == ("PDH+PWH", 1, 100.0, None)
    assert (b["Band Status"], b["EMA5High"], b["SetupHeadroom"], b["Level"]) == ("Setup", 100.5, 0.4, "")
    store.close()

    old = tmp_path / "old.db"                                           # the previous version's schema, with a row in it
    con = sqlite3.connect(old)
    con.execute("""CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, Date TEXT NOT NULL, Time TEXT NOT NULL,
        Timeframe TEXT NOT NULL, Scan_No INTEGER NOT NULL, Symbol TEXT NOT NULL, LTP REAL, Change_Pct REAL, Change_Basis TEXT,
        RSI REAL, RSI_Period INTEGER, Band_Status TEXT, ActionType TEXT, RelVol REAL, PrevDayHigh REAL)""")
    con.execute("INSERT INTO signals (Date,Time,Timeframe,Scan_No,Symbol,LTP,Change_Pct,Change_Basis,RSI,RSI_Period,Band_Status,"
                "ActionType,RelVol,PrevDayHigh) VALUES ('2026-01-02','10:00:00','5m',1,'OLD.NS',100,1,'open',60,14,'Above Band','New Signal',1,99)")
    con.commit()
    con.close()
    up = SignalStore(old)
    o = up.query("2026-01-02", "5m")[0]
    assert o["Symbol"] == "OLD.NS" and o["Level"] is None and o["PrevWeekHigh"] is None and o["EMA5High"] is None
    up.save_signal({**base, "Date": "2026-01-03"})
    assert up.query("2026-01-03", "5m")[0]["Level"] == "PDH+PWH"
    up.close()

    legacy = tmp_path / "legacy.db"                                     # an older file that already has PrevWeekHigh
    con = sqlite3.connect(legacy)
    con.execute("""CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, Date TEXT NOT NULL, Time TEXT NOT NULL,
        Timeframe TEXT NOT NULL, Scan_No INTEGER NOT NULL, Symbol TEXT NOT NULL, LTP REAL, Change_Pct REAL, RSI_14 REAL,
        Band_Status TEXT, ActionType TEXT, RelVol REAL, PrevWeekHigh REAL)""")
    con.execute("INSERT INTO signals (Date,Time,Timeframe,Scan_No,Symbol,LTP,Change_Pct,RSI_14,Band_Status,ActionType,RelVol,PrevWeekHigh) "
                "VALUES ('2026-01-02','10:00:00','5m',1,'LEG.NS',100,1,60,'Above Band','New Signal',1,123.4)")
    con.commit()
    con.close()
    lg = SignalStore(legacy)
    assert lg.query("2026-01-02", "5m")[0]["PrevWeekHigh"] == 123.4      # kept (it always meant the previous week's high)
    lg.close()


def test_pages_have_the_new_controls_columns_and_views(tmp_path):
    root = Path(__file__).resolve().parent.parent
    c = create_app(engine=ScannerEngine(fetcher=make_fetcher({}), store=SignalStore(tmp_path / "p.db")),
                   settings_path=tmp_path / "s.json").test_client()
    home = c.get("/").get_data(as_text=True)
    for needle in ('id="cfg-lvlbuf" value="0"', 'id="cfg-lvlconfirm"', 'id="cfg-setups"', 'id="cfg-setupprox" value="1"',
                   'id="f-level"', 'value="Both"', 'id="kind-nav"', 'data-kind="breakout"', 'data-kind="setup"',
                   'id="kpi-both"', 'id="kpi-setups"', "Level buffer (%)", "confirm over 2 scans", "flag PDH/PWH setups"):
        assert needle in home, needle
    assert 'id="cfg-setups"> flag' in home and 'id="cfg-setups" checked' not in home and 'id="cfg-lvlconfirm" checked' not in home
    page = c.get("/backdata").get_data(as_text=True)
    for needle in ('id="f-level"', 'id="kind-nav"', 'id="kpi-both"', 'id="kpi-setups"'):
        assert needle in page, needle
    for js in ("app.js", "backdata.js"):
        text = (root / "static/js" / js).read_text()
        for needle in ("'PrevWeekHigh': { label: 'Prev Week High'", "'Level': { label:", "'EMA5High': { label: 'EMA5 High'",
                       "'SetupHeadroom': { label: 'Headroom %'", "p.set('kind', S.kind)", "p.set('level', $('#f-level').value)",
                       "S.kind === 'breakout' && h > ltp"):
            assert needle in text, (js, needle)
    assert "toastNewBothLevels" in (root / "static/js/app.js").read_text()
    css = (root / "static/css/app.css").read_text()
    for needle in (".lvl-tag", "@keyframes lvl-new-blink", ".lvl-tag.lvl-new { animation", ".badge.setup", ".view-toggle"):
        assert needle in css, needle


def _bd_levels(tmp_path):
    store = SignalStore(tmp_path / "bd.db")
    row = {"Date": "2026-01-05", "Time": "09:30:00", "Timeframe": "5m", "Scan#": 1, "LTP": 101.0, "Change%": 1.0,
           "ChangeBasis": "prev_close", "RSI(14)": 60.0, "RSIPeriod": 14, "RelVol": 1.2, "PrevDayHigh": 99.0,
           "PrevWeekHigh": 100.0, "ActionType": "New Signal", "EMA5High": None, "SetupHeadroom": None}
    store.save_signal({**row, "Symbol": "AA.NS", "Band Status": "Above Band", "Level": "PDH+PWH", "LevelNew": True})
    store.save_signal({**row, "Symbol": "BB.NS", "Band Status": "Above Band", "Level": "PDH", "LevelNew": False})
    store.save_signal({**row, "Symbol": "CC.NS", "Band Status": "Setup", "Level": "", "LevelNew": False,
                       "PrevWeekHigh": 103.0, "EMA5High": 100.5, "SetupHeadroom": 0.4})
    eng = ScannerEngine(fetcher=make_fetcher({}), store=store)
    return create_app(engine=eng, settings_path=tmp_path / "s.json").test_client(), store


def test_backdata_shows_levels_and_setups_per_view(tmp_path):
    c, store = _bd_levels(tmp_path)
    base = "/api/backdata/results?tab=5m&date=2026-01-05&scan_no=all"
    b = c.get(base + "&kind=breakout").get_json()
    assert (b["total_all"], len(b["rows"]), b["both"], b["setups"]) == (2, 2, 1, 1)
    assert {r["Symbol"] for r in b["rows"]} == {"AA.NS", "BB.NS"}
    s = c.get(base + "&kind=setup").get_json()
    assert [r["Symbol"] for r in s["rows"]] == ["CC.NS"] and s["rows"][0]["EMA5High"] == 100.5
    assert len(c.get(base).get_json()["rows"]) == 3
    assert [r["Symbol"] for r in c.get(base + "&kind=breakout&level=Both").get_json()["rows"]] == ["AA.NS"]
    assert c.get(base + "&level=oops").status_code == 400
    exp = c.get("/api/backdata/export?tab=5m&date=2026-01-05&kind=setup").get_data(as_text=True).splitlines()
    assert len(exp) == 2 and ",Setup," in exp[1] and exp[1].split(",")[-3] == "100.5"
    assert len(c.get("/api/backdata/export?tab=5m&date=2026-01-05").get_data(as_text=True).splitlines()) == 4
    store.close()


# ============================================================================= OpenLow
def _session_frame(opens, lows, day="2026-01-08", start="09:15"):
    idx = pd.date_range(f"{day} {start}", periods=len(opens), freq="5min", tz="Asia/Kolkata")
    return pd.DataFrame({"Open": opens, "Low": lows, "High": [max(o, l) + 1 for o, l in zip(opens, lows)],
                         "Close": opens}, index=idx)


def test_open_low_detection():
    from scanner import _open_low
    assert _open_low(_session_frame([100, 101, 102], [100, 100.5, 101])) is True          # opened at the low, never went below
    assert _open_low(_session_frame([100, 101, 102], [99.5, 100.5, 101])) is False        # traded below the open
    assert _open_low(_session_frame([100, 101, 102], [100, 99.9, 101])) is False          # ... later in the session
    assert _open_low(_session_frame([100.0000001, 101], [100.0, 100.5])) is True          # float noise below a paisa doesn't matter
    assert _open_low(_session_frame([100.00, 101], [99.99, 100.5])) is False              # a whole paisa below does
    assert _open_low(_session_frame([float("nan"), 101], [100.0, 100.5])) is False
    # only the latest session counts: yesterday opened at its low, today did not
    yday = _session_frame([50, 51], [50, 50.5], day="2026-01-07")
    today = _session_frame([100, 101], [98, 100.5], day="2026-01-08")
    assert _open_low(pd.concat([yday, today])) is False
    assert _open_low(pd.concat([today, yday.set_axis(yday.index + pd.Timedelta(days=2))])) is True   # latest session is the 9th
    assert _open_low(pd.DataFrame({"Close": [1]}, index=pd.DatetimeIndex(["2026-01-08"]))) is False   # no Open/Low columns


def test_rows_carry_open_low_for_breakouts_and_setups():
    from scanner import check_setup
    tab = ScanTab("5m")
    up = calculate_indicators(intraday(last_move=+3.0))
    r = check_conditions(up, "UP.NS", tab, CFG)
    assert r["OpenLow"] is (float(up[up.index.date == up.index[-1].date()]["Open"].iloc[0]).__round__(2)
                            == float(up[up.index.date == up.index[-1].date()]["Low"].min()).__round__(2))
    flat = calculate_indicators(intraday(last_move=0.0))
    s = check_setup(flat, "F.NS", tab, CFG, lambda sym, d: float(flat["EMA5_High"].iloc[-1]) * 1.002)
    assert s is not None and isinstance(s["OpenLow"], bool)
    import json
    json.dumps(r, allow_nan=False)


def test_open_low_filter():
    from scanner import filter_results, parse_filters
    rows = [{"Symbol": s, "Band Status": "Above Band", "ActionType": "New Signal", "RelVol": 1.0, "Scan#": 1,
             "RSI(14)": 50.0, "Change%": 1.0, **extra}
            for s, extra in (("A", {"OpenLow": True}), ("B", {"OpenLow": False}), ("C", {}), ("D", {"OpenLow": None}),
                             ("E", {"OpenLow": 1}), ("F", {"OpenLow": 0}))]
    f = lambda **kw: [r["Symbol"] for r in filter_results(rows, parse_filters(kw))]
    assert f() == list("ABCDEF") and f(openlow="All") == list("ABCDEF")
    assert f(openlow="Yes") == ["A", "E"]                              # saved rows hold 1/0; old rows hold nothing
    assert f(openlow="No") == ["B", "C", "D", "F"]
    with pytest.raises(ValueError):
        parse_filters({"openlow": "maybe"})


def test_open_low_in_the_apis_csv_and_database(tmp_path):
    import sqlite3
    eng = ScannerEngine(fetcher=_fetcher_with_daily({"UP.NS": 3.0}), store=SignalStore(tmp_path / "ol.db"))
    eng.set_symbols(["UP.NS", "FLAT.NS"])
    eng._scan_tab(eng.tabs["5m"], ScanConfig(flag_setups=True))
    rows = eng.tabs["5m"].all_results
    assert all(isinstance(r["OpenLow"], bool) for r in rows)
    c = create_app(engine=eng, settings_path=tmp_path / "s.json").test_client()
    for val, expect in (("Yes", [r for r in rows if r["OpenLow"]]), ("No", [r for r in rows if not r["OpenLow"]])):
        assert c.get(f"/api/results?tab=5m&openlow={val}").get_json()["total_filtered"] == len(expect)
    assert c.get("/api/results?tab=5m&openlow=bogus").status_code == 400
    csv = c.get("/api/export?tab=5m").get_data(as_text=True).splitlines()
    assert csv[0].endswith(",OpenLow")
    assert sorted(l.split(",")[-1] for l in csv[1:]) == sorted("OpenLow" if r["OpenLow"] else "" for r in rows)
    saved = SignalStore(tmp_path / "ol.db").query(rows[0]["Date"], "5m")
    assert [bool(r["OpenLow"]) for r in saved] == [r["OpenLow"] for r in rows]          # stored as 1/0, same truth

    old = tmp_path / "old.db"                                          # a file from before this column existed
    con = sqlite3.connect(old)
    con.execute("""CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, Date TEXT NOT NULL, Time TEXT NOT NULL,
        Timeframe TEXT NOT NULL, Scan_No INTEGER NOT NULL, Symbol TEXT NOT NULL, LTP REAL, Change_Pct REAL, Change_Basis TEXT,
        RSI REAL, RSI_Period INTEGER, Band_Status TEXT, ActionType TEXT, RelVol REAL, PrevDayHigh REAL, PrevWeekHigh REAL,
        Level TEXT, LevelNew INTEGER, EMA5High REAL, Setup_Headroom REAL)""")
    con.execute("INSERT INTO signals (Date,Time,Timeframe,Scan_No,Symbol,LTP,Band_Status,ActionType) "
                "VALUES ('2026-01-02','10:00:00','5m',1,'OLD.NS',100,'Above Band','New Signal')")
    con.commit()
    con.close()
    up = SignalStore(old)
    assert up.query("2026-01-02", "5m")[0]["OpenLow"] is None                      # unknown for old rows
    up.save_signal({**saved[0], "Date": "2026-01-03", "OpenLow": True})
    assert up.query("2026-01-03", "5m")[0]["OpenLow"] == 1
    up.close()


def test_open_low_column_filter_and_settings_on_both_pages(tmp_path):
    root = Path(__file__).resolve().parent.parent
    c = create_app(engine=ScannerEngine(fetcher=make_fetcher({}), store=SignalStore(tmp_path / "p.db")),
                   settings_path=tmp_path / "s.json").test_client()
    for page in ("/", "/backdata"):
        html = c.get(page).get_data(as_text=True)
        assert 'id="f-openlow"' in html and "OpenLow only" in html and "Not OpenLow" in html
    for js in ("app.js", "backdata.js"):
        text = (root / "static/js" / js).read_text()
        assert "'OpenLow': { label: 'OpenLow'" in text and "'Level', 'OpenLow']" in text and "'SetupHeadroom', 'OpenLow']" in text
        assert "p.set('openlow', $('#f-openlow').value)" in text and "openlow: '#f-openlow'" in text and "ol-tag" in text
    assert ".ol-tag" in (root / "static/css/app.css").read_text()
    assert c.put("/api/settings/filters", json={"openlow": "Yes"}).get_json()["saved"] == {"openlow": "Yes"}
    assert c.put("/api/settings/backdata_filters", json={"openlow": "No"}).get_json()["saved"] == {"openlow": "No"}


# ============================================================================= speed-ups must not change any answer
import random as _random  # noqa: E402


def _reference_filter(results, f):
    """The original, plain row-by-row filter rules - kept here as the yardstick the optimised code is held to."""
    from scanner import CHANGE_OPS, RELVOL_OPS
    out = []
    for r in results:
        if f["symbol"] and f["symbol"] not in r["Symbol"]:
            continue
        if f["band"] != "All" and r["Band Status"] != f["band"]:
            continue
        if f.get("kind") == "breakout" and r["Band Status"] == "Setup":
            continue
        if f.get("kind") == "setup" and r["Band Status"] != "Setup":
            continue
        if f.get("openlow") == "Yes" and not r.get("OpenLow"):
            continue
        if f.get("openlow") == "No" and r.get("OpenLow"):
            continue
        lv = f.get("level", "All")
        if lv != "All" and not {"Any": bool(r.get("Level")), "Both": r.get("Level") == "PDH+PWH",
                                "PDH": r.get("Level") == "PDH", "PWH": r.get("Level") == "PWH"}[lv]:
            continue
        if f["action_types"] and r.get("ActionType") not in f["action_types"]:
            continue
        if f["relvol_op"] in RELVOL_OPS and not RELVOL_OPS[f["relvol_op"]](r.get("RelVol", 0.0), f["relvol_val"]):
            continue
        if f["scan_from"] is not None and r["Scan#"] < f["scan_from"]:
            continue
        if f["scan_to"] is not None and r["Scan#"] > f["scan_to"]:
            continue
        if f["rsi_op"] == "gt" and not r["RSI(14)"] > f["rsi_val"]:
            continue
        if f["rsi_op"] == "lt" and not r["RSI(14)"] < f["rsi_val"]:
            continue
        if f["change_op"] in CHANGE_OPS and not CHANGE_OPS[f["change_op"]](r["Change%"], f["change_val"]):
            continue
        out.append(r)
    return out


def _stock(rnd, i):
    band = rnd.choice(["Above Band", "Above Band", "Below Band", "Setup"])
    return {"Symbol": f"SYM{i % 17}.NS", "LTP": 100.0, "Change%": rnd.uniform(-5, 8), "ChangeBasis": "prev_close",
            "RSI(14)": rnd.uniform(20, 80), "RSIPeriod": 14, "Band Status": band, "RelVol": rnd.random() * 3,
            "PrevDayHigh": 99.0, "PrevWeekHigh": 101.0,
            "Level": rnd.choice(["", "PDH", "PWH", "PDH+PWH"]) if band == "Above Band" else "",
            "OpenLow": rnd.random() < 0.3, "EMA5High": None, "SetupHeadroom": None}


def _rand_filter(rnd):
    from scanner import CHANGE_OPS, parse_filters
    q = {}
    if rnd.random() < .25: q["symbol"] = rnd.choice(["sym1", "SYM2", "M3", "nomatch"])
    if rnd.random() < .25: q["band"] = rnd.choice(["Above Band", "Below Band", "Setup"])
    if rnd.random() < .5: q["kind"] = rnd.choice(["breakout", "setup", "all"])
    if rnd.random() < .3: q["level"] = rnd.choice(["Any", "Both", "PDH", "PWH"])
    if rnd.random() < .3: q["openlow"] = rnd.choice(["Yes", "No"])
    if rnd.random() < .3: q["rsi_op"], q["rsi_val"] = rnd.choice(["gt", "lt"]), str(rnd.randint(30, 70))
    if rnd.random() < .3: q["change_op"], q["change_val"] = rnd.choice(list(CHANGE_OPS)), str(rnd.randint(-3, 5))
    if rnd.random() < .3: q["relvol_op"], q["relvol_val"] = rnd.choice(list(CHANGE_OPS)), str(rnd.randint(0, 3))
    lo, hi = sorted((rnd.randint(1, 8), rnd.randint(1, 8)))              # the app rejects From > To, so only valid ranges
    if rnd.random() < .3: q["scan_from"] = str(lo)
    if rnd.random() < .3: q["scan_to"] = str(hi)
    f = parse_filters(q)
    if rnd.random() < .3:
        f["action_types"] = rnd.sample(["New Signal", "Continue 1", "Continue 2", "Continue 3", "Continue 5"], rnd.randint(1, 4))
    return f


def test_compiled_filters_behave_exactly_like_the_original_rules():
    from scanner import filter_results
    rnd = _random.Random(7)
    rows = []
    eng = ScannerEngine(fetcher=make_fetcher({}))
    for i in range(400):
        eng._record_match(eng.tabs["5m"], i // 10 + 1, "10:00:00", _stock(rnd, i), "2026-01-05")
    rows = eng.tabs["5m"].all_results
    for _ in range(400):
        f = _rand_filter(rnd)
        assert filter_results(rows, f) == _reference_filter(rows, f), f


def _expected_view(tab, f, limit):
    ref = _reference_filter(tab.all_results, f)
    kind_only = {**f, "symbol": "", "band": "All", "level": "All", "openlow": "All", "action_types": None,
                 "relvol_op": "none", "rsi_op": "none", "change_op": "none", "scan_from": None, "scan_to": None}
    return {"total_all": len(_reference_filter(tab.all_results, kind_only)), "total_filtered": len(ref),
            "above": sum(r["Band Status"] == "Above Band" for r in ref), "below": sum(r["Band Status"] == "Below Band" for r in ref),
            "both": len({r["Symbol"] for r in tab.all_results if r.get("Level") == "PDH+PWH"}),
            "setups": len({r["Symbol"] for r in tab.all_results if r["Band Status"] == "Setup"}),
            "rows": list(reversed(ref))[:limit]}


def test_results_view_equals_filtering_the_whole_list_as_rows_arrive_and_across_clears():
    rnd = _random.Random(11)
    eng = ScannerEngine(fetcher=make_fetcher({}))
    tab = eng.tabs["5m"]
    filters = [_rand_filter(rnd) for _ in range(25)]
    n = 0
    for batch in range(7):
        for _ in range(40):
            n += 1
            eng._record_match(tab, n // 10 + 1, "10:00:00", _stock(rnd, n), "2026-01-05")
        for f in filters:
            got = eng.results_view("5m", f, 30)                         # 30: small on purpose, so older matches roll off
            want = _expected_view(tab, f, 30)
            assert got == want, (batch, f)
        if batch == 3:                                                   # a cleared tab must not leak the old view
            tab.clear()
            n = 0
            assert eng.results_view("5m", filters[0], 30) == _expected_view(tab, filters[0], 30)
    from scanner import parse_filters
    everything = parse_filters({})
    assert len(eng.results_view("5m", everything, 30)["rows"]) == 30 and len(eng.results_view("5m", everything, 5)["rows"]) == 5   # limit is part of the key


def test_a_refresh_only_looks_at_the_rows_that_arrived_since_the_last_one(monkeypatch):
    import scanner
    from scanner import parse_filters
    calls = {"n": 0}
    real = scanner.compile_filter

    def counting(f):
        pred = real(f)
        def wrapped(r):
            calls["n"] += 1
            return pred(r)
        return wrapped

    monkeypatch.setattr(scanner, "compile_filter", counting)
    rnd = _random.Random(3)
    eng = ScannerEngine(fetcher=make_fetcher({}))
    tab = eng.tabs["5m"]
    for i in range(500):
        eng._record_match(tab, i // 10 + 1, "10:00:00", _stock(rnd, i), "2026-01-05")
    f = parse_filters({"band": "Above Band", "rsi_op": "gt", "rsi_val": "40"})
    eng.results_view("5m", f, 100)
    assert calls["n"] == 500                                             # the first look at a new filter: one pass
    eng.results_view("5m", f, 100)
    eng.results_view("5m", f, 100)
    assert calls["n"] == 500                                             # nothing new -> no row is looked at again
    for i in range(7):
        eng._record_match(tab, 99, "10:05:00", _stock(rnd, i), "2026-01-05")
    view = eng.results_view("5m", f, 100)
    assert calls["n"] == 507                                             # only the 7 new rows
    assert view["total_filtered"] == len(_reference_filter(tab.all_results, f))
    tab.clear()
    eng._record_match(tab, 1, "10:00:00", _stock(rnd, 0), "2026-01-05")
    eng.results_view("5m", f, 100)
    assert calls["n"] == 508                                             # after a clear it starts over, on the new list only


def test_view_cache_is_bounded_and_correct_under_many_filters():
    rnd = _random.Random(5)
    eng = ScannerEngine(fetcher=make_fetcher({}))
    tab = eng.tabs["5m"]
    for i in range(120):
        eng._record_match(tab, i // 10 + 1, "10:00:00", _stock(rnd, i), "2026-01-05")
    for _ in range(60):
        f = _rand_filter(rnd)
        assert eng.results_view("5m", f, 50) == _expected_view(tab, f, 50)
    assert len(eng._views) <= 16


def test_views_stay_correct_while_other_threads_keep_adding_rows():
    rnd = _random.Random(9)
    eng = ScannerEngine(fetcher=make_fetcher({}))
    tab = eng.tabs["5m"]
    f = _rand_filter(rnd)
    errors = []
    stop = threading.Event()

    def writer(seed):
        r = _random.Random(seed)
        for i in range(250):
            eng._record_match(tab, i // 10 + 1, "10:00:00", _stock(r, i), "2026-01-05")

    def reader():
        try:
            while not stop.is_set():
                v = eng.results_view("5m", f, 40)
                assert v["total_filtered"] >= len(v["rows"]) and len(v["rows"]) <= 40
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    writers = [threading.Thread(target=writer, args=(s,)) for s in range(4)]
    readers = [threading.Thread(target=reader) for _ in range(3)]
    for th in readers + writers:
        th.start()
    for th in writers:
        th.join()
    stop.set()
    for th in readers:
        th.join()
    assert not errors and len(tab.all_results) == 1000
    assert eng.results_view("5m", f, 40) == _expected_view(tab, f, 40)       # nothing lost or double counted


def test_scan_list_and_counters_stay_in_step_with_the_rows():
    rnd = _random.Random(13)
    eng = ScannerEngine(fetcher=make_fetcher({}))
    tab = eng.tabs["5m"]

    def naive():
        agg = {}
        for r in tab.all_results:
            e = agg.setdefault(r["Scan#"], {"scan_no": r["Scan#"], "time": r["Time"], "count": 0})
            e["count"] += 1
        return sorted(agg.values(), key=lambda e: e["scan_no"], reverse=True)

    for i in range(150):
        eng._record_match(tab, i // 12 + 1, f"10:{i // 12:02d}:00", _stock(rnd, i), "2026-01-05")
    assert eng.scan_list("5m") == naive() and len(naive()) > 5
    assert tab.n_breakout + tab.n_setup == len(tab.all_results)
    assert tab.n_setup == sum(r["Band Status"] == "Setup" for r in tab.all_results)
    assert tab.both_syms == {r["Symbol"] for r in tab.all_results if r.get("Level") == "PDH+PWH"}
    assert tab.setup_syms == {r["Symbol"] for r in tab.all_results if r["Band Status"] == "Setup"}
    eng.scan_list("5m")[0]["count"] = 999                                     # callers can't corrupt the counters
    assert eng.scan_list("5m") == naive()
    tab.clear()
    assert eng.scan_list("5m") == [] and (tab.n_breakout, tab.n_setup, tab.both_syms, tab.setup_syms) == (0, 0, set(), set())


def test_results_api_still_has_exactly_the_same_shape(tmp_path):
    c, _ = _levels_client(tmp_path)
    j = c.get("/api/results?tab=5m&kind=breakout").get_json()
    assert set(j) == {"ok", "tab", "limit", "total_all", "total_filtered", "above", "below", "both", "setups", "rows"}
    assert j["rows"] == sorted(j["rows"], key=lambda r: -r["id"])              # newest first, as before


def test_backdata_reads_are_cached_until_something_is_written(tmp_path):
    store = SignalStore(tmp_path / "c.db")
    row = {"Date": "2026-01-05", "Time": "09:30:00", "Timeframe": "5m", "Scan#": 1, "Symbol": "A.NS", "LTP": 1.0,
           "Change%": 1.0, "RSI(14)": 50.0, "Band Status": "Above Band", "ActionType": "New Signal", "RelVol": 1.0}
    store.save_signal(row)
    first = store.query("2026-01-05", "5m")
    assert store.query("2026-01-05", "5m") is first                           # served from memory, not re-read
    assert store.query("2026-01-05", "5m", 1) is not first and len(store.query("2026-01-05", "5m", 1)) == 1
    store.save_signal({**row, "Symbol": "B.NS"})
    fresh = store.query("2026-01-05", "5m")
    assert fresh is not first and [r["Symbol"] for r in fresh] == ["A.NS", "B.NS"]    # a write makes it re-read
    for d in range(10):
        store.query(f"2026-02-{d + 1:02d}", "5m")
    assert len(store._query_cache) <= 4
    store.close()


def test_page_scripts_keep_the_heavy_work_small():
    """Structural guards for the freeze fix (the behaviour is exercised in a real browser by the heavy test)."""
    root = Path(__file__).resolve().parent.parent
    css = (root / "static/css/app.css").read_text()
    for js in ("app.js", "backdata.js"):
        text = (root / "static/js" / js).read_text()
        assert "const CHUNK = 100;" in text and "const ANIM_ROWS = 60;" in text           # a small first batch, few animations
        assert "'IntersectionObserver' in window" in text and "appendChunk" in text         # more rows load as you scroll ...
        assert "e.target.closest('.more-row')" in text                                     # ... or when you click the line
        assert "S.renderTarget" in text                                                    # a refresh keeps what you scrolled to
        assert "let loading = null, loadAgain = false;" in text and "while (loadAgain" in text and "finally { loading = null; }" in text   # one request at a time
        assert " still" in text                                                            # rows past the cap don't animate
    app_js = (root / "static/js/app.js").read_text()
    assert "Date.now() - lastResultsAt > 2000" in app_js                                   # live refresh at most every 2 s
    assert "Date.now() - scanListAt < 5000" in app_js                                      # scan list at most every 5 s
    assert ".tag-pill.fresh.still, .pdh-blink.still, .lvl-tag.lvl-new.still { animation: none; }" in css
    assert "@keyframes new-blink { 0%, 100% { opacity: 1; } 50% { opacity: 0.25; } }" in css     # opacity only: no repaint every frame
    assert "will-change: opacity" in css and ".more-row td" in css
