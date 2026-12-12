"""
Intraday Breakout Scanner - Flask edition.

Run:  python app.py        then open  http://127.0.0.1:5000

Local-only tool: it listens on 127.0.0.1 and has no authentication. Scan state lives
in memory inside this process, so run a single process (`python app.py`).
"""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
from app_queries_addon import create_queries_blueprint

from flask import Flask, Response, jsonify, render_template, request

from scanner import (ACTION_TYPES, SYMBOL_FORMATS, TAB_DEFS, ScannerEngine, filter_results,
                     parse_filters, results_to_csv)
from sources import BundledWorkbook, UploadStore, parse_csv, parse_workbook, sheet_summary
from storage import SETTINGS_SECTIONS, SettingsStore, SignalStore

BASE_DIR = Path(__file__).resolve().parent
BUNDLED_PATH = Path(os.environ.get("SCANNER_DATA", BASE_DIR / "data" / "ScannerData.xlsx"))

# BackData: how many matching rows one Fetch returns (the page's "Matching row number" input).
BACKDATA_DEFAULT_ROWS = 1000
BACKDATA_MAX_ROWS = 20000

# SQLite file every signal is saved to (created on the first signal). Override with SCANNER_DB.
DB_PATH = Path(os.environ.get("SCANNER_DB", BASE_DIR / "data" / "scanner.db"))

# Remembered Scan setup / Filters / Export choices (JSON, created on the first save). Override with SCANNER_SETTINGS.
SETTINGS_PATH = Path(os.environ.get("SCANNER_SETTINGS", BASE_DIR / "data" / "settings.json"))

RESULT_LIMIT = 1000  # max rows sent to the browser per request (newest first)


def _level_counts(rows: list[dict]) -> dict:
    """KPI numbers over a whole list (all kinds, no filters): distinct symbols that have cleared both the
    previous day's and the previous week's high, and distinct symbols with a PDH/PWH setup."""
    return {
        "both": len({r["Symbol"] for r in rows if r.get("Level") == "PDH+PWH"}),
        "setups": len({r["Symbol"] for r in rows if r["Band Status"] == "Setup"}),
    }


