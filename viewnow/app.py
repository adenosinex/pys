# -*- coding: utf-8 -*-
"""viewnow - personal image browsing site over a B2-hosted ZIP.

Architecture (per the design brief):
  * The image ZIP lives on B2 (bucket viewnow). Files are read ONLINE via
    Range requests; the whole ZIP is never downloaded to the box.
  * Metadata is maintained SEPARATELY in SQLite: one row per image with
    precomputed width/height, is_fav, seen_at, deleted_at, tags. The ZIP
    is the read-only source of pixels; SQLite is the source of state.
  * Indexing reads the ZIP central directory + each image header (for
    width/height) once, then reuses it until the ZIP size changes.
  * Thumbnails are WebP, generated lazily on first request and cached on
    disk (the box is weak; ingest-time bulk thumbnailing would saturate
    it). The gallery uses precomputed aspect ratios for placeholders, so
    layout is stable while thumbnails load.
  * No auth in this project: identity verification lives only in the
    panel platform layer (App Hub rule); loopback access is trusted.
"""

import base64
import hashlib
import io
import json
import os
import sqlite3
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

from flask import Flask, Response, jsonify, request

# ---------------------------------------------------------------- data dir
def _data_dir():
    env = os.environ.get("DATA_DIR")
    if env:
        return Path(env)
    here = Path(__file__).resolve().parent
    link = here / "data"
    if link.is_symlink() or link.is_dir():
        return link
    return here / ".runtime"

DATA_DIR = _data_dir()
DATA_DIR.mkdir(parents=True, exist_ok=True)
CRED_PATH = DATA_DIR / "credentials.json"
DB_PATH = DATA_DIR / "viewnow.db"
THUMB_DIR = DATA_DIR / "thumbs"
THUMB_DIR.mkdir(parents=True, exist_ok=True)
PREVIEW_DIR = DATA_DIR / "previews"
PREVIEW_DIR.mkdir(parents=True, exist_ok=True)

# Variant cache (thumbs + previews) soft budget and warm-up sizes.
CACHE_BUDGET_BYTES = 2 * 1024 ** 3
WARM_NEWEST = 120
WARM_PER_FOLDER = 40
WARM_LOCAL_FIRST = 40  # first-screen head always generated locally on shoc
DEBI_WEIGHT = 0.4  # share of later warm items offered to debi (CPU ratio)
CPU_PROBE_PATH = Path("/var/lib/cpu-probe/cpu_state.json")

CF_B2_HOST = "b2cdn.zin7.de"
# Cloudflare blocks bare Python-urllib requests to b2cdn.zin7.de (403).
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

IMG_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")
THUMB_MAX = 480  # longest edge of a generated thumbnail, px
PREVIEW_MAX = 1440  # longest edge of the lightbox preview, px

# ---------------------------------------------------------------- creds
def _load_creds():
    with open(CRED_PATH, encoding="utf-8") as f:
        return json.load(f)

# ---------------------------------------------------------------- B2 access
_auth = {"api_url": None, "auth_token": None, "download_url": None, "expires": 0}
_auth_lock = threading.Lock()

