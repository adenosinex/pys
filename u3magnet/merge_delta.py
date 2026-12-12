#!/usr/bin/env python3
"""Merge u3magnet delta DB into the base DB (daily).

Delta pattern: the 30-min incremental crawler writes new rows into
u3c3_delta.db (small); this job folds them into u3c3.db (1.07GB)
once a day, then clears the delta. After a merge the base ships once
via reverse-sync (~1.1GB); between merges only the small delta ships.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import delta_sqlite

DATA_DIR = os.environ.get("DATA_DIR", "/srv/apphub/data/projects/u3magnet")
BASE = os.path.join(DATA_DIR, "u3c3.db")
DELTA = os.path.join(DATA_DIR, "u3c3_delta.db")


def log(msg):
    print("[u3magnet-merge %s] %s" % (
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), msg), flush=True)


def main():
    if not os.path.exists(DELTA):
        log("no delta DB; nothing to merge")
        return 0
    if not os.path.exists(BASE):
        log("no base DB; nothing to merge into")
        return 1
    copied = delta_sqlite.merge_delta(BASE, DELTA, ["items"])
    n = copied.get("items", 0)
    log("merged %d rows from delta into base; delta cleared" % n)
    return 0


if __name__ == "__main__":
    sys.exit(main())
