import csv
import io
import json
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_from_directory

app = Flask(__name__)
BASE = Path(__file__).resolve().parent


def data_dir() -> Path:
    env = os.environ.get("DATA_DIR")
    if env:
        return Path(env)
    link = BASE / "data"
    if link.exists():
        return link
    d = BASE / ".runtime"
    d.mkdir(parents=True, exist_ok=True)
    return d


DATA_DIR = data_dir()
DB_PATH = DATA_DIR / "esp_data.db"
SYNC_DIR = DATA_DIR / "sync"
PROCESSED_DIR = DATA_DIR / "processed"
for _d in (SYNC_DIR / "raw", PROCESSED_DIR):
    _d.mkdir(parents=True, exist_ok=True)


def _num(v):
    try:
        f = float(v)
        return int(f) if f == int(f) else f
    except (TypeError, ValueError):
        return v


def payload():
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    report = {}
    for r in con.execute("SELECT key, value FROM metadata"):
        report[r["key"]] = _num(r["value"])
    daily = []
    for r in con.execute("SELECT * FROM daily_summary ORDER BY date"):
        daily.append({
            "d": r["date"],
            "t_avg": round(r["temp_mean_c"], 2) if r["temp_mean_c"] is not None else None,
            "t_min": round(r["temp_min_c"], 2) if r["temp_min_c"] is not None else None,
            "t_max": round(r["temp_max_c"], 2) if r["temp_max_c"] is not None else None,
            "br": round(r["brightness_mean_pct"], 2) if r["brightness_mean_pct"] is not None else None,
            "off": r["lights_off_hour"],
            "off_s": r["lights_off_str"] or "",
            "morn": r["morning_bright_hour"],
            "cool": round(r["night_cooling_c_per_hr"], 3) if r["night_cooling_c_per_hr"] is not None else None,
            "away": bool(r["is_likely_away"]),
            "cov": round(r["coverage_pct"], 1) if r["coverage_pct"] is not None else None,
        })
    monthly = [{k: (round(v, 2) if isinstance(v, float) else v) for k, v in dict(r).items()} for r in con.execute("SELECT * FROM monthly_summary ORDER BY year_month")]
    seasons = [("春(3-5月)", (3, 4, 5)), ("夏(6-8月)", (6, 7, 8)), ("秋(9-11月)", (9, 10, 11)), ("冬(12-2月)", (12, 1, 2))]
    diurnal = {}
    rows = con.execute(
        "SELECT CAST(strftime('%m', datetime_hour) AS INT) AS m, CAST(strftime('%H', datetime_hour) AS INT) AS h,"
        " AVG(temp_mean_c) AS t, AVG(brightness_mean_pct) AS b FROM hourly_readings GROUP BY m, h"
    ).fetchall()
    agg = {(r["m"], r["h"]): (r["t"], r["b"]) for r in rows}
    for name, months in seasons:
        ts, bs = [], []
        for h in range(24):
            tv = [agg[(m, h)][0] for m in months if (m, h) in agg and agg[(m, h)][0] is not None]
            bv = [agg[(m, h)][1] for m in months if (m, h) in agg and agg[(m, h)][1] is not None]
            ts.append(round(sum(tv) / len(tv), 2) if tv else None)
            bs.append(round(sum(bv) / len(bv), 2) if bv else None)
        diurnal[name] = {"t": ts, "b": bs}
    cold = con.execute("SELECT date, temp_min_c FROM daily_summary WHERE temp_min_c IS NOT NULL ORDER BY temp_min_c ASC LIMIT 1").fetchone()
    hot = con.execute("SELECT date, temp_max_c FROM daily_summary WHERE temp_max_c IS NOT NULL ORDER BY temp_max_c DESC LIMIT 1").fetchone()
    latest_day = con.execute("SELECT * FROM daily_summary ORDER BY date DESC LIMIT 1").fetchone()
    latest_hour = con.execute("SELECT * FROM hourly_readings ORDER BY datetime_hour DESC LIMIT 1").fetchone()
    con.close()
    if daily:
        report["date_start"] = daily[0]["d"]
        report["date_end"] = daily[-1]["d"]
        report["days_with_data"] = len(daily)
    return {
        "report": report,
        "daily": daily,
        "monthly": monthly,
        "diurnal": diurnal,
        "extremes": {
            "coldest_date": cold["date"] if cold else "",
            "coldest_temp": cold["temp_min_c"] if cold else None,
            "hottest_date": hot["date"] if hot else "",
            "hottest_temp": hot["temp_max_c"] if hot else None,
        },
        "latest": {
            "day": dict(latest_day) if latest_day else None,
            "hour": dict(latest_hour) if latest_hour else None,
        },
    }


@app.get("/api/session")
def session():
    return jsonify({"authenticated": True})


