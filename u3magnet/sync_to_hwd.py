"""shoc -> hwd incremental sync for u3magnet (runs on shoc).

Pushes new delta-DB rows to hwd's /magnet/api/ingest (token scope
magnet-sync, minted with the shared secret), pulls back exclude.db
and export_blacklist.json copies (hwd is authoritative for those
user-state files once search moved there), then prunes the delta DB
to a recent window (dedup/stop-condition for the crawler).
State: hwd_sync_state.json beside the delta DB.
"""
import json
import os
import sqlite3
import ssl
import sys
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get(
    "U3MAGNET_DATA", "/srv/apphub/data/projects/u3magnet")
DELTA = os.path.join(DATA, "u3c3_delta.db")
STATE = os.path.join(DATA, "hwd_sync_state.json")
SECRET_FILE = os.environ.get(
    "HWD_SHARED_SECRET_FILE",
    "/srv/apphub/code/python/zhihu-core/.runtime/hwd-shared-secret")
HWD = os.environ.get("U3MAGNET_HWD_BASE", "https://139.9.100.221/magnet")
KEEP_ROWS = 20000

sys.path.insert(0, BASE)
from hwd_token import mint_token  # noqa: E402


def _state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(state):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE)


def _req(path, token, data=None):
    req = urllib.request.Request(HWD + path, data=data)
    req.add_header("Authorization", "Bearer " + token)
    if data:
        req.add_header("Content-Type", "application/json")
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=60, context=ctx) as r:
        return r.read()


def main():
    with open(SECRET_FILE) as f:
        secret = f.read().strip()
    token, _ = mint_token(secret, ttl=600, scope="magnet-sync")
    state = _state()
    wm = int(state.get("delta_rowid", 0))
    conn = sqlite3.connect("file:%s?mode=ro" % DELTA, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT rowid, * FROM items WHERE rowid > ? ORDER BY rowid",
        (wm,)).fetchall()
    conn.close()
    pushed = applied = 0
    if rows:
        cols = [c for c in rows[0].keys() if c != "rowid"]
        payload = {"columns": cols,
                   "rows": [{c: r[c] for c in cols} for r in rows]}
        out = json.loads(_req("/api/ingest", token,
                              json.dumps(payload).encode("utf-8")))
        if not out.get("ok"):
            print("ingest failed:", out)
            return 1
        pushed, applied = len(rows), out.get("applied", 0)
        state["delta_rowid"] = int(rows[-1]["rowid"])
        _save(state)
    # Pull user-state copies back for local/OD backup.
    for name, dest in (("exclude.db", "exclude.db"),
                       ("blacklist.json", "export_blacklist.json")):
        try:
            body = _req("/api/sync/" + name, token)
            tmp = os.path.join(DATA, dest + ".tmp")
            with open(tmp, "wb") as f:
                f.write(body)
            os.replace(tmp, os.path.join(DATA, dest))
        except Exception as exc:  # keep last copy
            print("pull %s failed: %s" % (name, exc))
    # Prune delta to recent window (only rows already pushed).
    conn = sqlite3.connect(DELTA, timeout=30)
    try:
        mx = conn.execute("SELECT COALESCE(MAX(rowid),0) FROM items").fetchone()[0]
        cut = min(mx - KEEP_ROWS, int(state.get("delta_rowid", 0)))
        if cut > 0:
            conn.execute("DELETE FROM items WHERE rowid <= ?", (cut,))
            conn.commit()
    finally:
        conn.close()
    print("pushed %d applied %d watermark %d" % (
        pushed, applied, state.get("delta_rowid", 0)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
