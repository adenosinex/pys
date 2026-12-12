"""Lightweight Flask WSGI app for inspecting L1 primitives, L2 behaviors, and submitting feedback."""

from __future__ import annotations

import json
import math
import statistics
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
from flask import Flask, jsonify, render_template, request

from src.db import get_conn, init_db
from src.pipeline import PROJECT_ROOT, load_configs, run_sync

app = Flask(__name__, template_folder=str(PROJECT_ROOT / "web/templates"))


def _paths() -> tuple[Path, Path]:
    src_cfg, _, _ = load_configs(PROJECT_ROOT)
    return (
        PROJECT_ROOT / src_cfg["storage"]["db_path"],
        PROJECT_ROOT / src_cfg["storage"]["cache_parquet"],
    )


def _ensure_ready() -> Path:
    db_path, _ = _paths()
    init_db(db_path)
    return db_path




BEHAVIOR_META = {
    "SLEEP_LIGHTS_OFF": {"label": "夜间关灯入睡", "mode": "time", "night_wrap": True},
    "WAKE_UP": {"label": "早晨起床阶跃", "mode": "time", "night_wrap": False},
    "DAYTIME_ACTIVITY": {"label": "午后有人/开灯", "mode": "time", "night_wrap": False},
    "EVENING_LIGHTS_ON": {"label": "傍晚/夜间开灯", "mode": "time", "night_wrap": False},
    "THERMAL_EVENT": {"label": "显著温变(开窗/温控)", "mode": "freq", "night_wrap": False},
    "LIKELY_AWAY_DAY": {"label": "疑似离家日", "mode": "freq", "night_wrap": False},
}

def _fmt_hour(h: float | None) -> str:
    if h is None:
        return "-"
    next_day = h >= 24.0
    h_mod = h % 24.0
    hh = int(h_mod)
    mm = int(round((h_mod - hh) * 60))
    if mm == 60:
        hh = (hh + 1) % 24
        mm = 0
    prefix = "次日 " if next_day else ""
    return f"{prefix}{hh:02d}:{mm:02d}"

RANGE_DAYS = {"24h": 1, "7d": 7, "30d": 30, "90d": 90}


def _parse_day(s):
    try:
        return date.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def _resolve_range(args, conn):
    """Resolve a time range against the newest date in the DB.

    Ranges are anchored on MAX(date) in daily_context, not on today,
    because upstream data stops at 2026-11-26. Returns
    (from_date, to_date, bucket, min_date, max_date).
    """
    row = conn.execute(
        "SELECT MIN(date) AS min_d, MAX(date) AS max_d FROM daily_context"
    ).fetchone()
    min_d = _parse_day(row["min_d"]) if row and row["min_d"] else None
    max_d = _parse_day(row["max_d"]) if row and row["max_d"] else None
    if not max_d:
        return None, None, "day", min_d, max_d
    rng = (args.get("range") or "30d").strip()
    if rng == "all":
        return min_d, max_d, "day", min_d, max_d
    if rng == "custom":
        f = _parse_day((args.get("from") or "").strip())
        t = _parse_day((args.get("to") or "").strip())
        if not f and not t:
            f, t = max_d - timedelta(days=29), max_d
        f = f or t
        t = t or f
        if f > t:
            f, t = t, f
        if min_d:
            f = max(f, min_d)
        t = min(t, max_d)
        span = (t - f).days + 1
        return f, t, ("week" if span > 120 else "day"), min_d, max_d
    days = RANGE_DAYS.get(rng, 30)
    if rng == "24h":
        return max_d, max_d, "hour", min_d, max_d
    return max_d - timedelta(days=days - 1), max_d, "day", min_d, max_d


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/overview")
def api_overview():
    db_path = _ensure_ready()
    with get_conn(db_path) as conn:
        sync = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM sync_state").fetchall()}
        use_range = bool(request.args.get("range") or request.args.get("from") or request.args.get("to"))
        rng_f, rng_t, _, _, _ = _resolve_range(request.args, conn) if use_range else (None, None, None, None, None)
        clauses = []
        params: list[Any] = []
        if rng_f:
            clauses.append("date >= ?")
            params.append(rng_f.isoformat())
        if rng_t:
            clauses.append("date <= ?")
            params.append(rng_t.isoformat())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        days = conn.execute(
            "SELECT COUNT(*) AS cnt, MIN(date) AS min_d, MAX(date) AS max_d FROM daily_context " + where, params
        ).fetchone()
        l1_counts = [
            dict(r)
            for r in conn.execute(
                "SELECT event_type, COUNT(*) AS cnt FROM l1_events " + where + " GROUP BY event_type ORDER BY cnt DESC", params
            ).fetchall()
        ]
        l2_counts = [
            dict(r)
            for r in conn.execute(
                "SELECT behavior_type, COUNT(*) AS cnt, ROUND(AVG(confidence), 2) AS avg_conf "
                "FROM l2_behaviors " + where + " GROUP BY behavior_type ORDER BY cnt DESC", params
            ).fetchall()
        ]
        recent_dates = [
            r["date"]
            for r in conn.execute("SELECT date FROM daily_context " + where + " ORDER BY date DESC LIMIT 120", params).fetchall()
        ]
        fb_cnt = conn.execute("SELECT COUNT(*) FROM l2_feedback").fetchone()[0]
    return jsonify(
        {
            "sync_state": sync,
            "days": {**(dict(days) if days else {}), "from": rng_f.isoformat() if rng_f else None, "to": rng_t.isoformat() if rng_t else None},
            "l1_counts": l1_counts,
            "l2_counts": l2_counts,
            "recent_dates": recent_dates,
            "feedback_count": fb_cnt,
            "behavior_meta": BEHAVIOR_META,
        }
    )