def _authorize():
    """b2_authorize_account; cache the token (valid ~24h)."""
    with _auth_lock:
        if _auth["auth_token"] and time.time() < _auth["expires"] - 300:
            return _auth
        creds = _load_creds()
        basic = base64.b64encode(
            (creds["key_id"] + ":" + creds["application_key"]).encode()
        ).decode()
        req = urllib.request.Request(
            "https://api.backblazeb2.com/b2api/v2/b2_authorize_account",
            headers={"Authorization": "Basic " + basic},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
        _auth.update(
            api_url=data["apiUrl"],
            auth_token=data["authorizationToken"],
            download_url=data["downloadUrl"],
            expires=time.time() + 23 * 3600,
        )
        return _auth

_dl_token = {"token": None, "expires": 0}

def _download_auth_token(file_name):
    """b2_get_download_authorization for one file prefix (7-day token)."""
    auth = _authorize()
    creds = _load_creds()
    body = json.dumps({
        "bucketId": creds["bucket_id"],
        "fileNamePrefix": file_name,
        "validDurationInSeconds": 7 * 24 * 3600,
    }).encode()
    req = urllib.request.Request(
        auth["api_url"] + "/b2api/v2/b2_get_download_authorization",
        data=body,
        headers={"Authorization": auth["auth_token"],
                 "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)["authorizationToken"]

def _zip_download_url():
    """CF-proxied B2 download URL for the viewnow ZIP (egress free via CF)."""
    creds = _load_creds()
    now = time.time()
    if not _dl_token["token"] or now >= _dl_token["expires"] - 3600:
        _dl_token["token"] = _download_auth_token(creds["zip_name"])
        _dl_token["expires"] = now + 7 * 24 * 3600
    enc = urllib.parse.quote(creds["zip_name"], safe="/")
    return ("https://" + CF_B2_HOST + "/file/" + creds["bucket"] + "/" + enc
            + "?Authorization=" + _dl_token["token"])

def _fetch_range(url, start, end, timeout=60):
    """Fetch bytes [start, end) from a URL (Range request)."""
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Range": "bytes=%d-%d" % (start, end - 1),
    }
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()

def _zip_size():
    """Size of the viewnow ZIP in B2 (from the bucket listing)."""
    creds = _load_creds()
    auth = _authorize()
    body = {"bucketId": creds["bucket_id"], "maxFileCount": 1000}
    req = urllib.request.Request(
        auth["api_url"] + "/b2api/v2/b2_list_file_names",
        data=json.dumps(body).encode(),
        headers={"Authorization": auth["auth_token"],
                 "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        d = json.load(resp)
    for f in d.get("files", []):
        if f["fileName"] == creds["zip_name"]:
            return int(f["contentLength"])
    raise RuntimeError("zip not found in bucket: " + creds["zip_name"])

# ---------------------------------------------------------------- ZIP parsing
def _parse_eocd(tail):
    """Find + parse the End of Central Directory record in the tail bytes."""
    sig = b"PK\x05\x06"
    idx = tail.rfind(sig)
    while idx >= 0:
        if idx + 22 <= len(tail):
            (disk, cd_disk, n_disk, n_total, cd_size, cd_off, c_len) = struct.unpack(
                "<HHHHIIH", tail[idx + 4: idx + 22]
            )
            if idx + 22 + c_len == len(tail):
                return {"count": n_total, "cd_size": cd_size, "cd_off": cd_off}
        idx = tail.rfind(sig, 0, idx)
    raise ValueError("EOCD not found")

def _decode_zip_name(raw, flags):
    """Decode a ZIP filename (UTF-8 flag, else UTF-8 -> GBK -> CP437)."""
    if flags & 0x800:
        return raw.decode("utf-8", "replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gbk")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("cp437")
    except UnicodeDecodeError:
        return raw.decode("utf-8", "replace")

def _parse_central_dir(data):
    """Parse central-directory bytes -> list of entries (dicts)."""
    entries = []
    off = 0
    while off + 46 <= len(data):
        if data[off: off + 4] != b"PK\x01\x02":
            break
        (ver_made, ver_need, flags, method, mtime, mdate, crc, comp, uncomp,
         n_len, x_len, c_len, disk, iattr, eattr, lh_off) = struct.unpack(
            "<HHHHHHIIIHHHHHII", data[off + 4: off + 46]
        )
        raw = data[off + 46: off + 46 + n_len]
        name = _decode_zip_name(raw, flags)
        entries.append({
            "name": name, "method": method, "comp": comp, "uncomp": uncomp,
            "lh_off": lh_off, "crc": crc,
        })
        off += 46 + n_len + x_len + c_len
    return entries

def _data_offset(url, lh_off):
    """Data start offset of a member, from its local header."""
    lh = _fetch_range(url, lh_off, lh_off + 64)
    if lh[:4] != b"PK\x03\x04":
        raise ValueError("bad local header")
    n_len, x_len = struct.unpack("<HH", lh[26:30])
    return lh_off + 30 + n_len + x_len

def _member_bytes(url, offset, comp, method):
    """Fetch + decompress one member's bytes (online, only this member)."""
    raw = _fetch_range(url, offset, offset + comp)
    if method == 0:
        return raw
    if method == 8:
        return zlib.decompress(raw, -15)
    raise ValueError("unsupported zip method %d" % method)

def _member_head(url, offset, comp, method, want=262144):
    """First `want` decompressed bytes of a member (for header parsing).

    Fetches only as much compressed data as needed to produce `want`
    decompressed bytes, so dimension extraction stays cheap.
    """
    if method == 0:
        n = min(comp, want)
        return _fetch_range(url, offset, offset + n)
    if method == 8:
        # fetch compressed data in chunks until we have `want` decompressed
        d = zlib.decompressobj(-15)
        out = b""
        pos = offset
        end = offset + comp
        while pos < end and len(out) < want:
            step = min(65536, end - pos)
            chunk = _fetch_range(url, pos, pos + step)
            pos += step
            out += d.decompress(chunk)
        return out
    raise ValueError("unsupported zip method %d" % method)

def _image_size(head_bytes):
    """(width, height) from image header bytes, or (0, 0) if unknown."""
    try:
        from PIL import Image
        with Image.open(io.BytesIO(head_bytes)) as im:
            w, h = im.size
            return int(w), int(h)
    except Exception:
        return 0, 0

# ---------------------------------------------------------------- SQLite
def _db():
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def _init_db():
    conn = _db()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS images (
                id INTEGER PRIMARY KEY,
                inner_path TEXT NOT NULL UNIQUE,
                folder TEXT NOT NULL DEFAULT '',
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                size INTEGER NOT NULL DEFAULT 0,
                comp_size INTEGER NOT NULL DEFAULT 0,
                data_off INTEGER NOT NULL DEFAULT 0,
                method INTEGER NOT NULL DEFAULT 0,
                crc INTEGER NOT NULL DEFAULT 0,
                is_fav INTEGER NOT NULL DEFAULT 0,
                seen_at TEXT,
                deleted_at TEXT,
                tags TEXT NOT NULL DEFAULT '',
                ingested_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_images_folder ON images(folder);
            CREATE INDEX IF NOT EXISTS idx_images_seen ON images(seen_at);
            CREATE INDEX IF NOT EXISTS idx_images_fav ON images(is_fav);
            CREATE INDEX IF NOT EXISTS idx_images_deleted ON images(deleted_at);
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            """
        )
        # note column (added for the reference-UI drawer); migrate in place
        cols = [r[1] for r in conn.execute("PRAGMA table_info(images)").fetchall()]
        if "note" not in cols:
            conn.execute("ALTER TABLE images ADD COLUMN note TEXT NOT NULL DEFAULT ''")
        conn.commit()
    finally:
        conn.close()

def _meta_get(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None

def _meta_set(conn, key, value):
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )

# ---------------------------------------------------------------- indexer
_index_lock = threading.Lock()
_index_state = {"running": False, "done": 0, "total": 0, "error": None}

def _is_image(name):
    return name.lower().endswith(IMG_EXTS)

def _folder_of(name):
    i = name.rfind("/")
    return name[:i] if i > 0 else ""

def _run_index():
    """(Re)build the metadata index from the B2 ZIP. Runs in a thread."""
    with _index_lock:
        if _index_state["running"]:
            return
        _index_state.update(running=True, done=0, total=0, error=None)
    try:
        _init_db()
        zip_size = _zip_size()
        conn = _db()
        try:
            prev = _meta_get(conn, "zip_size")
            if prev is not None and int(prev) == zip_size:
                cnt = conn.execute("SELECT COUNT(*) AS c FROM images").fetchone()["c"]
                if cnt > 0:
                    _index_state.update(running=False, done=cnt, total=cnt)
                    return
        finally:
            conn.close()

        url = _zip_download_url()
        tail_len = min(65557, zip_size)
        tail = _fetch_range(url, zip_size - tail_len, zip_size)
        eocd = _parse_eocd(tail)
        cd = _fetch_range(url, eocd["cd_off"], eocd["cd_off"] + eocd["cd_size"])
        entries = [e for e in _parse_central_dir(cd) if _is_image(e["name"])]
        entries.sort(key=lambda e: e["name"])
        _index_state["total"] = len(entries)
        # progress lives in the DB so the serving worker (a forked process
        # that does not run the indexer thread) can report it accurately
        conn = _db()
        try:
            _meta_set(conn, "index_total", str(len(entries)))
            _meta_set(conn, "indexing", "1")
            conn.commit()
        finally:
            conn.close()

        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        conn = _db()
        try:
            existing = {
                r["inner_path"]: (r["id"], r["crc"])
                for r in conn.execute("SELECT id, inner_path, crc FROM images").fetchall()
            }
            changed_ids = []
            seen_paths = set()
            for i, e in enumerate(entries):
                try:
                    off = _data_offset(url, e["lh_off"])
                    head = _member_head(url, off, e["comp"], e["method"])
                    w, h = _image_size(head)
                except Exception:
                    off, w, h = 0, 0, 0
                seen_paths.add(e["name"])
                old = existing.get(e["name"])
                if old is not None and old[1] != e["crc"]:
                    changed_ids.append(old[0])
                # upsert: keep user state (fav/seen/deleted/tags) on re-index
                conn.execute(
                    """
                    INSERT INTO images(inner_path, folder, width, height, size,
                                       comp_size, data_off, method, crc, ingested_at)
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(inner_path) DO UPDATE SET
                        folder=excluded.folder, width=excluded.width,
                        height=excluded.height, size=excluded.size,
                        comp_size=excluded.comp_size, data_off=excluded.data_off,
                        method=excluded.method, crc=excluded.crc
                    """,
                    (e["name"], _folder_of(e["name"]), w, h, e["uncomp"],
                     e["comp"], off, e["method"], e["crc"], now),
                )
                _index_state["done"] = i + 1
                if i % 50 == 49:
                    conn.commit()
            # drop rows for images no longer in the ZIP
            rows = conn.execute("SELECT id, inner_path FROM images").fetchall()
            stale_ids = [r["id"] for r in rows if r["inner_path"] not in seen_paths]
            for sid in stale_ids:
                conn.execute("DELETE FROM images WHERE id=?", (sid,))
            _meta_set(conn, "zip_size", str(zip_size))
            _meta_set(conn, "indexed_at", now)
            _meta_set(conn, "indexing", "0")
            conn.commit()
            # cached variants are keyed by id: drop them when content changed
            for vid in changed_ids + stale_ids:
                _unlink_variants(vid)
            _start_warm(force=True)
        finally:
            conn.close()
    except Exception as exc:
        _index_state["error"] = str(exc)[:300]
        try:
            conn = _db()
            try:
                _meta_set(conn, "index_error", str(exc)[:300])
                _meta_set(conn, "indexing", "0")
                conn.commit()
            finally:
                conn.close()
        except Exception:
            pass
    finally:
        _index_state["running"] = False

def _ensure_index():
    """Kick off indexing in the background if the index is missing/stale."""
    _init_db()
    conn = _db()
    try:
        cnt = conn.execute("SELECT COUNT(*) AS c FROM images").fetchone()["c"]
        prev = _meta_get(conn, "zip_size")
    finally:
        conn.close()
    try:
        cur = _zip_size()
    except Exception:
        cur = None
    if cnt == 0 or prev is None or (cur is not None and int(prev) != cur):
        threading.Thread(target=_run_index, daemon=True).start()

# ---------------------------------------------------------------- thumbnails
_thumb_locks = {}
_thumb_locks_guard = threading.Lock()
_variant_sem = threading.Semaphore(2)  # cap concurrent cold decodes on the weak box

def _thumb_lock(image_id):
    with _thumb_locks_guard:
        lk = _thumb_locks.get(image_id)
        if lk is None:
            lk = threading.Lock()
            _thumb_locks[image_id] = lk
        return lk

def _thumb_path(image_id):
    return THUMB_DIR / ("%d.webp" % image_id)

def _preview_path(image_id):
    return PREVIEW_DIR / ("%d.webp" % image_id)

def _unlink_variants(image_id):
    for path in (_thumb_path(image_id), _preview_path(image_id)):
        try:
            path.unlink()
        except OSError:
            pass

def _cache_files():
    out = []
    for kind, folder in (("preview", PREVIEW_DIR), ("thumb", THUMB_DIR)):
        for path in folder.glob("*.webp"):
            try:
                st = path.stat()
            except OSError:
                continue
            out.append((kind, path, st.st_size, st.st_mtime))
    return out

_cache_stats_cache = {"at": 0.0, "data": None}

def _cache_stats():
    now = time.time()
    cached = _cache_stats_cache["data"]
    if cached is not None and now - _cache_stats_cache["at"] < 30:
        return cached
    files = _cache_files()
    data = {
        "thumbs": sum(1 for f in files if f[0] == "thumb"),
        "previews": sum(1 for f in files if f[0] == "preview"),
        "bytes": sum(f[2] for f in files),
        "budget": CACHE_BUDGET_BYTES,
    }
    _cache_stats_cache["at"] = now
    _cache_stats_cache["data"] = data
    return data

def _touch(path):
    try:
        os.utime(path, None)
    except OSError:
        pass

def _evict_cache(keep_id=None):
    files = _cache_files()
    total = sum(f[2] for f in files)
    if total <= CACHE_BUDGET_BYTES:
        return
    target = int(CACHE_BUDGET_BYTES * 0.9)
    keep_name = ("%d.webp" % keep_id) if keep_id is not None else None
    for kind in ("preview", "thumb"):
        cands = sorted((f for f in files if f[0] == kind), key=lambda f: f[3])
        for _, path, size, _ in cands:
            if total <= target:
                return
            if path.name == keep_name:
                continue
            try:
                path.unlink()
                total -= size
            except OSError:
                pass

def _get_image_row(image_id):
    conn = _db()
    try:
        return conn.execute(
            "SELECT * FROM images WHERE id=?", (image_id,)
        ).fetchone()
    finally:
        conn.close()

def _full_image_bytes(row):
    """Decompressed bytes of one image (online Range read from B2)."""
    url = _zip_download_url()
    return _member_bytes(url, row["data_off"], row["comp_size"], row["method"])

def _save_variant(im, path, max_edge, quality):
    variant = im.copy()
    variant.thumbnail((max_edge, max_edge))
    tmp = path.with_suffix(".tmp")
    variant.save(str(tmp), "WEBP", quality=quality)
    os.replace(str(tmp), str(path))

def _ensure_variants(image_id):
    """Generate missing WebP variants (thumb + lightbox preview) in one fetch."""
    thumb = _thumb_path(image_id)
    preview = _preview_path(image_id)
    def ready(path):
        return path.is_file() and path.stat().st_size > 0
    if ready(thumb) and ready(preview):
        return True
    with _thumb_lock(image_id):
        if ready(thumb) and ready(preview):
            return True
        row = _get_image_row(image_id)
        if row is None:
            return False
        with _variant_sem:
            try:
                data = _full_image_bytes(row)
            except Exception:
                data = _full_image_bytes(row)
            from PIL import Image, ImageOps
            with Image.open(io.BytesIO(data)) as im:
                im = ImageOps.exif_transpose(im)
                if im.mode not in ("RGB", "RGBA"):
                    im = im.convert("RGB")
                if not ready(preview):
                    _save_variant(im, preview, PREVIEW_MAX, 82)
                if not ready(thumb):
                    _save_variant(im, thumb, THUMB_MAX, 80)
        _evict_cache(keep_id=image_id)
        return True

_user_active = 0
_user_active_lock = threading.Lock()

def _user_begin():
    global _user_active
    with _user_active_lock:
        _user_active += 1

def _user_end():
    global _user_active
    with _user_active_lock:
        _user_active = max(0, _user_active - 1)

def _user_busy():
    with _user_active_lock:
        return _user_active > 0

def _make_thumb(image_id):
    """Generate (or reuse) the cached WebP thumbnail for one image."""
    _user_begin()
    try:
        if not _ensure_variants(image_id):
            return None
    finally:
        _user_end()
    path = _thumb_path(image_id)
    _touch(path)
    return path

def _make_preview(image_id):
    """Generate (or reuse) the cached WebP lightbox preview for one image."""
    _user_begin()
    try:
        if not _ensure_variants(image_id):
            return None
    finally:
        _user_end()
    path = _preview_path(image_id)
    _touch(path)
    return path

# ---------------------------------------------------------------- warm-up
_warm_guard = threading.Lock()
_warm_running = False

_warm_current_folder = None
_warm_folder_lock = threading.Lock()

def _set_current_folder(folder):
    global _warm_current_folder
    with _warm_folder_lock:
        _warm_current_folder = folder or None

def _thumbgen_config():
    try:
        return json.loads((DATA_DIR / "thumbgen.json").read_text(encoding="utf-8"))
    except Exception:
        return None

_debi_down_until = 0.0
_debi_health_at = 0.0
_debi_health_ok = False

def _debi_available():
    global _debi_health_at, _debi_health_ok
    if time.time() < _debi_down_until:
        return False
    if time.time() - _debi_health_at < 10:
        return _debi_health_ok
    cfg = _thumbgen_config()
    if not cfg:
        _debi_health_ok = False
        _debi_health_at = time.time()
        return False
    try:
        req = urllib.request.Request(cfg["url"] + "/health")
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        _debi_health_ok = bool(data.get("ok")) and not data.get("busy")
    except Exception:
        _debi_health_ok = False
    _debi_health_at = time.time()
    return _debi_health_ok

def _gen_via_debi(image_id):
    cfg = _thumbgen_config()
    if not cfg:
        raise RuntimeError("thumbgen not configured")
    row = _get_image_row(image_id)
    if row is None:
        return False
    data = _full_image_bytes(row)
    req = urllib.request.Request(
        cfg["url"] + "/gen", data=data, method="POST",
        headers={"Authorization": "Bearer " + cfg["token"],
                 "Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if not result.get("ok"):
        raise RuntimeError("thumbgen rejected")
    pairs = ((_thumb_path(image_id), base64.b64decode(result["thumb_b64"])),
             (_preview_path(image_id), base64.b64decode(result["preview_b64"])))
    for path, blob in pairs:
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(blob)
        os.replace(str(tmp), str(path))
    _evict_cache(keep_id=image_id)
    return True

def _variants_ready(image_id):
    def ready(path):
        return path.is_file() and path.stat().st_size > 0
    return ready(_thumb_path(image_id)) and ready(_preview_path(image_id))

def _warm_wait_turn():
    while _warm_paused() or _user_busy():
        time.sleep(0.3)

def _warm_paused():
    """Hard pause conditions for background generation (absolute control)."""
    if (DATA_DIR / "warm_paused").exists():
        return True
    try:
        probe = json.loads(CPU_PROBE_PATH.read_text(encoding="utf-8"))
        if probe.get("alert"):
            return True
        avg10 = float(probe.get("avg10_pct") or 0)
        load1 = float(probe.get("load1") or 0)
        if avg10 >= 80 and load1 > 0.8:
            return True
    except Exception:
        pass
    return os.getloadavg()[0] > 1.5

def _warm_ids():
    conn = _db()
    try:
        ids = []
        seen = set()
        def add(rows):
            for r in rows:
                if r["id"] not in seen:
                    seen.add(r["id"])
                    ids.append(r["id"])
        add(conn.execute(
            "SELECT id FROM images WHERE deleted_at IS NULL ORDER BY id DESC LIMIT ?",
            (WARM_NEWEST,)).fetchall())
        folders = [r["folder"] for r in conn.execute(
            "SELECT DISTINCT folder FROM images WHERE deleted_at IS NULL").fetchall()]
        for folder in folders:
            add(conn.execute(
                "SELECT id FROM images WHERE deleted_at IS NULL AND folder=? "
                "ORDER BY id DESC LIMIT ?", (folder, WARM_PER_FOLDER)).fetchall())
        return ids
    finally:
        conn.close()

def _warm_meta(done=None, total=None, state=None, local=None, debi=None):
    conn = _db()
    try:
        if total is not None:
            _meta_set(conn, "warm_total", str(total))
        if done is not None:
            _meta_set(conn, "warm_done", str(done))
        if state is not None:
            _meta_set(conn, "warm_state", state)
        if local is not None:
            _meta_set(conn, "warm_local", str(local))
        if debi is not None:
            _meta_set(conn, "warm_debi", str(debi))
        _meta_set(conn, "warm_updated", str(int(time.time())))
        conn.commit()
    finally:
        conn.close()

def _run_warm(force=False):
    global _warm_running, _debi_down_until
    with _warm_guard:
        if _warm_running:
            return
        _warm_running = True
    try:
        conn = _db()
        try:
            state = _meta_get(conn, "warm_state")
            updated = _meta_get(conn, "warm_updated")
        finally:
            conn.close()
        if state == "running" and updated and time.time() - int(updated) < 180:
            return
        if state == "done" and not force:
            return
        ids = _warm_ids()
        conn = _db()
        try:
            folders = {r["id"]: r["folder"] for r in conn.execute(
                "SELECT id, folder FROM images WHERE deleted_at IS NULL").fetchall()}
        finally:
            conn.close()
        _warm_meta(done=0, total=len(ids), state="running", local=0, debi=0)
        queue = list(ids)
        queue_lock = threading.Lock()
        finish_lock = threading.Lock()
        counters = {"done": 0, "local": 0, "debi": 0}

        def pop_next():
            with queue_lock:
                if not queue:
                    return None
                with _warm_folder_lock:
                    current = _warm_current_folder
                if current:
                    for idx, image_id in enumerate(queue):
                        if folders.get(image_id) == current:
                            return queue.pop(idx)
                return queue.pop(0)

        def finish(via):
            with finish_lock:
                counters["done"] += 1
                counters[via] += 1
                if counters["done"] % 10 == 0:
                    _warm_meta(done=counters["done"], state="running",
                               local=counters["local"], debi=counters["debi"])

        def do_local(image_id):
            started = time.time()
            try:
                _ensure_variants(image_id)
            except Exception:
                pass
            time.sleep(max(0.3, time.time() - started))

        def do_debi(image_id):
            global _debi_down_until
            started = time.time()
            try:
                if not _debi_available():
                    raise RuntimeError("debi unavailable")
                _gen_via_debi(image_id)
                time.sleep(max(0.3, time.time() - started))
                return True
            except Exception:
                _debi_down_until = time.time() + 120
                return False

        # Phase A: the first-screen head is always generated locally.
        head = 0
        while head < WARM_LOCAL_FIRST:
            _warm_wait_turn()
            image_id = pop_next()
            if image_id is None:
                break
            head += 1
            if not _variants_ready(image_id):
                do_local(image_id)
            finish("local")

        # Phase B: weighted-random dispatch to local and debi workers.
        import random
        rng = random.Random(20261125)
        cond = threading.Condition()
        local_items = []
        debi_items = []
        stopped = {"flag": False}

        def worker(items, via):
            while True:
                with cond:
                    while not items and not stopped["flag"]:
                        cond.wait(timeout=1)
                    if stopped["flag"] and not items:
                        return
                    image_id = items.pop(0)
                    cond.notify_all()
                _warm_wait_turn()
                if _variants_ready(image_id):
                    finish(via)
                elif via == "debi" and do_debi(image_id):
                    finish("debi")
                else:
                    do_local(image_id)
                    finish("local")

        threads = [threading.Thread(target=worker, args=(local_items, "local"), daemon=True),
                   threading.Thread(target=worker, args=(debi_items, "debi"), daemon=True)]
        for thread in threads:
            thread.start()
        while True:
            with cond:
                pending = len(local_items) + len(debi_items)
            with queue_lock:
                remaining = len(queue)
            if remaining == 0 and pending == 0:
                break
            if remaining > 0 and pending < 3:
                _warm_wait_turn()
                image_id = pop_next()
                if image_id is None:
                    continue
                to_debi = rng.random() < DEBI_WEIGHT and _debi_available()
                with cond:
                    (debi_items if to_debi else local_items).append(image_id)
                    cond.notify_all()
            else:
                time.sleep(0.2)
        with cond:
            stopped["flag"] = True
            cond.notify_all()
        for thread in threads:
            thread.join(timeout=30)
        _warm_meta(done=counters["done"], state="done",
                   local=counters["local"], debi=counters["debi"])
    except Exception:
        try:
            _warm_meta(state="error")
        except Exception:
            pass
    finally:
        with _warm_guard:
            _warm_running = False

def _start_warm(force=False):
    threading.Thread(target=_run_warm, args=(force,), daemon=True).start()

_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
    ".avif": "image/avif",
}

def _mime_of(name):
    lower = name.lower()
    for ext, mime in _MIME.items():
        if lower.endswith(ext):
            return mime
    return "application/octet-stream"

# ---------------------------------------------------------------- Flask app
app = Flask(__name__)

_PAGE_PATH = Path(__file__).resolve().parent / "page.html"

def _load_page():
    try:
        return _PAGE_PATH.read_text(encoding="utf-8")
    except OSError:
        return "<h1>viewnow</h1><p>page.html missing</p>"

PAGE = _load_page()

def _tags_list(raw):
    return [t.strip() for t in (raw or "").split(",") if t.strip()]

def _row_to_item(r):
    return {
        "id": r["id"],
        "path": r["inner_path"],
        "filename": r["inner_path"].rsplit("/", 1)[-1],
        "folder": r["folder"],
        "width": r["width"],
        "height": r["height"],
        "file_size": r["size"],
        "is_fav": bool(r["is_fav"]),
        "seen_at": r["seen_at"],
        "deleted_at": r["deleted_at"],
        "tags": _tags_list(r["tags"]),
        "note": r["note"] if "note" in r.keys() else "",
    }

@app.route("/api/session")
def api_session():
    return jsonify({"authenticated": True})

@app.route("/api/stats")
def api_stats():
    _ensure_index()
    _start_warm()
    conn = _db()
    try:
        def one(sql):
            return conn.execute(sql).fetchone()["c"]
        total = one("SELECT COUNT(*) AS c FROM images WHERE deleted_at IS NULL")
        unseen = one("SELECT COUNT(*) AS c FROM images WHERE deleted_at IS NULL AND seen_at IS NULL")
        fav = one("SELECT COUNT(*) AS c FROM images WHERE deleted_at IS NULL AND is_fav=1")
        trash = one("SELECT COUNT(*) AS c FROM images WHERE deleted_at IS NOT NULL")
        folders = [{"folder": r["folder"], "count": r["c"]} for r in conn.execute(
            "SELECT folder, COUNT(*) AS c FROM images WHERE deleted_at IS NULL "
            "GROUP BY folder ORDER BY folder"
        ).fetchall()]
        tag_counts = {}
        for r in conn.execute(
            "SELECT tags FROM images WHERE deleted_at IS NULL AND tags<>''"
        ).fetchall():
            for t in _tags_list(r["tags"]):
                tag_counts[t] = tag_counts.get(t, 0) + 1
        tags = [{"name": k, "count": v} for k, v in sorted(tag_counts.items())]
        # progress from the DB (the indexer runs in another process)
        idx_total = _meta_get(conn, "index_total")
        indexing = _meta_get(conn, "indexing") == "1"
        index_error = _meta_get(conn, "index_error")
        warm_total = _meta_get(conn, "warm_total")
        warm_done = _meta_get(conn, "warm_done")
        warm_state = _meta_get(conn, "warm_state")
        warm_local = _meta_get(conn, "warm_local")
        warm_debi = _meta_get(conn, "warm_debi")
    finally:
        conn.close()
    return jsonify({
        "ok": True, "total": total, "unseen": unseen, "favorites": fav,
        "trash": trash, "folders": folders, "tags": tags,
        "indexing": indexing,
        "index_done": total,
        "index_total": int(idx_total) if idx_total else total,
        "index_error": index_error,
        "cache": _cache_stats(),
        "warm": {
            "total": int(warm_total) if warm_total else 0,
            "done": int(warm_done) if warm_done else 0,
            "state": warm_state or "idle",
            "local": int(warm_local) if warm_local else 0,
            "debi": int(warm_debi) if warm_debi else 0,
        },
    })

@app.route("/api/images")
def api_images():
    _ensure_index()
    flt = request.args.get("filter", "all")
    if flt == "favorites":
        flt = "fav"
    tag = (request.args.get("tag") or "").strip()
    q = (request.args.get("q") or "").strip()
    folder = request.args.get("folder")
    _set_current_folder(folder)
    sort = request.args.get("sort", "newest")
    try:
        seed = int(request.args.get("seed", "1") or "1")
    except ValueError:
        seed = 1
    try:
        offset = max(0, int(request.args.get("offset", "0")))
        limit = min(500, max(1, int(request.args.get("limit", "200"))))
    except ValueError:
        offset, limit = 0, 200

    where = []
    params = []
    if flt == "trash":
        where.append("deleted_at IS NOT NULL")
    else:
        where.append("deleted_at IS NULL")
        if flt == "unseen":
            where.append("seen_at IS NULL")
        elif flt == "fav":
            where.append("is_fav=1")
    if folder is not None and folder != "":
        where.append("folder=?")
        params.append(folder)
    if tag:
        where.append("(',' || REPLACE(tags, ' ', '') || ',') LIKE ?")
        params.append("%," + tag.replace(" ", "") + ",%")
    if q:
        where.append("(inner_path LIKE ? OR tags LIKE ? OR note LIKE ?)")
        like = "%" + q + "%"
        params.extend([like, like, like])
    clause = " WHERE " + " AND ".join(where) if where else ""

    if sort == "random":
        # deterministic per-seed shuffle so pagination stays stable
        order = " ORDER BY ((id * 2654435761 + ?) % 4294967296), id"
        order_params = [seed % 1000003]
    elif sort in ("largest", "resolution"):
        order = " ORDER BY (width*height) DESC, id"
        order_params = []
    elif sort == "oldest":
        order = " ORDER BY id ASC"
        order_params = []
    elif sort == "name":
        order = " ORDER BY inner_path"
        order_params = []
    else:  # newest
        order = " ORDER BY id DESC"
        order_params = []

    conn = _db()
    try:
        total = conn.execute(
            "SELECT COUNT(*) AS c FROM images" + clause, params
        ).fetchone()["c"]
        rows = conn.execute(
            "SELECT * FROM images" + clause + order + " LIMIT ? OFFSET ?",
            params + order_params + [limit, offset],
        ).fetchall()
    finally:
        conn.close()
    return jsonify({
        "ok": True, "total": total, "offset": offset,
        "has_more": offset + len(rows) < total,
        "items": [_row_to_item(r) for r in rows],
    })

def _ids_from_body():
    body = request.get_json(silent=True) or {}
    ids = body.get("ids")
    if isinstance(ids, list):
        out = []
        for v in ids:
            try:
                out.append(int(v))
            except (TypeError, ValueError):
                pass
        return out
    if body.get("id") is not None:
        try:
            return [int(body["id"])]
        except (TypeError, ValueError):
            return []
    return []

def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

@app.route("/api/seen", methods=["POST"])
def api_seen():
    ids = _ids_from_body()
    if not ids:
        return jsonify({"ok": True, "updated": 0})
    conn = _db()
    try:
        marks = ",".join("?" * len(ids))
        cur = conn.execute(
            "UPDATE images SET seen_at=? WHERE id IN (%s) AND seen_at IS NULL" % marks,
            [_now_iso()] + ids,
        )
        conn.commit()
        return jsonify({"ok": True, "updated": cur.rowcount})
    finally:
        conn.close()

@app.route("/api/fav", methods=["POST"])
def api_fav():
    body = request.get_json(silent=True) or {}
    ids = _ids_from_body()
    if not ids:
        return jsonify({"ok": False, "error": "no ids"}), 400
    conn = _db()
    try:
        marks = ",".join("?" * len(ids))
        if "value" in body:
            val = 1 if body["value"] else 0
            cur = conn.execute(
                "UPDATE images SET is_fav=? WHERE id IN (%s)" % marks, [val] + ids
            )
        else:
            cur = conn.execute(
                "UPDATE images SET is_fav=1-is_fav WHERE id IN (%s)" % marks, ids
            )
        conn.commit()
        return jsonify({"ok": True, "updated": cur.rowcount})
    finally:
        conn.close()

@app.route("/api/delete", methods=["POST"])
def api_delete():
    ids = _ids_from_body()
    if not ids:
        return jsonify({"ok": False, "error": "no ids"}), 400
    conn = _db()
    try:
        marks = ",".join("?" * len(ids))
        cur = conn.execute(
            "UPDATE images SET deleted_at=? WHERE id IN (%s) AND deleted_at IS NULL" % marks,
            [_now_iso()] + ids,
        )
        conn.commit()
        return jsonify({"ok": True, "updated": cur.rowcount})
    finally:
        conn.close()

@app.route("/api/restore", methods=["POST"])
def api_restore():
    ids = _ids_from_body()
    if not ids:
        return jsonify({"ok": False, "error": "no ids"}), 400
    conn = _db()
    try:
        marks = ",".join("?" * len(ids))
        cur = conn.execute(
            "UPDATE images SET deleted_at=NULL WHERE id IN (%s)" % marks, ids
        )
        conn.commit()
        return jsonify({"ok": True, "updated": cur.rowcount})
    finally:
        conn.close()

@app.route("/api/purge", methods=["POST"])
def api_purge():
    """Permanently remove trashed images from the index.

    The ZIP on B2 is a read-only source (synced from OneDrive), so purge
    removes the metadata row and cached thumbnail; the image disappears
    from the site for good. The ZIP itself is managed via OneDrive.
    """
    ids = _ids_from_body()
    if not ids:
        return jsonify({"ok": False, "error": "no ids"}), 400
    conn = _db()
    try:
        marks = ",".join("?" * len(ids))
        cur = conn.execute(
            "DELETE FROM images WHERE id IN (%s) AND deleted_at IS NOT NULL" % marks,
            ids,
        )
        conn.commit()
        removed = cur.rowcount
    finally:
        conn.close()
    for i in ids:
        _unlink_variants(i)
    return jsonify({"ok": True, "updated": removed})

@app.route("/api/tags", methods=["POST"])
def api_tags():
    body = request.get_json(silent=True) or {}
    ids = _ids_from_body()
    if not ids:
        return jsonify({"ok": False, "error": "no ids"}), 400
    add = [str(t).strip() for t in (body.get("add") or []) if str(t).strip()]
    remove = [str(t).strip() for t in (body.get("remove") or []) if str(t).strip()]
    conn = _db()
    try:
        updated = 0
        for i in ids:
            row = conn.execute("SELECT tags FROM images WHERE id=?", (i,)).fetchone()
            if row is None:
                continue
            cur = _tags_list(row["tags"])
            if "tags" in body and not add and not remove:
                cur = _tags_list(str(body.get("tags", "")))
            else:
                for t in add:
                    if t not in cur:
                        cur.append(t)
                cur = [t for t in cur if t not in remove]
            conn.execute("UPDATE images SET tags=? WHERE id=?", (",".join(cur), i))
            updated += 1
        conn.commit()
        item = None
        if len(ids) == 1:
            r = conn.execute("SELECT * FROM images WHERE id=?", (ids[0],)).fetchone()
            item = _row_to_item(r) if r else None
        return jsonify({"ok": True, "updated": updated, "item": item})
    finally:
        conn.close()

@app.route("/api/unseen", methods=["POST"])
def api_unseen():
    ids = _ids_from_body()
    if not ids:
        return jsonify({"ok": True, "updated": 0})
    conn = _db()
    try:
        marks = ",".join("?" * len(ids))
        cur = conn.execute(
            "UPDATE images SET seen_at=NULL WHERE id IN (%s)" % marks, ids
        )
        conn.commit()
        return jsonify({"ok": True, "updated": cur.rowcount})
    finally:
        conn.close()

@app.route("/api/note", methods=["POST"])
def api_note():
    body = request.get_json(silent=True) or {}
    ids = _ids_from_body()
    if not ids:
        return jsonify({"ok": False, "error": "no ids"}), 400
    note = str(body.get("note", ""))
    conn = _db()
    try:
        marks = ",".join("?" * len(ids))
        cur = conn.execute(
            "UPDATE images SET note=? WHERE id IN (%s)" % marks, [note] + ids
        )
        conn.commit()
        item = None
        if len(ids) == 1:
            r = conn.execute("SELECT * FROM images WHERE id=?", (ids[0],)).fetchone()
            item = _row_to_item(r) if r else None
        return jsonify({"ok": True, "updated": cur.rowcount, "item": item})
    finally:
        conn.close()

@app.route("/api/batch", methods=["POST"])
def api_batch():
    body = request.get_json(silent=True) or {}
    ids = _ids_from_body()
    action = str(body.get("action", ""))
    if not ids:
        return jsonify({"ok": False, "error": "no ids"}), 400
    conn = _db()
    try:
        marks = ",".join("?" * len(ids))
        if action == "favorite":
            cur = conn.execute("UPDATE images SET is_fav=1 WHERE id IN (%s)" % marks, ids)
        elif action == "seen":
            cur = conn.execute("UPDATE images SET seen_at=? WHERE id IN (%s)" % marks, [_now_iso()] + ids)
        elif action == "unseen":
            cur = conn.execute("UPDATE images SET seen_at=NULL WHERE id IN (%s)" % marks, ids)
        elif action == "delete":
            cur = conn.execute("UPDATE images SET deleted_at=? WHERE id IN (%s) AND deleted_at IS NULL" % marks, [_now_iso()] + ids)
        elif action == "restore":
            cur = conn.execute("UPDATE images SET deleted_at=NULL WHERE id IN (%s)" % marks, ids)
        elif action == "add_tag":
            tag = str(body.get("tag", "")).strip()
            if not tag:
                return jsonify({"ok": False, "error": "no tag"}), 400
            updated = 0
            for i in ids:
                row = conn.execute("SELECT tags FROM images WHERE id=?", (i,)).fetchone()
                if row is None:
                    continue
                cur_tags = _tags_list(row["tags"])
                if tag not in cur_tags:
                    cur_tags.append(tag)
                conn.execute("UPDATE images SET tags=? WHERE id=?", (",".join(cur_tags), i))
                updated += 1
            conn.commit()
            return jsonify({"ok": True, "updated": updated})
        else:
            return jsonify({"ok": False, "error": "bad action"}), 400
        conn.commit()
        return jsonify({"ok": True, "updated": cur.rowcount})
    finally:
        conn.close()

@app.route("/api/trash/empty", methods=["POST"])
def api_trash_empty():
    """Purge all trashed metadata rows (the B2 ZIP itself is read-only)."""
    conn = _db()
    try:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM images WHERE deleted_at IS NOT NULL"
        ).fetchall()]
        cur = conn.execute("DELETE FROM images WHERE deleted_at IS NOT NULL")
        conn.commit()
        removed = cur.rowcount
    finally:
        conn.close()
    for i in ids:
        _unlink_variants(i)
    return jsonify({"ok": True, "removed_records": removed})

@app.route("/api/reindex", methods=["POST"])
def api_reindex():
    """Re-check the B2 ZIP; re-index only if its size changed."""
    threading.Thread(target=_run_index, daemon=True).start()
    return jsonify({"ok": True})

@app.route("/thumb/<int:image_id>")
def thumb(image_id):
    try:
        path = _make_thumb(image_id)
    except Exception:
        return Response(status=502)
    if path is None:
        return Response(status=404)
    data = path.read_bytes()
    return Response(data, mimetype="image/webp", headers={
        "Content-Length": str(len(data)),
        "Cache-Control": "public, max-age=604800",
    })

@app.route("/preview/<int:image_id>")
def preview(image_id):
    try:
        path = _make_preview(image_id)
    except Exception:
        return Response(status=502)
    if path is None:
        return Response(status=404)
    data = path.read_bytes()
    return Response(data, mimetype="image/webp", headers={
        "Content-Length": str(len(data)),
        "Cache-Control": "public, max-age=604800",
    })

@app.route("/img/<int:image_id>")
def img(image_id):
    row = _get_image_row(image_id)
    if row is None:
        return Response(status=404)
    try:
        data = _full_image_bytes(row)
    except Exception:
        return Response(status=502)
    return Response(data, mimetype=_mime_of(row["inner_path"]), headers={
        "Content-Length": str(len(data)),
        "Cache-Control": "public, max-age=86400",
    })

@app.route("/")
def index():
    return Response(PAGE, mimetype="text/html; charset=utf-8")

# The panel launcher imports this module (not as __main__), so startup work
# must run at import time. DB init is cheap; indexing runs in a thread and
# is also re-checked lazily by /api/stats and /api/images.
try:
    _init_db()
    _ensure_index()
except Exception:
    pass

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=18098)
