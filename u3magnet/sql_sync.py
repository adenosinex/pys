"""Generic SQLite row-level sync (SQL-level sync).

Syncs new rows from a source SQLite DB to a target SQLite DB by
rowid watermark. Only the changed rows are transferred (as JSON),
not the database file. The target applies them with INSERT OR IGNORE
(idempotent, safe to re-run). FTS triggers on the target fire on
INSERT, keeping the FTS index in sync automatically.

Why not sync the DB file (even with a delta file)? A delta file
accumulates rows and grows; each sync transfers its changed blocks,
so the transfer grows with the file. Row-level sync transfers only
the new rows (a few KB), and there is no growing file to manage.
File-level (delta) sync is for FILES (documents, media); databases
sync ROWS.

Transport: the export writes a payload JSON file into a shared
outbox dir (synced by the existing file sync, or scp'd). The apply
side picks up payload files, applies them, and deletes them.
Payloads are named by their rowid range, so they are idempotent
and self-describing.

Usage (u3magnet example):
  # Source (shoc), every 5 min:
  #   python3 sql_sync.py export --db u3c3.db --table items \
  #       --outbox /srv/apphub/data/projects/u3magnet/sync_outbox \
  #       --state /srv/apphub/data/projects/u3magnet/sql_sync_state.json
  # Target (debi), every 5 min (offset):
  #   python3 sql_sync.py apply --db u3c3.db --table items \
  #       --outbox /srv/apphub/data/projects/u3magnet/sync_outbox
"""
import argparse
import json
import os
import sqlite3
import sys
import time


def _load_state(state_path):
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_state(state_path, state):
    tmp = state_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, state_path)


def _cleanup_old_payloads(outbox_dir, max_age_s=3600):
    """Delete payload files older than max_age_s. By then the file
    sync has transferred them and the target has applied them
    (both run every ~5 min). Re-application is safe anyway
    (INSERT OR IGNORE), so this is just hygiene."""
    if not os.path.isdir(outbox_dir):
        return
    now = time.time()
    for fname in os.listdir(outbox_dir):
        if not (fname.startswith("rows_") and fname.endswith(".json")):
            continue
        fpath = os.path.join(outbox_dir, fname)
        try:
            if now - os.path.getmtime(fpath) > max_age_s:
                os.unlink(fpath)
        except OSError:
            pass


def export_new(db_path, table, state_path, outbox_dir):
    """Export rows with rowid > watermark to a payload JSON file.
    Returns (exported_count, new_watermark)."""
    state = _load_state(state_path)
    watermark = int(state.get(table, 0))
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        # Select rowid explicitly: SELECT * hides it, and the apply side
        # re-inserts it so the replica keeps the same rowids (watermark
        # stays aligned). rowid is listed first.
        rows = conn.execute(
            "SELECT rowid, * FROM %s WHERE rowid > ? ORDER BY rowid" % table,
            (watermark,)).fetchall()
    finally:
        conn.close()
    if not rows:
        _cleanup_old_payloads(outbox_dir)
        return 0, watermark
    # Strip rowid: source may be the small delta DB whose rowids
    # collide with the target full DB; infohash PK dedupes instead.
    cols = [c for c in rows[0].keys() if c != "rowid"]
    data = [{c: r[c] for c in cols} for r in rows]
    new_watermark = int(rows[-1]["rowid"])
    os.makedirs(outbox_dir, exist_ok=True)
    payload = {
        "table": table,
        "rowid_from": watermark + 1,
        "rowid_to": new_watermark,
        "columns": cols,
        "rows": data,
        "exported_at": int(time.time()),
    }
    fname = "rows_%d_%d.json" % (watermark + 1, new_watermark)
    fpath = os.path.join(outbox_dir, fname)
    tmp = fpath + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, fpath)
    state[table] = new_watermark
    _save_state(state_path, state)
    _cleanup_old_payloads(outbox_dir)
    return len(data), new_watermark


def apply_payload(db_path, table, outbox_dir):
    """Apply all payload JSON files in outbox_dir to db_path.
    Returns (applied_rows, files_applied). Idempotent (INSERT OR IGNORE)."""
    if not os.path.isdir(outbox_dir):
        return 0, 0
    files = sorted(f for f in os.listdir(outbox_dir)
                   if f.startswith("rows_") and f.endswith(".json"))
    if not files:
        return 0, 0
    conn = sqlite3.connect(db_path, timeout=60)
    try:
        conn.execute("PRAGMA busy_timeout = 60000")
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    applied = 0
    nfiles = 0
    for fname in files:
        fpath = os.path.join(outbox_dir, fname)
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, ValueError):
            continue
        if payload.get("table") != table:
            continue
        cols = payload.get("columns") or []
        rows = payload.get("rows") or []
        if not cols or not rows:
            # Empty payload: just remove it.
            try:
                os.unlink(fpath)
            except OSError:
                pass
            nfiles += 1
            continue
        placeholders = ",".join("?" * len(cols))
        collist = ",".join('"%s"' % c for c in cols)
        sql = ("INSERT OR IGNORE INTO %s (%s) VALUES (%s)"
               % (table, collist, placeholders))
        for r in rows:
            vals = [r.get(c) for c in cols]
            cur = conn.execute(sql, vals)
            applied += cur.rowcount
        conn.commit()
        try:
            os.unlink(fpath)
        except OSError:
            pass
        nfiles += 1
    conn.close()
    return applied, nfiles


def main():
    ap = argparse.ArgumentParser(description="SQLite row-level sync")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export", help="export new rows to outbox")
    e.add_argument("--db", required=True)
    e.add_argument("--table", required=True)
    e.add_argument("--outbox", required=True)
    e.add_argument("--state", required=True)
    a = sub.add_parser("apply", help="apply outbox payloads to db")
    a.add_argument("--db", required=True)
    a.add_argument("--table", required=True)
    a.add_argument("--outbox", required=True)
    args = ap.parse_args()
    if args.cmd == "export":
        n, wm = export_new(args.db, args.table, args.state, args.outbox)
        print("exported %d rows, watermark now %d" % (n, wm))
    else:
        n, f = apply_payload(args.db, args.table, args.outbox)
        print("applied %d rows from %d payload files" % (n, f))
    return 0


if __name__ == "__main__":
    sys.exit(main())