@app.get("/api/latest")
def latest():
    p = payload()
    return jsonify({"ok": True, "latest": p["latest"], "date_end": p["report"].get("date_end")})


@app.get("/")
def index():
    html = (BASE / "dashboard.html").read_text(encoding="utf-8")
    p = payload()
    data_line = "const DATA = " + json.dumps(p, ensure_ascii=False) + ";"
    html = re.sub(r"const DATA = .*?;", lambda m: data_line, html, count=1, flags=re.S)
    resp = Response(html, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/charts/<path:name>")
def charts(name):
    return send_from_directory(BASE / "charts", name)


def _validate_db(path: Path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    need = {"hourly_readings", "daily_summary", "monthly_summary", "metadata"}
    if not need.issubset(tables):
        con.close()
        return False, f"missing tables: {sorted(need - tables)}"
    n = con.execute("SELECT COUNT(*) FROM daily_summary").fetchone()[0]
    con.close()
    return (n > 0), f"daily rows {n}"


@app.post("/api/sync")
def sync():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "no file"}), 400
    name = Path(f.filename).name
    ts = time.strftime("%Y%m%d%H%M%S")
    if name.endswith(".db"):
        incoming = SYNC_DIR / f"incoming-{ts}.db"
        f.save(incoming)
        ok, msg = _validate_db(incoming)
        if not ok:
            return jsonify({"ok": False, "error": msg}), 400
        if DB_PATH.exists():
            shutil.copy2(DB_PATH, PROCESSED_DIR / f"esp_data.db.bak-{ts}")
        shutil.copy2(incoming, PROCESSED_DIR / "esp_data.db")
        os.replace(incoming, DB_PATH)
        p = payload()
        return jsonify({"ok": True, "kind": "db", "date_end": p["report"].get("date_end"), "latest": p["latest"]})
    if name.endswith(".log"):
        dest = SYNC_DIR / "raw" / name
        f.save(dest)
        return jsonify({"ok": True, "kind": "raw_log", "stored": name, "note": "raw log stored for ETL"})
    return jsonify({"ok": False, "error": "only .db or .log accepted"}), 400


TABLES = {
    "daily": ("daily_summary", "date"),
    "hourly": ("hourly_readings", "datetime_hour"),
    "monthly": ("monthly_summary", "year_month"),
}


def _cols(con, table):
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


def _query(kind):
    table, tcol = TABLES[kind]
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    cols = _cols(con, table)
    want = [c.strip() for c in (request.args.get("fields") or "").split(",") if c.strip()]
    sel = [c for c in want if c in cols] or cols
    where, args = [], []
    if request.args.get("from"):
        where.append(f"{tcol} >= ?")
        args.append(request.args["from"])
    if request.args.get("to"):
        where.append(f"{tcol} <= ?")
        args.append(request.args["to"])
    sql = f"SELECT {', '.join(sel)} FROM {table}"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" ORDER BY {tcol}"
    limit = request.args.get("limit", type=int)
    if limit and limit > 0:
        sql += f" LIMIT {int(limit)}"
    rows = [dict(r) for r in con.execute(sql, args)]
    con.close()
    return sel, rows


@app.get("/api/data/meta")
def data_meta():
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    out = {}
    for kind, (table, tcol) in TABLES.items():
        lo, hi, n = con.execute(f"SELECT MIN({tcol}), MAX({tcol}), COUNT(*) FROM {table}").fetchone()
        out[kind] = {"fields": _cols(con, table), "from": lo, "to": hi, "rows": n}
    con.close()
    files = sorted(f.name for f in PROCESSED_DIR.iterdir() if f.is_file())
    return jsonify({"ok": True, "tables": out, "files": files})


@app.get("/api/data/<kind>")
def data_query(kind):
    if kind not in TABLES:
        return jsonify({"ok": False, "error": "kind must be daily|hourly|monthly"}), 404
    sel, rows = _query(kind)
    fmt = (request.args.get("format") or "json").lower()
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=sel)
        w.writeheader()
        w.writerows(rows)
        resp = Response(buf.getvalue(), mimetype="text/csv; charset=utf-8")
        resp.headers["Content-Disposition"] = f'attachment; filename="esp_{kind}.csv"'
        return resp
    return jsonify({"ok": True, "kind": kind, "fields": sel, "count": len(rows), "rows": rows})


@app.get("/api/data/files/<path:name>")
def data_file(name):
    safe = Path(name).name
    target = PROCESSED_DIR / safe
    if not target.is_file():
        return jsonify({"ok": False, "error": "not found"}), 404
    return send_from_directory(PROCESSED_DIR, safe, as_attachment=True)


@app.get("/data")
def data_page():
    resp = Response((BASE / "datapage.html").read_text(encoding="utf-8"), mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    return resp