@app.route("/api/series")
def api_series():
    """Time-bucketed trend series for the range filter.

    Query: range=24h|7d|30d|90d|all|custom, plus from/to for custom.
    Optional type=<behavior_type>: each point also carries "filtered",
    the count of L2 behaviors of that type in the bucket, and totals
    carries "filtered" / "filtered_type". Without type, filtered is None.
    Buckets: hour for 24h, day normally, week when a custom span tops 120 days.
    Each point carries l1/l2 counts plus daily temp/bright/coverage means.
    """
    db_path = _ensure_ready()
    btype = (request.args.get("type") or "").strip() or None
    with get_conn(db_path) as conn:
        f, t, bucket, min_d, max_d = _resolve_range(request.args, conn)
        if not f or not t:
            return jsonify({"range": request.args.get("range", "30d"), "from": None, "to": None,
                            "bucket": bucket, "days": 0, "points": [],
                            "totals": {"l1": 0, "l2": 0, "l1_per_day": 0, "l2_per_day": 0,
                                       "filtered": 0, "filtered_type": btype}})
        fs, ts = f.isoformat(), t.isoformat()
        points: list[dict[str, Any]] = []
        if bucket == "hour":
            l1h = {r["h"]: r["cnt"] for r in conn.execute(
                "SELECT CAST(substr(ts_start, 12, 2) AS INTEGER) AS h, COUNT(*) AS cnt "
                "FROM l1_events WHERE date = ? GROUP BY h", (fs,)).fetchall()}
            l2h = {r["h"]: r["cnt"] for r in conn.execute(
                "SELECT CAST(substr(ts_start, 12, 2) AS INTEGER) AS h, COUNT(*) AS cnt "
                "FROM l2_behaviors WHERE date = ? GROUP BY h", (fs,)).fetchall()}
            fh = {}
            if btype:
                fh = {r["h"]: r["cnt"] for r in conn.execute(
                    "SELECT CAST(substr(ts_start, 12, 2) AS INTEGER) AS h, COUNT(*) AS cnt "
                    "FROM l2_behaviors WHERE date = ? AND behavior_type = ? GROUP BY h",
                    (fs, btype)).fetchall()}
            for h in range(24):
                points.append({"label": "%02d:00" % h, "l1": l1h.get(h, 0), "l2": l2h.get(h, 0),
                               "filtered": fh.get(h, 0) if btype else None,
                               "temp_mean": None, "bright_mean": None, "coverage": None})
        else:
            ctx_rows = conn.execute(
                "SELECT * FROM daily_context WHERE date >= ? AND date <= ? ORDER BY date", (fs, ts)
            ).fetchall()
            l1d = {r["date"]: r["cnt"] for r in conn.execute(
                "SELECT date, COUNT(*) AS cnt FROM l1_events WHERE date >= ? AND date <= ? GROUP BY date",
                (fs, ts)).fetchall()}
            l2d = {r["date"]: r["cnt"] for r in conn.execute(
                "SELECT date, COUNT(*) AS cnt FROM l2_behaviors WHERE date >= ? AND date <= ? GROUP BY date",
                (fs, ts)).fetchall()}
            fd = {}
            if btype:
                fd = {r["date"]: r["cnt"] for r in conn.execute(
                    "SELECT date, COUNT(*) AS cnt FROM l2_behaviors "
                    "WHERE date >= ? AND date <= ? AND behavior_type = ? GROUP BY date",
                    (fs, ts, btype)).fetchall()}
            ctx_map = {r["date"]: r for r in ctx_rows}
            all_dates = sorted(set(ctx_map) | set(l1d) | set(l2d))
            if bucket == "week":
                weeks: dict[str, dict[str, Any]] = {}
                for dstr in all_dates:
                    r = ctx_map.get(dstr)
                    d = _parse_day(dstr)
                    wk = (d - timedelta(days=d.weekday())).isoformat()
                    w = weeks.setdefault(wk, {"label": wk, "l1": 0, "l2": 0, "filtered": 0,
                                              "temp": [], "bright": [], "cov": []})
                    w["l1"] += l1d.get(dstr, 0)
                    w["l2"] += l2d.get(dstr, 0)
                    w["filtered"] += fd.get(dstr, 0)
                    if r is None:
                        continue
                    if r["temp_mean_c"] is not None:
                        w["temp"].append(r["temp_mean_c"])
                    if r["bright_mean_pct"] is not None:
                        w["bright"].append(r["bright_mean_pct"])
                    if r["coverage_pct"] is not None:
                        w["cov"].append(r["coverage_pct"])
                for wk in sorted(weeks):
                    w = weeks[wk]
                    points.append({"label": wk, "l1": w["l1"], "l2": w["l2"],
                                   "filtered": w["filtered"] if btype else None,
                                   "temp_mean": round(sum(w["temp"]) / len(w["temp"]), 2) if w["temp"] else None,
                                   "bright_mean": round(sum(w["bright"]) / len(w["bright"]), 2) if w["bright"] else None,
                                   "coverage": round(sum(w["cov"]) / len(w["cov"]), 1) if w["cov"] else None})
            else:
                for d in all_dates:
                    r = ctx_map.get(d)
                    points.append({"label": d, "l1": l1d.get(d, 0), "l2": l2d.get(d, 0),
                                   "filtered": fd.get(d, 0) if btype else None,
                                   "temp_mean": r["temp_mean_c"] if r else None,
                                   "bright_mean": r["bright_mean_pct"] if r else None,
                                   "coverage": r["coverage_pct"] if r else None})
        total_l1 = sum(p["l1"] for p in points)
        total_l2 = sum(p["l2"] for p in points)
        total_f = sum(p["filtered"] or 0 for p in points) if btype else 0
        ndays = (t - f).days + 1
        return jsonify({
            "range": request.args.get("range", "30d"),
            "from": fs, "to": ts, "bucket": bucket, "days": ndays,
            "points": points,
            "totals": {"l1": total_l1, "l2": total_l2,
                       "l1_per_day": round(total_l1 / ndays, 1),
                       "l2_per_day": round(total_l2 / ndays, 1),
                       "filtered": total_f, "filtered_type": btype},
        })


