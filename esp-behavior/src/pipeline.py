"""CLI pipeline for incremental sync, L1/L2 replay, and statistics."""

from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from .db import (
    get_conn,
    get_sync_value,
    init_db,
    replace_daily_context,
    replace_l1_events,
    replace_l2_behaviors,
    set_sync_value,
)
from .ingest import sync_parquet
from .l1_detector import compute_daily_context, extract_l1_events
from .l2_engine import infer_l2_behaviors

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_configs(root: Path = PROJECT_ROOT) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    with open(root / "config/source.yaml", "r", encoding="utf-8") as f:
        src_cfg = yaml.safe_load(f)
    with open(root / "config/l1_params.yaml", "r", encoding="utf-8") as f:
        l1_cfg = yaml.safe_load(f)
    with open(root / "config/l2_rules.yaml", "r", encoding="utf-8") as f:
        l2_cfg = yaml.safe_load(f)
    return src_cfg, l1_cfg, l2_cfg


def run_sync(
    full: bool = False,
    offline: bool = False,
    force_download: bool = False,
    l2_only: bool = False,
    root: Path = PROJECT_ROOT,
) -> dict[str, Any]:
    t0 = time.time()
    src_cfg, l1_cfg, l2_cfg = load_configs(root)
    db_path = root / src_cfg["storage"]["db_path"]
    cache_path = root / src_cfg["storage"]["cache_parquet"]
    lookback_days = int(src_cfg["storage"].get("incremental_lookback_days", 7))

    init_db(db_path)

    with get_conn(db_path) as conn:
        ingest_res: dict[str, Any] = {"downloaded": False, "reason": "offline_mode"}
        if not offline and not l2_only:
            ingest_res = sync_parquet(src_cfg, conn, root, force_download=force_download)

        if l2_only:
            # Fast L2-only replay straight from SQLite l1_events (takes < 1s)
            l1_rows = [dict(r) for r in conn.execute("SELECT * FROM l1_events ORDER BY ts_start_unix").fetchall()]
            ctx_rows = [dict(r) for r in conn.execute("SELECT * FROM daily_context ORDER BY date").fetchall()]
            dates = [r["date"] for r in ctx_rows]
            behaviors = infer_l2_behaviors(l1_rows, ctx_rows, l2_cfg)
            n_l2 = replace_l2_behaviors(conn, dates, behaviors)
            set_sync_value(conn, "l2_version", l2_cfg["version"])
            set_sync_value(conn, "last_run_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            conn.commit()
            return {
                "mode": "l2_only",
                "dates_processed": len(dates),
                "l2_behaviors": n_l2,
                "elapsed_sec": round(time.time() - t0, 2),
            }

        if not cache_path.exists():
            raise FileNotFoundError(f"Local parquet cache not found: {cache_path}")

        df = pd.read_parquet(cache_path, columns=["datetime", "temp_c", "brightness_pct"])
        df = df.sort_values("datetime").reset_index(drop=True)
        max_ts = df["datetime"].max()
        max_ts_str = max_ts.strftime("%Y-%m-%d %H:%M:%S")
        prev_max_ts = get_sync_value(conn, "last_processed_ts")

        if not full and prev_max_ts and prev_max_ts == max_ts_str and not ingest_res.get("downloaded"):
            return {
                "mode": "incremental_noop",
                "ingest": ingest_res,
                "last_processed_ts": prev_max_ts,
                "elapsed_sec": round(time.time() - t0, 2),
            }

        # Determine incremental vs full date window
        if full or not prev_max_ts:
            mode = "full"
            df_window = df
            target_dates = None
        else:
            mode = "incremental"
            prev_dt = datetime.strptime(prev_max_ts, "%Y-%m-%d %H:%M:%S")
            # Extra 7 days before target window so rolling dark_floor is accurate
            target_start_dt = (prev_dt - timedelta(days=lookback_days)).replace(hour=0, minute=0, second=0)
            read_start_dt = target_start_dt - timedelta(days=int(l1_cfg["dark_floor"]["rolling_days"]))
            df_window = df[df["datetime"] >= pd.Timestamp(read_start_dt)].copy()
            all_win_dates = sorted(df_window["datetime"].dt.strftime("%Y-%m-%d").unique())
            target_start_str = target_start_dt.strftime("%Y-%m-%d")
            target_dates = {d for d in all_win_dates if d >= target_start_str}

        daily_ctx_all, floor_map = compute_daily_context(df_window, l1_cfg)
        l1_all = extract_l1_events(df_window, floor_map, l1_cfg)

        if target_dates is not None:
            daily_ctx_save = [r for r in daily_ctx_all if r["date"] in target_dates]
            l1_save = [e for e in l1_all if e["date"] in target_dates]
            replace_dates = sorted(target_dates)
        else:
            daily_ctx_save = daily_ctx_all
            l1_save = l1_all
            replace_dates = [r["date"] for r in daily_ctx_all]

        l2_save = infer_l2_behaviors(l1_all, daily_ctx_all, l2_cfg, target_dates=target_dates)

        n_ctx = replace_daily_context(conn, replace_dates, daily_ctx_save)
        n_l1 = replace_l1_events(conn, replace_dates, l1_save)
        n_l2 = replace_l2_behaviors(conn, replace_dates, l2_save)

        set_sync_value(conn, "last_processed_ts", max_ts_str)
        set_sync_value(conn, "l1_version", l1_cfg["version"])
        set_sync_value(conn, "l2_version", l2_cfg["version"])
        set_sync_value(conn, "last_run_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        conn.commit()

    return {
        "mode": mode,
        "ingest": ingest_res,
        "dates_processed": n_ctx,
        "l1_events": n_l1,
        "l2_behaviors": n_l2,
        "last_processed_ts": max_ts_str,
        "elapsed_sec": round(time.time() - t0, 2),
    }


def print_stats(root: Path = PROJECT_ROOT) -> None:
    src_cfg, _, _ = load_configs(root)
    db_path = root / src_cfg["storage"]["db_path"]
    with get_conn(db_path) as conn:
        sync = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM sync_state").fetchall()}
        days = conn.execute("SELECT COUNT(*), MIN(date), MAX(date) FROM daily_context").fetchone()
        l1_dist = conn.execute(
            "SELECT event_type, COUNT(*) AS cnt FROM l1_events GROUP BY event_type ORDER BY cnt DESC"
        ).fetchall()
        l2_dist = conn.execute(
            "SELECT behavior_type, COUNT(*) AS cnt, ROUND(AVG(confidence), 2) AS avg_conf "
            "FROM l2_behaviors GROUP BY behavior_type ORDER BY cnt DESC"
        ).fetchall()
    out = {
        "sync_state": sync,
        "days": {"count": days[0], "from": days[1], "to": days[2]},
        "l1_events": [dict(r) for r in l1_dist],
        "l2_behaviors": [dict(r) for r in l2_dist],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="ESP Home two-layer behavior pipeline")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="Fetch latest data via API and run incremental L1+L2")
    p_sync.add_argument("--full", action="store_true", help="Rebuild all dates from scratch")
    p_sync.add_argument("--force-download", action="store_true", help="Force parquet re-download")

    p_rep = sub.add_parser("replay", help="Re-run L1/L2 locally without network fetch")
    p_rep.add_argument("--l2-only", action="store_true", help="Only re-run Layer 2 from existing L1 events")

    sub.add_parser("stats", help="Print local DB summary stats")

    args = parser.parse_args()
    if args.cmd == "sync":
        res = run_sync(full=args.full, offline=False, force_download=args.force_download)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "replay":
        res = run_sync(full=True, offline=True, l2_only=args.l2_only)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "stats":
        print_stats()


if __name__ == "__main__":
    main()
