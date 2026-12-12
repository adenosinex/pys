"""Incremental API fetcher for esp-home minute-level parquet data."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

import requests

from .db import get_sync_value, set_sync_value


def _resolve_source(cfg: dict[str, Any]) -> tuple[str, str, int, str]:
    src = cfg["source"]
    base_url = os.environ.get("ESP_HOME_BASE_URL", src["base_url"]).rstrip("/")
    token = os.environ.get("ESP_HOME_TOKEN", src.get("token", ""))
    timeout = int(src.get("timeout_sec", 60))
    ua = src.get("user_agent", "esp-behavior-sync/1.0")
    return base_url, token, timeout, ua


def fetch_remote_meta(cfg: dict[str, Any]) -> dict[str, Any]:
    base_url, token, timeout, ua = _resolve_source(cfg)
    endpoint = cfg["source"].get("meta_endpoint", "api/data/meta").lstrip("/")
    url = f"{base_url}/{endpoint}"
    params = {"token": token} if token else {}
    resp = requests.get(url, params=params, headers={"User-Agent": ua}, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def sync_parquet(
    cfg: dict[str, Any],
    conn: sqlite3.Connection,
    project_root: Path,
    force_download: bool = False,
) -> dict[str, Any]:
    """
    Check remote metadata and download esp_clean_full.parquet if updated (or missing locally).
    Uses ETag / Last-Modified + atomic rename so local cache is never half-written.
    """
    base_url, token, timeout, ua = _resolve_source(cfg)
    cache_path = project_root / cfg["storage"]["cache_parquet"]
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    meta = fetch_remote_meta(cfg)
    remote_hourly_to = meta.get("tables", {}).get("hourly", {}).get("to", "")
    remote_daily_to = meta.get("tables", {}).get("daily", {}).get("to", "")
    prev_hourly_to = get_sync_value(conn, "remote_hourly_to")

    if (
        not force_download
        and cache_path.exists()
        and remote_hourly_to
        and remote_hourly_to == prev_hourly_to
    ):
        return {
            "downloaded": False,
            "reason": "up_to_date",
            "cache_path": str(cache_path),
            "remote_daily_to": remote_daily_to,
            "remote_hourly_to": remote_hourly_to,
        }

    endpoint = cfg["source"].get("parquet_endpoint", "api/data/files/esp_clean_full.parquet").lstrip("/")
    url = f"{base_url}/{endpoint}"
    params = {"token": token} if token else {}
    headers = {"User-Agent": ua}

    if not force_download and cache_path.exists():
        etag = get_sync_value(conn, "parquet_etag")
        last_mod = get_sync_value(conn, "parquet_last_modified")
        if etag:
            headers["If-None-Match"] = etag
        if last_mod:
            headers["If-Modified-Since"] = last_mod

    with requests.get(url, params=params, headers=headers, timeout=timeout, stream=True) as resp:
        if resp.status_code == 304 and cache_path.exists():
            set_sync_value(conn, "remote_hourly_to", remote_hourly_to)
            set_sync_value(conn, "remote_daily_to", remote_daily_to)
            conn.commit()
            return {
                "downloaded": False,
                "reason": "http_304_not_modified",
                "cache_path": str(cache_path),
                "remote_daily_to": remote_daily_to,
                "remote_hourly_to": remote_hourly_to,
            }
        resp.raise_for_status()
        tmp_path = cache_path.with_suffix(".parquet.tmp")
        total_bytes = 0
        with open(tmp_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 256):
                if chunk:
                    f.write(chunk)
                    total_bytes += len(chunk)
        os.replace(tmp_path, cache_path)

        if resp.headers.get("ETag"):
            set_sync_value(conn, "parquet_etag", resp.headers["ETag"])
        if resp.headers.get("Last-Modified"):
            set_sync_value(conn, "parquet_last_modified", resp.headers["Last-Modified"])
        set_sync_value(conn, "remote_hourly_to", remote_hourly_to)
        set_sync_value(conn, "remote_daily_to", remote_daily_to)
        conn.commit()

    return {
        "downloaded": True,
        "bytes": total_bytes,
        "cache_path": str(cache_path),
        "remote_daily_to": remote_daily_to,
        "remote_hourly_to": remote_hourly_to,
    }
