import re
from datetime import datetime
from flask import Blueprint, Response, jsonify, render_template, request

from storage_queries_addon import (
    cross_date_counts_across_timeframes,
    get_signal_dates,
    resolve_db_path,
    run_cross_date_change_query,
)

VALID_COMPARE_OPS = {">", ">=", "<", "<=", "="}


def _valid_date(raw) -> str | None:
    s = str(raw or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return None
    try:
        datetime.strptime(s, "%Y-%m-%d")
        return s
    except ValueError:
        return None


def _normalize_time(raw, is_end: bool) -> str | None:
    s = str(raw or "").strip()
    m = re.match(r"^(\d{2}):(\d{2})(?::(\d{2}))?$", s)
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    ss = int(m.group(3)) if m.group(3) is not None else (59 if is_end else 0)
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        return None
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def _parse_window_rule(prefix: str, label: str, args) -> dict:
    op = str(args.get(f"op_{prefix}", ">")).strip()
    if op not in VALID_COMPARE_OPS:
        raise ValueError(f"Invalid operator for {label}. Use >, >=, <, <=, or =.")

    raw_val = str(args.get(f"val_{prefix}", "")).strip()
    try:
        pct = float(raw_val)
    except ValueError as exc:
        raise ValueError(f"Please enter a valid Change % number for {label}.") from exc

    date = _valid_date(args.get(f"date_{prefix}"))
    if not date:
        raise ValueError(f"Please choose a valid date for {label}.")

    time_from = _normalize_time(args.get(f"time_{prefix}_from"), is_end=False)
    time_to = _normalize_time(args.get(f"time_{prefix}_to"), is_end=True)
    if not time_from or not time_to:
        raise ValueError(f"Please enter valid HH:MM start and end times for {label}.")
    if time_from > time_to:
        raise ValueError(f"{label} 'From' time cannot be later than 'To' time.")

    return {
        "op": op,
        "pct": pct,
        "date": date,
        "time_from": time_from,
        "time_to": time_to,
    }


def _summarize_scans_list(rows: list[dict]) -> list[dict]:
    by_scan: dict[int, dict] = {}
    for r in rows:
        sn = r["Scan#"]
        if sn not in by_scan:
            by_scan[sn] = {"scan_no": sn, "time": r["Time"], "count": 1}
        else:
            if r["Time"] < by_scan[sn]["time"]:
                by_scan[sn]["time"] = r["Time"]
            by_scan[sn]["count"] += 1
    return sorted(by_scan.values(), key=lambda x: x["scan_no"], reverse=True)


def _query_level_counts(rows: list[dict]) -> dict:
    both = {r["Symbol"] for r in rows if r.get("Level") == "PDH+PWH"}
    setups = {r["Symbol"] for r in rows if r.get("Band Status") == "Setup"}
    return {"both": len(both), "setups": len(setups)}


def create_queries_blueprint(
    signal_store,
    tab_defs: dict,
    action_types: list,
    symbol_formats,
    parse_filters,
    filter_results,
    results_to_csv,
) -> Blueprint:
    bp = Blueprint("queries", __name__)
    db_path = resolve_db_path(signal_store)

    @bp.route("/queries")
    def queries_page():
        return render_template("queries.html", action_types=action_types, tabs=tab_defs)

    @bp.route("/api/queries/dates")
    def api_queries_dates():
        dates = signal_store.dates() if hasattr(signal_store, "dates") else get_signal_dates(db_path)
        return jsonify({"ok": True, "dates": dates})

    @bp.route("/api/queries/results")
    def api_queries_results():
        tab = request.args.get("tab", "5m")
        if tab not in tab_defs:
            return jsonify({"ok": False, "error": "Unknown tab."}), 400

        query_type = request.args.get("query_type", "cross_date_change").strip()
        if query_type != "cross_date_change":
            return jsonify({"ok": False, "error": f"Unknown query_type: {query_type}."}), 400

        try:
            window_a = _parse_window_rule("a", "Window A (Baseline)", request.args)
            window_b = _parse_window_rule("b", "Window B (Target)", request.args)
            filters = parse_filters(request.args)
        except ValueError as err:
            return jsonify({"ok": False, "error": str(err)}), 400

        row_order = request.args.get("row_order", "oldest").strip().lower()
        if row_order not in ("oldest", "newest"):
            return jsonify({"ok": False, "error": "Matching rows must be Oldest or Newest."}), 400

        raw_limit = request.args.get("row_limit", "").strip()
        row_limit = 1000
        if raw_limit:
            if not re.match(r"^-?\d+$", raw_limit):
                return jsonify({"ok": False, "error": "Matching row number must be a whole number."}), 400
            row_limit = int(raw_limit)
        if row_limit < 1:
            return jsonify({"ok": False, "error": "Matching row number must be 1 or more."}), 400
        row_limit = min(row_limit, 20000)

        result = run_cross_date_change_query(db_path, tab, window_a, window_b)
        counts = cross_date_counts_across_timeframes(db_path, window_a, window_b)

        all_rows = result["rows"]
        rows = filter_results(all_rows, filters)
        picked = rows[:row_limit] if row_order == "oldest" else rows[-row_limit:]

        kind = filters.get("kind", "all") if isinstance(filters, dict) else getattr(filters, "kind", "all")
        if kind == "all":
            in_view = len(all_rows)
        else:
            in_view = sum(1 for r in all_rows if (r["Band Status"] == "Setup") == (kind == "setup"))

        return jsonify({
            "ok": True,
            "tab": tab,
            "query_type": query_type,
            "date_a": window_a["date"],
            "date_b": window_b["date"],
            "counts": counts,
            "scans": _summarize_scans_list(all_rows),
            "window_a_symbols": result["window_a_symbols_count"],
            "matching_symbols": len(result["matching_symbols"]),
            **_query_level_counts(all_rows),
            "total_all": in_view,
            "total_filtered": len(rows),
            "above": sum(1 for r in rows if r["Band Status"] == "Above Band"),
            "below": sum(1 for r in rows if r["Band Status"] == "Below Band"),
            "row_order": row_order,
            "row_limit": row_limit,
            "rows": list(reversed(picked)),
        })

    @bp.route("/api/queries/export")
    def api_queries_export():
        tab = request.args.get("tab", "5m")
        if tab not in tab_defs:
            return jsonify({"ok": False, "error": "Unknown tab."}), 400

        query_type = request.args.get("query_type", "cross_date_change").strip()
        if query_type != "cross_date_change":
            return jsonify({"ok": False, "error": f"Unknown query_type: {query_type}."}), 400

        symbol_format = request.args.get("symbol_format", "ns")
        if symbol_format not in symbol_formats:
            return jsonify({"ok": False, "error": "Unknown symbol_format."}), 400

        try:
            window_a = _parse_window_rule("a", "Window A (Baseline)", request.args)
            window_b = _parse_window_rule("b", "Window B (Target)", request.args)
            filters = parse_filters(request.args)
        except ValueError as err:
            return jsonify({"ok": False, "error": str(err)}), 400

        result = run_cross_date_change_query(db_path, tab, window_a, window_b)
        rows = filter_results(result["rows"], filters)
        if not rows:
            return jsonify({"ok": False, "error": "No query results match this export."}), 404

        csv_text = results_to_csv(rows, symbol_format)
        fname = f"query_{tab}_{window_b['date']}.csv"
        return Response(
            csv_text,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    return bp