@app.route("/api/behaviors")
def api_behaviors():
    """Behavior list: follows the time-range filter like /api/series, with
    optional server-side pagination (page/page_size), feedback and min_conf
    filters. Without page/page_size it keeps the legacy limit behaviour."""
    db_path = _ensure_ready()
    btype = request.args.get("type", "").strip()
    date_from = request.args.get("from", "").strip()
    date_to = request.args.get("to", "").strip()
    fb_filter = request.args.get("feedback", "").strip()
    min_conf_raw = request.args.get("min_conf", "").strip()
    try:
        page = max(1, int(request.args.get("page", 0) or 0))
    except ValueError:
        page = 0
    try:
        page_size = min(100, max(10, int(request.args.get("page_size", 30))))
    except ValueError:
        page_size = 30
    paged = page > 0 or "page_size" in request.args
    try:
        limit = min(500, max(10, int(request.args.get("limit", 100))))
    except ValueError:
        limit = 100

    with get_conn(db_path) as conn:
        # No explicit from/to: honor the time-range filter (range=24h|7d|30d|
        # 90d|all|custom) exactly like /api/series and /api/overview.
        if not date_from and not date_to and request.args.get("range"):
            rng_f, rng_t, _, _, _ = _resolve_range(request.args, conn)
            if rng_f:
                date_from = rng_f.isoformat()
            if rng_t:
                date_to = rng_t.isoformat()

        clauses = []
        params: list[Any] = []
        if btype:
            clauses.append("b.behavior_type = ?")
            params.append(btype)
        if date_from:
            clauses.append("b.date >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("b.date <= ?")
            params.append(date_to)
        if min_conf_raw:
            try:
                clauses.append("b.confidence >= ?")
                params.append(float(min_conf_raw))
            except ValueError:
                pass
        if fb_filter == "unreviewed":
            clauses.append("lf.verdict IS NULL")
        elif fb_filter in ("correct", "wrong", "uncertain"):
            clauses.append("lf.verdict = ?")
            params.append(fb_filter)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        latest_fb_cte = """
            WITH latest_fb AS (
                SELECT f.behavior_id, f.verdict
                FROM l2_feedback f
                INNER JOIN (
                    SELECT behavior_id, MAX(id) AS max_id FROM l2_feedback GROUP BY behavior_id
                ) m ON f.id = m.max_id
            )
        """
        total = conn.execute(
            f"{latest_fb_cte} SELECT COUNT(*) FROM l2_behaviors b "
            f"LEFT JOIN latest_fb lf ON lf.behavior_id = b.behavior_id {where}",
            params,
        ).fetchone()[0]
        if paged:
            total_pages = max(1, math.ceil(total / page_size))
            page = min(max(page, 1), total_pages)
            offset = (page - 1) * page_size
            limit_sql, extra = "LIMIT ? OFFSET ?", [page_size, offset]
        else:
            total_pages = 1
            page = 1
            page_size = limit
            limit_sql, extra = "LIMIT ?", [limit]
        sql = f"""
            {latest_fb_cte}
            SELECT b.*,
                   lf.verdict AS feedback_verdict
            FROM l2_behaviors b
            LEFT JOIN latest_fb lf ON lf.behavior_id = b.behavior_id
            {where}
            ORDER BY b.ts_start_unix DESC
            {limit_sql}
        """
        rows = []
        for r in conn.execute(sql, [*params, *extra]).fetchall():
            d = dict(r)
            src_ids = json.loads(d["source_event_ids"] or "[]")
            d["source_event_ids"] = src_ids
            d["src_count"] = len(src_ids)
            d["detail"] = json.loads(d["detail_json"] or "{}")
            rows.append(d)
    return jsonify({"rows": rows, "count": len(rows), "total": total,
                    "page": page, "page_size": page_size, "total_pages": total_pages})


@app.route("/api/behavior-series")
def api_behavior_series():
    """Compact daily trend & distribution series for charting a selected behavior across time."""
    db_path = _ensure_ready()
    btype = request.args.get("type", "SLEEP_LIGHTS_OFF").strip() or "SLEEP_LIGHTS_OFF"
    date_from = request.args.get("from", "").strip()
    date_to = request.args.get("to", "").strip()
    if not date_from and not date_to and request.args.get("range"):
        with get_conn(_ensure_ready()) as _rc:
            _rf, _rt, _, _, _ = _resolve_range(request.args, _rc)
        if _rf:
            date_from = _rf.isoformat()
        if _rt:
            date_to = _rt.isoformat()

    meta = BEHAVIOR_META.get(btype, {"label": btype, "mode": "time", "night_wrap": False})
    clauses = ["behavior_type = ?"]
    params: list[Any] = [btype]
    if date_from:
        clauses.append("date >= ?")
        params.append(date_from)
    if date_to:
        clauses.append("date <= ?")
        params.append(date_to)
    where = "WHERE " + " AND ".join(clauses)

    with get_conn(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT date, ts_start, confidence, sub_label
            FROM l2_behaviors
            {where}
            ORDER BY date ASC, ts_start_unix ASC
            """,
            params,
        ).fetchall()

    points: list[dict[str, Any]] = []
    monthly_counts: dict[str, int] = {}
    hour_hist = [0] * 24
    hours_for_stats: list[float] = []

    for r in rows:
        d = r["date"]
        ts = r["ts_start"]
        ym = d[:7]
        monthly_counts[ym] = monthly_counts.get(ym, 0) + 1

        hh = int(ts[11:13])
        mm = int(ts[14:16])
        ss = int(ts[17:19])
        hour_hist[hh] += 1
        h = hh + mm / 60.0 + ss / 3600.0
        if meta["night_wrap"] and h < 6.0:
            h += 24.0
        hours_for_stats.append(h)

        points.append(
            {
                "d": d,
                "h": round(h, 3),
                "t": ts[11:16],
                "c": r["confidence"],
                "s": r["sub_label"],
            }
        )

    # 14-point rolling median for time-of-day fluctuation curve
    rolling: list[dict[str, Any]] = []
    if meta["mode"] == "time" and points:
        win = 14
        vals = [p["h"] for p in points]
        for idx, p in enumerate(points):
            lo = max(0, idx - win + 1)
            med = statistics.median(vals[lo : idx + 1])
            rolling.append({"d": p["d"], "h": round(med, 3)})

    summary: dict[str, Any] = {
        "count": len(points),
        "unique_days": len({p["d"] for p in points}),
    }
    if meta["mode"] == "time" and hours_for_stats:
        sh = sorted(hours_for_stats)
        n = len(sh)
        summary["median_str"] = _fmt_hour(statistics.median(sh))
        summary["p25_str"] = _fmt_hour(sh[int(n * 0.25)])
        summary["p75_str"] = _fmt_hour(sh[min(n - 1, int(n * 0.75))])
        summary["min_h"] = round(min(sh), 2)
        summary["max_h"] = round(max(sh), 2)

    monthly_list = [{"ym": k, "cnt": monthly_counts[k]} for k in sorted(monthly_counts.keys())]

    return jsonify(
        {
            "type": btype,
            "meta": meta,
            "summary": summary,
            "points": points,
            "rolling": rolling,
            "monthly": monthly_list,
            "hour_hist": hour_hist,
        }
    )



@app.route("/api/day/<date_str>")
def api_day(date_str: str):
    db_path, cache_path = _paths()
    init_db(db_path)

    with get_conn(db_path) as conn:
        ctx = conn.execute("SELECT * FROM daily_context WHERE date = ?", (date_str,)).fetchone()
        l1_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM l1_events WHERE date = ? ORDER BY ts_start_unix", (date_str,)
            ).fetchall()
        ]
        l2_rows = []
        for r in conn.execute(
            """
            SELECT b.*,
                   (SELECT verdict FROM l2_feedback f WHERE f.behavior_id = b.behavior_id ORDER BY f.id DESC LIMIT 1) AS feedback_verdict
            FROM l2_behaviors b
            WHERE b.date = ?
            ORDER BY b.ts_start_unix
            """,
            (date_str,),
        ).fetchall():
            d = dict(r)
            d["source_event_ids"] = json.loads(d["source_event_ids"] or "[]")
            d["detail"] = json.loads(d["detail_json"] or "{}")
            l2_rows.append(d)

    for ev in l1_rows:
        ev["meta"] = json.loads(ev["meta_json"] or "{}")

    series: list[dict[str, Any]] = []
    if cache_path.exists():
        t_start = pd.Timestamp(f"{date_str} 00:00:00")
        t_end = pd.Timestamp(f"{date_str} 23:59:59")
        df = pd.read_parquet(
            cache_path,
            columns=["datetime", "brightness_pct", "temp_c"],
            filters=[("datetime", ">=", t_start), ("datetime", "<=", t_end)],
        )
        df = df.sort_values("datetime")
        for row in df.itertuples(index=False):
            series.append(
                {
                    "ts": row.datetime.strftime("%H:%M:%S"),
                    "h": round(row.datetime.hour + row.datetime.minute / 60.0 + row.datetime.second / 3600.0, 4),
                    "b": None if pd.isna(row.brightness_pct) else round(float(row.brightness_pct), 2),
                    "t": None if pd.isna(row.temp_c) else round(float(row.temp_c), 2),
                }
            )

    return jsonify(
        {
            "date": date_str,
            "context": dict(ctx) if ctx else None,
            "series": series,
            "l1_events": l1_rows,
            "l2_behaviors": l2_rows,
        }
    )


@app.route("/api/feedback", methods=["POST"])
def api_feedback():
    db_path = _ensure_ready()
    payload = request.get_json(force=True)
    behavior_id = str(payload.get("behavior_id", "")).strip()
    date_str = str(payload.get("date", "")).strip()
    verdict = str(payload.get("verdict", "")).strip()
    corrected_label = str(payload.get("corrected_label", "")).strip()
    note = str(payload.get("note", "")).strip()
    if not behavior_id or verdict not in ("correct", "wrong", "uncertain"):
        return jsonify({"ok": False, "error": "invalid behavior_id or verdict"}), 400
    with get_conn(db_path) as conn:
        conn.execute(
            "INSERT INTO l2_feedback (behavior_id, date, verdict, corrected_label, note) VALUES (?, ?, ?, ?, ?)",
            (behavior_id, date_str, verdict, corrected_label, note),
        )
        conn.commit()
    return jsonify({"ok": True})


@app.route("/api/sync", methods=["POST"])
def api_sync():
    payload = request.get_json(silent=True) or {}
    l2_only = bool(payload.get("l2_only", False))
    offline = bool(payload.get("offline", False))
    full = bool(payload.get("full", False))
    try:
        res = run_sync(full=full, offline=offline, l2_only=l2_only, root=PROJECT_ROOT)
        return jsonify({"ok": True, "result": res})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8092, debug=False)
