#!/usr/bin/env python3
"""lightapi: the shared data gateway for light apps (HTML pages + a few
data APIs, backed by PocketBase).

Design (settled 2026-11-17):
- Identity verification lives ONLY in the panel layer. This app does no
  auth of its own: it sits behind the panel /web/ proxy gate, and the
  browser's panel session / direct code is the auth. Loopback is trusted.
- PocketBase has no scoped API keys and a superuser token bypasses all
  rules, so the browser must never see one. The gateway holds the
  superuser credential server-side (0600 file in its data dir) and is
  the ONLY process that talks to PocketBase on the apps' behalf.
- Per-app isolation is enforced HERE, by an allowlist: an app key maps
  to the collections it may touch, whether it may write, an optional
  fixed filter ANDed with every client filter, and an optional
  server-stamped field on create. Unknown app/collection -> 404.
  Only record CRUD (+ query params) is forwarded; /api/sql, admin and
  auth endpoints are never reachable through this gateway.
- Blob mode: one app key may expose a single-document KV endpoint
  (GET returns the bare payload, POST {payload} upserts it), for apps
  whose cloud store is one backed-up blob (Prompt Vault).

Config files in DATA_DIR (never in code, never in chat):
- gateway.secret.json  {email, password} 0600, the dedicated PB superuser
- allowlist.json       {app: {collections: {...}, blob: {...}}}

Fail-closed everywhere: missing credential, unreachable PB, unknown
app/collection, oversized body, bad method -> an error, never a guess.
No unbounded reads: every upstream call has a timeout; bodies are capped.
"""
import hashlib
import html
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
PB_BASE = os.environ.get("PB_BASE", "http://127.0.0.1:8090")
MAX_BODY = 10 * 1024 * 1024
UPSTREAM_TIMEOUT = 8
HASH_UPSTREAM_TIMEOUT = 30
_HASH_CACHE_TTL = 300
_HASH_CHUNK_SIZE = 2000
_HASH_CHUNKS_COLL = "hash_chunks"
_HASH_CACHE = {}
TZ = ZoneInfo("Asia/Shanghai")

# Query params forwarded to PocketBase list endpoints (nothing else).
ALLOWED_PARAMS = ("filter", "sort", "page", "perPage", "fields", "skipTotal", "expand")


def _data_dir():
    env = os.environ.get("DATA_DIR")
    if env:
        return env
    link = os.path.join(BASE, "data")
    if os.path.isdir(link):
        return link
    return os.path.join(BASE, ".runtime")


DATA_DIR = _data_dir()
SECRET_PATH = os.path.join(DATA_DIR, "gateway.secret.json")
ALLOWLIST_PATH = os.path.join(DATA_DIR, "allowlist.json")

_tokens = {}  # (pb_base, secret_file) -> {"value": ..., "got_at": ...}
_allowlist = {"data": None, "mtime": 0.0}


def _load_secret(secret_file="gateway.secret.json"):
    try:
        with open(os.path.join(DATA_DIR, secret_file), "r", encoding="utf-8") as fh:
            cred = json.load(fh)
        email = cred.get("email")
        password = cred.get("password")
        if email and password:
            return email, password
    except Exception:
        pass
    return None, None


