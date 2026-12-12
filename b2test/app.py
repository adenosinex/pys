"""b2test — B2 video playback test site (smart/adaptive edition).

Four delivery paths for the same video:
  1. direct  (/direct/<file>)  — 302 to B2 native download URL (browser -> B2)
  2. proxy   (/proxy/<file>)   — VPS streams bytes from B2 (browser -> VPS -> B2)
  3. cf+vps  — same as proxy but via a Cloudflare-proxied domain
  4. cf+b2   — Cloudflare CNAME straight to B2 (Bandwidth Alliance)

Smart player (top card):
  - Speed-tests all four paths (1 MB range fetch each) and plays the fastest.
  - Direct-first by default; when B2 egress reaches half of the monthly free
    allowance, CF paths are preferred (they cost no B2 egress).
  - If the playing path buffers repeatedly, it auto-switches to the next
    fastest path, keeping the current playback position.

Egress accounting (server side, usage.json in DATA_DIR):
  - /proxy counts exact bytes streamed; /direct counts one full file size
    per redirect (conservative estimate — the browser may watch less).
  - CF paths cost no B2 egress and are not counted.
  - Allowance defaults to 1500 GB/month (3x 500 GB stored); threshold 50%.

B2 native API only (urllib, no boto3). Credentials live in
DATA_DIR/credentials.json (0600). The application key is never printed.
"""
import base64
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

from flask import Flask, Response, jsonify, redirect, render_template_string, request

DATA_DIR = os.environ.get("DATA_DIR", "/srv/apphub/data/projects/b2test")
CRED_PATH = os.path.join(DATA_DIR, "credentials.json")
USAGE_PATH = os.path.join(DATA_DIR, "usage.json")
VIDEO = "test-video.mp4"
FILE_SIZE = 80151300  # test-video.mp4 bytes; used to estimate direct-path egress
ALLOWANCE_BYTES = 1500 * 1000**3  # 1500 GB/month free egress (3x 500 GB stored)
CF_THRESHOLD = 0.5  # at 50% of allowance, prefer CF paths
CF_VPS_HOST = "b2test.zin7.de"
CF_B2_HOST = "b2cdn.zin7.de"
# Browser User-Agent: Cloudflare blocks bare Python-urllib requests to b2cdn.zin7.de (403).
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"




PLAY_BUCKET = "playnow"
PLAY_BUCKET_ID = "5ee54c59ca1002dda5270410"
PLAY_FILES = [
    "X-Likes/video/2026-02-02/kittyovo133_20260202_2136_18s_播561.4万_评489_2018317603077579051_1.mp4",
    "X-Likes/video/2026-06-13/TianQiPaiDui_20260613_1623_49s_播120.3万_评24_2065711715300561370_1.mp4",
    "X-Likes/video/2026-08-13/kittyovo133_20260813_1958_33s_播71.5万_评58_2087871335418716653_1.mp4",
    "X-Likes/video/2026-09-21/xiaoyizimeihao_20260921_1529_48s_播106.3万_评37_2101936901607526492_1.mp4",
    "X-Likes/video/2026-10-12/aureliogodoy_20261012_1652_18s_播45.9万_评0_2109567787844968593_1.mp4",
    "X-Likes/video/2026-10-16/alpenliebeacrg_20261016_1945_16s_播36.1万_评0_2111060922206994748_1.mp4",
    "X-Likes/video/2026-10-16/alpenliebeacrg_20261016_1945_8s_播17.5万_评0_2111061003094175873_1.mp4",
    "X-Likes/video/2026-10-17/alpenliebeacrg_20261017_1900_10s_播65.4万_评0_2111412011636756969_1.mp4",
    "X-Likes/video/2026-10-27/kittyovo133_20261027_1915_11s_播123.2万_评174_2115039599554941098_1.mp4",
    "X-Likes/video/2026-10-28/FUNM0MENT_20261028_0018_1m06s_播46.4万_评21_2115115834612093014_1.mp4",
]


# ---------------- ZIP-in-bucket support (playnow) ----------------
# A ZIP in the playnow bucket is a folder of videos. The VPS reads the
# video out of the ZIP (Range fetch + decompress) and streams it to the
# user. Metadata is maintained by us, not re-read from the ZIP on every
# request:
#   * per-ZIP metadata JSON (one file per ZIP, in ZIPMETA_DIR) built ONCE
#     from the ZIP central directory; reused until the ZIP size changes.
#   * one catalog JSON (CATALOG_PATH) listing every playable video
#     (loose .mp4 + videos inside ZIPs); rebuilt only when the bucket
#     listing changes, and only new ZIPs get their metadata read then.
#   * decompressed video bytes are cached in memory (LRU, 64 MB cap) so
#     a seek does not re-download + re-decompress.
import hashlib
import struct
import zlib
from collections import OrderedDict

ZIPMETA_DIR = os.path.join(DATA_DIR, "zipmeta")
CATALOG_PATH = os.path.join(DATA_DIR, "play_catalog.json")
ZIP_VIDEO_CACHE_MB = 64
CATALOG_TTL_S = 300

_zip_video_cache = OrderedDict()
_zip_video_cache_bytes = {"n": 0}
_catalog_mem = {"items": None, "hash": None, "built_at": 0}


def _zip_meta_path(zip_path):
    h = hashlib.sha256(zip_path.encode("utf-8")).hexdigest()[:16]
    return os.path.join(ZIPMETA_DIR, h + ".json")


def _fetch_range(url, start, end):
    """Fetch bytes [start, end) from a URL (Range request)."""
    headers = {
        "User-Agent": BROWSER_UA,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Range": f"bytes={start}-{end - 1}",
    }
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def _parse_eocd(tail, zip_size):
    """Find + parse the End of Central Directory record in the tail bytes."""
    sig = b"PK\x05\x06"
    idx = tail.rfind(sig)
    while idx >= 0:
        if idx + 22 <= len(tail):
            (disk, cd_disk, n_disk, n_total, cd_size, cd_off, c_len) = struct.unpack(
                "<HHHHIIH", tail[idx + 4 : idx + 22]
            )
            # the EOCD must end exactly at the end of the file
            if idx + 22 + c_len == len(tail):
                return {"count": n_total, "cd_size": cd_size, "cd_off": cd_off}
        idx = tail.rfind(sig, 0, idx)
    raise ValueError("EOCD not found")


def _decode_zip_name(raw, flags):
    """Decode a ZIP filename. Flag bit 11 set -> UTF-8. Otherwise the name
    is in the creator's local encoding (GBK for Chinese Windows tools);
    try UTF-8 first (some tools write UTF-8 without the flag), then GBK,
    then CP437 (the spec default), then UTF-8 with replacement."""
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
        if data[off : off + 4] != b"PK\x01\x02":
            break
        (ver_made, ver_need, flags, method, mtime, mdate, crc, comp, uncomp,
         n_len, x_len, c_len, disk, iattr, eattr, lh_off) = struct.unpack(
            "<HHHHHHIIIHHHHHII", data[off + 4 : off + 46]
        )
        raw = data[off + 46 : off + 46 + n_len]
        name = _decode_zip_name(raw, flags)
        entries.append({
            "name": name, "method": method, "comp": comp, "uncomp": uncomp,
            "lh_off": lh_off, "crc": crc,
        })
        off += 46 + n_len + x_len + c_len
    return entries


def _zip_metadata(zip_path, zip_size):
    """Per-ZIP metadata (cached on disk). Only reads the ZIP when new/changed."""
    os.makedirs(ZIPMETA_DIR, exist_ok=True)
    meta_path = _zip_meta_path(zip_path)
    try:
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
        if meta.get("zip") == zip_path and (zip_size == 0 or meta.get("zip_size") == zip_size):
            return meta
    except (OSError, ValueError):
        pass
    # Build it once: EOCD -> central directory -> local headers (data offsets).
    url = _cf_download_url(zip_path, PLAY_BUCKET, PLAY_BUCKET_ID)
    tail_len = min(65557, zip_size)
    tail = _fetch_range(url, zip_size - tail_len, zip_size)
    eocd = _parse_eocd(tail, zip_size)
    cd = _fetch_range(url, eocd["cd_off"], eocd["cd_off"] + eocd["cd_size"])
    entries = _parse_central_dir(cd)
    videos = []
    for e in entries:
        if not e["name"].lower().endswith(".mp4"):
            continue
        # local header: 30 fixed bytes, then name + extra; data follows.
        lh = _fetch_range(url, e["lh_off"], e["lh_off"] + 64)
        if lh[:4] != b"PK\x03\x04":
            continue
        n_len, x_len = struct.unpack("<HH", lh[26:30])
        data_off = e["lh_off"] + 30 + n_len + x_len
        videos.append({
            "name": e["name"], "method": e["method"], "comp": e["comp"],
            "uncomp": e["uncomp"], "offset": data_off, "crc": e["crc"],
        })
    videos.sort(key=lambda v: v["name"])
    meta = {"zip": zip_path, "zip_size": zip_size, "files": videos}
    tmp = meta_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    os.replace(tmp, meta_path)
    return meta


