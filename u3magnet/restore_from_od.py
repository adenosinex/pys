"""Disaster-recovery restore of u3magnet DB from OneDrive (runs on debi).

Downloads the newest full backup under
onedrive:vps-backup/u3magnet/full/, verifies its sha256 manifest,
applies every incremental payload newer than the full backup, and
writes the rebuilt DB to the path given as argv[1] (default
/tmp/u3c3-restored.db). Then ship it to shoc (local search mode:
set U3MAGNET_HWD=0) or to hwd, e.g.:
  gzip -c /tmp/u3c3-restored.db | ssh <shoc> 'gzip -d > .../u3c3.db'
"""
import gzip
import hashlib
import json
import os
import sqlite3
import subprocess
import sys

REMOTE = "onedrive:vps-backup/u3magnet"
RCLONE = ["rclone", "--config", "/root/.config/rclone/rclone.conf"]


def _ls(path):
    out = subprocess.run(RCLONE + ["lsf", REMOTE + "/" + path],
                         check=True, capture_output=True, text=True)
    return sorted(x for x in out.stdout.splitlines() if x)


def _download(remote_name, local):
    subprocess.run(RCLONE + ["copyto", REMOTE + "/" + remote_name, local],
                   check=True)


def main():
    dest = sys.argv[1] if len(sys.argv) > 1 else "/tmp/u3c3-restored.db"
    fulls = [x for x in _ls("full") if x.endswith(".db.gz")]
    if not fulls:
        print("no full backup on OneDrive")
        return 1
    full = fulls[-1]
    gz = "/tmp/u3c3-full.db.gz"
    _download("full/" + full, gz)
    _download("full/" + full + ".sha256", gz + ".sha256")
    expect = open(gz + ".sha256").read().split()[0]
    h = hashlib.sha256()
    with open(gz, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != expect:
        print("sha256 mismatch for", full)
        return 1
    with gzip.open(gz, "rb") as fi, open(dest, "wb") as fo:
        while True:
            chunk = fi.read(1 << 20)
            if not chunk:
                break
            fo.write(chunk)
    print("full restored:", full)
    # Incrementals named rows-<from>-<to>.json.gz; apply those whose
    # range starts after the full backup date is unknown here, so
    # apply all (INSERT OR IGNORE by infohash makes it idempotent).
    try:
        incrs = [x for x in _ls("incr") if x.endswith(".json.gz")]
    except subprocess.CalledProcessError:
        incrs = []
    conn = sqlite3.connect(dest, timeout=60)
    applied = 0
    for name in incrs:
        local = "/tmp/u3magnet-incr.json.gz"
        _download("incr/" + name, local)
        with gzip.open(local, "rt", encoding="utf-8") as f:
            payload = json.load(f)
        cols = payload["columns"]
        sql = "INSERT OR IGNORE INTO items (%s) VALUES (%s)" % (
            ",".join('"%s"' % c for c in cols), ",".join("?" * len(cols)))
        for r in payload["rows"]:
            applied += conn.execute(sql, [r.get(c) for c in cols]).rowcount
        conn.commit()
        print("applied", name)
    total = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    conn.close()
    print("restored db %s total %d incremental-applied %d" % (
        dest, total, applied))
    return 0


if __name__ == "__main__":
    sys.exit(main())