def _load_allowlist():
    try:
        mtime = os.path.getmtime(ALLOWLIST_PATH)
    except OSError:
        return {}
    if _allowlist["data"] is not None and mtime == _allowlist["mtime"]:
        return _allowlist["data"]
    try:
        with open(ALLOWLIST_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        data = {}
    _allowlist["data"] = data if isinstance(data, dict) else {}
    _allowlist["mtime"] = mtime
    return _allowlist["data"]


def _pb_request(method, path, body=None, auth=True, pb=None, _retried=False, max_resp=None, timeout=None):
    """One PocketBase call. Returns (status, parsed_json_or_None).
    pb is an optional allowlist dict {"base": ..., "secret": ...}; without
    it the shared PocketBase (PB_BASE + gateway.secret.json) is used."""
    base = (pb or {}).get("base") or PB_BASE
    url = base + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if auth:
        token = _pb_token(pb)
        if not token:
            return 503, {"error": "gateway credential unavailable"}
        req.add_header("Authorization", token)
    try:
        with urllib.request.urlopen(req, timeout=timeout or UPSTREAM_TIMEOUT) as resp:
            cap = max_resp or MAX_BODY
            raw = resp.read(cap + 1)
            if len(raw) > cap:
                return 502, {"error": "upstream response too large"}
            return resp.status, json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as e:
        if e.code == 401 and auth and not _retried:
            _tokens.pop(_pb_key(pb), None)
            return _pb_request(method, path, body, auth=True, pb=pb, _retried=True, max_resp=max_resp, timeout=timeout)
        try:
            payload = json.loads(e.read(MAX_BODY).decode("utf-8"))
        except Exception:
            payload = {"error": "upstream error"}
        return e.code, payload
    except Exception:
        return 502, {"error": "upstream unreachable"}


def _pb_key(pb):
    base = (pb or {}).get("base") or PB_BASE
    secret = (pb or {}).get("secret") or "gateway.secret.json"
    return (base, secret)


def _pb_token(pb=None):
    key = _pb_key(pb)
    cached = _tokens.get(key)
    if cached and cached.get("value"):
        return cached["value"]
    secret = (pb or {}).get("secret") or "gateway.secret.json"
    email, password = _load_secret(secret)
    if not email:
        return None
    status, payload = _pb_request(
        "POST", "/api/collections/_superusers/auth-with-password",
        {"identity": email, "password": password}, auth=False, pb=pb)
    if status == 200 and isinstance(payload, dict) and payload.get("token"):
        _tokens[key] = {"value": payload["token"], "got_at": time.time()}
        return payload["token"]
    return None


def _pb_health():
    try:
        req = urllib.request.Request(PB_BASE + "/api/health", method="GET")
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


# ------------------------------------------------------------------ wsgi

def _send(start_response, status, obj):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    start_response(status, [("Content-Type", "application/json; charset=utf-8"),
                            ("Content-Length", str(len(body)))])
    return [body]

def _send_html(start_response, status, html):
    body = html.encode("utf-8")
    start_response(status, [("Content-Type", "text/html; charset=utf-8"),
                            ("Content-Length", str(len(body)))])
    return [body]


def _read_body(environ):
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        return None, 400
    if length < 0 or length > MAX_BODY:
        return None, 413
    raw = environ["wsgi.input"].read(length) if length else b""
    if not raw:
        return {}, None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:
        return None, 400
    if not isinstance(parsed, (dict, list)):
        return None, 400
    return parsed, None


def _merge_filter(fixed, client):
    fixed = (fixed or "").strip()
    client = (client or "").strip()
    if fixed and client:
        return "(%s) && (%s)" % (fixed, client)
    return fixed or client




def _chunk_record_id(proj_id, idx):
    """Deterministic PB record id for a hash chunk: two workers migrating
    the same project concurrently create the same id, so the second
    create collides instead of duplicating the chunk."""
    return hashlib.md5(("%s:%d" % (proj_id, idx)).encode("utf-8")).hexdigest()[:15]


def _load_hash_chunks(proj_id, pb=None):
    """List a project's chunk records (each <=2000 entries, ~530KB).
    Returns {idx: {"id": ..., "entries": [...]}} or None on upstream error."""
    path = "/api/collections/%s/records?%s" % (
        _HASH_CHUNKS_COLL,
        urllib.parse.urlencode({
            "filter": "project = %s" % json.dumps(proj_id),
            "perPage": "500", "fields": "id,chunk,entries,count",
            "sort": "chunk"}))
    status, out = _pb_request("GET", path, pb=pb,
                              max_resp=64 * 1024 * 1024,
                              timeout=HASH_UPSTREAM_TIMEOUT)
    if status != 200 or not isinstance(out, dict):
        return None
    chunks = {}
    for rec in out.get("items") or []:
        try:
            idx = int(rec.get("chunk"))
            arr = json.loads(rec.get("entries") or "[]")
        except (ValueError, TypeError):
            continue
        if isinstance(arr, list):
            chunks[idx] = {"id": rec.get("id"), "entries": arr}
    return chunks


def _save_hash_chunk(proj_id, idx, chunk_rec, pb=None):
    """Write one chunk back (~530KB max). Returns True on success.
    A concurrent worker may have created the same chunk first: then
    reload it, merge in any entries it lacks, and retry the patch once."""
    body = {"entries": json.dumps(chunk_rec["entries"], ensure_ascii=False),
            "count": len(chunk_rec["entries"])}
    if chunk_rec.get("id"):
        st, _o = _pb_request("PATCH", "/api/collections/%s/records/%s" % (
            _HASH_CHUNKS_COLL, chunk_rec["id"]), body, pb=pb,
            timeout=HASH_UPSTREAM_TIMEOUT)
        if st == 200:
            return True
    body2 = dict(body)
    body2.update({"id": _chunk_record_id(proj_id, idx),
                  "project": proj_id, "chunk": idx})
    st, out = _pb_request("POST", "/api/collections/%s/records" % _HASH_CHUNKS_COLL,
                          body2, pb=pb, timeout=HASH_UPSTREAM_TIMEOUT)
    if st in (200, 201) and isinstance(out, dict) and out.get("id"):
        chunk_rec["id"] = out["id"]
        return True
    cur = _load_hash_chunks(proj_id, pb=pb) or {}
    if idx in cur:
        have = {e.get("hash") for e in cur[idx]["entries"]
                if isinstance(e, dict)}
        for e in chunk_rec["entries"]:
            if isinstance(e, dict) and e.get("hash") not in have:
                cur[idx]["entries"].append(e)
        chunk_rec["id"] = cur[idx]["id"]
        chunk_rec["entries"] = cur[idx]["entries"]
        st, _o = _pb_request("PATCH", "/api/collections/%s/records/%s" % (
            _HASH_CHUNKS_COLL, chunk_rec["id"]),
            {"entries": json.dumps(chunk_rec["entries"], ensure_ascii=False),
             "count": len(chunk_rec["entries"])},
            pb=pb, timeout=HASH_UPSTREAM_TIMEOUT)
        return st == 200
    return False


def _migrate_legacy_hashes(rec_id, rec, pb=None):
    """One-time lazy migration: legacy single 18MB `hashes` blob on the
    project record -> append-only chunk records (2000 entries each).
    Only clears the blob after verifying every legacy hash is present
    in chunks; a failed run leaves the blob and retries next time."""
    try:
        stored = json.loads(rec.get("hashes") or "[]")
    except (ValueError, TypeError):
        stored = []
    if not isinstance(stored, list):
        stored = []
    chunks = _load_hash_chunks(rec_id, pb=pb)
    if chunks is None:
        return None
    legacy_hashes = {e.get("hash") for e in stored
                     if isinstance(e, dict) and e.get("hash")}
    main_path = "/api/collections/hash_projects/records/%s?fields=id" % urllib.parse.quote(rec_id, safe="")
    if not legacy_hashes:
        _pb_request("PATCH", main_path, {"hashes": "[]"}, pb=pb,
                    timeout=HASH_UPSTREAM_TIMEOUT)
        return chunks
    have = {e.get("hash") for ch in chunks.values() for e in ch["entries"]
            if isinstance(e, dict)}
    missing = [e for e in stored
               if isinstance(e, dict) and e.get("hash") and e["hash"] not in have]
    if missing:
        # chunk numbers are 1-based: PB rejects number 0 as blank
        # on a required field.
        tail = max(chunks) if chunks else 0
        touched = set()
        for e in missing:
            while tail > 0 and len(chunks[tail]["entries"]) >= _HASH_CHUNK_SIZE:
                tail += 1
                if tail not in chunks:
                    chunks[tail] = {"id": None, "entries": []}
            if tail == 0:
                tail = 1
                chunks[tail] = {"id": None, "entries": []}
            chunks[tail]["entries"].append(e)
            touched.add(tail)
        for idx in sorted(touched):
            _save_hash_chunk(rec_id, idx, chunks[idx], pb=pb)
        chunks = _load_hash_chunks(rec_id, pb=pb) or {}
    have = {e.get("hash") for ch in chunks.values() for e in ch["entries"]
            if isinstance(e, dict)}
    if legacy_hashes <= have:
        _pb_request("PATCH", main_path, {"hashes": "[]"}, pb=pb,
                    timeout=HASH_UPSTREAM_TIMEOUT)
        rec["hashes"] = "[]"
    return chunks


def _handle_hash_merge(environ, start_response, coll, rec_id, body, pb=None):
    """hashscan incremental merge. Entries live in append-only chunk
    records (2000 each); a merge only rewrites the chunks it touches
    (new entries append to the tail chunk, moves patch one chunk),
    and the project record only gets summary fields. The client only
    sends the delta, so a single upload stays small no matter how
    large the library grows."""
    added = body.get("add_hashes")
    if not isinstance(added, list):
        return _send(start_response, "400 Bad Request",
                     {"error": "add_hashes must be a list"})
    path = "/api/collections/%s/records/%s" % (
        urllib.parse.quote(coll, safe=""), urllib.parse.quote(rec_id, safe=""))
    rec, merged, status = _load_hash_entries(coll, rec_id, pb)
    if merged is None:
        return _send(start_response, "%d Gateway" % status,
                     {"error": "record not found"})
    hit = _HASH_CACHE.get((coll, rec_id)) or {}
    chunks = hit.get("chunks") or {}
    chunk_of = hit.get("chunk_of") or {}
    dirty = set()
    n_new = 0
    n_updated = 0
    # chunk numbers are 1-based: PB rejects number 0 as blank.
    tail = max(chunks) if chunks else 0
    for it in added:
        if not isinstance(it, dict) or not it.get("hash"):
            continue
        if it.get("update_path") and it["hash"] in merged:
            cur = merged[it["hash"]]
            if int(it.get("size") or 0) == int(cur.get("size") or 0):
                cur["path"] = it.get("path", cur.get("path"))
                cur["mtime"] = it.get("mtime", cur.get("mtime"))
                dirty.add(chunk_of.get(it["hash"], -1))
                n_updated += 1
            continue
        if it["hash"] not in merged:
            it.pop("update_path", None)
            merged[it["hash"]] = it
            while tail > 0 and len(chunks[tail]["entries"]) >= _HASH_CHUNK_SIZE:
                tail += 1
                if tail not in chunks:
                    chunks[tail] = {"id": None, "entries": []}
            if tail == 0:
                tail = 1
                chunks[tail] = {"id": None, "entries": []}
            chunks[tail]["entries"].append(it)
            chunk_of[it["hash"]] = tail
            dirty.add(tail)
            n_new += 1
    total_size = sum(int(v.get("size") or 0) for v in merged.values())
    failed = [idx for idx in sorted(dirty)
              if idx >= 0 and not _save_hash_chunk(rec_id, idx, chunks[idx], pb=pb)]
    if failed:
        _HASH_CACHE.pop((coll, rec_id), None)
        return _send(start_response, "502 Gateway",
                     {"error": "chunk save failed", "chunks": failed})
    payload = {
        "file_count": len(merged),
        "total_size": total_size,
        "updated_at": body.get("updated_at") or datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
    }
    status, out = _pb_request(
        "PATCH", path + "?fields=id,name,file_count,total_size,updated_at",
        payload, pb=pb, timeout=HASH_UPSTREAM_TIMEOUT)
    if status != 200:
        _HASH_CACHE.pop((coll, rec_id), None)
        return _send(start_response, "%d Gateway" % status,
                     out if isinstance(out, dict) else {"error": "merge failed"})
    if isinstance(rec, dict):
        rec["file_count"] = len(merged)
        rec["total_size"] = total_size
        rec["updated_at"] = payload["updated_at"]
    _HASH_CACHE[(coll, rec_id)] = {
        "rec": rec, "entries": merged, "chunk_of": chunk_of,
        "chunks": chunks, "loaded_at": time.time()}
    summary = {k: out.get(k) for k in
               ("id", "name", "file_count", "total_size", "updated_at")} \
        if isinstance(out, dict) else {}
    summary["added"] = n_new
    summary["updated_paths"] = n_updated
    return _send(start_response, "200 OK", summary)


def _load_hash_entries(coll, rec_id, pb=None):
    """Load a hash project's entries, cached briefly per record so one
    multi-batch run does not re-download the whole index on every batch.
    Storage is append-only chunks (2000 entries each) since 2026-12-11:
    a merge only rewrites the chunks it touches, and the project record
    itself only carries summary fields -- the old design rewrote an
    18MB `hashes` blob on every batch, which is what timed out under
    memory pressure (10MB is not big; rewriting it 29 times is)."""
    key = (coll, rec_id)
    now = time.time()
    hit = _HASH_CACHE.get(key)
    if hit and now - hit["loaded_at"] < _HASH_CACHE_TTL:
        probe_path = "/api/collections/%s/records/%s?fields=file_count" % (
            urllib.parse.quote(coll, safe=""),
            urllib.parse.quote(rec_id, safe=""))
        status, probe = _pb_request("GET", probe_path, pb=pb,
                                    timeout=HASH_UPSTREAM_TIMEOUT)
        if status == 200 and isinstance(probe, dict) and \
                int(probe.get("file_count") or 0) == len(hit["entries"]):
            return hit["rec"], hit["entries"], 200
        _HASH_CACHE.pop(key, None)
    path = "/api/collections/%s/records/%s" % (
        urllib.parse.quote(coll, safe=""), urllib.parse.quote(rec_id, safe=""))
    status, rec = _pb_request("GET", path, pb=pb, max_resp=64 * 1024 * 1024,
                              timeout=HASH_UPSTREAM_TIMEOUT)
    if status != 200 or not isinstance(rec, dict):
        _HASH_CACHE.pop(key, None)
        return None, None, status
    legacy = rec.get("hashes") or ""
    if legacy not in ("", "[]"):
        chunks = _migrate_legacy_hashes(rec_id, rec, pb=pb)
        if chunks is None:
            return None, None, 502
    else:
        chunks = _load_hash_chunks(rec_id, pb=pb)
        if chunks is None:
            return None, None, 502
    entries = {}
    chunk_of = {}
    for idx in sorted(chunks):
        for it in chunks[idx]["entries"]:
            if isinstance(it, dict) and it.get("hash"):
                entries[it["hash"]] = it
                chunk_of[it["hash"]] = idx
    _HASH_CACHE[key] = {"rec": rec, "entries": entries, "chunk_of": chunk_of,
                        "chunks": chunks, "loaded_at": now}
    return rec, entries, 200


def _delete_hash_chunks(proj_id, pb=None):
    """Deleting a project also deletes its chunk records."""
    chunks = _load_hash_chunks(proj_id, pb=pb)
    if not chunks:
        return
    for idx in sorted(chunks):
        cid = chunks[idx].get("id")
        if cid:
            _pb_request("DELETE", "/api/collections/%s/records/%s" % (
                _HASH_CHUNKS_COLL, cid), pb=pb, timeout=HASH_UPSTREAM_TIMEOUT)
    _HASH_CACHE.pop(("hash_projects", proj_id), None)


def _hash_summary(rec, entries):
    heads = {}
    no_head = 0
    for v in entries.values():
        h = v.get("head_mb")
        if h is None:
            no_head += 1
        else:
            heads[str(h)] = heads.get(str(h), 0) + 1
    return {"id": rec.get("id"), "name": rec.get("name"),
            "file_count": len(entries),
            "total_size": sum(int(v.get("size") or 0) for v in entries.values()),
            "updated_at": rec.get("updated_at"),
            "head_mb_counts": heads, "no_head": no_head}


def _handle_hash_check(environ, start_response, coll, rec_id, body, pb=None):
    """Server-side compare: client sends batches of hashes, server returns
    only the ones already stored (with stored path). Avoids shipping the
    whole hashes field (34k entries > 10MB response cap -> 502)."""
    want = body.get("check_hashes")
    if not isinstance(want, list) or len(want) > 5000:
        return _send(start_response, "400 Bad Request",
                     {"error": "check_hashes must be a list of <=5000"})
    rec, entries, status = _load_hash_entries(coll, rec_id, pb)
    if entries is None:
        return _send(start_response, "%d Gateway" % status,
                     {"error": "record not found"})
    existing = {}
    for h in want:
        if isinstance(h, str) and h in entries:
            e = entries[h]
            existing[h] = {"path": e.get("path", ""), "size": e.get("size"),
                           "head_mb": e.get("head_mb")}
    out = _hash_summary(rec, entries)
    out["existing"] = existing
    return _send(start_response, "200 OK", out)


def _handle_hash_export(environ, start_response, coll, rec_id, body, pb=None):
    """Paged export of stored entries for dataset download."""
    spec = body.get("export_hashes") or {}
    try:
        offset = max(0, int(spec.get("offset") or 0))
        limit = min(2000, max(1, int(spec.get("limit") or 2000)))
    except (ValueError, TypeError):
        return _send(start_response, "400 Bad Request", {"error": "bad paging"})
    rec, entries, status = _load_hash_entries(coll, rec_id, pb)
    if entries is None:
        return _send(start_response, "%d Gateway" % status,
                     {"error": "record not found"})
    vals = list(entries.values())
    out = _hash_summary(rec, entries)
    out["entries"] = vals[offset:offset + limit]
    out["offset"] = offset
    return _send(start_response, "200 OK", out)


def _handle_records(environ, start_response, method, app, coll, rec_id, spec, pb=None):
    if method not in ("GET", "POST", "PATCH", "DELETE"):
        return _send(start_response, "405 Method Not Allowed",
                     {"error": "method not allowed"})
    if method != "GET" and not spec.get("write"):
        return _send(start_response, "403 Forbidden",
                     {"error": "collection is read-only"})
    query = urllib.parse.parse_qs(
        environ.get("QUERY_STRING", ""), keep_blank_values=True)
    params = {}
    for key in ALLOWED_PARAMS:
        if key in query and query[key]:
            params[key] = query[key][0]
    if method == "GET":
        merged = _merge_filter(spec.get("fixedFilter"), params.get("filter"))
        if merged:
            params["filter"] = merged
        elif "filter" in params:
            del params["filter"]
    body = None
    if method in ("POST", "PATCH"):
        body, err = _read_body(environ)
        if err:
            return _send(start_response, "%d Error" % err,
                         {"error": "invalid body"})
        if not isinstance(body, dict):
            return _send(start_response, "400 Bad Request",
                         {"error": "object body required"})
        if method == "DELETE" and rec_id and coll == "hash_projects":
            _delete_hash_chunks(rec_id, pb=pb)
        if method == "PATCH" and rec_id and coll == "hash_projects":
            if isinstance(body.get("add_hashes"), list):
                return _handle_hash_merge(environ, start_response, coll, rec_id, body, pb)
            if isinstance(body.get("check_hashes"), list):
                return _handle_hash_check(environ, start_response, coll, rec_id, body, pb)
            if isinstance(body.get("export_hashes"), dict):
                return _handle_hash_export(environ, start_response, coll, rec_id, body, pb)
        stamp = spec.get("stampField")
        if method == "POST" and stamp and stamp not in body:
            body[stamp] = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    path = "/api/collections/%s/records" % urllib.parse.quote(coll, safe="")
    if rec_id:
        path += "/%s" % urllib.parse.quote(rec_id, safe="")
    if params:
        path += "?" + urllib.parse.urlencode(params)
    status, payload = _pb_request(method, path, body, pb=pb)
    return _send(start_response, "%d Gateway" % status, payload)


def _handle_blob(environ, start_response, method, spec, pb=None):
    coll = spec["collection"]
    key_field = spec.get("keyField", "key")
    key_value = spec.get("keyValue", "backup")
    payload_field = spec.get("payloadField", "payload")
    filt = "%s = %s" % (key_field, json.dumps(key_value))
    if method == "GET":
        path = ("/api/collections/%s/records?%s"
                % (urllib.parse.quote(coll, safe=""),
                   urllib.parse.urlencode(
                       {"filter": filt, "perPage": "1"})))
        status, payload = _pb_request("GET", path, pb=pb)
        if status != 200:
            return _send(start_response, "%d Gateway" % status, payload)
        items = payload.get("items") or []
        if not items:
            return _send(start_response, "404 Not Found",
                         {"error": "no cloud data"})
        return _send(start_response, "200 OK", items[0].get(payload_field))
    if method == "POST":
        body, err = _read_body(environ)
        if err:
            return _send(start_response, "%d Error" % err,
                         {"error": "invalid body"})
        payload = body.get("payload") if isinstance(body, dict) else body
        path = ("/api/collections/%s/records?%s"
                % (urllib.parse.quote(coll, safe=""),
                   urllib.parse.urlencode(
                       {"filter": filt, "perPage": "1",
                        "fields": "id"})))
        status, found = _pb_request("GET", path, pb=pb)
        if status != 200:
            return _send(start_response, "%d Gateway" % status, found)
        items = found.get("items") or []
        record = {key_field: key_value, payload_field: payload}
        if items:
            rid = items[0]["id"]
            status, saved = _pb_request(
                "PATCH",
                "/api/collections/%s/records/%s"
                % (urllib.parse.quote(coll, safe=""),
                   urllib.parse.quote(rid, safe="")),
                record, pb=pb)
        else:
            status, saved = _pb_request(
                "POST",
                "/api/collections/%s/records"
                % urllib.parse.quote(coll, safe=""),
                record, pb=pb)
        if status in (200, 201):
            return _send(start_response, "200 OK", {"status": "success"})
        return _send(start_response, "%d Gateway" % status, saved)
    return _send(start_response, "405 Method Not Allowed",
                 {"error": "method not allowed"})



import socket as _socket

# Per-app forwarding: LIGHTAPI_FORWARD_<APP> env var names an upstream
# lightapi base (e.g. https://app.shoc.zin7.de/web/lightapi). Forwarding
# is inert on the authoritative box (shock3) so the same code + env can
# ship to both boxes; the standby box proxies to the authoritative one.
_FORWARD_CACHE = {}


def _forward_base(app_name):
    key = "LIGHTAPI_FORWARD_" + app_name.upper().replace("-", "_")
    base = os.environ.get(key, "").rstrip("/")
    if not base:
        return ""
    if _socket.gethostname() == "shock3":
        return ""
    return base


def _handle_forward(environ, start_response, method, app_name, path):
    base = _forward_base(app_name)
    if not base:
        return None
    qs = environ.get("QUERY_STRING", "")
    url = base + "/" + path + (("?" + qs) if qs else "")
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = -1
    if length < 0 or length > MAX_BODY:
        return _send(start_response, "413 Payload Too Large",
                     {"error": "body too large"})
    body = environ["wsgi.input"].read(length) if length else b""
    req = urllib.request.Request(url, data=body or None, method=method)
    ctype = environ.get("CONTENT_TYPE")
    if ctype:
        req.add_header("Content-Type", ctype)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read(MAX_BODY + 1)
            status = resp.status
    except urllib.error.HTTPError as e:
        raw = e.read(MAX_BODY + 1)
        status = e.code
    except Exception:
        return _send(start_response, "502 Bad Gateway",
                     {"error": "forward unreachable"})
    if len(raw) > MAX_BODY:
        return _send(start_response, "502 Bad Gateway",
                     {"error": "upstream response too large"})
    try:
        payload = json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        return _send(start_response, "502 Bad Gateway",
                     {"error": "upstream bad response"})
    reason = {200: "200 OK", 201: "201 Created", 400: "400 Bad Request",
              401: "401 Unauthorized", 403: "403 Forbidden",
              404: "404 Not Found", 409: "409 Conflict",
              413: "413 Payload Too Large",
              502: "502 Bad Gateway"}.get(status, "%d Status" % status)
    return _send(start_response, reason, payload)


def application(environ, start_response):
    method = environ.get("REQUEST_METHOD", "GET")
    path = (environ.get("PATH_INFO", "/") or "/").strip("/") or "/"
    started = time.time()
    try:
        if path == "health" and method == "GET":
            return _send(start_response, "200 OK",
                         {"ok": True, "pb_up": _pb_health()})
        if path == "/" and method == "GET":
            allowlist = _load_allowlist()
            items = "".join(
                '<li><a href="%s/">%s</a></li>' % (
                    urllib.parse.quote(name, safe=""),
                    html.escape(name))
                for name in sorted(allowlist))
            page = ("<!doctype html><html lang=\"zh-CN\"><head>"
                    "<meta charset=\"utf-8\">"
                    "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
                    "<title>轻应用数据网关</title></head><body>"
                    "<h1>轻应用数据网关</h1>"
                    "<p>数据接口网关，请选择应用：</p><ul>" + items + "</ul>"
                    "</body></html>")
            return _send_html(start_response, "200 OK", page)
        parts = path.split("/")
        allowlist = _load_allowlist()
        app = allowlist.get(parts[0]) if parts else None
        if not app:
            return _send(start_response, "404 Not Found",
                         {"error": "unknown app"})
        forwarded = _handle_forward(environ, start_response, method,
                                    parts[0], path)
        if forwarded is not None:
            return forwarded
        if len(parts) >= 2 and parts[1] == "blob" and len(parts) == 2:
            spec = app.get("blob")
            if not spec or not spec.get("collection"):
                return _send(start_response, "404 Not Found",
                             {"error": "no blob endpoint"})
            pb = app.get("pb") if isinstance(app.get("pb"), dict) else None
            return _handle_blob(environ, start_response, method, spec, pb)
        if len(parts) >= 3 and parts[1] == "records":
            coll = urllib.parse.unquote(parts[2])
            spec = (app.get("collections") or {}).get(coll)
            if not spec:
                return _send(start_response, "404 Not Found",
                             {"error": "unknown collection"})
            rec_id = urllib.parse.unquote(parts[3]) if len(parts) > 3 else None
            if len(parts) > 4:
                return _send(start_response, "404 Not Found",
                             {"error": "bad path"})
            pb = app.get("pb") if isinstance(app.get("pb"), dict) else None
            return _handle_records(environ, start_response, method, app,
                                   coll, rec_id, spec, pb)
        return _send(start_response, "404 Not Found", {"error": "bad path"})
    finally:
        elapsed = (time.time() - started) * 1000
        print("lightapi %s /%s %.0fms" % (method, path, elapsed),
              flush=True)


app = application

if __name__ == "__main__":
    from wsgiref.simple_server import make_server
    port = int(os.environ.get("PORT", "0") or 0)
    if not port:
        raise SystemExit("PORT env var is required")
    httpd = make_server("127.0.0.1", port, application)
    print("lightapi listening on 127.0.0.1:%d" % port, flush=True)
    httpd.serve_forever()
