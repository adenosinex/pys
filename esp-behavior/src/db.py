"""SQLite storage layer for sync state, daily context, L1 events, L2 behaviors, and feedback."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS sync_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS daily_context (
    date TEXT PRIMARY KEY,
    records_total INTEGER NOT NULL,
    coverage_pct REAL NOT NULL,
    dark_floor_pct REAL NOT NULL,
    temp_mean_c REAL,
    temp_min_c REAL,
    temp_max_c REAL,
    bright_mean_pct REAL,
    l1_version TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS l1_events (
    event_id TEXT PRIMARY KEY,
    date TEXT NOT NULL,
    event_type TEXT NOT NULL,
    ts_start TEXT NOT NULL,
    ts_end TEXT NOT NULL,
    ts_start_unix INTEGER NOT NULL,
    ts_end_unix INTEGER NOT NULL,
    duration_min REAL NOT NULL,
    pre_val REAL,
    post_val REAL,
    peak_delta REAL,
    sustained_delta REAL,
    post_std REAL,
    dark_floor_pct REAL,
    is_flat_plateau INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL DEFAULT '{}',
    l1_version TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_l1_date ON l1_events(date);
CREATE INDEX IF NOT EXISTS idx_l1_type_ts ON l1_events(event_type, ts_start_unix);

CREATE TABLE IF NOT EXISTS l2_behaviors (
    behavior_id TEXT PRIMARY KEY,
    date TEXT NOT NULL,
    behavior_type TEXT NOT NULL,
    sub_label TEXT NOT NULL DEFAULT '',
    ts_start TEXT NOT NULL,
    ts_end TEXT NOT NULL,
    ts_start_unix INTEGER NOT NULL,
    confidence REAL NOT NULL,
    rule_id TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    source_event_ids TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_l2_date ON l2_behaviors(date);
CREATE INDEX IF NOT EXISTS idx_l2_type_date ON l2_behaviors(behavior_type, date);

CREATE TABLE IF NOT EXISTS l2_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    behavior_id TEXT NOT NULL,
    date TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK(verdict IN ('correct', 'wrong', 'uncertain')),
    corrected_label TEXT DEFAULT '',
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_fb_behavior ON l2_feedback(behavior_id);
CREATE INDEX IF NOT EXISTS idx_fb_date ON l2_feedback(date);
"""


def get_conn(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: str | Path) -> None:
    with get_conn(db_path) as conn:
        conn.executescript(SCHEMA_SQL)


def get_sync_value(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_sync_value(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO sync_state (key, value, updated_at)
        VALUES (?, ?, datetime('now', 'localtime'))
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value,
            updated_at = datetime('now', 'localtime')
        """,
        (key, str(value)),
    )


def replace_daily_context(conn: sqlite3.Connection, dates: list[str], rows: Iterable[dict[str, Any]]) -> int:
    if dates:
        placeholders = ",".join("?" for _ in dates)
        conn.execute(f"DELETE FROM daily_context WHERE date IN ({placeholders})", dates)
    items = list(rows)
    if not items:
        return 0
    conn.executemany(
        """
        INSERT OR REPLACE INTO daily_context (
            date, records_total, coverage_pct, dark_floor_pct,
            temp_mean_c, temp_min_c, temp_max_c, bright_mean_pct, l1_version
        ) VALUES (
            :date, :records_total, :coverage_pct, :dark_floor_pct,
            :temp_mean_c, :temp_min_c, :temp_max_c, :bright_mean_pct, :l1_version
        )
        """,
        items,
    )
    return len(items)


def replace_l1_events(conn: sqlite3.Connection, dates: list[str], events: Iterable[dict[str, Any]]) -> int:
    if dates:
        placeholders = ",".join("?" for _ in dates)
        conn.execute(f"DELETE FROM l1_events WHERE date IN ({placeholders})", dates)
    items = list(events)
    if not items:
        return 0
    for it in items:
        if isinstance(it.get("meta_json"), dict):
            it["meta_json"] = json.dumps(it["meta_json"], ensure_ascii=False)
    conn.executemany(
        """
        INSERT OR REPLACE INTO l1_events (
            event_id, date, event_type, ts_start, ts_end,
            ts_start_unix, ts_end_unix, duration_min,
            pre_val, post_val, peak_delta, sustained_delta,
            post_std, dark_floor_pct, is_flat_plateau, meta_json, l1_version
        ) VALUES (
            :event_id, :date, :event_type, :ts_start, :ts_end,
            :ts_start_unix, :ts_end_unix, :duration_min,
            :pre_val, :post_val, :peak_delta, :sustained_delta,
            :post_std, :dark_floor_pct, :is_flat_plateau, :meta_json, :l1_version
        )
        """,
        items,
    )
    return len(items)


def replace_l2_behaviors(conn: sqlite3.Connection, dates: list[str], behaviors: Iterable[dict[str, Any]]) -> int:
    if dates:
        placeholders = ",".join("?" for _ in dates)
        conn.execute(f"DELETE FROM l2_behaviors WHERE date IN ({placeholders})", dates)
    items = list(behaviors)
    if not items:
        return 0
    for it in items:
        if isinstance(it.get("source_event_ids"), list):
            it["source_event_ids"] = json.dumps(it["source_event_ids"], ensure_ascii=False)
        if isinstance(it.get("detail_json"), dict):
            it["detail_json"] = json.dumps(it["detail_json"], ensure_ascii=False)
    conn.executemany(
        """
        INSERT OR REPLACE INTO l2_behaviors (
            behavior_id, date, behavior_type, sub_label,
            ts_start, ts_end, ts_start_unix, confidence,
            rule_id, rule_version, source_event_ids, detail_json
        ) VALUES (
            :behavior_id, :date, :behavior_type, :sub_label,
            :ts_start, :ts_end, :ts_start_unix, :confidence,
            :rule_id, :rule_version, :source_event_ids, :detail_json
        )
        """,
        items,
    )
    return len(items)