def _b2_list_files():
    """List files in the playnow bucket via the B2 API (name + size)."""
    auth = _authorize()
    out = []
    start = None
    while True:
        body = {"bucketId": PLAY_BUCKET_ID, "maxFileCount": 1000}
        if start:
            body["startFileName"] = start
        req = urllib.request.Request(
            f"{auth['api_url']}/b2api/v2/b2_list_file_names",
            data=json.dumps(body).encode(),
            headers={"Authorization": auth["auth_token"], "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            d = json.load(resp)
        for f in d.get("files", []):
            out.append({"name": f["fileName"], "size": f["contentLength"]})
        start = d.get("nextFileName")
        if not start:
            break
    return out


def _catalog_id(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _build_catalog(listing):
    """Build the unified video catalog from a bucket listing."""
    items = []
    loose = [f for f in listing if f["name"].lower().endswith(".mp4")]
    zips = [f for f in listing if f["name"].lower().endswith(".zip")]
    for f in sorted(loose, key=lambda x: x["name"]):
        items.append({
            "id": _catalog_id("file:" + f["name"]),
            "file": f["name"], "zip": None, "inner": None,
            "size": f["size"], "src": "file",
        })
    for z in sorted(zips, key=lambda x: x["name"]):
        try:
            meta = _zip_metadata(z["name"], z["size"])
        except Exception:  # noqa: BLE001 - a bad ZIP just contributes nothing
            continue
        for v in meta["files"]:
            items.append({
                "id": _catalog_id("zip:" + z["name"] + "|" + v["name"]),
                "file": v["name"], "zip": z["name"], "inner": v["name"],
                "size": v["uncomp"], "src": "zip", "zip_size": z["size"],
            })
    return items


def _get_catalog(force=False):
    """Catalog (cached in memory 5 min; rebuilt only when the listing changes)."""
    now = time.time()
    if (not force and _catalog_mem["items"] is not None
            and now - _catalog_mem["built_at"] < CATALOG_TTL_S):
        return _catalog_mem["items"]
    listing = _b2_list_files()
    listing_hash = hashlib.sha256(
        json.dumps(sorted((f["name"], f["size"]) for f in listing)).encode()
    ).hexdigest()
    if not force and _catalog_mem["items"] is not None and _catalog_mem["hash"] == listing_hash:
        _catalog_mem["built_at"] = now
        return _catalog_mem["items"]
    # disk cache: same listing -> reuse, no ZIP metadata re-read at all
    try:
        with open(CATALOG_PATH, encoding="utf-8") as f:
            disk = json.load(f)
        if (not force and disk.get("hash") == listing_hash
                and isinstance(disk.get("items"), list)):
            _catalog_mem.update({"items": disk["items"], "hash": listing_hash, "built_at": now})
            return disk["items"]
    except (OSError, ValueError):
        pass
    items = _build_catalog(listing)
    tmp = CATALOG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"hash": listing_hash, "built_at": now, "items": items}, f, ensure_ascii=False)
    os.replace(tmp, CATALOG_PATH)
    _catalog_mem.update({"items": items, "hash": listing_hash, "built_at": now})
    return items


def _resolve_play_id(play_id):
    """Resolve a play id: numeric fallback (original 10) or catalog hash id."""
    if play_id.isdigit():
        idx = int(play_id)
        if 0 <= idx < len(PLAY_FILES):
            return {"id": play_id, "file": PLAY_FILES[idx], "zip": None,
                    "inner": None, "size": 0, "src": "file"}
    try:
        for it in _get_catalog():
            if it["id"] == play_id:
                return it
    except Exception:  # noqa: BLE001
        pass
    return None


def _get_zip_video_bytes(entry):
    """Decompressed bytes of one video inside a ZIP (LRU-cached, 64 MB cap)."""
    vid = entry["id"]
    if vid in _zip_video_cache:
        _zip_video_cache.move_to_end(vid)
        return _zip_video_cache[vid]
    # read only this ZIP's metadata (cached; rebuilt only if the ZIP changed)
    meta = _zip_metadata(entry["zip"], entry.get("zip_size") or 0)
    target = None
    for v in meta["files"]:
        if v["name"] == entry["inner"]:
            target = v
            break
    if target is None:
        raise ValueError("video not in ZIP metadata")
    url = _cf_download_url(entry["zip"], PLAY_BUCKET, PLAY_BUCKET_ID)
    comp = _fetch_range(url, target["offset"], target["offset"] + target["comp"])
    if target["method"] == 0:
        data = comp
    elif target["method"] == 8:
        data = zlib.decompress(comp, -15)
    else:
        raise ValueError(f"unsupported ZIP method {target['method']}")
    _zip_video_cache[vid] = data
    _zip_video_cache.move_to_end(vid)
    _zip_video_cache_bytes["n"] += len(data)
    while (_zip_video_cache_bytes["n"] > ZIP_VIDEO_CACHE_MB * 1000 * 1000
           and len(_zip_video_cache) > 1):
        _, old = _zip_video_cache.popitem(last=False)
        _zip_video_cache_bytes["n"] -= len(old)
    return data


def _serve_zip_video(entry):
    """Stream a video that lives inside a ZIP (Range-aware, from cache)."""
    try:
        data = _get_zip_video_bytes(entry)
    except Exception as e:  # noqa: BLE001
        return f"zip video failed: {type(e).__name__}\n", 502
    total = len(data)
    range_hdr = request.headers.get("Range")
    if range_hdr:
        m = re.match(r"bytes=(\d*)-(\d*)", range_hdr or "")
        if m:
            start = int(m.group(1)) if m.group(1) else 0
            end = int(m.group(2)) if m.group(2) else total - 1
            end = min(end, total - 1)
            if start > end:
                return Response(status=416, headers={"Content-Range": f"bytes */{total}"})
            body = data[start : end + 1]
            return Response(body, status=206, headers={
                "Content-Type": "video/mp4", "Accept-Ranges": "bytes",
                "Content-Length": str(len(body)),
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Cache-Control": "no-store",
            })
    return Response(data, status=200, headers={
        "Content-Type": "video/mp4", "Accept-Ranges": "bytes",
        "Content-Length": str(total), "Cache-Control": "no-store",
    })


app = Flask(__name__)
_auth = {"api_url": None, "auth_token": None, "download_url": None, "expires": 0}
_usage_lock = threading.Lock()


def _load_creds():
    with open(CRED_PATH) as f:
        return json.load(f)


def _authorize():
    """b2_authorize_account; cache token (valid ~24h)."""
    if _auth["auth_token"] and time.time() < _auth["expires"] - 300:
        return _auth
    creds = _load_creds()
    basic = base64.b64encode(
        f"{creds['key_id']}:{creds['application_key']}".encode()
    ).decode()
    req = urllib.request.Request(
        "https://api.backblazeb2.com/b2api/v2/b2_authorize_account",
        headers={"Authorization": f"Basic {basic}"},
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


def _download_auth_token(file_name, bucket_id=None, valid_seconds=7 * 24 * 3600):
    """b2_get_download_authorization for one file (private bucket)."""
    auth = _authorize()
    creds = _load_creds()
    body = json.dumps(
        {
            "bucketId": bucket_id or creds["bucket_id"],
            "fileNamePrefix": file_name,
            "validDurationInSeconds": valid_seconds,
        }
    ).encode()
    req = urllib.request.Request(
        f"{auth['api_url']}/b2api/v2/b2_get_download_authorization",
        data=body,
        headers={
            "Authorization": auth["auth_token"],
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)["authorizationToken"]


def _b2_download_url(file_name):
    """Native B2 download URL + fresh download-auth token."""
    import urllib.parse

    auth = _authorize()
    token = _download_auth_token(file_name)
    base = auth["download_url"].rstrip("/")
    enc = urllib.parse.quote(file_name, safe="/")
    return f"{base}/file/{_load_creds()['bucket']}/{enc}?Authorization={token}"


def _month_key():
    return time.strftime("%Y-%m")


def _load_usage():
    try:
        with open(USAGE_PATH) as f:
            data = json.load(f)
        if data.get("month") == _month_key():
            return data
    except (OSError, ValueError):
        pass
    return {"month": _month_key(), "proxy_bytes": 0, "direct_count": 0}


def _save_usage(data):
    tmp = USAGE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, USAGE_PATH)


def _add_usage(proxy_bytes=0, direct_count=0):
    with _usage_lock:
        data = _load_usage()
        data["proxy_bytes"] = data.get("proxy_bytes", 0) + proxy_bytes
        data["direct_count"] = data.get("direct_count", 0) + direct_count
        _save_usage(data)


def _egress_status():
    data = _load_usage()
    used = data.get("proxy_bytes", 0) + data.get("direct_count", 0) * FILE_SIZE
    percent = used / ALLOWANCE_BYTES if ALLOWANCE_BYTES else 0
    return {
        "month": data.get("month"),
        "used_bytes": used,
        "used_gb": round(used / 1000**3, 2),
        "allowance_gb": round(ALLOWANCE_BYTES / 1000**3, 1),
        "percent": round(percent * 100, 1),
        "mode": "cf" if percent >= CF_THRESHOLD else "direct",
        "proxy_bytes": data.get("proxy_bytes", 0),
        "direct_count": data.get("direct_count", 0),
    }


@app.route("/")
def index():
    return render_template_string(INDEX_HTML)


@app.route("/direct/<path:file_name>")
def direct(file_name):
    """302 straight to B2 (browser downloads directly from B2)."""
    try:
        url = _b2_download_url(file_name)
    except Exception as e:  # noqa: BLE001 - surface as plain 502
        return f"direct failed: {type(e).__name__}\n", 502
    _add_usage(direct_count=1)
    return redirect(url, code=302)


@app.route("/proxy/<path:file_name>")
def proxy(file_name):
    """VPS fetches from B2 via Cloudflare and streams bytes back (Range-aware)."""
    try:
        creds = _load_creds()
        url = _cf_download_url(file_name, creds["bucket"], creds["bucket_id"])
    except Exception as e:  # noqa: BLE001
        return f"proxy auth failed: {type(e).__name__}\n", 502
    headers = {"Accept": "video/mp4", "User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9", "Accept-Encoding": "identity"}
    range_hdr = request.headers.get("Range")
    if range_hdr:
        headers["Range"] = range_hdr
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=120)
    except urllib.error.HTTPError as e:
        return e.read(), e.code

    sent = {"n": 0}

    def generate():
        try:
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                sent["n"] += len(chunk)
                yield chunk
        finally:
            resp.close()
            if sent["n"]:
                _add_usage(proxy_bytes=sent["n"])

    out_headers = {
        "Content-Type": resp.headers.get("Content-Type", "video/mp4"),
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }
    for h in ("Content-Length", "Content-Range"):
        if resp.headers.get(h):
            out_headers[h] = resp.headers[h]
    return Response(
        generate(), status=resp.status, headers=out_headers, direct_passthrough=True
    )


@app.route("/api/info")
def info():
    creds = _load_creds()
    return {
        "bucket": creds["bucket"],
        "file": VIDEO,
        "paths": {
            "direct": f"/direct/{VIDEO}",
            "proxy": f"/proxy/{VIDEO}",
        },
    }


@app.route("/api/egress")
def egress():
    """Current B2 egress usage vs the monthly free allowance."""
    return jsonify(_egress_status())


@app.route("/api/paths")
def paths():
    """All four playback URLs (fresh CF+B2 token each call)."""
    import socket

    try:
        socket.gethostbyname(CF_B2_HOST)
        cf_b2_ok = True
    except OSError:
        cf_b2_ok = False
    cf_b2_url = ""
    if cf_b2_ok:
        try:
            token = _download_auth_token(VIDEO)
            cf_b2_url = (
                f"https://{CF_B2_HOST}/file/{_load_creds()['bucket']}/{VIDEO}"
                f"?Authorization={token}"
            )
        except Exception:  # noqa: BLE001
            cf_b2_ok = False
    return jsonify(
        {
            "direct": {"label": "直连 302", "url": f"direct/{VIDEO}"},
            "proxy": {"label": "VPS 转发", "url": f"proxy/{VIDEO}"},
            "cf_vps": {
                "label": "CF + VPS",
                "url": f"https://{CF_VPS_HOST}/web/b2test/proxy/{VIDEO}",
            },
            "cf_b2": {"label": "CF + B2", "url": cf_b2_url, "ok": cf_b2_ok},
        }
    )


INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>B2 视频播放测试</title>
<style>
  body { font-family: system-ui, -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif; margin: 0; padding: 16px; background: #f6f7f9; color: #222; }
  h1 { font-size: 20px; margin: 4px 0 2px; }
  .sub { color: #666; font-size: 13px; margin-bottom: 14px; line-height: 1.6; }
  .card { background: #fff; border: 1px solid #e3e5e8; border-radius: 10px; padding: 14px; margin-bottom: 14px; }
  .card h2 { font-size: 16px; margin: 0 0 4px; }
  .card p { font-size: 13px; color: #555; margin: 4px 0 10px; line-height: 1.6; }
  .url { font-size: 12px; color: #888; word-break: break-all; margin: 6px 0; }
  video { width: 100%; max-height: 360px; background: #000; border-radius: 6px; display: block; }
  button { padding: 9px 16px; font-size: 14px; border-radius: 8px; border: 1px solid #ccc; background: #fff; cursor: pointer; margin-right: 8px; margin-top: 8px; }
  button.primary { background: #2471a3; color: #fff; border-color: #2471a3; }
  .status { font-size: 12px; color: #888; margin-top: 8px; min-height: 16px; }
  .tag { display: inline-block; font-size: 11px; padding: 2px 8px; border-radius: 20px; background: #eaf2f8; color: #2471a3; margin-left: 6px; vertical-align: middle; }
  .tag.cf { background: #fef5e7; color: #b7950b; }
  .tag.vps { background: #eafaf1; color: #1e8449; }
  .tag.smart { background: #f4ecf7; color: #7d3c98; }
  .note { font-size: 12px; color: #888; line-height: 1.6; }
  .meter { height: 8px; background: #eee; border-radius: 4px; overflow: hidden; margin: 6px 0; }
  .meter > div { height: 100%; background: #2471a3; }
  .meter.cf > div { background: #b7950b; }
  .speedrow { font-size: 12px; color: #555; line-height: 1.8; }
  .speedrow b { color: #222; }
</style>
</head>
<body>
<h1>B2 视频播放测试</h1>
<div class="sub">同一段 5 分钟 720p 视频（77 MB，带时间码）。上面是智能播放：先给四条链路各测 1 MB 速度，自动选最快的播；播着卡了会自动换下一条快的。默认直连优先；当月 B2 出站流量用到免费额度一半时，默认改走 Cloudflare（不耗 B2 流量）。下面四张卡是手动单路测试。</div>

<div class="card">
  <h2>智能播放 <span class="tag smart">自动选路</span></h2>
  <p id="egress-line">正在读本月流量…</p>
  <div class="meter" id="egress-meter"><div style="width:0%"></div></div>
  <video id="vs" controls preload="none" playsinline></video>
  <div><button class="primary" onclick="smartPlay()">智能播放</button><button onclick="smartRetest()">重新测速</button></div>
  <div class="url" id="us"></div>
  <div class="status" id="ss"></div>
  <div class="speedrow" id="speeds"></div>
</div>

<div class="card">
  <h2>1. 直连 302 <span class="tag">浏览器 → B2</span></h2>
  <p>本站返回 302，浏览器直接从 B2 拉流。不经过 VPS、不经过 Cloudflare。测的是 B2 出口到国内的直连速度。</p>
  <video id="v1" controls preload="none" playsinline></video>
  <div><button class="primary" onclick="playTest('v1', 'direct/test-video.mp4')">播放测试</button><button onclick="reloadFresh('v1', 'direct/test-video.mp4')">重新加载（清缓存）</button></div>
  <div class="url" id="u1"></div>
  <div class="status" id="s1"></div>
</div>

<div class="card">
  <h2>2. VPS 转发 <span class="tag vps">浏览器 → VPS → B2</span></h2>
  <p>VPS 从 B2 取流再转发给你（支持 Range 分段）。测的是 VPS 到国内的带宽。VPS 不走 Cloudflare。</p>
  <video id="v2" controls preload="none" playsinline></video>
  <div><button class="primary" onclick="playTest('v2', 'proxy/test-video.mp4')">播放测试</button><button onclick="reloadFresh('v2', 'proxy/test-video.mp4')">重新加载（清缓存）</button></div>
  <div class="url" id="u2"></div>
  <div class="status" id="s2"></div>
</div>

<div class="card">
  <h2>3. 叠加 CF + VPS 转发 <span class="tag cf">浏览器 → Cloudflare → VPS → B2</span></h2>
  <p>同 2 的 VPS 转发，但前面套一层 Cloudflare。域名 b2test.zin7.de（CF 代理开）。看 CF 边缘到国内是否比 VPS 直连快。</p>
  <video id="v3" controls preload="none" playsinline></video>
  <div><button class="primary" onclick="playTest('v3', 'https://b2test.zin7.de/web/b2test/proxy/test-video.mp4')">播放测试</button><button onclick="reloadFresh('v3', 'https://b2test.zin7.de/web/b2test/proxy/test-video.mp4')">重新加载（清缓存）</button></div>
  <div class="url" id="u3"></div>
  <div class="status" id="s3"></div>
</div>

<div class="card">
  <h2>4. 单独 CF 转发 <span class="tag cf">浏览器 → Cloudflare → B2</span></h2>
  <p>Cloudflare 直接回源 B2（Bandwidth Alliance，B2 侧出站免费）。域名 b2cdn.zin7.de，CNAME 到 B2，不经过 VPS。看 CF 边缘 + B2 直出的效果。</p>
  <video id="v4" controls preload="none" playsinline></video>
  <div><button class="primary" onclick="playTest('v4', window.CF_B2_URL)">播放测试</button><button onclick="reloadFresh('v4', window.CF_B2_URL)">重新加载（清缓存）</button></div>
  <div class="url" id="u4"></div>
  <div class="status" id="s4"></div>
</div>

<div class="note">第 4 路的地址里带一个 B2 下载授权 token（7 天有效），页面加载时从本站 /api/cf-b2-url 取一次；token 只在浏览器地址栏里出现，不进缓存键。测试时建议每条路都拖一下进度条，看 seek 是否立刻有画面；卡住的话看下方状态行的时间。</div>

<script>
function pageToken() {
  const m = window.location.search.match(/[?&]token=([^&]+)/);
  return m ? m[1] : '';
}
function bust(url) {
  const sep = url.indexOf('?') >= 0 ? '&' : '?';
  let out = url + sep + '_t=' + Date.now();
  const tok = pageToken();
  if (tok && url.indexOf('b2cdn.zin7.de') < 0) out += '&token=' + encodeURIComponent(tok);
  return out;
}
function playTest(vid, base) {
  if (!base) { document.getElementById('s' + vid.slice(1)).textContent = '地址还没准备好，稍后再试。'; return; }
  const v = document.getElementById(vid);
  const url = bust(base);
  v.src = url;
  document.getElementById('u' + vid.slice(1)).textContent = url;
  document.getElementById('s' + vid.slice(1)).textContent = '已发请求 ' + new Date().toLocaleTimeString() + '，等首帧…';
  v.play().catch(function (e) { document.getElementById('s' + vid.slice(1)).textContent = '播放失败：' + e.message; });
  v.oncanplay = function () { document.getElementById('s' + vid.slice(1)).textContent = '可播，首帧 ' + new Date().toLocaleTimeString(); };
  v.onwaiting = function () { document.getElementById('s' + vid.slice(1)).textContent = '缓冲中 ' + new Date().toLocaleTimeString(); };
  v.onplaying = function () { document.getElementById('s' + vid.slice(1)).textContent = '播放中 ' + new Date().toLocaleTimeString(); };
  v.onerror = function () { document.getElementById('s' + vid.slice(1)).textContent = '视频出错（可能是链路不通或 token 过期）。'; };
}
function reloadFresh(vid, base) { playTest(vid, base); }
fetch('api/cf-b2-url').then(function (r) { return r.json(); }).then(function (d) {
  window.CF_B2_URL = d.url || '';
  if (!d.url) document.getElementById('u4').textContent = 'CF+B2 地址暂未配置：' + (d.error || '');
}).catch(function () { document.getElementById('u4').textContent = 'CF+B2 地址获取失败。'; });

// ---- 智能播放：测速 + 流量策略 + 卡顿自动换路 ----
var smart = { order: [], idx: 0, mode: 'direct', waits: [], switching: false };

function loadEgress() {
  return fetch('api/egress').then(function (r) { return r.json(); }).then(function (d) {
    smart.mode = d.mode;
    var line = '本月 B2 出站：' + d.used_gb + ' GB / 免费额度 ' + d.allowance_gb + ' GB（' + d.percent + '%）';
    line += d.mode === 'cf' ? ' —— 已过半，默认走 Cloudflare（不耗 B2 流量）。' : ' —— 未过半，直连优先。';
    document.getElementById('egress-line').textContent = line;
    var m = document.getElementById('egress-meter');
    m.className = 'meter' + (d.mode === 'cf' ? ' cf' : '');
    m.firstElementChild.style.width = Math.min(100, d.percent) + '%';
    return d;
  }).catch(function () {
    document.getElementById('egress-line').textContent = '流量数据读不到，先按直连优先测速。';
    return { mode: 'direct' };
  });
}
function probeSpeed(entry) {
  // 用 <video> 测首帧时间：fetch() 跨域读不到直连/CF 路的字节（CORS），
  // 但 <video> 播放不受 CORS 限制；首帧越快，起播体验越好。
  return new Promise(function (resolve) {
    var v = document.createElement('video');
    v.preload = 'auto'; v.muted = true; v.playsInline = true;
    var t0 = performance.now();
    var done = false;
    var timer = setTimeout(function () {
      if (done) return; done = true; stop();
      resolve({ key: entry.key, label: entry.label, url: entry.url, ms: -1, ok: false, err: 'timeout' });
    }, 40000);
    function stop() { clearTimeout(timer); v.removeAttribute('src'); try { v.load(); } catch (e) {} }
    v.addEventListener('loadeddata', function () {
      if (done) return; done = true;
      var ms = performance.now() - t0; stop();
      resolve({ key: entry.key, label: entry.label, url: entry.url, ms: ms, ok: true });
    });
    v.addEventListener('error', function () {
      if (done) return; done = true; stop();
      resolve({ key: entry.key, label: entry.label, url: entry.url, ms: -1, ok: false, err: 'load error' });
    });
    v.src = bust(entry.url);
  });
}
function orderPaths(results, mode) {
  var ok = results.filter(function (r) { return r.ok; }).sort(function (a, b) { return a.ms - b.ms; });
  var bad = results.filter(function (r) { return !r.ok; });
  var cfKeys = ['cf_vps', 'cf_b2'];
  if (mode === 'cf') {
    // 流量过半：CF 路优先（不耗 B2 流量），CF 内部再按实测速度排
    var cf = ok.filter(function (r) { return cfKeys.indexOf(r.key) >= 0; });
    var direct = ok.filter(function (r) { return cfKeys.indexOf(r.key) < 0; });
    return cf.concat(direct).concat(bad);
  }
  return ok.concat(bad);
}
function fmtSpeed(r) { if (r.ok) return '首帧 ' + (r.ms / 1000).toFixed(1) + ' 秒'; return r.err === 'timeout' ? '超时（40秒未出首帧）' : '失败'; }
function playSmartAt(i) {
  var v = document.getElementById('vs');
  var entry = smart.order[i];
  if (!entry) { document.getElementById('ss').textContent = '四条路都测速失败，稍后再试。'; return; }
  smart.idx = i;
  var t = 0;
  try { t = v.currentTime || 0; } catch (e) {}
  var url = bust(entry.url);
  v.src = url;
  document.getElementById('us').textContent = entry.label + ' · ' + url;
  document.getElementById('ss').textContent = '正在用「' + entry.label + '」播放（' + fmtSpeed(entry) + '）…';
  var onMeta = function () {
    try { if (t > 1 && t < v.duration - 2) v.currentTime = t; } catch (e) {}
    v.removeEventListener('loadedmetadata', onMeta);
  };
  v.addEventListener('loadedmetadata', onMeta);
  v.play().catch(function (e) { document.getElementById('ss').textContent = '播放失败：' + e.message; });
}
function smartPlay() {
  var ss = document.getElementById('ss');
  ss.textContent = '正在给四条链路测首帧速度…';
  document.getElementById('speeds').textContent = '';
  Promise.all([loadEgress(), fetch('api/paths').then(function (r) { return r.json(); })]).then(function (pair) {
    var egress = pair[0], paths = pair[1];
    var list = [
      { key: 'direct', label: paths.direct.label, url: paths.direct.url },
      { key: 'proxy', label: paths.proxy.label, url: paths.proxy.url },
      { key: 'cf_vps', label: paths.cf_vps.label, url: paths.cf_vps.url },
      { key: 'cf_b2', label: paths.cf_b2.label, url: paths.cf_b2.url }
    ].filter(function (e) { return !!e.url; });
    return Promise.all(list.map(probeSpeed)).then(function (results) {
      smart.order = orderPaths(results, egress.mode);
      document.getElementById('speeds').innerHTML = '测速结果：' + smart.order.map(function (r) {
        return '<b>' + r.label + '</b> ' + fmtSpeed(r);
      }).join('　·　');
      var why = egress.mode === 'cf' ? '（流量已过半，CF 路优先）' : '（直连优先，按实测速度排）';
      document.getElementById('ss').textContent = '测速完成' + why + '，正在用最快的播。';
      smart.waits = [];
      playSmartAt(0);
    });
  }).catch(function (e) {
    ss.textContent = '测速失败：' + (e && e.message || e) + '，请重试。';
  });
}
function smartRetest() { smartPlay(); }
// 播放中卡顿 2 次（20 秒内）就自动换下一条路
(function () {
  var v = document.getElementById('vs');
  v.addEventListener('waiting', function () {
    var now = Date.now();
    smart.waits = smart.waits.filter(function (t) { return now - t < 20000; });
    smart.waits.push(now);
    document.getElementById('ss').textContent = '缓冲中 ' + new Date().toLocaleTimeString() + '（' + smart.waits.length + ' 次）';
    if (smart.waits.length >= 2 && !smart.switching) {
      var next = smart.idx + 1;
      if (next < smart.order.length && smart.order[next].ok) {
        smart.switching = true;
        document.getElementById('ss').textContent = '当前链路反复缓冲，自动换到「' + smart.order[next].label + '」…';
        setTimeout(function () { smart.switching = false; smart.waits = []; playSmartAt(next); }, 600);
      }
    }
  });
  v.addEventListener('playing', function () {
    document.getElementById('ss').textContent = '播放中 ' + new Date().toLocaleTimeString() + ' · ' + (smart.order[smart.idx] ? smart.order[smart.idx].label : '');
  });
  v.addEventListener('error', function () {
    document.getElementById('ss').textContent = '视频出错，试试换一路或点“重新测速”。';
  });
  loadEgress();
})();
</script>
</body>
</html>
"""


@app.route("/api/cf-b2-url")
def cf_b2_url():
    """Build the CF->B2 direct URL (native path + download-auth token)."""
    import socket

    host = CF_B2_HOST
    try:
        socket.gethostbyname(host)
    except OSError:
        return {"url": "", "error": "b2cdn.zin7.de 未解析（CF CNAME 还没配好）"}, 200
    try:
        token = _download_auth_token(VIDEO)
        url = f"https://{host}/file/{_load_creds()['bucket']}/{VIDEO}?Authorization={token}"
        return {"url": url}, 200
    except Exception as e:  # noqa: BLE001
        return {"url": "", "error": f"{type(e).__name__}"}, 200



def _play_download_url(file_name):
    """Native B2 download URL for the video-playback bucket."""
    import urllib.parse

    auth = _authorize()
    token = _download_auth_token(file_name, bucket_id=PLAY_BUCKET_ID)
    base = auth["download_url"].rstrip("/")
    enc = urllib.parse.quote(file_name, safe="/")
    return f"{base}/file/{PLAY_BUCKET}/{enc}?Authorization={token}"


def _cf_download_url(file_name, bucket, bucket_id):
    """CF-proxied B2 download URL (B2 egress free via Bandwidth Alliance)."""
    import urllib.parse

    token = _download_auth_token(file_name, bucket_id=bucket_id)
    enc = urllib.parse.quote(file_name, safe="/")
    return f"https://{CF_B2_HOST}/file/{bucket}/{enc}?Authorization={token}"


def _play_cf_url(file_name):
    """CF-proxied download URL for the video-playback bucket."""
    return _cf_download_url(file_name, PLAY_BUCKET, PLAY_BUCKET_ID)


@app.route("/play/direct/<path:file_name>")
def play_direct(file_name):
    """302 straight to B2 (playback bucket)."""
    try:
        url = _play_download_url(file_name)
    except Exception as e:  # noqa: BLE001
        return f"direct failed: {type(e).__name__}\n", 502
    return redirect(url, code=302)


@app.route("/play/proxy/<path:file_name>")
def play_proxy(file_name):
    """VPS fetches from B2 via Cloudflare (playback bucket) and streams back."""
    try:
        url = _play_cf_url(file_name)
    except Exception as e:  # noqa: BLE001
        return f"proxy auth failed: {type(e).__name__}\n", 502
    headers = {"Accept": "video/mp4", "User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9", "Accept-Encoding": "identity"}
    range_hdr = request.headers.get("Range")
    if range_hdr:
        headers["Range"] = range_hdr
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=120)
    except urllib.error.HTTPError as e:
        return e.read(), e.code

    sent = {"n": 0}

    def generate():
        try:
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                sent["n"] += len(chunk)
                yield chunk
        finally:
            resp.close()
            if sent["n"]:
                _add_usage(proxy_bytes=sent["n"])

    out_headers = {
        "Content-Type": resp.headers.get("Content-Type", "video/mp4"),
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }
    for h in ("Content-Length", "Content-Range"):
        if resp.headers.get(h):
            out_headers[h] = resp.headers[h]
    return Response(
        generate(), status=resp.status, headers=out_headers, direct_passthrough=True
    )


def _stream_b2_url(url):
    """Stream a B2 download URL back to the browser (Range-aware)."""
    headers = {"Accept": "video/mp4", "User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9", "Accept-Encoding": "identity"}
    range_hdr = request.headers.get("Range")
    if range_hdr:
        headers["Range"] = range_hdr
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=120)
    except urllib.error.HTTPError as e:
        return e.read(), e.code

    sent = {"n": 0}

    def generate():
        try:
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                sent["n"] += len(chunk)
                yield chunk
        finally:
            resp.close()
            if sent["n"]:
                _add_usage(proxy_bytes=sent["n"])

    out_headers = {
        "Content-Type": resp.headers.get("Content-Type", "video/mp4"),
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }
    for h in ("Content-Length", "Content-Range"):
        if resp.headers.get(h):
            out_headers[h] = resp.headers[h]
    return Response(
        generate(), status=resp.status, headers=out_headers, direct_passthrough=True
    )


@app.route("/play/d/<play_id>")
def play_direct_id(play_id):
    """Direct 302 by play id (string hash; numeric ids still work for the original 10)."""
    entry = _resolve_play_id(play_id)
    if entry is None:
        return "not found\n", 404
    if entry["src"] == "zip":
        # B2 cannot serve a file inside a ZIP directly; fall through to the VPS.
        return redirect(f"/play/p/{play_id}", code=302)
    try:
        url = _play_download_url(entry["file"])
    except Exception as e:  # noqa: BLE001
        return f"direct failed: {type(e).__name__}\n", 502
    return redirect(url, code=302)


@app.route("/play/p/<play_id>")
def play_proxy_id(play_id):
    """VPS proxy by play id (VPS fetches via Cloudflare, B2 egress free)."""
    entry = _resolve_play_id(play_id)
    if entry is None:
        return "not found\n", 404
    if entry["src"] == "zip":
        return _serve_zip_video(entry)
    try:
        url = _play_cf_url(entry["file"])
    except Exception as e:  # noqa: BLE001
        return f"proxy auth failed: {type(e).__name__}\n", 502
    return _stream_b2_url(url)


@app.route("/api/play-list")
def play_list():
    """Unified catalog: loose .mp4 files + videos inside ZIPs (playnow bucket)."""
    force = request.args.get("refresh") == "1"
    try:
        items = _get_catalog(force=force)
    except Exception as e:  # noqa: BLE001 - fall back to the hardcoded 10
        items = [
            {"id": str(i), "file": f, "zip": None, "inner": None, "size": 0, "src": "file"}
            for i, f in enumerate(PLAY_FILES)
        ]
    files = [it["file"] for it in items if it["src"] == "file"]
    return jsonify({"bucket": PLAY_BUCKET, "files": files, "items": items})


@app.route("/feed", strict_slashes=False)
def feed():
    return render_template_string(FEED_HTML)


FEED_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>B2 抖音测试</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body { height: 100%; background: #000; overflow: hidden; }
  body { font-family: system-ui, -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif; color: #fff; -webkit-tap-highlight-color: transparent; }
  #feed { height: 100vh; height: 100dvh; overflow-y: auto; scroll-snap-type: y mandatory; scrollbar-width: none; overscroll-behavior: contain; }
  #feed::-webkit-scrollbar { display: none; }
  .slide { position: relative; height: 100vh; height: 100dvh; scroll-snap-align: start; scroll-snap-stop: always; background: #000; overflow: hidden; }
  .stage { position: absolute; top: max(12px, env(safe-area-inset-top)); bottom: max(28px, calc(env(safe-area-inset-bottom) + 16px)); left: 0; right: 0; border-radius: 16px; overflow: hidden; background: #000; }
  .slide video.bgvideo { position: absolute; inset: -5%; width: 110%; height: 110%; object-fit: cover; filter: blur(28px) brightness(0.55) saturate(1.3); z-index: 0; background: #000; }
  .slide video.fgvideo { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; z-index: 1; background: transparent; }
  .slide .tap { position: absolute; inset: 0; z-index: 2; }
  .topbar { position: absolute; top: 0; left: 0; right: 0; z-index: 5; display: flex; align-items: center; gap: 10px; padding: 10px 12px; background: linear-gradient(rgba(0,0,0,.45), transparent); pointer-events: none; }
  .topbar .ttl { flex: 1; min-width: 0; font-size: 14px; font-weight: 700; text-shadow: 0 1px 4px rgba(0,0,0,.7); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .topbar .sicon { flex: none; pointer-events: auto; width: 34px; height: 34px; border-radius: 50%; background: rgba(0,0,0,.5); border: 1px solid rgba(255,255,255,.35); color: #fff; font-size: 16px; cursor: pointer; }
  .topbar .route { flex: none; pointer-events: auto; font-size: 12px; padding: 7px 10px; border-radius: 20px; background: rgba(0,0,0,.5); border: 1px solid rgba(255,255,255,.35); color: #fff; cursor: pointer; white-space: nowrap; }
  #searchOverlay { position: fixed; top: 0; left: 0; right: 0; z-index: 100; display: none; align-items: center; gap: 8px; padding: calc(10px + env(safe-area-inset-top)) 12px 12px; background: rgba(0,0,0,.94); }
  #searchOverlay.open { display: flex; }
  #searchOverlay input { flex: 1; min-width: 0; background: rgba(255,255,255,.14); border: 1px solid rgba(255,255,255,.25); border-radius: 20px; padding: 9px 14px; color: #fff; font-size: 14px; outline: none; }
  #searchOverlay input::placeholder { color: rgba(255,255,255,.6); }
  #searchOverlay button { flex: none; background: #fe2c55; border: none; color: #fff; font-size: 14px; padding: 9px 14px; border-radius: 20px; cursor: pointer; }
  #searchOverlay .x { background: transparent; border: 1px solid rgba(255,255,255,.35); }
  .actions { position: absolute; right: 10px; bottom: 96px; z-index: 5; display: flex; flex-direction: column; align-items: center; gap: 20px; }
  .avatar { width: 48px; height: 48px; border-radius: 50%; background: linear-gradient(135deg, #fe2c55, #25f4ee); display: flex; align-items: center; justify-content: center; font-size: 20px; font-weight: 700; color: #fff; position: relative; border: 2px solid #fff; }
  .avatar .plus { position: absolute; bottom: -6px; left: 50%; transform: translateX(-50%); width: 18px; height: 18px; border-radius: 50%; background: #fe2c55; color: #fff; font-size: 13px; line-height: 18px; text-align: center; }
  .act { display: flex; flex-direction: column; align-items: center; gap: 3px; background: none; border: none; color: #fff; cursor: pointer; padding: 0; }
  .act svg { width: 34px; height: 34px; filter: drop-shadow(0 1px 3px rgba(0,0,0,.6)); }
  .act span { font-size: 12px; text-shadow: 0 1px 3px rgba(0,0,0,.8); }
  .act.liked svg { fill: #fe2c55; stroke: #fe2c55; }
  .info { position: absolute; left: 12px; right: 78px; bottom: 92px; z-index: 5; }
  .info .user { font-size: 17px; font-weight: 700; text-shadow: 0 1px 4px rgba(0,0,0,.8); }
  .info .cap { font-size: 14px; line-height: 1.45; margin-top: 6px; text-shadow: 0 1px 4px rgba(0,0,0,.8); word-break: break-word; }
  .info .cap b { color: #f7c948; }
  .info .music { display: flex; align-items: center; gap: 6px; margin-top: 10px; font-size: 13px; text-shadow: 0 1px 4px rgba(0,0,0,.8); }
  .info .music .disc { width: 22px; height: 22px; border-radius: 50%; background: #222; border: 2px solid #555; display: inline-flex; align-items: center; justify-content: center; font-size: 11px; flex: none; animation: spin 6s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  .info .music span:last-child { font-size: 13px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .progress { position: absolute; left: 0; right: 0; bottom: 0; height: 28px; z-index: 6; cursor: pointer; touch-action: none; }
  .progress .track { position: absolute; left: 0; right: 0; bottom: 0; height: 4px; background: rgba(255,255,255,.25); }
  .progress .fill { position: absolute; left: 0; bottom: 0; height: 4px; width: 0%; background: #fe2c55; }
  .progress .buf { position: absolute; left: 0; bottom: 0; height: 4px; width: 0%; background: rgba(255,255,255,.45); }
  .progress .knob { position: absolute; bottom: -4px; width: 12px; height: 12px; border-radius: 50%; background: #fe2c55; transform: translateX(-50%); display: none; box-shadow: 0 0 0 2px rgba(255,255,255,.6); }
  .progress.dragging .knob { display: block; }
  .time { position: absolute; right: 12px; bottom: 36px; z-index: 5; font-size: 12px; color: rgba(255,255,255,.9); text-shadow: 0 1px 3px rgba(0,0,0,.8); pointer-events: none; font-variant-numeric: tabular-nums; }
  .bigplay { position: absolute; left: 50%; top: 50%; transform: translate(-50%,-50%); z-index: 4; width: 72px; height: 72px; border-radius: 50%; background: rgba(0,0,0,.45); display: none; align-items: center; justify-content: center; pointer-events: none; }
  .bigplay svg { width: 34px; height: 34px; fill: #fff; }
  .heartpop { position: absolute; left: 50%; top: 42%; transform: translate(-50%,-50%) scale(0); z-index: 7; pointer-events: none; transition: transform .18s ease; }
  .heartpop.show { transform: translate(-50%,-50%) scale(1); }
  .heartpop svg { width: 92px; height: 92px; fill: #fe2c55; filter: drop-shadow(0 2px 10px rgba(0,0,0,.5)); }
  .st { position: absolute; left: 12px; bottom: 12px; z-index: 5; font-size: 12px; color: rgba(255,255,255,.85); text-shadow: 0 1px 3px rgba(0,0,0,.8); pointer-events: none; }
  .mute { position: absolute; right: 12px; bottom: 64px; z-index: 6; width: 34px; height: 34px; border-radius: 50%; background: rgba(0,0,0,.5); border: 1px solid rgba(255,255,255,.35); color: #fff; font-size: 16px; cursor: pointer; }
  .navbtn { position: absolute; right: 14px; top: 50%; transform: translateY(-50%); z-index: 6; display: flex; flex-direction: column; gap: 10px; }
  .navbtn button { width: 34px; height: 34px; border-radius: 50%; background: rgba(0,0,0,.45); border: 1px solid rgba(255,255,255,.3); color: #fff; font-size: 16px; cursor: pointer; }
</style>
</head>
<body>
<div id="feed"></div>
<div id="searchOverlay">
  <input id="searchInput" type="search" placeholder="搜索你感兴趣的内容" enterkeyhint="search">
  <button id="searchGo">搜索</button>
  <button id="searchClose" class="x">×</button>
</div>
<script>
function pageToken() {
  var m = window.location.search.match(/[?&]token=([^&]+)/);
  return m ? m[1] : '';
}
function bust(url) {
  var sep = url.indexOf('?') >= 0 ? '&' : '?';
  var out = url + sep + '_t=' + Date.now();
  var tok = pageToken();
  if (tok) out += '&token=' + encodeURIComponent(tok);
  return out;
}
function parseMeta(file) {
  var name = file.split('/').pop().replace(/\.mp4$/i, '');
  var parts = name.split('_');
  var user = parts[0] || 'video';
  var views = '', comments = '', dur = '', date = '';
  var m;
  if ((m = name.match(/播([\d.]+万?)/))) views = m[1];
  if ((m = name.match(/评(\d+)/))) comments = m[1];
  if ((m = name.match(/(\d+m)?\d+s/))) dur = m[0];
  if (parts.length > 1 && /^\d{8}$/.test(parts[1])) date = parts[1].slice(0,4) + '-' + parts[1].slice(4,6) + '-' + parts[1].slice(6,8);
  return { user: user, views: views, comments: comments, dur: dur, date: date, name: name };
}
function urlsFor(sec) {
  var it = sec._item || {};
  var id = it.id != null ? it.id : sec.dataset.idx;
  if (it.src === 'zip') return { direct: null, proxy: 'play/p/' + id };
  return { direct: 'play/d/' + id, proxy: 'play/p/' + id };
}
var HEART = '<svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="1.8"><path d="M12 21s-7.5-4.7-9.5-9C1 8.5 3 5 6.5 5c2 0 3.5 1 4.5 2.5l1 1.2 1-1.2C14 6 15.5 5 17.5 5 21 5 23 8.5 21.5 12c-2 4.3-9.5 9-9.5 9z"/></svg>';
var BUBBLE = '<svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="1.8"><path d="M21 12a8 8 0 0 1-8 8H4l2-3a8 8 0 1 1 15-5z"/></svg>';
var SHARE = '<svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="1.8"><path d="M4 12v7a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-7M12 3v13M7 8l5-5 5 5"/></svg>';
var PLAYICON = '<svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>';
var slides = [];
var routeMode = 'proxy';
var routeLabels = { smart: '智能', direct: '直连', proxy: 'VPS 转发' };
var ROUTE_KEY = 'b2feed_route_v1';
var MUTE_KEY = 'b2feed_muted_v1';
function getMutedPref() {
  try {
    var v = localStorage.getItem(MUTE_KEY);
    if (v === '0') return false;
    if (v === '1') return true;
  } catch (e) {}
  return true;
}
function setMutedPref(m) {
  try { localStorage.setItem(MUTE_KEY, m ? '1' : '0'); } catch (e) {}
}
var mutedPref = getMutedPref();
function syncMuteButtons() {
  document.querySelectorAll('.mute').forEach(function (b) { b.textContent = mutedPref ? '🔇' : '🔊'; });
}
function applyMuteToVideo(v) {
  v.muted = mutedPref;
}
function getCachedRoute() {
  try {
    var raw = localStorage.getItem(ROUTE_KEY);
    if (!raw) return null;
    var obj = JSON.parse(raw);
    if (obj && (obj.route === 'direct' || obj.route === 'proxy')) return obj.route;
  } catch (e) {}
  return null;
}
function setCachedRoute(r) {
  try { localStorage.setItem(ROUTE_KEY, JSON.stringify({ route: r, ts: Date.now() })); } catch (e) {}
}
function cycleRoute() {
  routeMode = routeMode === 'proxy' ? 'smart' : routeMode === 'smart' ? 'direct' : 'proxy';
  document.querySelectorAll('.route').forEach(function (b) { b.textContent = '线路：' + routeLabels[routeMode]; });
  var cur = slides.find(function (s) { return s._active; });
  if (cur) {
    if (routeMode !== 'smart') setCachedRoute(routeMode);
    cur._srcSet = false; cur._waits = []; playSlide(cur, routeMode, true);
  }
}
function probe(url) {
  return new Promise(function (resolve) {
    var v = document.createElement('video');
    v.preload = 'auto'; v.muted = true; v.playsInline = true;
    var t0 = performance.now(); var done = false;
    var timer = setTimeout(function () { if (done) return; done = true; stop(); resolve(-1); }, 10000);
    function stop() { clearTimeout(timer); v.removeAttribute('src'); try { v.load(); } catch (e) {} }
    v.addEventListener('loadeddata', function () { if (done) return; done = true; var ms = performance.now() - t0; stop(); resolve(ms); });
    v.addEventListener('error', function () { if (done) return; done = true; stop(); resolve(-1); });
    v.src = bust(url);
  });
}
function pickRoute(sec) {
  var u = urlsFor(sec);
  if (!u.direct) return Promise.resolve('proxy');
  return Promise.all([probe(u.direct), probe(u.proxy)]).then(function (r) {
    var d = r[0], p = r[1];
    if (d < 0 && p >= 0) return 'proxy';
    if (d >= 0 && p >= 0) return p < d ? 'proxy' : 'direct';
    return 'direct';
  });
}
function setSrc(sec, which, keepTime) {
  var v = sec._video;
  var u = urlsFor(sec);
  if (which === 'direct' && !u.direct) which = 'proxy';
  var url = which === 'direct' ? u.direct : u.proxy;
  var t = 0;
  if (keepTime) { try { t = v.currentTime || 0; } catch (e) {} }
  sec._cur = which;
  sec._curLabel = which === 'direct' ? '直连' : 'VPS 转发';
  var busted = bust(url);
  v.src = busted;
  if (sec._bg) { sec._bg.src = busted; }
  sec._srcSet = true;
  if (t > 1) {
    var onMeta = function () { try { if (t < v.duration - 2) v.currentTime = t; } catch (e) {} v.removeEventListener('loadedmetadata', onMeta); };
    v.addEventListener('loadedmetadata', onMeta);
  }
  updateRouteLabel(sec);
}
function updateRouteLabel(sec) {
  var el = sec.querySelector('.route');
  if (!el) return;
  if (sec._item && sec._item.src === 'zip') { el.textContent = '线路：VPS 转发'; return; }
  if (routeMode === 'smart') el.textContent = '线路：智能 · ' + (sec._curLabel || '');
  else el.textContent = '线路：' + routeLabels[routeMode];
}
function playSlide(sec, mode, force) {
  sec._mode = mode || sec._mode || 'smart';
  var v = sec._video;
  applyMuteToVideo(v);
  if (!sec._srcSet || force) {
    if (sec._mode === 'smart') {
      var cached = getCachedRoute();
      var keep = sec._started && v.currentTime > 1;
      if (cached) {
        sec._st.textContent = '用上次的「' + (cached === 'direct' ? '直连' : 'VPS 转发') + '」播放';
        setSrc(sec, cached, keep);
        v.play().catch(function () {});
      } else {
        sec._st.textContent = '测速中…';
        pickRoute(sec).then(function (pick) {
          setCachedRoute(pick);
          sec._st.textContent = '用「' + (pick === 'direct' ? '直连' : 'VPS 转发') + '」播放';
          setSrc(sec, pick, keep);
          v.play().catch(function () {});
        });
      }
    } else {
      var keep2 = sec._started && v.currentTime > 1;
      setSrc(sec, sec._mode, keep2);
      v.play().catch(function () {});
    }
  } else if (v.paused) {
    v.play().catch(function () {});
  }
  sec._started = true;
}
function preloadNext(sec) {
  // Current video first: only start preloading the next slides once the
  // current video is well buffered (can play through), so the download
  // bandwidth goes to the video being watched, not to a batch of preloads.
  var vis = visibleSlides();
  var vi = vis.indexOf(sec);
  var targets = [];
  if (vis[vi + 1]) targets.push(vis[vi + 1]);
  if (vis[vi + 2]) targets.push(vis[vi + 2]);
  if (!targets.length) return;
  var v = sec._video;
  var done = false;
  function bufferedEnough() {
    try {
      if (v.readyState >= 4) return true;
      if (v.duration && v.buffered && v.buffered.length) {
        var end = v.buffered.end(v.buffered.length - 1);
        if (end >= v.duration - 1) return true;
        if (end - v.currentTime > 10) return true;
      }
    } catch (e) {}
    return false;
  }
  function cleanup() {
    v.removeEventListener('canplaythrough', onReady);
    v.removeEventListener('progress', onReady);
  }
  function go() {
    if (done) return;
    done = true;
    cleanup();
    targets.forEach(function (t) { preloadSlide(t); });
  }
  function onReady() { if (bufferedEnough()) go(); }
  if (bufferedEnough()) { go(); return; }
  v.addEventListener('canplaythrough', onReady);
  v.addEventListener('progress', onReady);
  setTimeout(go, 4000);
}
function preloadSlide(sec) {
  if (!sec || sec._srcSet || sec._preloading) return;
  sec._preloading = true;
  var mode = routeMode;
  if (mode === 'smart') {
    var cached = getCachedRoute();
    if (cached) { setSrc(sec, cached, false); sec._preloading = false; }
    else pickRoute(sec).then(function (pick) { setCachedRoute(pick); setSrc(sec, pick, false); sec._preloading = false; });
  } else {
    setSrc(sec, mode, false);
    sec._preloading = false;
  }
}
function visibleSlides() {
  return slides.filter(function (s) { return s.style.display !== 'none'; });
}
function currentVisibleIndex() {
  var vis = visibleSlides();
  for (var k = 0; k < vis.length; k++) if (vis[k]._active) return k;
  return 0;
}
function goToVisible(i) {
  var vis = visibleSlides();
  if (i < 0 || i >= vis.length) return;
  vis[i].scrollIntoView({ behavior: 'smooth', block: 'start' });
}
function refreshTitles() {
  var vis = visibleSlides();
  vis.forEach(function (s, k) {
    var ttl = s.querySelector('.ttl');
    if (ttl) ttl.textContent = 'B2 抖音测试 · ' + (k + 1) + ' / ' + vis.length;
  });
}
var searchToast = null;
function applySearch(q) {
  var needle = (q || '').trim().toLowerCase();
  slides.forEach(function (s) {
    var hit = !needle || s.dataset.file.toLowerCase().indexOf(needle) >= 0;
    s.style.display = hit ? '' : 'none';
  });
  refreshTitles();
  if (!searchToast) {
    searchToast = document.createElement('div');
    searchToast.style.cssText = 'position:fixed;left:50%;top:18%;transform:translateX(-50%);z-index:99;background:rgba(0,0,0,.75);color:#fff;font-size:14px;padding:10px 18px;border-radius:20px;display:none;pointer-events:none;';
    document.body.appendChild(searchToast);
  }
  var shown = visibleSlides().length;
  if (needle && shown === 0) {
    searchToast.textContent = '没有找到相关视频';
    searchToast.style.display = 'block';
    setTimeout(function () { searchToast.style.display = 'none'; }, 2000);
  } else {
    searchToast.style.display = 'none';
    if (needle && shown > 0) goToVisible(0);
  }
}
document.addEventListener('keydown', function (e) {
  if (document.getElementById('searchOverlay').classList.contains('open')) return;
  if (e.key === 'ArrowDown') { e.preventDefault(); goToVisible(currentVisibleIndex() + 1); }
  if (e.key === 'ArrowUp') { e.preventDefault(); goToVisible(currentVisibleIndex() - 1); }
});
function openSearch() {
  var ov = document.getElementById('searchOverlay');
  ov.classList.add('open');
  var inp = document.getElementById('searchInput');
  setTimeout(function () { inp.focus(); }, 50);
}
function closeSearch() {
  document.getElementById('searchOverlay').classList.remove('open');
  document.getElementById('searchInput').blur();
}
function doSearch() {
  var q = document.getElementById('searchInput').value.trim();
  closeSearch();
  applySearch(q);
}
document.getElementById('searchGo').addEventListener('click', doSearch);
document.getElementById('searchClose').addEventListener('click', function () { closeSearch(); });
document.getElementById('searchInput').addEventListener('keydown', function (e) {
  if (e.key === 'Enter') { e.preventDefault(); doSearch(); }
  if (e.key === 'Escape') { closeSearch(); }
});
function buildSlide(item, idx, total) {
  var file = (typeof item === 'string') ? item : item.file;
  var meta = parseMeta(file);
  var sec = document.createElement('div');
  sec.className = 'slide';
  sec._item = (typeof item === 'string') ? { id: idx, file: file, src: 'file' } : item;
  sec.dataset.file = file;
  sec.dataset.idx = idx;
  var stage = document.createElement('div');
  stage.className = 'stage';
  sec.appendChild(stage);
  var bg = document.createElement('video');
  bg.className = 'bgvideo'; bg.preload = 'auto'; bg.playsInline = true; bg.loop = true; bg.muted = true;
  stage.appendChild(bg);
  var v = document.createElement('video');
  v.className = 'fgvideo'; v.preload = 'auto'; v.playsInline = true; v.loop = true; v.muted = mutedPref;
  stage.appendChild(v);
  var tap = document.createElement('div');
  tap.className = 'tap';
  stage.appendChild(tap);
  var topbar = document.createElement('div');
  topbar.className = 'topbar';
  var ttl = document.createElement('div');
  ttl.className = 'ttl';
  ttl.textContent = 'B2 抖音测试 · ' + (idx + 1) + ' / ' + total;
  var sicon = document.createElement('button');
  sicon.className = 'sicon';
  sicon.textContent = '🔍';
  sicon.onclick = function (e) { e.stopPropagation(); openSearch(); };
  var route = document.createElement('button');
  route.className = 'route';
  route.textContent = '线路：VPS 转发';
  route.onclick = function (e) { e.stopPropagation(); cycleRoute(); };
  topbar.appendChild(ttl); topbar.appendChild(sicon); topbar.appendChild(route);
  stage.appendChild(topbar);
  var actions = document.createElement('div');
  actions.className = 'actions';
  var av = document.createElement('div');
  av.className = 'avatar';
  av.textContent = (meta.user || 'v')[0].toUpperCase();
  var plus = document.createElement('div');
  plus.className = 'plus';
  plus.textContent = '+';
  av.appendChild(plus);
  actions.appendChild(av);
  function mkAct(svg, label, fn) {
    var b = document.createElement('button');
    b.className = 'act';
    b.innerHTML = svg + '<span>' + label + '</span>';
    b.onclick = function (e) { e.stopPropagation(); if (fn) fn(b); };
    actions.appendChild(b);
    return b;
  }
  var likeBtn = mkAct(HEART, meta.views ? meta.views : '点赞', function (b) {
    b.classList.toggle('liked');
  });
  mkAct(BUBBLE, meta.comments || '评论', null);
  mkAct(SHARE, '分享', function () {
    if (navigator.share) { navigator.share({ title: 'B2 视频', text: meta.name }).catch(function () {}); }
  });
  stage.appendChild(actions);
  var info = document.createElement('div');
  info.className = 'info';
  var user = document.createElement('div');
  user.className = 'user';
  user.textContent = '@' + meta.user;
  var cap = document.createElement('div');
  cap.className = 'cap';
  cap.innerHTML = (meta.date ? meta.date + ' · ' : '') + (meta.dur ? meta.dur + ' · ' : '') + (meta.views ? '播放 <b>' + meta.views + '</b>' : '') + (meta.comments ? ' · 评论 ' + meta.comments : '');
  var music = document.createElement('div');
  music.className = 'music';
  music.innerHTML = '<span class="disc">♪</span><span>原声 · ' + meta.user + '</span>';
  info.appendChild(user); info.appendChild(cap); info.appendChild(music);
  stage.appendChild(info);
  var prog = document.createElement('div');
  prog.className = 'progress';
  var track = document.createElement('div');
  track.className = 'track';
  var buf = document.createElement('div');
  buf.className = 'buf';
  var fill = document.createElement('div');
  fill.className = 'fill';
  var knob = document.createElement('div');
  knob.className = 'knob';
  prog.appendChild(track); prog.appendChild(buf); prog.appendChild(fill); prog.appendChild(knob);
  var timeEl = document.createElement('div');
  timeEl.className = 'time';
  timeEl.textContent = '00:00 / 00:00';
  function fmt(t) {
    if (!isFinite(t) || t < 0) t = 0;
    var m = Math.floor(t / 60), s = Math.floor(t % 60);
    return (m < 10 ? '0' + m : m) + ':' + (s < 10 ? '0' + s : s);
  }
  function updateTime() {
    timeEl.textContent = fmt(v.currentTime) + ' / ' + fmt(v.duration);
    if (v.duration) {
      var pct = v.currentTime / v.duration * 100;
      fill.style.width = pct + '%';
      knob.style.left = pct + '%';
    }
  }
  var dragging = false;
  function seekFromEvent(e) {
    var r = prog.getBoundingClientRect();
    var x = (e.clientX !== undefined && e.clientX !== null) ? e.clientX : (e.touches && e.touches[0] ? e.touches[0].clientX : 0);
    var ratio = (x - r.left) / r.width;
    ratio = Math.max(0, Math.min(1, ratio));
    if (v.duration) {
      v.currentTime = ratio * v.duration;
      fill.style.width = (ratio * 100) + '%';
      knob.style.left = (ratio * 100) + '%';
      timeEl.textContent = fmt(ratio * v.duration) + ' / ' + fmt(v.duration);
    }
    return ratio;
  }
  function onDragMove(e) { if (!dragging) return; e.preventDefault(); seekFromEvent(e); }
  function onDragUp(e) {
    if (!dragging) return;
    dragging = false;
    prog.classList.remove('dragging');
    window.removeEventListener('pointermove', onDragMove);
    window.removeEventListener('pointerup', onDragUp);
    window.removeEventListener('pointercancel', onDragUp);
  }
  prog.addEventListener('pointerdown', function (e) {
    e.stopPropagation(); e.preventDefault();
    dragging = true;
    prog.classList.add('dragging');
    seekFromEvent(e);
    window.addEventListener('pointermove', onDragMove);
    window.addEventListener('pointerup', onDragUp);
    window.addEventListener('pointercancel', onDragUp);
  });
  prog.addEventListener('click', function (e) { e.stopPropagation(); });
  stage.appendChild(prog);
  stage.appendChild(timeEl);
  var bigplay = document.createElement('div');
  bigplay.className = 'bigplay';
  bigplay.innerHTML = PLAYICON;
  stage.appendChild(bigplay);
  var heartpop = document.createElement('div');
  heartpop.className = 'heartpop';
  heartpop.innerHTML = '<svg viewBox="0 0 24 24"><path d="M12 21s-7.5-4.7-9.5-9C1 8.5 3 5 6.5 5c2 0 3.5 1 4.5 2.5l1 1.2 1-1.2C14 6 15.5 5 17.5 5 21 5 23 8.5 21.5 12c-2 4.3-9.5 9-9.5 9z"/></svg>';
  stage.appendChild(heartpop);
  var muteBtn = document.createElement('button');
  muteBtn.className = 'mute';
  muteBtn.textContent = mutedPref ? '🔇' : '🔊';
  muteBtn.onclick = function (e) {
    e.stopPropagation();
    mutedPref = !mutedPref;
    setMutedPref(mutedPref);
    v.muted = mutedPref;
    if (sec._bg) sec._bg.muted = true;
    syncMuteButtons();
  };
  stage.appendChild(muteBtn);
  var nav = document.createElement('div');
  nav.className = 'navbtn';
  var upBtn = document.createElement('button');
  upBtn.textContent = '∧';
  upBtn.onclick = function (e) { e.stopPropagation(); goToVisible(currentVisibleIndex() - 1); };
  var dnBtn = document.createElement('button');
  dnBtn.textContent = '∨';
  dnBtn.onclick = function (e) { e.stopPropagation(); goToVisible(currentVisibleIndex() + 1); };
  nav.appendChild(upBtn); nav.appendChild(dnBtn);
  stage.appendChild(nav);
  var st = document.createElement('div');
  st.className = 'st';
  st.textContent = '待播放';
  stage.appendChild(st);
  sec._video = v; sec._bg = bg; sec._st = st; sec._timeEl = timeEl; sec._mode = 'proxy'; sec._waits = []; sec._srcSet = false; sec._started = false;
  var lastTap = 0;
  var downX = 0, downY = 0;
  tap.addEventListener('pointerdown', function (e) { downX = e.clientX; downY = e.clientY; });
  tap.addEventListener('click', function (e) {
    var dx = Math.abs(e.clientX - downX), dy = Math.abs(e.clientY - downY);
    if (dx > 12 || dy > 12) return;
    var now = Date.now();
    if (now - lastTap < 300) {
      likeBtn.classList.add('liked');
      heartpop.classList.add('show');
      setTimeout(function () { heartpop.classList.remove('show'); }, 500);
      lastTap = 0;
      return;
    }
    lastTap = now;
    setTimeout(function () {
      if (Date.now() - lastTap >= 300 && lastTap !== 0) {
        lastTap = 0;
        if (v.paused) { v.play().catch(function () {}); bigplay.style.display = 'none'; }
        else { v.pause(); bigplay.style.display = 'flex'; }
      }
    }, 300);
  });
  v.addEventListener('timeupdate', function () {
    updateTime();
    try {
      if (v.buffered.length && v.duration) sec._buf.style.width = (v.buffered.end(v.buffered.length - 1) / v.duration * 100) + '%';
    } catch (e) {}
  });
  v.addEventListener('loadedmetadata', function () { updateTime(); });
  v.addEventListener('playing', function () { sec._st.textContent = '播放中 · ' + (sec._curLabel || ''); bigplay.style.display = 'none'; if (sec._bg && sec._bg.paused) sec._bg.play().catch(function () {}); });
  v.addEventListener('timeupdate', function () {
    if (sec._bg && sec._bg.readyState >= 2) {
      var drift = Math.abs(sec._bg.currentTime - v.currentTime);
      if (drift > 0.6) { try { sec._bg.currentTime = v.currentTime; } catch (e) {} }
    }
  });
  v.addEventListener('pause', function () { if (sec._started) bigplay.style.display = 'flex'; if (sec._bg && !sec._bg.paused) sec._bg.pause(); });
  v.addEventListener('waiting', function () {
    var now = Date.now();
    sec._waits = sec._waits.filter(function (t) { return now - t < 20000; });
    sec._waits.push(now);
    sec._st.textContent = '缓冲中 ' + new Date().toLocaleTimeString() + '（' + sec._waits.length + ' 次）';
    if (sec._waits.length >= 2 && sec._mode === 'smart' && !sec._switching) {
      sec._switching = true;
      var other = sec._cur === 'direct' ? 'proxy' : 'direct';
      sec._st.textContent = '反复缓冲，自动换到' + (other === 'direct' ? '直连' : 'VPS 转发') + '…';
      setTimeout(function () { sec._switching = false; sec._waits = []; setCachedRoute(other); setSrc(sec, other, true); v.play().catch(function () {}); }, 600);
    }
  });
  v.addEventListener('error', function () { sec._st.textContent = '视频出错，换一路试试。'; });
  return sec;
}
function pauseOthers(active) {
  slides.forEach(function (s) {
    if (s !== active) {
      if (s._video && !s._video.paused) s._video.pause();
      if (s._bg && !s._bg.paused) s._bg.pause();
      if (s._started && s._st) s._st.textContent = '已暂停';
    }
  });
}
fetch('api/play-list').then(function (r) { return r.json(); }).then(function (d) {
  var feed = document.getElementById('feed');
  var list = (d.items && d.items.length) ? d.items : (d.files || []);
  list.forEach(function (f, i) {
    var s = buildSlide(f, i, list.length);
    feed.appendChild(s);
    slides.push(s);
  });
  var io = new IntersectionObserver(function (entries) {
    entries.forEach(function (en) {
      if (en.isIntersecting && en.intersectionRatio >= 0.6) {
        var sec = en.target;
        slides.forEach(function (s) { s._active = (s === sec); });
        refreshTitles();
        pauseOthers(sec);
        playSlide(sec, sec._mode || routeMode, false);
        preloadNext(sec);
      }
    });
  }, { root: feed, threshold: [0, 0.6] });
  slides.forEach(function (s) { io.observe(s); });
}).catch(function (e) {
  document.getElementById('feed').textContent = '列表加载失败：' + e.message;
});
</script>
</body>
</html>
"""


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=19899)
