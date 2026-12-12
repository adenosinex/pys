"""OneDrive backup for u3magnet (runs on debi, root, daily).

debi holds the full replica DB (rows synced shoc -> debi via
sql_sync outbox). This script uploads to OneDrive:
  vps-backup/u3magnet/full/u3c3-<YYYYMMDD>.db.gz   (weekly, Mon)
  vps-backup/u3magnet/incr/rows-<from>-<to>.json.gz (daily new rows)
plus a sha256 manifest beside each file. State in
/srv/apphub/data/projects/u3magnet/od_backup_state.json.
Restore: restore_from_od.py (same directory).
"""
import gzip
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time

DATA = "/srv/apphub/data/projects/u3magnet"
DB = os.path.join(DATA, "u3c3.db")
STATE = os.path.join(DATA, "od_backup_state.json")
REMOTE = "onedrive:vps-backup/u3magnet"
RCLONE = ["rclone", "--config", "/root/.config/rclone/rclone.conf",
          "--bwlimit", "8M", "--transfers", "1"]


def _state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(s):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f)
    os.replace(tmp, STATE)


def _upload(local, remote_name):
    subprocess.run(RCLONE + ["copyto", local, REMOTE + "/" + remote_name],
                   check=True)
    h = hashlib.sha256()
    with open(local, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    manifest = "/tmp/u3magnet-manifest.txt"
    with open(manifest, "w") as f:
        f.write("%s  %s  %d\n" % (h.hexdigest(),
                                  os.path.basename(remote_name),
                                  os.path.getsize(local)))
    subprocess.run(RCLONE + ["copyto", manifest,
                             REMOTE + "/" + remote_name + ".sha256"],
                   check=True)
    return h.hexdigest(), os.path.getsize(local)


def main():
    force_full = "--full" in sys.argv
    state = _state()
    today = time.strftime("%Y%m%d")
    is_monday = time.localtime().tm_wday == 0
    if force_full or is_monday or not state.get("full_at"):
        snap = "/tmp/u3c3-snapshot.db"
        src = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=60)
        dst = sqlite3.connect(snap)
        src.backup(dst)
        dst.close(); src.close()
        gz = snap + ".gz"
        with open(snap, "rb") as fi, gzip.open(gz, "wb", compresslevel=6) as fo:
            while True:
                chunk = fi.read(1 << 20)
                if not chunk:
                    break
                fo.write(chunk)
        os.unlink(snap)
        name = "full/u3c3-%s.db.gz" % today
        sha, size = _upload(gz, name)
        os.unlink(gz)
        conn = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
        wm = conn.execute("SELECT COALESCE(MAX(rowid),0) FROM items").fetchone()[0]
        conn.close()
        state.update({"full_at": today, "full_name": name,
                      "incr_rowid": wm})
        _save(state)
        print("full uploaded %s size %d sha256 %s watermark %d" % (
            name, size, sha, wm))
        return 0
    wm = int(state.get("incr_rowid", 0))
    conn = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=60)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM items WHERE rowid > ? ORDER BY rowid", (wm,)).fetchall()
    conn.close()
    if not rows:
        print("no incremental rows")
        return 0
    cols = list(rows[0].keys())
    payload = {"columns": cols, "rows": [dict(r) for r in rows]}
    local = "/tmp/u3magnet-incr.json.gz"
    with gzip.open(local, "wt", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    new_wm = wm + len(rows)  # rowids are append-only on debi replica
    name = "incr/rows-%d-%d.json.gz" % (wm + 1, new_wm)
    sha, size = _upload(local, name)
    os.unlink(local)
    # Recompute true watermark (rowid gaps possible after ignore-inserts).
    conn = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
    state["incr_rowid"] = conn.execute(
        "SELECT COALESCE(MAX(rowid),0) FROM items").fetchone()[0]
    conn.close()
    _save(state)
    print("incr uploaded %s rows %d size %d sha256 %s" % (
        name, len(rows), size, sha))
    return 0


if __name__ == "__main__":
    sys.exit(main())