def create_app(engine: ScannerEngine | None = None, bundled_path: Path | None = None,
               settings_path: Path | None = None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # 5 MB upload cap
    eng = engine or ScannerEngine(store=SignalStore(DB_PATH))
    app.extensions["scanner"] = eng
    settings = SettingsStore(settings_path or SETTINGS_PATH)
    saved_setup = settings.get("scan_setup")
    if saved_setup:
        eng.set_idle_config(saved_setup)          # the page's first load then shows the remembered Scan setup
    bundled = BundledWorkbook(bundled_path or BUNDLED_PATH)
    uploads = UploadStore()

    def bad(msg: str, code: int = 400):
        return jsonify(ok=False, error=msg), code

    def tab_or_400():
        key = request.values.get("tab") or (request.get_json(silent=True) or {}).get("tab") or "5m"
        return key if key in TAB_DEFS else None

    # ---------------------------------------------------------------- pages
    @app.get("/")
    def index():
        return render_template("index.html", action_types=ACTION_TYPES, tabs=TAB_DEFS)

    @app.get("/backdata")
    def backdata():
        return render_template("backdata.html", action_types=ACTION_TYPES, tabs=TAB_DEFS)

    # ------------------------------------------------------------------ API
    @app.get("/api/state")
    def state():
        return jsonify(eng.snapshot())

    def load_list(symbols: list[str], label: str):
        eng.set_symbols(symbols, label)
        note = " It applies from the next scan." if eng.snapshot()["scanning"] else ""
        return jsonify(ok=True, count=len(symbols), file_name=label, note=note)

    def upload_info():
        latest = uploads.latest()
        if not latest:
            return None
        token, item = latest
        return {"token": token, "file_name": item["file_name"], "sheets": sheet_summary(item["sheets"])}

    @app.get("/api/sources")
    def sources():
        sheets = bundled.sheets()
        return jsonify(ok=True,
                       bundled={"available": bool(sheets), "file_name": bundled.file_name,
                                "sheets": sheet_summary(sheets)},
                       upload=upload_info())

    @app.post("/api/import")
    def import_symbols():
        f = request.files.get("file")
        if not f or not f.filename:
            return bad("No file uploaded.")
        name = f.filename
        ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
        try:
            if ext == "csv":
                symbols = parse_csv(f.stream)
                if not symbols:
                    return bad("No symbols found in the first column of the file.")
                return load_list(symbols, name)
            if ext != "xlsx":
                return bad("Unsupported file type. Please upload a .csv or .xlsx file.")
            sheets = parse_workbook(f.stream)
        except Exception as e:  # noqa: BLE001
            return bad(f"Failed to import file: {e}")
        if not sheets:
            return bad("No symbols found in any sheet of the workbook.")
        if len(sheets) == 1:                       # one sheet: nothing to choose
            sheet, symbols = next(iter(sheets.items()))
            return load_list(symbols, name)
        token = uploads.add(name, sheets)          # several sheets: let the user pick one
        return jsonify(ok=True, needs_sheet=True, token=token, file_name=name,
                       sheets=sheet_summary(sheets))

    @app.post("/api/load")
    def load_sheet():
        body = request.get_json(silent=True) or {}
        source, sheet = body.get("source"), body.get("sheet")
        if source == "bundled":
            sheets, label = bundled.sheets(), bundled.file_name
        else:
            item = uploads.get(str(source or ""))
            if not item:
                return bad("That upload is no longer available. Please upload the file again.", 404)
            sheets, label = item["sheets"], item["file_name"]
        if sheet not in sheets:
            return bad(f"Sheet '{sheet}' was not found.", 404)
        return load_list(sheets[sheet], f"{label} \u203a {sheet}")

    @app.post("/api/scan/start")
    def scan_start():
        ok, msg = eng.start(request.get_json(silent=True) or {})
        return (jsonify(ok=True, message=msg) if ok else bad(msg, 409))

    @app.post("/api/scan/config")
    def scan_config():
        ok, msg = eng.update_config(request.get_json(silent=True) or {})
        return (jsonify(ok=True, message=msg) if ok else bad(msg))

    @app.post("/api/scan/stop")
    def scan_stop():
        eng.stop()
        return jsonify(ok=True)

    @app.post("/api/clear")
    def clear():
        key = tab_or_400()
        if not key:
            return bad("Unknown tab.")
        eng.clear(key)
        return jsonify(ok=True)

    @app.get("/api/results")
    def results():
        key = tab_or_400()
        if not key:
            return bad("Unknown tab.")
        try:
            filters = parse_filters(request.args)
        except ValueError as e:
            return bad(str(e))
        view = eng.results_view(key, filters, RESULT_LIMIT)       # incremental: only looks at rows new since the last call
        return jsonify(ok=True, tab=key, limit=RESULT_LIMIT, **view)

    @app.get("/api/scans")
    def scans():
        key = tab_or_400()
        if not key:
            return bad("Unknown tab.")
        return jsonify(ok=True, tab=key, scans=eng.scan_list(key))

    @app.get("/api/export")
    def export():
        key = tab_or_400()
        if not key:
            return bad("Unknown tab.")
        try:
            filters = parse_filters(request.args)
        except ValueError as e:
            return bad(str(e))
        symbol_format = request.args.get("symbol_format") or "ns"
        if symbol_format not in SYMBOL_FORMATS:
            return bad(f"Unknown symbol_format. Use one of: {', '.join(SYMBOL_FORMATS)}.")
        rows = eng.query(key, filters)
        if not rows:
            return bad("No (filtered) results in this tab to export.", 404)
        fname = f"breakout_{key}_{dt.datetime.now():%Y%m%d_%H%M%S}.csv"
        return Response(results_to_csv(rows, symbol_format), mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{fname}"'})

    # ------------------------------------------------ remembered card settings
    @app.get("/api/settings")
    def settings_get():
        return jsonify(ok=True, settings=settings.load())

    @app.put("/api/settings/<section>")
    def settings_put(section):
        if section not in SETTINGS_SECTIONS:
            return bad("Unknown settings section.", 404)
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return bad("Settings must be a JSON object.")
        try:
            saved = settings.save(section, body)
        except OSError as e:
            return bad(f"Could not save settings: {e}", 500)
        if section == "scan_setup":
            eng.set_idle_config(saved)
        return jsonify(ok=True, saved=saved)

    # ----------------------------------------------------- BackData (saved signals)
    store = eng.store

    def valid_date(raw: str | None):
        try:
            return dt.datetime.strptime(raw or "", "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            return None

    @app.get("/api/backdata/dates")
    def backdata_dates():
        return jsonify(ok=True, dates=store.dates() if store else [])

    @app.get("/api/backdata/scans")
    def backdata_scans():
        key = tab_or_400()
        if not key:
            return bad("Unknown tab.")
        date = valid_date(request.args.get("date"))
        if not date:
            return bad("Please choose a valid date.")
        return jsonify(ok=True, tab=key, date=date,
                       scans=store.scans(date, key) if store else [],
                       counts=store.counts_for_date(date) if store else {})

    @app.get("/api/backdata/results")
    def backdata_results():
        key = tab_or_400()
        if not key:
            return bad("Unknown tab.")
        date = valid_date(request.args.get("date"))
        if not date:
            return bad("Please choose a valid date.")
        raw_scan = (request.args.get("scan_no") or "all").strip().lower()
        scan_no = None
        if raw_scan != "all":
            try:
                scan_no = int(raw_scan)
            except ValueError:
                return bad("Scan no must be a number or ALL.")
        row_order = (request.args.get("row_order") or "oldest").strip().lower()
        if row_order not in ("oldest", "newest"):
            return bad("Matching rows must be Oldest or Newest.")
        try:
            row_limit = int((request.args.get("row_limit") or "").strip() or BACKDATA_DEFAULT_ROWS)
        except ValueError:
            return bad("Matching row number must be a whole number.")
        if row_limit < 1:
            return bad("Matching row number must be 1 or more.")
        row_limit = min(row_limit, BACKDATA_MAX_ROWS)
        try:
            filters = parse_filters(request.args)
        except ValueError as e:
            return bad(str(e))
        saved = store.query(date, key, scan_no) if store else []
        rows = filter_results(saved, filters)                 # oldest first (saved order)
        picked = rows[:row_limit] if row_order == "oldest" else rows[-row_limit:]
        in_view = len(saved) if filters["kind"] == "all" else sum(
            1 for r in saved if (r["Band Status"] == "Setup") == (filters["kind"] == "setup"))
        return jsonify(
            ok=True, tab=key, date=date, scan_no="all" if scan_no is None else scan_no,
            **_level_counts(saved),
            total_all=in_view,
            total_filtered=len(rows),
            above=sum(1 for r in rows if r["Band Status"] == "Above Band"),
            below=sum(1 for r in rows if r["Band Status"] == "Below Band"),
            row_order=row_order, row_limit=row_limit,
            rows=picked[::-1],                                # newest first, the way the table lists them
        )


    app.register_blueprint(
        create_queries_blueprint(
            store,
                TAB_DEFS,
                ACTION_TYPES,
                SYMBOL_FORMATS,
                parse_filters,
                filter_results,
                results_to_csv,
        )
)

    @app.get("/api/backdata/export")
    def backdata_export():
        """CSV of saved signals for one date + timeframe (+ optional single scan, + optional filters).
        The JS sends the filter query only for the 'filtered results' scope."""
        key = tab_or_400()
        if not key:
            return bad("Unknown tab.")
        date = valid_date(request.args.get("date"))
        if not date:
            return bad("Please choose a valid date.")
        raw_scan = (request.args.get("scan_no") or "all").strip().lower()
        scan_no = None
        if raw_scan != "all":
            try:
                scan_no = int(raw_scan)
            except ValueError:
                return bad("Scan no must be a number or ALL.")
        symbol_format = request.args.get("symbol_format") or "ns"
        if symbol_format not in SYMBOL_FORMATS:
            return bad(f"Unknown symbol_format. Use one of: {', '.join(SYMBOL_FORMATS)}.")
        try:
            filters = parse_filters(request.args)
        except ValueError as e:
            return bad(str(e))
        rows = filter_results(store.query(date, key, scan_no) if store else [], filters)
        if not rows:
            return bad("No saved signals match this export.", 404)
        scan_part = "all" if scan_no is None else f"scan{scan_no}"
        fname = f"backdata_{key}_{date}_{scan_part}_{dt.datetime.now():%H%M%S}.csv"
        return Response(results_to_csv(rows, symbol_format), mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{fname}"'})

    return app


app = create_app()

if __name__ == "__main__":
    app.run(
        host="127.0.0.1",          # local only - never exposed to the network
        port=int(os.environ.get("PORT", "5000")),
        debug=False,
        threaded=True,
    )
