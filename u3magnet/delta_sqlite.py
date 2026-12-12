"""Delta-DB compatibility layer for large SQLite files.

Problem: a large SQLite DB (e.g. 1GB) that receives small incremental
writes. rsync's block delta re-sends nearly the whole file when the
changes are scattered across the file (e.g. an FTS5 index: one INSERT
touches index pages all over the file, and rsync's block size for a
1GB file is ~1MB, so a single changed 4KB page forces a whole 1MB
block to be sent). The result: every sync ships ~the whole file.

Pattern (the ONLY approach for large data files):
  - base DB: the large stable file. Written only by a periodic merge.
  - delta DB: a small file with the same schema. ALL incremental writes go here.
  - reads: query both, merge in Python (dedupe by PK, sort, paginate).
  - merge: periodically fold delta into base (INSERT OR IGNORE), then clear delta.
  - sync: the small delta ships every cycle; the big base ships only after a merge.

IMPORTANT SQLite quirk: the FTS5 MATCH operator does NOT accept a
database-qualified table name (``delta.items_fts MATCH ...`` fails
with "no such column"). So reads MUST use two separate connections
(one per DB, unqualified names) and merge in Python -- ATTACH +
qualified names works for plain tables but NOT for FTS MATCH.
Callers use the helpers below and stay unaware of the split: the write
side opens the delta, the read side opens both and merges.
"""
import os
import sqlite3


def ensure_delta_db(delta_path, schema_sql, wal=True):
    """Create the delta DB with the given schema if it does not exist.

    schema_sql: the DDL for the tables/indexes/triggers the delta needs
    (normally the same as the base DB's, minus any huge static content).
    Returns a connection to the delta DB.
    """
    need_init = not os.path.exists(delta_path)
    conn = sqlite3.connect(delta_path, timeout=60)
    try:
        conn.execute("PRAGMA busy_timeout = 60000")
    except sqlite3.Error:
        pass
    if wal:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
    if need_init:
        conn.executescript(schema_sql)
        conn.commit()
    return conn


def open_both(base_path, delta_path, timeout=30):
    """Open a (base, delta-or-None) connection pair for reads.

    Use one connection per DB (never ATTACH for FTS): run the same
    query on each with unqualified names and merge the rows in Python.
    Returns (base_conn, delta_conn); delta_conn is None when the delta
    file does not exist yet.
    """
    base = sqlite3.connect(base_path, timeout=timeout)
    base.row_factory = sqlite3.Row
    delta = None
    if delta_path and os.path.exists(delta_path):
        delta = sqlite3.connect(delta_path, timeout=timeout)
        delta.row_factory = sqlite3.Row
    return base, delta


def merge_delta(base_path, delta_path, tables):
    """Fold delta rows into the base DB, then clear the delta.

    tables: list of table names present in both DBs (same schema).
    Rows are copied with INSERT OR IGNORE (base wins on PK conflict),
    so a row already in the base is never overwritten. FTS/triggers
    on the base fire normally during the copy. Returns the number of
    rows copied per table. The delta tables are emptied afterwards
    (DELETE, no VACUUM: the file stays small and is reused).
    """
    if not os.path.exists(delta_path):
        return {}
    base = sqlite3.connect(base_path, timeout=120)
    try:
        base.execute("PRAGMA busy_timeout = 120000")
        base.execute("ATTACH DATABASE ? AS delta", (delta_path,))
        copied = {}
        for table in tables:
            cur = base.execute(
                "INSERT OR IGNORE INTO %s SELECT * FROM delta.%s" % (table, table))
            copied[table] = cur.rowcount
        base.commit()
        for table in tables:
            base.execute("DELETE FROM delta.%s" % table)
        base.commit()
        return copied
    finally:
        base.close()
