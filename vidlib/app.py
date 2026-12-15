"""视频库 (vidlib) - App Hub project.

Three layers, files never move after ingest:
  * Library (this app): media files are content-addressed by
    SHA-256. Two tables keep identity straight:
      files   - one row per distinct file (hash PK): size,
                duration, Drive path, archive status.
      entries - one row per *visible item*: display title,
                date folder (YYYY-MM), tags, source, playback
                progress. Several entries can point at one file.
    Renames and deletes touch entries only; the Drive object
    (named by hash) never moves. Orphaned files are reaped a
    week after their last entry disappears.
  * Link source (AList): loopback only; holds the Google Drive
    mount and hands signed URLs to this backend via its API.
  * Surfaces: the web UI (thumbnail wall, database search,
    watch page) and a WebDAV translation layer at /dav - the
    WebDAV tree is virtual: folders are entry months, file
    names are entry titles, every verb resolves through the
    database to a hash and then to AList. Nothing on disk and
    nothing in Drive carries an original filename.
"""

import base64
import codecs
import hashlib
import struct
import zlib
import html
import http.client
import json
import os
import queue
import random
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import unicodedata
import mimetypes
import urllib.parse
import urllib.request
from wsgiref.util import setup_testing_defaults
try:
    import feed_monitor as _feedmon
except Exception:
    _feedmon = None
try:
    import likes_zip as _likeszip
except Exception:
    _likeszip = None
try:
    import recommend as _rec
except Exception:
    _rec = None
try:
    import dedupe as _dedupe
except Exception:
    _dedupe = None

# ------------------------------------------------------------ data dirs

def _platform_data_dir():
    env = os.environ.get("DATA_DIR")
    if env:
        return env
    link = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    if os.path.isdir(link):
        return link
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), ".runtime")


DATA_DIR = _platform_data_dir()
RUNTIME_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".runtime")
DB_PATH = os.path.join(DATA_DIR, "vidlib.db")
THUMB_DIR = os.path.join(DATA_DIR, "thumbs")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
STAGING_DIR = os.path.join(RUNTIME_DIR, "staging")
CACHE_DIR = os.path.join(RUNTIME_DIR, "cache")
CRED_PATH = os.path.join(DATA_DIR, "credentials.json")
for _d in (DATA_DIR, THUMB_DIR, BACKUP_DIR, STAGING_DIR, CACHE_DIR):
    os.makedirs(_d, exist_ok=True)

PUBLIC_VIDEO_BASE = os.environ.get("VIDLIB_PUBLIC_BASE",
                                   "https://debi.su7.dpdns.org")
CHUNK_BYTES = 8 * 1024 * 1024
STAGING_BUDGET = 4 * 1024 * 1024 * 1024
SHORT_MAX_BYTES = 32 * 1024 * 1024
FULL_HASH_MAX = 32 * 1024 * 1024
CACHE_BUDGET_BYTES = 1 * 1024 * 1024 * 1024
DISK_MIN_FREE = 6 * 1024 * 1024 * 1024
ORPHAN_GRACE = 7 * 24 * 3600
VIDEO_EXTS = {"mp4", "mkv", "webm", "mov", "m4v", "avi", "ts", "flv",
              "wmv", "mpg", "mpeg", "3gp", "rmvb"}
PLAYABLE_EXTS = {"mp4", "webm", "m4v", "mov"}
IMAGE_EXTS = {"png", "jpg", "jpeg", "gif", "webp", "bmp", "avif", "svg",
              "heic", "heif", "tif", "tiff"}
AUDIO_EXTS = {"mp3", "flac", "m4a", "aac", "ogg", "opus", "wav"}


def _kind(ext):
    ext = (ext or "").lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in AUDIO_EXTS:
        return "music"
    if ext == "txt":
        return "novel"
    return "file"


_MIME_OVERRIDES = {"mkv": "video/x-matroska", "ts": "video/mp2t",
                   "flv": "video/x-flv", "wmv": "video/x-ms-wmv",
                   "rmvb": "application/vnd.rn-realmedia-vbr",
                   "m4v": "video/mp4", "3gp": "video/3gpp",
                   "mp3": "audio/mpeg", "flac": "audio/flac",
                   "m4a": "audio/mp4", "aac": "audio/aac",
                   "ogg": "audio/ogg", "opus": "audio/opus",
                   "wav": "audio/x-wav"}


def _mime_for(ext):
    ext = (ext or "").lower()
    if ext in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[ext]
    return (mimetypes.guess_type("file." + (ext or "bin"))[0]
            or "application/octet-stream")

_db_lock = threading.Lock()
_worker_started = False
_worker_lock = threading.Lock()
_dav_locks = {}
_dav_locks_lock = threading.Lock()


def _db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _db_lock, _db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS files (
            hash TEXT PRIMARY KEY,
            ext TEXT DEFAULT '',
            size INTEGER DEFAULT 0,
            duration REAL DEFAULT 0,
            width INTEGER DEFAULT 0,
            height INTEGER DEFAULT 0,
            status TEXT DEFAULT 'local',
            gpath TEXT DEFAULT '',
            error TEXT DEFAULT '',
            retries INTEGER DEFAULT 0,
            dup_count INTEGER DEFAULT 0,
            orphaned_at REAL DEFAULT 0,
            created_at REAL DEFAULT 0,
            updated_at REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hash TEXT NOT NULL,
            title TEXT NOT NULL,
            folder TEXT DEFAULT '',
            tags TEXT DEFAULT '',
            source TEXT DEFAULT '',
            play_pos REAL DEFAULT 0,
            play_count INTEGER DEFAULT 0,
            created_at REAL DEFAULT 0,
            updated_at REAL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_entries_folder
            ON entries(folder);
        CREATE INDEX IF NOT EXISTS idx_entries_hash
            ON entries(hash);
        CREATE TABLE IF NOT EXISTS kv (
            key TEXT PRIMARY KEY, value TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS playnow_state (
            bid TEXT PRIMARY KEY,
            seen_at REAL DEFAULT 0,
            mark INTEGER DEFAULT 0,
            mark_at REAL DEFAULT 0,
            play_pos REAL DEFAULT 0,
            title TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS zip_state (
            zid TEXT PRIMARY KEY,
            seen_at REAL DEFAULT 0,
            mark INTEGER DEFAULT 0,
            mark_at REAL DEFAULT 0,
            play_pos REAL DEFAULT 0,
            title TEXT DEFAULT ''
        );
        """)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "videos" in tables:
            count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            if count == 0:
                for row in conn.execute("SELECT * FROM videos").fetchall():
                    conn.execute(
                        "INSERT OR IGNORE INTO files(hash, ext, size, "
                        "duration, width, height, status, gpath, error, "
                        "retries, dup_count, created_at, updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (row["hash"], row["ext"], row["size"],
                         row["duration"], row["width"], row["height"],
                         row["status"], row["gpath"], row["error"],
                         row["retries"], row["dup_count"],
                         row["created_at"], row["updated_at"]))
                    folder = time.strftime(
                        "%Y-%m", time.localtime(row["created_at"] or 0))
                    conn.execute(
                        "INSERT INTO entries(hash, title, folder, tags, "
                        "source, play_pos, play_count, created_at, "
                        "updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (row["hash"], row["title"], folder, row["tags"],
                         row["source"], row["play_pos"], row["play_count"],
                         row["created_at"], row["updated_at"]))
            conn.execute("ALTER TABLE videos RENAME TO videos_legacy")
        _ecols = {r[1] for r in conn.execute(
            "PRAGMA table_info(entries)")}
        if "seen_at" not in _ecols:
            conn.execute(
                "ALTER TABLE entries ADD COLUMN seen_at "
                "REAL DEFAULT 0")
            conn.execute(
                "UPDATE entries SET seen_at = updated_at "
                "WHERE play_count > 0")
        if "mark" not in _ecols:
            conn.execute(
                "ALTER TABLE entries ADD COLUMN mark "
                "INTEGER NOT NULL DEFAULT 0")
        if "mark_at" not in _ecols:
            conn.execute(
                "ALTER TABLE entries ADD COLUMN mark_at "
                "REAL DEFAULT 0")
        # ---- v2: resource library. Kinds on files, libraries
        # on entries, novel index/read state, file category
        # rules. Everything below is idempotent.
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS libraries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            kind TEXT NOT NULL,
            prefix TEXT DEFAULT '',
            is_default INTEGER DEFAULT 0,
            created_at REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS novel_meta (
            hash TEXT PRIMARY KEY,
            encoding TEXT DEFAULT '',
            char_count INTEGER DEFAULT 0,
            chapters TEXT DEFAULT '[]',
            updated_at REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS novel_read (
            entry_id INTEGER PRIMARY KEY,
            chapter INTEGER DEFAULT 0,
            offset INTEGER DEFAULT 0,
            percent REAL DEFAULT 0,
            updated_at REAL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS file_categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            exts TEXT DEFAULT '',
            sort INTEGER DEFAULT 0,
            builtin INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS novel_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            author TEXT DEFAULT '',
            status TEXT DEFAULT 'unrated',
            note TEXT DEFAULT '',
            dislike_reason TEXT DEFAULT '',
            like_tags TEXT DEFAULT '',
            like_text TEXT DEFAULT '',
            link TEXT DEFAULT '',
            created_at REAL DEFAULT 0,
            updated_at REAL DEFAULT 0
        );
        """)
        _ncols = {r[1] for r in conn.execute(
            "PRAGMA table_info(novel_meta)")}
        if "title_len" not in _ncols:
            conn.execute(
                "ALTER TABLE novel_meta ADD COLUMN title_len "
                "INTEGER DEFAULT 0")
        if "split_stats" not in _ncols:
            conn.execute(
                "ALTER TABLE novel_meta ADD COLUMN split_stats "
                "TEXT DEFAULT ''")
        _fcols = {r[1] for r in conn.execute(
            "PRAGMA table_info(files)")}
        if "kind" not in _fcols:
            conn.execute(
                "ALTER TABLE files ADD COLUMN kind "
                "TEXT DEFAULT 'video'")
        if "category" not in _fcols:
            conn.execute(
                "ALTER TABLE files ADD COLUMN category "
                "TEXT DEFAULT ''")
        if "artist" not in _fcols:
            conn.execute(
                "ALTER TABLE files ADD COLUMN artist "
                "TEXT DEFAULT ''")
        if "album" not in _fcols:
            conn.execute(
                "ALTER TABLE files ADD COLUMN album "
                "TEXT DEFAULT ''")
        if "bit_rate" not in _fcols:
            conn.execute(
                "ALTER TABLE files ADD COLUMN bit_rate "
                "INTEGER DEFAULT 0")
        if "library_id" not in _ecols:
            conn.execute(
                "ALTER TABLE entries ADD COLUMN library_id "
                "INTEGER DEFAULT 0")
        if "orig_name" not in _ecols:
            conn.execute(
                "ALTER TABLE entries ADD COLUMN orig_name "
                "TEXT DEFAULT ''")
            # Backfill legacy rows with the codebase's own
            # notion of the original filename (title + "." +
            # ext, cf. _mark_filename) so the upload name
            # precheck can hit pre-existing entries too.
            for _r in conn.execute(
                    "SELECT e.id AS id, e.title AS title, "
                    "f.ext AS ext FROM entries e "
                    "JOIN files f ON f.hash = e.hash").fetchall():
                conn.execute(
                    "UPDATE entries SET orig_name = ? "
                    "WHERE id = ?",
                    (_r["title"] + (
                        "." + _r["ext"] if _r["ext"] else ""),
                     _r["id"]))
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_entries_lib_orig "
                "ON entries(library_id, orig_name)")
        for _k, _n, _p in (("video", "默认库", "视频/默认库"),
                           ("image", "默认库", "图片"),
                           ("novel", "默认库", "小说"),
                           ("file", "默认库", "文件"),
                           ("music", "默认库", "音乐")):
            if conn.execute(
                    "SELECT id FROM libraries WHERE kind = ? "
                    "AND is_default = 1", (_k,)).fetchone() is None:
                conn.execute(
                    "INSERT INTO libraries(name, kind, prefix, "
                    "is_default, created_at) VALUES(?,?,?,1,?)",
                    (_n, _k, _p, time.time()))
        if conn.execute(
                "SELECT value FROM kv WHERE key = 'schema_v2'"
        ).fetchone() is None:
            for _r in conn.execute(
                    "SELECT hash, ext FROM files").fetchall():
                conn.execute(
                    "UPDATE files SET kind = ? WHERE hash = ?",
                    (_kind(_r["ext"]), _r["hash"]))
            _defs = {r["kind"]: r["id"] for r in conn.execute(
                "SELECT id, kind FROM libraries "
                "WHERE is_default = 1")}
            for _r in conn.execute(
                    "SELECT e.id AS id, f.kind AS kind FROM entries e "
                    "JOIN files f ON f.hash = e.hash "
                    "WHERE e.library_id = 0").fetchall():
                conn.execute(
                    "UPDATE entries SET library_id = ? WHERE id = ?",
                    (_defs.get(_r["kind"], 0), _r["id"]))
            conn.execute(
                "INSERT OR REPLACE INTO kv(key, value) "
                "VALUES('schema_v2', '1')")
        if conn.execute(
                "SELECT COUNT(*) c FROM file_categories"
        ).fetchone()["c"] == 0:
            for _i, (_n, _e, _b) in enumerate((
                    ("安装包", "apk exe msi dmg ipa pkg deb rpm", 0),
                    ("压缩包", "zip 7z rar tar gz bz2 xz", 0),
                    ("镜像", "iso img bin cue", 0),
                    ("文档", "pdf doc docx xls xlsx ppt pptx odt "
                             "rtf csv md", 0),
                    ("其他", "", 1))):
                conn.execute(
                    "INSERT INTO file_categories(name, exts, sort, "
                    "builtin) VALUES(?,?,?,?)", (_n, _e, _i, _b))


init_db()


def kv_get(key, default=""):
    with _db() as conn:
        row = conn.execute("SELECT value FROM kv WHERE key = ?",
                           (key,)).fetchone()
    return row["value"] if row else default


def _libraries(kind=None):
    with _db() as conn:
        if kind:
            return conn.execute(
                "SELECT * FROM libraries WHERE kind = ? "
                "ORDER BY is_default DESC, id", (kind,)).fetchall()
        return conn.execute(
            "SELECT * FROM libraries "
            "ORDER BY kind, is_default DESC, id").fetchall()


def _default_library(kind):
    with _db() as conn:
        return conn.execute(
            "SELECT * FROM libraries WHERE kind = ? "
            "AND is_default = 1 ORDER BY id LIMIT 1",
            (kind,)).fetchone()


def _library_by_id(library_id):
    try:
        library_id = int(library_id)
    except Exception:
        return None
    with _db() as conn:
        return conn.execute(
            "SELECT * FROM libraries WHERE id = ?",
            (library_id,)).fetchone()


def _resolve_library_id(kind, library_id):
    """The library an entry belongs to: the requested one when
    it exists and matches the kind, else the kind's default."""
    lib = _library_by_id(library_id) if library_id else None
    if lib is not None and lib["kind"] == kind:
        return lib["id"]
    d = _default_library(kind)
    return d["id"] if d else 0


def _file_categories():
    with _db() as conn:
        return conn.execute(
            "SELECT * FROM file_categories ORDER BY sort, id"
        ).fetchall()


def _norm_exts(text):
    seen = []
    for e in re.split(r"[\s,，;；]+", text or ""):
        e = e.strip().lower().lstrip(".")
        if e and e not in seen:
            seen.append(e)
    return " ".join(seen)


def _novel_chapter_spans(meta):
    """Stored chapters are {t, o}; expand to {t, o, e} spans using
    the next chapter's offset (or the total char count)."""
    raw = (meta or {}).get("chapters") or []
    total = (meta or {}).get("char_count") or 0
    spans = []
    for i, c in enumerate(raw):
        o = c.get("o", 0)
        e = raw[i + 1].get("o", total) if i + 1 < len(raw) else total
        spans.append({"t": c.get("t", ""), "o": o, "e": e})
    return spans


def _category_for_ext(ext):
    """Match an extension against the editable category rules;
    the rule with an empty extension list is the fallback, so
    an unknown future format can never fail ingest."""
    ext = (ext or "").lower()
    fallback = "其他"
    for r in _file_categories():
        exts = {e.strip().lower() for e in re.split(
            r"[\s,，;；]+", r["exts"] or "") if e.strip()}
        if not exts:
            fallback = r["name"]
        elif ext in exts:
            return r["name"]
    return fallback


def _entry_library(hash_):
    with _db() as conn:
        row = conn.execute(
            "SELECT library_id FROM entries WHERE hash = ? "
            "ORDER BY id LIMIT 1", (hash_,)).fetchone()
    if row and row["library_id"]:
        return _library_by_id(row["library_id"])
    return None


def _target_gpath(row):
    """The single place physical Drive paths are composed:
    category -> library/category -> month -> hash name, so a
    future storage switch can move one category, one library
    or one month as a unit."""
    month = _folder_of(row["created_at"] or time.time())
    name = row["hash"] + "." + (row["ext"] or "bin")
    kind = row["kind"] or "video"
    if kind == "video":
        lib = _entry_library(row["hash"])
        prefix = (lib["prefix"] if lib and lib["prefix"]
                  else "视频/默认库")
        return "/" + prefix.strip("/") + "/" + month + "/" + name
    if kind == "image":
        return "/图片/" + month + "/" + name
    if kind == "novel":
        return "/小说/" + month + "/" + name
    if kind == "music":
        return "/音乐/" + month + "/" + name
    return ("/文件/" + (row["category"] or "其他") + "/"
            + month + "/" + name)


def kv_set(key, value):
    with _db() as conn:
        conn.execute("INSERT INTO kv(key, value) VALUES(?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (key, value))


# ------------------------------------------------------- credentials
# Import-only credential store (values are never rendered back):
#   alist_base / alist_user / alist_pass - this app -> AList
#   google_* - AList -> Drive (client id/secret + refresh token)
#   dav_salt / dav_pass_hash - WebDAV Basic password (hashed)

def _load_creds():
    try:
        with open(CRED_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save_creds(creds):
    tmp = CRED_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(creds, fh, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CRED_PATH)


def _cred(key, env_key=None):
    if env_key and os.environ.get(env_key):
        return os.environ[env_key]
    return _load_creds().get(key) or ""


def dav_password_set(password):
    creds = _load_creds()
    salt = secrets.token_hex(8)
    creds["dav_salt"] = salt
    creds["dav_pass_hash"] = hashlib.sha256(
        (salt + password).encode("utf-8")).hexdigest()
    _save_creds(creds)


def dav_password_check(password):
    creds = _load_creds()
    salt = creds.get("dav_salt") or ""
    want = creds.get("dav_pass_hash") or ""
    if not salt or not want:
        return False
    got = hashlib.sha256((salt + password).encode("utf-8")).hexdigest()
    return secrets.compare_digest(got, want)


# ------------------------------------------------------------ AList

class AlistError(Exception):
    pass


class AlistClient:
    def __init__(self):
        self._token = None
        self._token_at = 0.0

    def base(self):
        return (_cred("alist_base", "ALIST_BASE")
                or "http://127.0.0.1:5244").rstrip("/")

    def _raw(self, method, path, payload=None, headers=None, timeout=30):
        url = self.base() + path
        data = None
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method,
                                     headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            try:
                return json.loads(exc.read().decode("utf-8", "replace"))
            except Exception:
                raise AlistError("AList HTTP %s" % exc.code)
        except Exception as exc:
            raise AlistError("AList 不可达：%s" % str(exc)[:100])

    def login(self, force=False):
        if (not force and self._token
                and time.time() - self._token_at < 40 * 3600):
            return self._token
        user = _cred("alist_user", "ALIST_USER") or "admin"
        password = _cred("alist_pass", "ALIST_PASS")
        if not password:
            raise AlistError("尚未配置 AList 管理员密码（见管理页）。")
        out = self._raw("POST", "/api/auth/login",
                        {"username": user, "password": password})
        token = (out.get("data") or {}).get("token")
        if not token:
            raise AlistError("AList 登录失败：%s"
                             % (out.get("message") or "未知错误"))
        self._token = token
        self._token_at = time.time()
        return token

    def api(self, method, path, payload=None, timeout=30):
        token = self.login()
        out = self._raw(method, path, payload,
                        headers={"Authorization": token}, timeout=timeout)
        if out.get("code") == 401:
            token = self.login(force=True)
            out = self._raw(method, path, payload,
                            headers={"Authorization": token},
                            timeout=timeout)
        if out.get("code") not in (200, 0, None):
            raise AlistError("AList %s：%s"
                             % (path, out.get("message") or out.get("code")))
        return out.get("data")

    # -- storage ----------------------------------------------------
    def storages(self):
        data = self.api("GET", "/api/admin/storage/list")
        if isinstance(data, dict):
            return data.get("content") or []
        return data or []

    def drive_storage(self):
        for st in self.storages():
            if st.get("mount_path") == "/":
                return st
        return None

    def storage_ready(self):
        st = self.drive_storage()
        return bool(st) and st.get("status") == "work"

    def ensure_drive_storage(self, refresh_token, root_folder_id="",
                             client_id="", client_secret=""):
        addition = json.dumps({
            "root_folder_id": root_folder_id or "",
            "client_id": client_id or "",
            "client_secret": client_secret or "",
            "refresh_token": refresh_token,
            "chunk_size": 5,
        })
        st = self.drive_storage()
        if st:
            payload = dict(st)
            payload["addition"] = addition
            payload["status"] = "work"
            self.api("POST", "/api/admin/storage/update", payload)
            return "updated"
        self.api("POST", "/api/admin/storage/create", {
            "mount_path": "/", "order": 0, "driver": "GoogleDrive",
            "cache_expiration": 30, "status": "work",
            "addition": addition,
        })
        return "created"

    # -- files --------------------------------------------------------
    def _rel(self, path):
        return (path or "").strip().lstrip("/")

    def fs_list(self, path, timeout=30):
        data = self.api("POST", "/api/onedrive/list",
                        {"path": self._rel(path)}, timeout=timeout) or {}
        out = []
        for f in data.get("files") or []:
            name = f.get("name") or ""
            out.append({"name": name.rstrip("/"), "size": f.get("size", 0),
                        "is_dir": bool(f.get("is_dir")) or name.endswith("/"),
                        "modified": str(f.get("mtime") or "")})
        return out

    def fs_get(self, path):
        rel = self._rel(path)
        parent, _, name = rel.rpartition("/")
        for item in self.fs_list(parent):
            if item.get("name") == name and not item.get("is_dir"):
                return {"size": item.get("size", 0),
                        "modified": item.get("modified", "")}
        raise AlistError("object not found")

    def fs_mkdir(self, path):
        return {}

    def fs_remove(self, dir_path, names):
        for n in names:
            rel = (self._rel(dir_path).rstrip("/") + "/" + n).lstrip("/")
            self.api("POST", "/api/onedrive/remove", {"name": rel})
        return {}

    def fs_move(self, src_dir, dst_dir, names):
        for n in names:
            src = (self._rel(src_dir).rstrip("/") + "/" + n).lstrip("/")
            dst = (self._rel(dst_dir).rstrip("/") + "/" + n).lstrip("/")
            self.api("POST", "/api/onedrive/move", {"src": src, "dst": dst})
        return {}

    def upload_file(self, local_path, remote_path):
        token = self.login()
        size = os.path.getsize(local_path)
        parsed = urllib.parse.urlparse(self.base())
        conn = http.client.HTTPConnection(parsed.hostname, parsed.port,
                                          timeout=600)
        try:
            conn.putrequest("PUT", "/api/onedrive/put")
            conn.putheader("Authorization", token)
            conn.putheader("File-Path", urllib.parse.quote(self._rel(remote_path), safe="/"))
            conn.putheader("Content-Type", "application/octet-stream")
            conn.putheader("Content-Length", str(size))
            conn.endheaders()
            with open(local_path, "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    conn.send(chunk)
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", "replace")
            if resp.status != 200:
                raise AlistError("OD put HTTP %s" % resp.status)
            out = json.loads(body)
            if out.get("code") != 200:
                raise AlistError("OD put failed")
        finally:
            conn.close()

def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(1024 * 1024)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


_SAMPLE = 1024 * 1024


def _file_digest(path):
    """Dedupe key for a staged file. Up to FULL_HASH_MAX the
    file is hashed in full (exact dedupe). Above that, a
    sampled digest - the size plus the first, middle and last
    1 MiB - keeps ingest CPU flat (~0.03 s) instead of ~7 s
    per GiB on this single-core box. A false duplicate would
    need the same size AND identical content at all three
    sample points."""
    size = os.path.getsize(path)
    if size <= FULL_HASH_MAX:
        return _sha256_file(path)
    h = hashlib.sha256()
    h.update(str(size).encode())
    with open(path, "rb") as fh:
        for off in (0, (size - _SAMPLE) // 2, size - _SAMPLE):
            fh.seek(off)
            h.update(fh.read(_SAMPLE))
    return h.hexdigest()


def _probe(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_format", "-show_streams", path],
            capture_output=True, timeout=60)
        info = json.loads(out.stdout.decode("utf-8", "replace") or "{}")
    except Exception:
        return {}
    result = {"duration": 0.0, "width": 0, "height": 0}
    fmt = info.get("format") or {}
    try:
        result["duration"] = float(fmt.get("duration") or 0)
    except Exception:
        pass
    for stream in info.get("streams") or []:
        if stream.get("codec_type") == "video":
            result["width"] = int(stream.get("width") or 0)
            result["height"] = int(stream.get("height") or 0)
            if not result["duration"]:
                try:
                    result["duration"] = float(stream.get("duration") or 0)
                except Exception:
                    pass
            break
    return result


def _make_thumb(video_path, hash_):
    out_path = os.path.join(THUMB_DIR, hash_ + ".jpg")
    if os.path.exists(out_path):
        return True
    meta = _probe_cache.get(hash_) or {}
    duration = meta.get("duration") or 0
    seek = max(0.0, min(3.0, duration / 3.0)) if duration else 1.0
    try:
        res = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", "%.2f" % seek, "-i", video_path,
             "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "5",
             out_path, "-y"],
            capture_output=True, timeout=60)
        return res.returncode == 0 and os.path.exists(out_path)
    except Exception:
        return False


_probe_cache = {}


def _make_image_thumb(path, hash_):
    out_path = os.path.join(THUMB_DIR, hash_ + ".jpg")
    if os.path.exists(out_path):
        return True
    try:
        res = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", path, "-frames:v", "1",
             "-vf", "scale=480:-2", "-q:v", "5", out_path, "-y"],
            capture_output=True, timeout=60)
        return res.returncode == 0 and os.path.exists(out_path)
    except Exception:
        return False


def _probe_audio(path):
    """ffprobe for audio files: duration, bit rate and the
    common format tags (title / artist / album)."""
    result = {"duration": 0.0, "bit_rate": 0, "title": "",
              "artist": "", "album": ""}
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_format", path],
            capture_output=True, timeout=60)
        info = json.loads(out.stdout.decode("utf-8", "replace")
                          or "{}")
    except Exception:
        return result
    fmt = info.get("format") or {}
    try:
        result["duration"] = float(fmt.get("duration") or 0)
    except Exception:
        pass
    try:
        result["bit_rate"] = int(fmt.get("bit_rate") or 0)
    except Exception:
        pass
    tags = {}
    for k, v in (fmt.get("tags") or {}).items():
        tags[str(k).lower()] = v
    result["title"] = str(tags.get("title") or "").strip()
    result["artist"] = str(tags.get("artist") or "").strip()
    result["album"] = str(tags.get("album") or "").strip()
    return result


def _make_cover_thumb(path, hash_):
    """Extract the embedded cover image of an audio file, if
    it has one; pure audio without art yields no thumbnail
    (the frontend placeholder takes over)."""
    out_path = os.path.join(THUMB_DIR, hash_ + ".jpg")
    if os.path.exists(out_path):
        return True
    try:
        res = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", path, "-frames:v", "1",
             "-vf", "scale=320:-2", "-q:v", "5", out_path, "-y"],
            capture_output=True, timeout=60)
        ok = (res.returncode == 0 and os.path.exists(out_path)
              and os.path.getsize(out_path) > 0)
        if not ok and os.path.exists(out_path):
            os.unlink(out_path)
        return ok
    except Exception:
        return False


# ------------------------------------------------------------- novels

NOVEL_TEXT_DIR = os.path.join(RUNTIME_DIR, "novel_text")
os.makedirs(NOVEL_TEXT_DIR, exist_ok=True)

# Runtime cache TTL (user ruling 2026-12-08): .runtime is scratch only.
# Files older than 3 days are deleted automatically; anything still
# needed is re-created on demand (re-extracted from the zip).
RUNTIME_CACHE_TTL_SECONDS = 3 * 24 * 3600
_last_runtime_prune = 0.0

def _prune_runtime_cache():
    """Delete .runtime cache files older than the TTL.

    Covers the video cache, the staging area and the decoded novel
    texts. Hourly guard: at most one sweep per hour per worker.
    """
    global _last_runtime_prune
    now = time.time()
    if now - _last_runtime_prune < 3600:
        return
    _last_runtime_prune = now
    cutoff = now - RUNTIME_CACHE_TTL_SECONDS
    for d in (CACHE_DIR, STAGING_DIR, NOVEL_TEXT_DIR):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            p = os.path.join(d, name)
            try:
                if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                    os.unlink(p)
            except OSError:
                pass


_MONTH_RE = re.compile(r"\d{4}-\d{2}")


# ------------------------------------------------- AI title config
_AI_DEFAULT_MODEL = "google/gemini-2.5-flash"


def _ai_title_config():
    """(key, model, enabled) for AI title delimitation. The
    key is import-only in credentials.json (openrouter_key);
    the model name and the on/off switch are plain kv
    settings."""
    return (_cred("openrouter_key"),
            kv_get("ai_title_model") or _AI_DEFAULT_MODEL,
            kv_get("ai_title_enabled") == "1")


def _ai_cfg_if_active():
    key, model, enabled = _ai_title_config()
    if key and enabled:
        return {"key": key, "model": model,
                "batch": _ai_batch_size()}
    return None


# ------------------------------------------------------ chapter split
# Smart chapter splitting. Matching runs on a normalized detection
# copy (full-width chars folded to half-width, strictly one char to
# one char, so offsets stay valid for the original text); titles
# and body are always sliced from the original text. Anchors are
# separator runs / symbol-only lines and chapter heads (the Nth
# chapter pattern or a special name); embedded titles are
# delimited by structural breaks, a per-book inferred title
# length, or a fixed char count after the head. All title
# lengths are PURE char counts (see _is_pure_char): letters and
# numbers count, punctuation / symbols / spaces never do, so a
# count-based delimitation skips decoration inside the span and
# extends into the following text until the count is met.
# Stored titles are purified to pure chars only. As a last
# resort an AI model can judge the lengths of titles no rule
# can delimit (see _ai_delimit_batch).

_CH_NUM = "0-9零〇一二三四五六七八九十百千万两壹贰叁肆伍陆柒捌玖拾佰仟"
_HEAD_RE = re.compile(r"第([" + _CH_NUM + r"]+)[章节回卷部集篇话幕季]")
_LINE_TITLE_RE = re.compile(
    r"^\s*(第[" + _CH_NUM + r"]+[章节回卷部集篇话幕]"
    r"|序章|序言|前言|楔子|引子|引言|后记|尾声|终章|大结局|外传|番外[^\s]{0,6})")
_SEP_RUN_RE = re.compile(r"(?:[*※◇◆][ \t]*){3,}")
_SYMBOL_LINE_RE = re.compile(r"^[*※◇◆\-—–=~_#·•… ]+$")
_SPECIAL_RE = re.compile(r"(序章|序言|前言|楔子|引子|引言|后记|尾声|终章|大结局|外传|番外)")
_TITLE_WINDOW = 60
_TITLE_MAX_AFTER = 20
_TITLE_FALLBACK = 20
_TITLE_DEFAULT_N = 4
_SEP_GAP_MAX = 40
_MERGE_MIN = 200
_MECH_MIN_CHARS = 50000
_MECH_SPAN = 9000

# Punctuation / symbols / spaces that may sit between a chapter
# head and its title ( \u3001\uff0c\uff0e\uff1a\uff1b\u300c\u300d\u300e\u300f\u30fb\u2026 ):
# decoration, not title chars. They never count toward a
# title length (pure-char semantics), and purification drops
# them from the stored title altogether.
_LEAD_PUNCT = "\u3001\uff0c\uff0e\uff1a\uff1b\u300c\u300d\u300e\u300f\u30fb\u2026 ,.:;\t "
_AI_WINDOW = 24
# Head recovery for bare anchors: a separator chapter whose
# own head the strict head pattern rejected (a corrupted
# numeral char, say) may still carry its head in the first
# chars of its fragment, right behind the decoration field.
# The scan only crosses decoration (non-pure chars) and the
# recovered span is the loose shape of a head: the head char
# plus up to _RECOVER_INNER_MAX arbitrary chars plus the
# chapter char, the numeral inside never validated. Real
# books stack separator fields up to about 52 chars, so the
# scan window is 64; the binding guard is that nothing but
# decoration may precede the head.
_RECOVER_SCAN = 64
_RECOVER_INNER_MAX = 6

_FW_TABLE = {0x3000: 0x20}
for _fw_i in range(0x21, 0x7F):
    _FW_TABLE[_fw_i + 0xFEE0] = _fw_i
_FW_TABLE = str.maketrans(_FW_TABLE)

_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
              "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
              "壹": 1, "贰": 2, "叁": 3, "肆": 4, "伍": 5, "陆": 6,
              "柒": 7, "捌": 8, "玖": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000,
             "拾": 10, "佰": 100, "仟": 1000}


def _cn2num(s):
    """Arabic or Chinese numeral string -> int, else None."""
    if not s:
        return None
    if s.isdigit():
        try:
            return int(s)
        except Exception:
            return None
    total = 0
    section = 0
    num = None
    for ch in s:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if unit == 10000:
                total += (section + (num or 0)) * unit
                section = 0
            else:
                section += (1 if num is None else num) * unit
            num = None
        else:
            return None
    result = total + section + (num or 0)
    return result if result > 0 else None


def _normalize_detect(text):
    """1:1 full-width -> half-width folding, detection only."""
    return text.translate(_FW_TABLE)


def _lead_punct_len(norm, pos):
    """Length of the punctuation / symbol / space run at pos
    in the detection copy: the decoration between a chapter
    head and its title proper. Skipped before any fixed or
    inferred title length is counted, and before an AI title
    window is cut."""
    j = pos
    n = len(norm)
    while j < n and norm[j] in _LEAD_PUNCT:
        j += 1
    return j - pos


def _is_pure_char(ch):
    """A pure title char: a letter or a number in the Unicode
    sense (CJK ideographs are Lo; full-width digits and
    letters count as themselves). Punctuation, symbols,
    spaces and other decoration are not pure: they never
    count toward a title length and never survive in a
    stored chapter title."""
    return unicodedata.category(ch)[:1] in ("L", "N")


def _pure_len(s):
    """How many pure chars a string contains."""
    return sum(1 for ch in s if _is_pure_char(ch))


def _purify_title(t):
    """A stored chapter title reduced to its pure chars:
    punctuation, symbols, spaces and decoration dropped,
    so a chapter name is nothing but text and numbers."""
    if not t:
        return ""
    return "".join(ch for ch in t if _is_pure_char(ch))


def _pure_take_end(norm, start, k, bound):
    """Offset just past the k-th pure char at/after start in
    the detection copy (offsets are 1:1 with the original
    text). Non-pure chars inside the span are skipped: they
    do not count, so a count-based title extends forward
    until k pure chars are gathered. The scan never crosses
    bound (the next anchor, or the text end); a span with
    fewer than k pure chars ends just past its last pure
    char (at start when it has none)."""
    if k <= 0:
        return start
    bound = min(bound, len(norm))
    end = start
    seen = 0
    j = start
    while j < bound:
        if _is_pure_char(norm[j]):
            seen += 1
            end = j + 1
            if seen >= k:
                break
        j += 1
    return end


def _match_head(norm, j):
    """Chapter head at position j in the detection copy:
    (head_end, num) or None; num is None for special names
    (序章 / 楔子 / 番外 etc.)."""
    m = _HEAD_RE.match(norm, j)
    if m:
        return m.end(), _cn2num(m.group(1))
    m = _SPECIAL_RE.match(norm, j)
    if m:
        return m.end(), None
    return None


def _recover_head(norm, o):
    """Loose head recovery at a bare anchor: skip the
    decoration field at o (non-pure chars only, at most
    _RECOVER_SCAN of them); when the first pure char is the
    head char and the chapter char follows within
    _RECOVER_INNER_MAX arbitrary chars, the span between
    them is a recovered head, returned as (hs, he). The
    numeral inside is never validated: a corrupted char
    there is exactly what the strict pattern rejected.
    None when the fragment does not open with such a head
    (plain prose, or decoration longer than the scan)."""
    n = len(norm)
    j = o
    while j < n and j - o < _RECOVER_SCAN \
            and not _is_pure_char(norm[j]):
        j += 1
    if j >= n or norm[j] != "第":
        return None
    for e in range(j + 2,
                   min(j + 2 + _RECOVER_INNER_MAX, n)):
        if norm[e] == "章":
            return j, e + 1
    return None


def _pure_chars_from(norm, start, bound):
    """The first _AI_WINDOW pure chars at/after start in the
    detection copy, gathered without crossing bound:
    non-pure chars are skipped, never counted, exactly the
    window a boundary-selection candidate is judged on."""
    out = []
    j = start
    bound = min(bound, len(norm))
    while j < bound and len(out) < _AI_WINDOW:
        if _is_pure_char(norm[j]):
            out.append(norm[j])
        j += 1
    return "".join(out)


def _seg_words(s):
    """jieba word list tiling s exactly, or None when jieba
    is unavailable, raises, or its tokens do not reassemble
    into s. Callers treat None as no segmentation: the
    chapter falls back, splitting never breaks over it."""
    if not s:
        return None
    try:
        import jieba
        try:
            jieba.setLogLevel(60)
        except Exception:
            pass
        words = [w for w in jieba.cut(s) if w]
    except Exception:
        return None
    if not words or "".join(words) != s:
        return None
    return words


def _strong_title_end(norm, hs, he):
    """Structural end of an embedded title: earliest newline,
    else earliest sentence punctuation, within the window and
    at most _TITLE_MAX_AFTER chars past the head. None when the
    title is glued to the body without a usable break."""
    window = norm[hs:hs + _TITLE_WINDOW]
    for marks in ("\n", "。！？!?"):
        best = None
        for mk in marks:
            i = window.find(mk)
            if i >= 0 and (best is None or i < best):
                best = i
        if best is not None and hs + best - he <= _TITLE_MAX_AFTER:
            return hs + best
    return None


def _comma_title_end(norm, hs, he):
    """Weak structural end: a comma shortly after the head
    (full-width commas fold to half-width in the detection
    copy, so both forms are searched)."""
    best = None
    for mk in ("，", ","):
        i = norm.find(mk, hs, hs + _TITLE_WINDOW)
        if i >= 0 and (best is None or i < best):
            best = i
    if best is not None and best - he <= _TITLE_MAX_AFTER:
        return best
    return None


def _is_symbol_line(nstrip):
    """A line made only of separator glyphs (a printed divider:
    ***, ※※※, ---, ———, ===, ◇◇◇ ...)."""
    if len(nstrip) < 3 or not _SYMBOL_LINE_RE.match(nstrip):
        return False
    return sum(1 for ch in nstrip if ch not in " \t") >= 3


def _first_fragment(text, start):
    """Auto-title fragment after a bare separator: the first
    pure chars (at most 12) of the chapter's first sentence.
    The leading separator field (stars / spaces / newlines,
    possibly several printed lines of it) is skipped first,
    so a decorative header can never leak into the name."""
    seg = text[start:start + 400]
    j = 0
    while j < len(seg) and not _is_pure_char(seg[j]):
        j += 1
    seg = seg[j:]
    cut = len(seg)
    for mk in "。！？\n":
        i = seg.find(mk)
        if 0 <= i < cut:
            cut = i
    out = []
    for ch in seg[:cut]:
        if _is_pure_char(ch):
            out.append(ch)
            if len(out) >= 12:
                break
    return "".join(out)


def _forced_title(text, norm, start, idx):
    """Forced chapter title for markerless books: the opening
    sentence at the split position, cut at the first sentence
    symbol (at a separator symbol when it runs long) and
    capped at 16 pure chars, behind a 第N章 head."""
    n = len(text)
    k = start
    skipped = 0
    while k < n and skipped < 200 and not _is_pure_char(norm[k]):
        k += 1
        skipped += 1
    end = min(n, k + 300)
    for q in range(k, end):
        if norm[q] in _TITLE_SENT_SYMS or norm[q] == "\n":
            end = q
            break
    if _pure_len(norm[k:end]) > 16:
        for q in range(k, end):
            if _pure_len(norm[k:q]) >= 8 and norm[q] in _TITLE_SEP_SYMS:
                end = q
                break
    end = _pure_take_end(norm, k, 16, end)
    body = _purify_title(text[k:end])
    return "第%d章%s" % (idx, body)


def _split_mechanical(text):
    """Forced chapters for a long markerless book: cut every
    ~9000 chars at the nearest paragraph / sentence boundary
    and title each chapter with its opening sentence."""
    chapters = []
    norm = _normalize_detect(text)
    n = len(text)
    start = 0
    idx = 1
    while n - start > _MECH_SPAN:
        target = start + _MECH_SPAN
        lo = max(start + 1000, target - 1500)
        hi = min(n, target + 1500)
        cut = -1
        for marks in ("\n", "。！？!?"):
            best = None
            for p in range(lo, hi):
                if text[p] in marks and (
                        best is None
                        or abs(p - target) < abs(best - target)):
                    best = p
            if best is not None:
                cut = best + 1
                break
        if cut < 0:
            cut = target
        chapters.append({"t": _forced_title(text, norm, start, idx), "o": start})
        idx += 1
        start = cut
        while start < n and text[start] in "\r\n":
            start += 1
        if start >= n:
            break
    if start < n and (not chapters or chapters[-1]["o"] != start):
        chapters.append({"t": _forced_title(text, norm, start, idx), "o": start})
    return chapters or [{"t": "正文", "o": 0}]




_TITLE_SENT_SYMS = "。！？；!?;"
_TITLE_SEP_SYMS = "，,、：:—–·…|/\\()（）【】《》<>“”‘’\"\' \t\u00a0"


def _split_keyword_rescue(text):
    """Last-resort chapter extraction for books the smart
    splitter could not anchor: line-initial chapter heads
    (第…章 and friends, specials included) become chapters;
    the title after the head is cut at the first sentence
    symbol, at a separator symbol when the remainder runs
    long, and capped at 30 pure chars. Anchors closer than
    _MERGE_MIN chars to the previous one are dropped, which
    also collapses table-of-contents listings."""
    norm = _normalize_detect(text)
    n = len(text)
    chapters = []
    last_o = -_MERGE_MIN
    pos = 0
    for line in text.splitlines(keepends=True):
        lend = pos + len(line)
        j = pos
        skipped = 0
        while j < lend and skipped <= 8 and not _is_pure_char(norm[j]):
            j += 1
            skipped += 1
        if norm[j:j + 2] == "正文":
            j += 2
            while j < lend and not _is_pure_char(norm[j]):
                j += 1
        if j < lend:
            hd = _match_head(norm, j)
            if hd and pos - last_o >= _MERGE_MIN:
                he = hd[0]
                keyword = _purify_title(text[j:he])
                k = he
                while k < lend and norm[k] in _LEAD_PUNCT:
                    k += 1
                end = lend
                for q in range(k, lend):
                    if norm[q] in _TITLE_SENT_SYMS:
                        end = q
                        break
                if _pure_len(norm[k:end]) > 12:
                    for q in range(k, end):
                        if norm[q] in _TITLE_SEP_SYMS:
                            end = q
                            break
                end = _pure_take_end(norm, k, 16, end)
                rest = _purify_title(text[k:end])
                chapters.append({"t": (keyword + rest)[:36], "o": pos})
                last_o = pos
        pos = lend
    if len(chapters) < 3:
        glued = _split_glued_heads(text, norm)
        if glued:
            return glued
        return None
    if chapters[0]["o"] > 0:
        chapters.insert(0, {"t": "正文", "o": 0})
    return chapters


def _rescue_title(text, norm, hs, he, bound, keyword=None):
    if keyword is None:
        keyword = _purify_title(text[hs:he])
    k = he
    while k < bound and norm[k] in _LEAD_PUNCT:
        k += 1
    end = bound
    for q in range(k, bound):
        if norm[q] in _TITLE_SENT_SYMS:
            end = q
            break
    if _pure_len(norm[k:end]) > 12:
        for q in range(k, end):
            if norm[q] in _TITLE_SEP_SYMS:
                end = q
                break
    end = _pure_take_end(norm, k, 16, end)
    return (keyword + _purify_title(text[k:end]))[:36]


def _split_glued_heads(text, norm):
    """Heads glued mid-line behind symbols or metadata runs
    (…【书名】第六章…, 字数：7167第八章…): accept only a
    strictly increasing chapter-number sequence of at
    least three, spaced by _MERGE_MIN, so body mentions
    of chapter numbers cannot fabricate chapters."""
    cands = []
    for m in re.finditer(r"[（(]([0-9]{1,4}|[" + _CH_NUM + r"]{1,4})[）)]", norm):
        hs = m.start()
        if hs == 0:
            continue
        prev = norm[hs - 1]
        if _is_pure_char(prev) and not prev.isdigit():
            continue
        num = _cn2num(m.group(1))
        if num is None:
            continue
        lend = norm.find("\n", hs)
        if lend < 0:
            lend = len(norm)
        cands.append((hs, m.end(), num, lend, "第" + m.group(1) + "章"))
    for m in _HEAD_RE.finditer(norm):
        hs = m.start()
        if hs == 0:
            continue
        prev = norm[hs - 1]
        if _is_pure_char(prev) and not prev.isdigit():
            if not (prev == "日" and hs >= 2 and norm[hs - 2].isdigit()):
                continue
        num = _cn2num(m.group(1))
        if num is None:
            continue
        lend = norm.find("\n", hs)
        if lend < 0:
            lend = len(norm)
        cands.append((hs, m.end(), num, lend, None))
    pos = 0
    for line in text.splitlines(keepends=True):
        lend = pos + len(line)
        raw = norm[pos:lend].rstrip("\r\n")
        stripped = raw.strip()
        base = pos + (len(raw) - len(raw.lstrip()))
        if stripped.startswith("正文"):
            base += 2
            while base < lend and norm[base] in " 	 ":
                base += 1
        seg = norm[base:lend]
        mm = re.match(r"【([0-9]{1,4})】", seg)
        if mm is None and _pure_len(seg) <= 34:
            mm = re.match(r"([0-9]{1,4})[ \t\u00a0]+\S", seg)
        if mm is None and _pure_len(seg) <= 34:
            mm = re.match(r"([" + _CH_NUM + r"]{1,3})[ \t\u00a0]+\S", seg)
        if mm is not None:
            num = _cn2num(mm.group(1))
            if num is not None:
                cands.append((base, base + mm.end(), num, lend,
                              "第" + mm.group(1) + "章"))
        pos = lend
    cands.sort()
    chapters = []
    last_o = -_MERGE_MIN
    last_num = 0
    for hs, he, num, lend, kw in cands:
        if num <= last_num or hs - last_o < _MERGE_MIN:
            continue
        chapters.append({"t": _rescue_title(text, norm, hs, he, lend, kw),
                         "o": hs})
        last_o = hs
        last_num = num
    if len(chapters) < 3:
        return None
    if chapters[0]["o"] > 0:
        chapters.insert(0, {"t": "正文", "o": 0})
    return chapters


def _txt_junk_ratio(text):
    if not text:
        return 0.0
    junk = 0
    for ch in text:
        if ch == "�" or (unicodedata.category(ch) == "Cc"
                          and ch not in "\t\r\n"):
            junk += 1
    return junk / len(text)


def _repair_mojibake(text):
    """Repair a mixed-encoding book: UTF-8 headings over a
    GBK body whose bytes partly survived as valid UTF-8
    two-byte sequences (Cyrillic/Armenian-looking chars)
    and partly as U+FFFD. Per line, map the surviving
    two-byte chars back to their original GBK bytes and
    decode as GB18030; keep the line only when it gains
    CJK characters. Bytes already replaced by U+FFFD in
    the source stay lost and show as ?."""
    def _cjk(s):
        return sum(1 for c in s if "\u4e00" <= c <= "\u9fff")
    out = []
    for line in text.splitlines(keepends=True):
        weird = sum(1 for c in line
                    if c == "\ufffd" or "\u0400" <= c <= "\u07ff")
        if not weird:
            out.append(line)
            continue
        buf = bytearray()
        for c in line:
            o = ord(c)
            if o < 128:
                buf.append(o)
            elif o == 0xFFFD:
                buf.append(0x3F)
            elif o < 0x800:
                buf.extend(c.encode("utf-8"))
            else:
                buf.extend(c.encode("gb18030", "replace"))
        fixed = bytes(buf).decode("gb18030", "replace")
        out.append(fixed if _cjk(fixed) > _cjk(line) else line)
    return "".join(out)


def _decode_txt(raw):
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        try:
            return raw.decode("utf-16"), "utf-16"
        except Exception:
            pass
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", "replace"), "utf-8"
    try:
        text = raw.decode("utf-8")
        if _txt_junk_ratio(text) > 0.001:
            try:
                alt = raw.decode("gb18030")
                if _txt_junk_ratio(alt) < _txt_junk_ratio(text):
                    return alt, "gb18030"
            except UnicodeDecodeError:
                pass
            fixed = _repair_mojibake(text)
            if _txt_junk_ratio(fixed) < _txt_junk_ratio(text):
                return fixed, "gb18030"
        return text, "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gb18030"), "gb18030"
    except UnicodeDecodeError:
        return raw.decode("utf-8", "replace"), "utf-8"


_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_AI_BATCH_DEFAULT = 10
_AI_MAX_WORKERS = 4
_AI_MARK = "（AI）"
_AI_RAW_KEEP = 2000
_AI_MAX_TOKENS_BASE = 40
_AI_MAX_TOKENS_PER_ITEM = 16
_AI_MAX_TOKENS_CAP = 512
_AI_RESP_BYTES_PER_ITEM = 256
_AI_RESP_BYTES_SLACK = 2048
_AI_RESP_CHUNK = 8192
_AI_PAIR_RE = re.compile(r"(\d{1,6})\s*[:：]\s*(\d{1,3})")
_AI_SYSTEM = (
    "你是小说章节标题定界助手。用户会给出带序号的文字片段，每条都"
    "是一章开头处标题与正文连排在一起的片段：标题在前，正文紧随"
    "其后，中间没有标点或换行。请判断每条片段中属于标题的字数："
    "字数只数文字（汉字、字母、数字），片段里混入的标点、符号、"
    "空格都不算字。标题是简短的名称性短语，正文是叙述句子的开始。逐条回答，每行"
    "一条，格式为「序号:字数」，序号与用户给出的序号相同；只输出"
    "这些行，不要输出任何其他文字。\n"
    "示例：片段「101: 江湖夜雨十年灯他推开客栈的门」中，标题是"
    "「江湖夜雨十年灯」共 7 字，应回答「101:7」；片段「102: 归乡"
    "他背着行囊沿着山路往回走」中，标题是「归乡」共 2 字，应回答"
    "「102:2」。")


def _ai_batch_size():
    """Configured AI batch size (kv ai_title_batch); the
    code default applies when unset or invalid."""
    try:
        v = int(kv_get("ai_title_batch") or "")
    except Exception:
        return _AI_BATCH_DEFAULT
    if v <= 0:
        return _AI_BATCH_DEFAULT
    return min(50, v)


def _ai_parse_batch(content, batch):
    """Tolerant per-batch reply parsing. Primary: explicit
    id:length pairs, aligned by id. Fallbacks when no pair
    matches a batch id: pair values in reply order (when
    their count equals the batch size), then all integers
    in the text (same count condition). Returns {id: k}
    with batch ids only; k still needs range validation."""
    want = [it["id"] for it in batch]
    pairs = []
    for m in _AI_PAIR_RE.finditer(content or ""):
        try:
            pairs.append((int(m.group(1)), int(m.group(2))))
        except Exception:
            pass
    by_id = {}
    for i, k in pairs:
        if i in want and i not in by_id:
            by_id[i] = k
    if by_id:
        return by_id
    if pairs and len(pairs) == len(batch):
        return {it["id"]: k for it, (_i, k) in zip(batch, pairs)}
    ints = []
    for x in re.findall(r"\d+", content or ""):
        try:
            ints.append(int(x))
        except Exception:
            pass
    if ints and len(ints) == len(batch):
        return {it["id"]: k for it, k in zip(batch, ints)}
    return {}


def _ai_max_tokens(n):
    """Request-side reply budget for one batch. A batch
    reply is one short id:length line per item, so the
    allowance scales with the batch size under a hard cap
    that also guards a bogus batch-size configuration."""
    try:
        n = int(n)
    except Exception:
        n = 1
    return min(_AI_MAX_TOKENS_CAP, _AI_MAX_TOKENS_BASE
               + _AI_MAX_TOKENS_PER_ITEM * max(1, n))


def _ai_resp_bytes(n):
    """Read-side hard cap, in bytes, on one batch response:
    the JSON envelope plus one short reply line per item,
    with slack. A reply anywhere near this cap is already
    far outside the expected shape (runaway generation,
    loops, long refusals); reading stops at the cap and
    the batch fails instead of consuming the whole reply."""
    try:
        n = int(n)
    except Exception:
        n = 1
    return _AI_RESP_BYTES_SLACK + _AI_RESP_BYTES_PER_ITEM * max(1, n)


def _ai_ask_batch(batch, key, model):
    """One OpenRouter chat-completions call for one small
    batch of title windows (each window starts at its
    title's first char: chapter head and leading
    punctuation already skipped). Returns (lengths, raw,
    error): lengths maps item id -> judged length
    (range-validated) and may be partial or empty; raw is
    the model's reply text (truncated), or None when the
    request itself failed; error is a short reason or
    None. Never raises; the key only travels in the
    Authorization header. The reply size is bounded on
    both sides: the request disables reasoning (a
    reasoning model otherwise spends thousands of hidden
    reasoning tokens before the tiny visible answer,
    dwarfing the reply and eating any token budget),
    carries a max_tokens budget scaled to the batch, and
    the response is read under a byte cap; a reply that
    overruns the cap is cut off
    mid-read (connection closed) and the batch fails with
    an over-limit reason, keeping only the in-cap prefix
    as raw."""
    listing = "\n".join("%d: %s" % (it["id"], it["window"])
                        for it in batch)
    payload = {"model": model, "temperature": 0,
               "max_tokens": _ai_max_tokens(len(batch)),
               "reasoning": {"effort": "none"},
               "messages": [
                   {"role": "system", "content": _AI_SYSTEM},
                   {"role": "user", "content": listing}]}
    try:
        req = urllib.request.Request(
            _OPENROUTER_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": "Bearer " + key,
                     "Content-Type": "application/json"})
        cap = _ai_resp_bytes(len(batch))
        buf = bytearray()
        over = False
        with urllib.request.urlopen(req, timeout=90) as resp:
            while True:
                chunk = resp.read(min(_AI_RESP_CHUNK,
                                      cap + 1 - len(buf)))
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > cap:
                    over = True
                    break
        if over:
            prefix = bytes(buf[:cap]).decode("utf-8", "replace")
            return {}, prefix[:_AI_RAW_KEEP], "AI 输出超限终止"
        data = json.loads(bytes(buf).decode("utf-8"))
        content = data["choices"][0]["message"]["content"] or ""
    except Exception as exc:
        return {}, None, "AI 请求失败：%s" % str(exc)[:120]
    raw = content[:_AI_RAW_KEEP]
    got = _ai_parse_batch(content, batch)
    if not got:
        return {}, raw, "AI 返回不可解析"
    out = {}
    winlen = {it["id"]: len(it["window"]) for it in batch}
    for i, k in got.items():
        if (isinstance(k, int) and not isinstance(k, bool)
                and 1 <= k <= winlen.get(i, _AI_WINDOW)):
            out[i] = k
    if not out:
        return {}, raw, "AI 返回全部越界"
    return out, raw, None


def _ai_delimit_batch(items, key, model,
                      batch_size=_AI_BATCH_DEFAULT):
    """Protocol v2: judge title lengths for unique windows
    in small numbered batches. items is a list of
    {"id", "window"} with unique windows and stable ids
    (the candidate's chapter number where available).
    Batches are independent requests and run concurrently
    (up to _AI_MAX_WORKERS in flight); each batch keeps its
    own tolerant parsing, fallback and raw record, and the
    records are reassembled in batch order, so the outcome
    is identical to running the batches one by one. Only
    the HTTP calls and parsing run in worker threads; the
    aggregation here is single-threaded. Returns
    (results, batches): results maps id -> validated
    length for the items the model settled; batches is a
    per-batch record {"ids", "raw", "error"} kept for
    observability (the raw reply text is what v1 never
    surfaced). A failed batch only leaves its own items
    unsettled. Never raises."""
    results = {}
    batches = []
    if not items:
        return results, batches
    try:
        bs = int(batch_size)
    except Exception:
        bs = _AI_BATCH_DEFAULT
    bs = max(1, min(50, bs))
    chunks = [items[s:s + bs] for s in range(0, len(items), bs)]
    slots = [None] * len(chunks)

    def run(pair):
        i, batch = pair
        try:
            got, raw, err = _ai_ask_batch(batch, key, model)
        except Exception as exc:
            # _ai_ask_batch never raises by contract; keep
            # the batch-isolation guarantee regardless.
            got, raw, err = {}, None, (
                "AI 请求失败：%s" % str(exc)[:120])
        return i, got, {"ids": [it["id"] for it in batch],
                        "raw": raw, "error": err}

    if len(chunks) > 1:
        from concurrent.futures import ThreadPoolExecutor
        workers = min(_AI_MAX_WORKERS, len(chunks))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for i, got, rec in ex.map(run, enumerate(chunks)):
                slots[i] = (got, rec)
    else:
        for pair in enumerate(chunks):
            i, got, rec = run(pair)
            slots[i] = (got, rec)
    for got, rec in slots:
        results.update(got)
        batches.append(rec)
    return results, batches


_AI_BOUND_SYSTEM = (
    "你是小说章节标题定界助手。用户会给出带序号的若干条片段，"
    "每条是一个章节的开头：先是章首（如「第土四章」，章首里可"
    "能有个别错字，不用管它），紧跟着是标题与正文连排在一起"
    "的文字：标题在前，正文紧随其后，中间没有标点或换行。"
    "每条的候选文字已经按词切分并逐词编号。请判断每条的标题"
    "在第几个词之后结束：标题是简短的名称性短语，正文是叙述"
    "句子的开始。逐条回答，每行一条，格式为「序号:界号」，"
    "序号与用户给出的序号相同；只输出这些行，不要输出任何"
    "其他文字。\n"
    "示例：片段「101: 章首：「第三章」候选（已分词编号）："
    "[1]江湖 [2]夜雨 [3]十年 [4]灯 [5]他 [6]推开 [7]客栈」中，"
    "标题是「江湖夜雨十年灯」，在第 4 个词之后结束，应回答"
    "「101:4」。")


def _ai_ask_bounds(batch, key, model):
    """One OpenRouter call for one small batch of recovered
    head boundary items (each item carries its head span and
    its candidate window already segmented into numbered
    words). Returns (bounds, raw, error): bounds maps item
    id -> chosen word boundary (range-validated against the
    item's word count) and may be partial or empty; raw is
    the model's reply text (truncated), or None when the
    request itself failed; error is a short reason or None.
    Same transport discipline as _ai_ask_batch: reasoning
    off, a max_tokens budget scaled to the batch, and a
    byte cap on the read with an over-limit abort. Never
    raises; the key only travels in the Authorization
    header."""
    listing = "\n".join(
        "%d: 章首：「%s」候选（已分词编号）：%s"
        % (it["id"], it["head"], it["numbered"])
        for it in batch)
    payload = {"model": model, "temperature": 0,
               "max_tokens": _ai_max_tokens(len(batch)),
               "reasoning": {"effort": "none"},
               "messages": [
                   {"role": "system", "content": _AI_BOUND_SYSTEM},
                   {"role": "user", "content": listing}]}
    try:
        req = urllib.request.Request(
            _OPENROUTER_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": "Bearer " + key,
                     "Content-Type": "application/json"})
        cap = _ai_resp_bytes(len(batch))
        buf = bytearray()
        over = False
        with urllib.request.urlopen(req, timeout=90) as resp:
            while True:
                chunk = resp.read(min(_AI_RESP_CHUNK,
                                      cap + 1 - len(buf)))
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > cap:
                    over = True
                    break
        if over:
            prefix = bytes(buf[:cap]).decode("utf-8", "replace")
            return {}, prefix[:_AI_RAW_KEEP], "AI 输出超限终止"
        data = json.loads(bytes(buf).decode("utf-8"))
        content = data["choices"][0]["message"]["content"] or ""
    except Exception as exc:
        return {}, None, "AI 请求失败：%s" % str(exc)[:120]
    raw = content[:_AI_RAW_KEEP]
    got = _ai_parse_batch(content, batch)
    if not got:
        return {}, raw, "AI 返回不可解析"
    out = {}
    nwords = {it["id"]: it["nwords"] for it in batch}
    for i, k in got.items():
        if (isinstance(k, int) and not isinstance(k, bool)
                and 1 <= k <= nwords.get(i, 0)):
            out[i] = k
    if not out:
        return {}, raw, "AI 返回全部越界"
    return out, raw, None


def _ai_delimit_bounds(items, key, model,
                       batch_size=_AI_BATCH_DEFAULT):
    """Boundary selection for recovered heads: judge, in
    small numbered batches under the same concurrency and
    per-batch isolation as _ai_delimit_batch, after which
    word each item's title ends. items is a list of
    {"id", "head", "numbered", "nwords"} with stable unique
    ids. Returns (results, batches) with the same shapes as
    _ai_delimit_batch: results maps id -> validated word
    boundary for the items the model settled; a failed
    batch only leaves its own items unsettled. Never
    raises."""
    results = {}
    batches = []
    if not items:
        return results, batches
    try:
        bs = int(batch_size)
    except Exception:
        bs = _AI_BATCH_DEFAULT
    bs = max(1, min(50, bs))
    chunks = [items[s:s + bs] for s in range(0, len(items), bs)]
    slots = [None] * len(chunks)

    def run(pair):
        i, batch = pair
        try:
            got, raw, err = _ai_ask_bounds(batch, key, model)
        except Exception as exc:
            got, raw, err = {}, None, (
                "AI 请求失败：%s" % str(exc)[:120])
        return i, got, {"ids": [it["id"] for it in batch],
                        "raw": raw, "error": err}

    if len(chunks) > 1:
        from concurrent.futures import ThreadPoolExecutor
        workers = min(_AI_MAX_WORKERS, len(chunks))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for i, got, rec in ex.map(run, enumerate(chunks)):
                slots[i] = (got, rec)
    else:
        for pair in enumerate(chunks):
            i, got, rec = run(pair)
            slots[i] = (got, rec)
    for got, rec in slots:
        results.update(got)
        batches.append(rec)
    return results, batches


def _split_chapters_full(text, fixed_n=0, ai_cfg=None,
                         ai_all_glued=False, defer_ai=False,
                         ai_only_offsets=None):
    """Chapter splitting with a breakdown of how each title
    was delimited. Returns (chapters, stats, ai_debug):
    stats counts delimitation methods per anchor (pre-merge)
    as rule / ai / fixed, or a mechanical count when the
    whole book fell back to mechanical segmentation;
    ai_debug carries per-candidate detail for the admin
    dry-run test. ai_cfg is {"key", "model"} or None.
    defer_ai runs the rules only (any ai_cfg is ignored and
    no AI request is made) and instead marks the chapters
    AI could still improve: they carry a "pend" flag here
    and stats gains an ai_pending count. ai_only_offsets
    restricts AI candidacy to anchors at those offsets
    (the deferred pass for one book, run on first read)."""
    if defer_ai:
        ai_cfg = None
    norm = _normalize_detect(text)
    n = len(text)
    claimed = bytearray(n)
    anchors = []    # {"o","hs","he","num","title","ahl"}

    def claim(a, b):
        b = min(n, b)
        if b > a:
            claimed[a:b] = b"\x01" * (b - a)

    def gap_head(e):
        j = e
        while j < n and j - e <= _SEP_GAP_MAX and norm[j] in " \t\r\n":
            j += 1
        if j < n:
            hd = _match_head(norm, j)
            if hd:
                return j, hd[0], hd[1]
        return None

    def bare(o):
        return {"o": o, "hs": None, "he": None, "num": None,
                "title": None, "ahl": None}

    # Pass 1: inline separator runs (asterisk / ※ / ◇◆ groups).
    # A chapter head right after the run (same line or immediately
    # following) starts the chapter at the run; a bare run also
    # starts a chapter and gets an auto title below.
    for m in _SEP_RUN_RE.finditer(norm):
        s, e = m.start(), m.end()
        gh = gap_head(e)
        if gh:
            j, he, num = gh
            anchors.append({"o": s, "hs": j, "he": he, "num": num,
                            "title": None, "ahl": None})
            claim(s, j + _TITLE_WINDOW)
        else:
            anchors.append(bare(s))
            claim(s, e)

    # Pass 2: line pass — symbol-only separator lines, whole-line
    # titles, and paragraph-style lines starting with a head.
    pos = 0
    for line in text.splitlines(keepends=True):
        lend = pos + len(line)
        raw = line.rstrip("\r\n")
        stripped = raw.strip()
        nstrip = norm[pos:lend].rstrip("\r\n").strip()
        head_pos = pos + (len(raw) - len(raw.lstrip()))
        if stripped and not (head_pos < n and claimed[head_pos]):
            if _is_symbol_line(nstrip):
                gh = gap_head(lend)
                if gh:
                    j, he, num = gh
                    anchors.append({"o": pos, "hs": j, "he": he,
                                    "num": num, "title": None,
                                    "ahl": None})
                    claim(pos, j + _TITLE_WINDOW)
                else:
                    anchors.append(bare(pos))
                    claim(pos, lend)
            elif _LINE_TITLE_RE.match(norm[pos:lend].rstrip("\r\n")):
                hd = _match_head(norm, head_pos)
                if len(stripped) <= 60:
                    anchors.append({
                        "o": pos, "hs": head_pos,
                        "he": hd[0] if hd else None,
                        "num": hd[1] if hd else None,
                        "title": stripped[:80],
                        "tend": pos + len(raw),
                        "ahl": (_pure_len(stripped[:80]
                                          [hd[0] - head_pos:])
                                if hd else None)})
                elif hd:
                    anchors.append({"o": pos, "hs": head_pos,
                                    "he": hd[0], "num": hd[1],
                                    "title": None, "ahl": None})
        pos = lend

    anchors.sort(key=lambda c: c["o"])
    dedup = []
    for a in anchors:
        if dedup and dedup[-1]["o"] == a["o"]:
            if dedup[-1]["title"] is None and a["title"] is not None:
                dedup[-1] = a
            continue
        dedup.append(a)
    anchors = dedup

    stats = {"rule": 0, "ai": 0, "fixed": 0, "mechanical": 0,
             "chapters": 0, "model": None, "fallback": None}
    debug = []
    debug_by_idx = {}

    # Head recovery: a bare anchor whose fragment opens with
    # a loosely shaped head (corrupted numeral, decoration
    # the gap scan could not cross) is promoted to a
    # recovered head. Recovered heads are delimited only by
    # boundary selection further down; when that cannot
    # settle one (no AI, no segmentation, a failed batch),
    # the anchor is demoted back to bare and keeps the auto
    # title it would have had today.
    recovered_n = 0
    recovered_idx = set()
    for idx, a in enumerate(anchors):
        if a["hs"] is None:
            rec = _recover_head(norm, a["o"])
            if rec and idx + 1 < len(anchors) \
                    and rec[1] > anchors[idx + 1]["o"]:
                # The head lies past the next anchor: it is
                # that chapter's head, not this one's (a
                # stack of separator fields before one head
                # promotes only the closest anchor).
                rec = None
            if rec:
                a["hs"], a["he"] = rec
                a["recovered"] = True
                recovered_idx.add(idx)
                num = _cn2num(norm[rec[0] + 1:rec[1] - 1])
                if num is not None:
                    a["num"] = num
                recovered_n += 1
    if recovered_n:
        stats["recovered"] = recovered_n

    # Mechanical fallback: smart splitting found almost nothing
    # in a long book.
    if len(anchors) < 3 and n > _MECH_MIN_CHARS:
        rescue = _split_keyword_rescue(text)
        if rescue:
            stats["rescue"] = len(rescue)
            stats["chapters"] = len(rescue)
            return rescue, stats, debug
        chs = _split_mechanical(text)
        chs = [{"t": _purify_title(c["t"]), "o": c["o"]}
               for c in chs]
        stats["mechanical"] = len(chs)
        stats["chapters"] = len(chs)
        return chs, stats, debug

    # Resolve embedded titles: strong structural breaks first;
    # the after-head lengths they yield feed a per-book median
    # inference for titles glued to the body without a break.
    for a in anchors:
        if a["title"] is None and a["hs"] is not None \
                and not a.get("recovered"):
            end = _strong_title_end(norm, a["hs"], a["he"])
            if end is not None:
                a["title"] = text[a["hs"]:end].strip()[:60]
                a["how"] = "rule"
                a["tend"] = end
                a["ahl"] = _pure_len(norm[a["he"]:end])
    ahls = sorted(a["ahl"] for a in anchors
                  if a["ahl"] is not None and a["num"] is not None)
    num_anchors = sum(1 for a in anchors
                      if a["hs"] is not None and a["num"] is not None
                      and not a.get("recovered"))
    inferred = None
    if len(ahls) >= 3 and len(ahls) * 2 >= num_anchors:
        mid = len(ahls) // 2
        inferred = (ahls[mid] if len(ahls) % 2
                    else int((ahls[mid - 1] + ahls[mid]) / 2 + 0.5))
    # AI candidates: embedded titles still unsettled. In a
    # real split, titles the inference can settle are not
    # candidates; the dry-run test passes ai_all_glued=True
    # to judge every glued title. Each window is cut on the
    # detection copy starting at the title's first char
    # (head and leading punctuation already skipped), and a
    # returned length k is a PURE char count: the title end
    # is where the k-th pure char after the head sits in the
    # original text (symbols inside the span are skipped,
    # never counted).
    ai_map = {}
    if ai_cfg:
        stats["model"] = ai_cfg.get("model") or ""
        cand = []
        for idx, a in enumerate(anchors):
            if a["title"] is not None or a["hs"] is None \
                    or a.get("recovered"):
                continue
            if (not ai_all_glued and a["num"] is not None
                    and inferred):
                continue
            if ai_only_offsets is not None \
                    and a["o"] not in ai_only_offsets:
                continue
            lead = _lead_punct_len(norm, a["he"])
            window = norm[a["he"] + lead:
                          a["he"] + lead + _AI_WINDOW]
            if window:
                cand.append((idx, lead, window))
        if cand:
            # Protocol v2: identical windows are asked once
            # and the verdict maps back to every copy; the
            # rest go in small numbered batches, so a bad
            # batch can only hurt its own items.
            uniq = []
            by_win = {}
            used_ids = set()
            synth = 900000
            for ci, (idx, lead, window) in enumerate(cand):
                ent = by_win.get(window)
                if ent is None:
                    num = anchors[idx]["num"]
                    if num is not None and num not in used_ids:
                        uid = num
                    else:
                        while synth in used_ids:
                            synth += 1
                        uid = synth
                        synth += 1
                    used_ids.add(uid)
                    ent = {"id": uid, "members": []}
                    by_win[window] = ent
                    uniq.append(ent)
                ent["members"].append(ci)
            items = [{"id": e["id"],
                      "window": cand[e["members"][0]][2]}
                     for e in uniq]
            results, batches = _ai_delimit_batch(
                items, ai_cfg.get("key") or "",
                ai_cfg.get("model") or "",
                ai_cfg.get("batch") or _AI_BATCH_DEFAULT)
            raw_by_id = {}
            reasons = []
            for b in batches:
                for i in b["ids"]:
                    raw_by_id[i] = b["raw"]
                if b["error"] and b["error"] not in reasons:
                    reasons.append(b["error"])
            stats["ai_batches"] = [
                {"ids": b["ids"],
                 "raw": (b["raw"] or "")[:300] or None,
                 "error": b["error"]} for b in batches]
            unresolved = 0
            for e in uniq:
                k = results.get(e["id"])
                raw = raw_by_id.get(e["id"])
                for ci in e["members"]:
                    idx, lead, window = cand[ci]
                    if k is not None:
                        he_i = anchors[idx]["he"]
                        bnd = (anchors[idx + 1]["o"]
                               if idx + 1 < len(anchors) else n)
                        ai_map[idx] = _pure_take_end(
                            norm, he_i, k, max(bnd, he_i))
                    else:
                        unresolved += 1
                    debug_by_idx[idx] = {
                        "o": anchors[idx]["o"],
                        "num": anchors[idx]["num"],
                        "window": window,
                        "ai_len": k,
                        "ai_raw": (raw or "")[:1000] or None,
                        "ai_title": None}
            if unresolved:
                reasons.append(
                    "AI %d 项未判，已单独回退" % unresolved)
            if reasons:
                stats["fallback"] = "；".join(reasons[:3])
        debug = [debug_by_idx[i] for i in sorted(debug_by_idx)]

    # Boundary selection for recovered heads: the candidate
    # window after the recovered head is segmented into
    # numbered words and the model picks the word boundary
    # the title ends at, instead of counting raw chars over
    # a head the rules could not even recognise. A chapter
    # the model settles is applied below; every other
    # recovered anchor is demoted back to bare there and
    # keeps its auto title, so a recovered chapter can never
    # end up worse than it is today.
    bound_map = {}
    if ai_cfg:
        stats["model"] = ai_cfg.get("model") or ""
        rec_cand = []
        for idx, a in enumerate(anchors):
            if not a.get("recovered") or a["title"] is not None:
                continue
            if ai_only_offsets is not None \
                    and a["o"] not in ai_only_offsets:
                continue
            bnd = (anchors[idx + 1]["o"]
                   if idx + 1 < len(anchors) else n)
            pure = _pure_chars_from(norm, a["he"],
                                    max(bnd, a["he"]))
            words = _seg_words(pure) if pure else None
            if words and len(words) >= 2:
                rec_cand.append((idx, pure, words))
        if rec_cand:
            used_ids = set()
            synth = 800000
            items = []
            meta_by_id = {}
            for idx, pure, words in rec_cand:
                while synth in used_ids:
                    synth += 1
                uid = synth
                used_ids.add(uid)
                synth += 1
                numbered = " ".join(
                    "[%d]%s" % (i, w)
                    for i, w in enumerate(words, 1))
                items.append({
                    "id": uid,
                    "head": text[anchors[idx]["hs"]:
                                 anchors[idx]["he"]],
                    "numbered": numbered,
                    "nwords": len(words)})
                meta_by_id[uid] = (idx, pure, words)
            results, rbatches = _ai_delimit_bounds(
                items, ai_cfg.get("key") or "",
                ai_cfg.get("model") or "",
                ai_cfg.get("batch") or _AI_BATCH_DEFAULT)
            raw_by_id = {}
            reasons = []
            for b in rbatches:
                for i in b["ids"]:
                    raw_by_id[i] = b["raw"]
                if b["error"] and b["error"] not in reasons:
                    reasons.append(b["error"])
            stats["ai_batches"] = (stats.get("ai_batches")
                                   or []) + [
                {"ids": b["ids"],
                 "raw": (b["raw"] or "")[:300] or None,
                 "error": b["error"]} for b in rbatches]
            unresolved = 0
            for it in items:
                idx, pure, words = meta_by_id[it["id"]]
                k = results.get(it["id"])
                pure_k = None
                if k is not None:
                    pure_k = sum(len(w) for w in words[:k])
                    he_i = anchors[idx]["he"]
                    bnd = (anchors[idx + 1]["o"]
                           if idx + 1 < len(anchors) else n)
                    bound_map[idx] = _pure_take_end(
                        norm, he_i, pure_k, max(bnd, he_i))
                else:
                    unresolved += 1
                debug_by_idx[idx] = {
                    "o": anchors[idx]["o"],
                    "num": anchors[idx]["num"],
                    "window": pure,
                    "ai_len": pure_k,
                    "ai_raw": (raw_by_id.get(it["id"])
                               or "")[:1000] or None,
                    "ai_title": None}
            if unresolved:
                reasons.append(
                    "AI %d 项未判，已单独回退" % unresolved)
            if reasons:
                prev = stats.get("fallback")
                stats["fallback"] = "；".join(
                    ([prev] if prev else []) + reasons[:3])
            debug = [debug_by_idx[i] for i in sorted(debug_by_idx)]

    for idx, a in enumerate(anchors):
        if not a.get("recovered"):
            continue
        if idx in bound_map:
            a["title"] = text[a["hs"]:bound_map[idx]].strip()[:60]
            a["tend"] = bound_map[idx]
            a["how"] = "ai"
            a["rec_ok"] = True
        else:
            a["hs"] = None
            a["he"] = None
            a.pop("recovered", None)

    # Deferred-pass bare chapters (ai_only_offsets mode
    # only, i.e. the on-read completion pass for one marked
    # book): a bare anchor has no head for either protocol,
    # but its auto title is a blind slice of the opening
    # sentence, so the char-count protocol judges where the
    # opening fragment should end. The fragment is applied
    # by the numbering loop below; a chapter the model does
    # not settle keeps its auto title and stays pending.
    if ai_cfg and ai_only_offsets is not None:
        bare_cand = []
        for idx, a in enumerate(anchors):
            if a["hs"] is not None or a["title"] is not None \
                    or idx in recovered_idx:
                continue
            if a["o"] not in ai_only_offsets:
                continue
            j = a["o"]
            while j < n and not _is_pure_char(norm[j]):
                j += 1
            if j >= n:
                continue
            window = norm[j:j + _AI_WINDOW]
            if window:
                bare_cand.append((idx, j, window))
        if bare_cand:
            stats["model"] = ai_cfg.get("model") or ""
            used_ids = set()
            synth = 700000
            items = []
            meta_by_id = {}
            for idx, j, window in bare_cand:
                while synth in used_ids:
                    synth += 1
                uid = synth
                used_ids.add(uid)
                synth += 1
                items.append({"id": uid, "window": window})
                meta_by_id[uid] = (idx, j, window)
            results, bbatches = _ai_delimit_batch(
                items, ai_cfg.get("key") or "",
                ai_cfg.get("model") or "",
                ai_cfg.get("batch") or _AI_BATCH_DEFAULT)
            raw_by_id = {}
            reasons = []
            for b in bbatches:
                for i in b["ids"]:
                    raw_by_id[i] = b["raw"]
                if b["error"] and b["error"] not in reasons:
                    reasons.append(b["error"])
            stats["ai_batches"] = (stats.get("ai_batches")
                                   or []) + [
                {"ids": b["ids"],
                 "raw": (b["raw"] or "")[:300] or None,
                 "error": b["error"]} for b in bbatches]
            unresolved = 0
            for it in items:
                idx, j, window = meta_by_id[it["id"]]
                k = results.get(it["id"])
                if k is not None:
                    bnd = (anchors[idx + 1]["o"]
                           if idx + 1 < len(anchors) else n)
                    end = _pure_take_end(norm, j, k,
                                         max(bnd, j))
                    frag = text[j:end].strip()
                    if frag:
                        anchors[idx]["bare_frag"] = frag
                        anchors[idx]["how"] = "ai"
                    else:
                        k = None
                if k is None:
                    unresolved += 1
                debug_by_idx[idx] = {
                    "o": anchors[idx]["o"],
                    "num": anchors[idx]["num"],
                    "window": window,
                    "ai_len": k,
                    "ai_raw": (raw_by_id.get(it["id"])
                               or "")[:1000] or None,
                    "ai_title": None}
            if unresolved:
                reasons.append(
                    "AI %d 项未判，已单独回退" % unresolved)
            if reasons:
                prev = stats.get("fallback")
                stats["fallback"] = "；".join(
                    ([prev] if prev else []) + reasons[:3])
            debug = [debug_by_idx[i] for i in sorted(debug_by_idx)]

    # Deferred (lazy) splits: the anchors AI could still
    # improve are the recovered heads, every bare anchor
    # (auto titles), and the glued heads the eager candidate
    # collection would have sent to the model. Their
    # chapters are flagged "pend" below and counted into
    # stats["ai_pending"]; nothing was asked of the model.
    pending_idx = set()
    if defer_ai:
        for idx, a in enumerate(anchors):
            if idx in recovered_idx or a["hs"] is None:
                pending_idx.add(idx)
            elif a["title"] is None and not (
                    a["num"] is not None and inferred):
                pending_idx.add(idx)

    for idx, a in enumerate(anchors):
        if a["title"] is not None or a["hs"] is None:
            continue
        end = None
        bnd = (anchors[idx + 1]["o"] if idx + 1 < len(anchors)
               else n)
        if idx in ai_map:
            end = ai_map[idx]
            a["how"] = "ai"
        elif a["num"] is not None:
            if fixed_n and fixed_n > 0:
                end = _pure_take_end(norm, a["he"], fixed_n,
                                     max(bnd, a["he"]))
                a["how"] = "fixed"
            elif inferred:
                end = _pure_take_end(norm, a["he"], inferred,
                                     max(bnd, a["he"]))
                a["how"] = "rule"
        if end is None:
            end = _comma_title_end(norm, a["hs"], a["he"])
            if end is not None:
                a["how"] = "rule"
        if end is None:
            end = (_pure_take_end(norm, a["he"],
                                  _TITLE_DEFAULT_N,
                                  max(bnd, a["he"]))
                   if a["num"] is not None
                   else _pure_take_end(norm, a["hs"],
                                       _TITLE_FALLBACK,
                                       max(bnd, a["hs"])))
            a["how"] = "fixed"
        a["title"] = text[a["hs"]:end].strip()[:60]
        a["tend"] = end

    # Auto titles for bare separator chapters, numbered after the
    # previous known chapter number when there is one.
    ordinal = 0
    last_num = 0
    for a in anchors:
        ordinal += 1
        if a["title"] is None:
            num = last_num + 1 if last_num else ordinal
            frag = a.get("bare_frag") or _first_fragment(
                text, a["o"])
            a["title"] = ("第%d章 %s" % (num, frag)).strip()
            a["num"] = num
        elif a["num"] is None and a.pop("rec_ok", False):
            # A recovered head settled by boundary selection
            # still consumes the chapter-number slot its auto
            # title would have used, so the numbering of the
            # bare chapters after it does not drift.
            a["num"] = last_num + 1 if last_num else ordinal
        if a["num"]:
            last_num = a["num"]

    # Final titles: purify every title to its pure chars. A
    # head chapter whose delimited segment carried decoration
    # but no pure char beyond the head itself (an
    # all-decoration segment, e.g. a head followed by a star
    # field) is extended into the following body text to
    # collect its first pure chars: a chapter never ends up
    # with an empty or decoration-only name, and no
    # placeholder is ever invented. A clean bare head (a
    # heading-only line with nothing after it) is left as is.
    for idx, a in enumerate(anchors):
        if a["title"] is None:
            continue
        if a["hs"] is not None and a["he"] is not None:
            head_raw = text[a["hs"]:a["he"]]
            headpart = _purify_title(head_raw)
            pure = _purify_title(a["title"])
            content = (pure[len(headpart):]
                       if headpart and pure.startswith(headpart)
                       else pure)
            raw_after = a["title"][len(head_raw):] \
                if a["title"].startswith(head_raw) else ""
            if (not content and raw_after
                    and _pure_len(raw_after) < len(raw_after)):
                bnd = (anchors[idx + 1]["o"]
                       if idx + 1 < len(anchors) else n)
                start = a.get("tend") or a["he"]
                fend = _pure_take_end(norm, start, 12,
                                      max(bnd, start))
                if fend > start:
                    a["title"] = a["title"] + text[start:fend]
        a["title"] = _purify_title(a["title"])
        if idx in debug_by_idx and a.get("how") == "ai":
            debug_by_idx[idx]["ai_title"] = a["title"]

    chapters = []
    for aidx, a in enumerate(anchors):
        c = {"t": a["title"], "o": a["o"]}
        if aidx in pending_idx:
            c["pend"] = True
        if a.get("how") == "ai":
            # Per-chapter provenance: this title's length was
            # judged by the AI. Stored on the chapter itself
            # so the AI-delimited subset stays exactly
            # identifiable (batch ids and chapter numbers
            # cannot reconstruct it once duplicate windows
            # and merge folding have had their say) and can
            # be exported for the data repo.
            c["ai"] = True
        chapters.append(c)
    if not chapters:
        stats["chapters"] = 1
        return [{"t": "正文", "o": 0}], stats, debug
    if chapters[0]["o"] > 0:
        chapters.insert(0, {"t": "正文", "o": 0})

    # Merge protection (single pass): a chapter shorter than
    # _MERGE_MIN chars is folded into the following chapter.
    merged = []
    for c in chapters:
        if merged and c["o"] - merged[-1]["o"] < _MERGE_MIN:
            merged[-1] = c
        else:
            merged.append(c)
    for a in anchors:
        stats[a.get("how") or "rule"] += 1
    stats["chapters"] = len(merged)
    if defer_ai:
        pend_n = sum(1 for c in merged if c.get("pend"))
        if pend_n:
            stats["ai_pending"] = pend_n
    return merged, stats, debug


def _split_chapters(text, fixed_n=0):
    chapters, _stats, _debug = _split_chapters_full(text, fixed_n)
    return chapters


def _persist_novel_split(hash_, text, enc, chapters, stats,
                         fixed):
    """Single persistence point for a finished split: the
    AI first-chapter mark, the split timestamp, and the
    novel_meta row. Internal per-chapter "pend" flags (from
    a deferred split) never reach storage; the pending
    count lives in split_stats."""
    for c in chapters:
        c.pop("pend", None)
        c["t"] = _purify_title(c.get("t") or "")[:36]
    # AI split marker: when this split settled at least
    # one title via AI, the first chapter's stored title
    # carries a trailing full-width "（AI）" mark, so every
    # surface (web reader, book source, admin) shows the
    # provenance. Any stale mark is stripped first, so
    # re-splits never stack it, and a pure-rule re-split
    # makes it disappear again: the mark always reflects
    # the current split.
    if chapters:
        t0 = chapters[0].get("t") or ""
        while t0.endswith(_AI_MARK):
            t0 = t0[:-len(_AI_MARK)]
        if (stats.get("ai") or 0) > 0:
            t0 += _AI_MARK
            stats["ai_marked"] = True
        chapters[0]["t"] = t0
    stats["at"] = time.time()
    with _db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO novel_meta(hash, encoding, "
            "char_count, chapters, title_len, split_stats, "
            "updated_at) VALUES(?,?,?,?,?,?,?)",
            (hash_, enc, len(text),
             json.dumps(chapters, ensure_ascii=False), fixed,
             json.dumps(stats, ensure_ascii=False), time.time()))
    return {"encoding": enc, "char_count": len(text),
            "chapters": chapters, "title_len": fixed}


def _store_novel_meta(hash_, text, enc, defer_ai=False):
    fixed = 0
    with _db() as conn:
        row = conn.execute(
            "SELECT title_len FROM novel_meta WHERE hash = ?",
            (hash_,)).fetchone()
        if row is not None:
            fixed = row["title_len"] or 0
    if defer_ai:
        # Import path: rules only, no AI request; the split
        # itself records how many chapters AI could still
        # improve (stats["ai_pending"]) and the first read
        # of the book completes them in the background.
        chapters, stats, _dbg = _split_chapters_full(
            text, fixed, defer_ai=True)
    else:
        chapters, stats, _dbg = _split_chapters_full(
            text, fixed, ai_cfg=_ai_cfg_if_active())
    return _persist_novel_split(hash_, text, enc, chapters,
                                stats, fixed)


# --------------------------------------- deferred AI completion
# A book imported with a pending mark is completed lazily:
# the first reader (web reader opening the book, or the
# phone book source pulling its table of contents) starts a
# background single-flight pass that runs AI delimitation
# for the pending chapters only. Readers always get the
# current titles immediately; a failed pass leaves the mark
# in place so the next visit retries.
_AI_FLIGHT = {}
_AI_FLIGHT_LOCK = threading.Lock()


def _set_ai_pending(hash_, count):
    """Rewrite only the ai_pending field of a book's stored
    split_stats (0 removes the mark)."""
    with _db() as conn:
        row = conn.execute(
            "SELECT split_stats FROM novel_meta WHERE hash = ?",
            (hash_,)).fetchone()
        if row is None:
            return
        try:
            stats = json.loads(row["split_stats"] or "")
        except Exception:
            stats = {}
        if not isinstance(stats, dict):
            stats = {}
        if count:
            stats["ai_pending"] = count
        else:
            stats.pop("ai_pending", None)
        conn.execute(
            "UPDATE novel_meta SET split_stats = ? "
            "WHERE hash = ?",
            (json.dumps(stats, ensure_ascii=False), hash_))


def _ai_trigger_run(hash_, cfg):
    try:
        file_row = get_file(hash_)
        if file_row is None:
            return
        text = _novel_text(file_row)
        meta = _novel_meta(hash_)
        fixed = (meta or {}).get("title_len") or 0
        enc = (meta or {}).get("encoding") or ""
        stored = (meta or {}).get("chapters") or []
        d_chs, _dst, _dbg = _split_chapters_full(
            text, fixed, defer_ai=True)
        # Pending chapters are matched to the stored split
        # by chapter index, not by offset: for books whose
        # source had CRLF line endings, the stored offsets
        # sit on the untranslated text while _novel_text
        # reads the cache with newline translation, so the
        # two offset bases drift apart even though the
        # chapter sequence is identical. Index mapping is
        # exact whenever the chapter counts agree; offset
        # intersection is the fallback when they do not.
        pend_idx = {i for i, c in enumerate(d_chs)
                    if c.get("pend")}
        if len(stored) == len(d_chs):
            pend_idx = {i for i in pend_idx
                        if not stored[i].get("ai")}
            pend = {d_chs[i]["o"] for i in pend_idx}
        else:
            stored_open = {c.get("o") for c in stored
                           if not c.get("ai")}
            pend = {c["o"] for c in d_chs if c.get("pend")}
            pend &= stored_open
            pend_idx = {i for i, c in enumerate(d_chs)
                        if c["o"] in pend}
        if not pend:
            _set_ai_pending(hash_, 0)
            return
        chapters, stats, _dbg = _split_chapters_full(
            text, fixed, ai_cfg=cfg, ai_only_offsets=pend)
        residual = [c for i, c in enumerate(chapters)
                    if i in pend_idx and not c.get("ai")]
        if residual:
            stats["ai_pending"] = len(residual)
        _persist_novel_split(hash_, text, enc, chapters,
                             stats, fixed)
    except Exception:
        pass
    finally:
        with _AI_FLIGHT_LOCK:
            _AI_FLIGHT.pop(hash_, None)


def _maybe_ai_trigger(hash_):
    """Start the deferred AI pass for one book when it
    carries a pending mark and AI is active. Returns True
    when a pass is running for the book (just started or
    already in flight), for the reader's analysing hint."""
    cfg = _ai_cfg_if_active()
    if not cfg:
        return False
    meta = _novel_meta(hash_)
    if not meta:
        return False
    stats = meta.get("split_stats") or {}
    if not (stats.get("ai_pending") or 0):
        return False
    with _AI_FLIGHT_LOCK:
        if hash_ in _AI_FLIGHT:
            return True
        _AI_FLIGHT[hash_] = True
    threading.Thread(target=_ai_trigger_run, args=(hash_, cfg),
                     daemon=True).start()
    return True


def _read_text_file(path):
    """The single way novel text is read back from a
    text file: Python text mode with universal-newline
    translation (CRLF / CR become LF). Every stored
    chapter offset lives on this basis, so the import /
    index paths must split the text exactly as this
    function returns it — never the raw decoded string,
    whose carriage returns would silently shift every
    offset after the first line break (the CRLF drift
    rooted out 2026-11-07)."""
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _index_novel(path, hash_):
    with open(path, "rb") as fh:
        raw = fh.read()
    text, enc = _decode_txt(raw)
    cache = os.path.join(NOVEL_TEXT_DIR, hash_ + ".txt")
    with open(cache, "w", encoding="utf-8") as fh:
        fh.write(text)
    return _store_novel_meta(hash_, _read_text_file(cache),
                             enc, defer_ai=True)


def _novel_meta(hash_):
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM novel_meta WHERE hash = ?",
            (hash_,)).fetchone()
    if row is None:
        return None
    try:
        stats = json.loads(row["split_stats"] or "")
    except Exception:
        stats = None
    return {"encoding": row["encoding"],
            "char_count": row["char_count"],
            "title_len": row["title_len"] or 0,
            "split_stats": stats,
            "chapters": json.loads(row["chapters"] or "[]")}


def _novel_text(file_row):
    """Decoded full text of a novel: normalized cache first,
    else decode the original bytes (staging copy, server cache
    copy, or a loopback pull of the archived object)."""
    _prune_runtime_cache()
    cache = os.path.join(NOVEL_TEXT_DIR, file_row["hash"] + ".txt")
    if os.path.exists(cache):
        return _read_text_file(cache)
    raw = None
    local = _local_path(file_row)
    cached = _cache_file(file_row)
    if os.path.exists(local):
        with open(local, "rb") as fh:
            raw = fh.read()
    elif cached:
        with open(cached, "rb") as fh:
            raw = fh.read()
    elif file_row["status"] == "archived":
        url = resolve_loopback_url(file_row)
        with urllib.request.urlopen(url, timeout=120) as resp:
            raw = resp.read()
    if raw is None:
        raise ValueError("小说文件不可用。")
    text, enc = _decode_txt(raw)
    with open(cache, "w", encoding="utf-8") as fh:
        fh.write(text)
    text = _read_text_file(cache)
    if _novel_meta(file_row["hash"]) is None:
        _store_novel_meta(file_row["hash"], text, enc,
                          defer_ai=True)
    return text



# ------------------------------------------------- ext book source
# Phone reader channel (Legado-format sources, e.g. Soushu Dashi /
# Yuedu): token-guarded JSON endpoints under /ext, reached from the
# internet via Caddy at /vidlib-api/* (the panel /web gate cannot
# serve phone app clients). The token lives in credentials.json as
# ext_token; the admin page shows the full import URL because it
# sits behind the panel gate.

EXT_BASE = "https://shoc4.zin7.de/vidlib-api"


def _ext_token():
    tok = _cred("ext_token")
    if not tok:
        creds = _load_creds()
        tok = secrets.token_urlsafe(24)
        creds["ext_token"] = tok
        _save_creds(creds)
    return tok


def _ext_import_url():
    return EXT_BASE + "/ext/source.json?t=" + _ext_token()


def _ext_check(params):
    given = params.get("t") or ""
    return bool(given) and secrets.compare_digest(given, _ext_token())


def _upload_token():
    tok = _cred("upload_token")
    if not tok:
        creds = _load_creds()
        tok = secrets.token_urlsafe(24)
        creds["upload_token"] = tok
        _save_creds(creds)
    return tok


def _upload_check(environ, params):
    given = params.get("t") or environ.get("HTTP_X_UPLOAD_TOKEN") or ""
    return bool(given) and secrets.compare_digest(given, _upload_token())


def _ext_words(chars):
    chars = chars or 0
    if chars >= 10000:
        return "%.1f \u4e07\u5b57" % (chars / 10000.0)
    return "%d \u5b57" % chars


def _ext_book_row(r, tok):
    try:
        raw = json.loads(r["chaps"] or "[]")
    except Exception:
        raw = []
    words = _ext_words(r["chars"])
    return {
        "id": r["e_id"],
        "title": r["e_title"] or "",
        "author": "",
        "intro": "%d \u7ae0 \u00b7 %s" % (len(raw), words),
        "chapters": len(raw),
        "words": words,
        "lastChapter": (raw[-1].get("t") or "") if raw else "",
        "tocUrl": "%s/ext/toc?id=%d&t=%s" % (EXT_BASE, r["e_id"], tok),
    }



def _ext_intro(zid, fallback):
    rec = _json_map("novel_tags.json").get(zid) or {}
    summary = (rec.get("summary") or "").strip()
    if not summary:
        return fallback
    bits = [summary]
    tags = [t for t in (rec.get("tags") or []) if t]
    if tags:
        bits.append("标签：" + "、".join(tags[:6]))
    return "\n".join(bits)


def _ext_kind(zid):
    rec = _json_map("novel_tags.json").get(zid) or {}
    return ",".join([t for t in (rec.get("tags") or []) if t][:6])


def _ext_search(params):
    key = (params.get("key") or "").strip()
    tok = _ext_token()
    books = []
    for it in _novel_catalog():
        if it["zid"] in _novel_deleted():
            continue
        if key and key not in it["title"] and key not in (it.get("author") or ""):
            continue
        words = _ext_words(it.get("chars"))
        books.append({
            "id": it["zid"], "title": it["title"],
            "author": it.get("author") or "",
            "intro": _ext_intro(it["zid"], "%d \u7ae0 \u00b7 %s" % (it.get("nch") or 0, words)),
            "kind": _ext_kind(it["zid"]),
            "chapters": it.get("nch") or 0, "words": words,
            "lastChapter": "",
            "tocUrl": "%s/ext/toc?id=%s&t=%s" % (EXT_BASE, it["zid"], tok),
        })
        if len(books) >= 50:
            break
    return {"books": books}


def _ext_toc(params):
    zid = params.get("id") or ""
    if zid in _novel_deleted():
        return None
    try:
        info = _novel_zip_info(zid)
    except Exception:
        return None
    tok = _ext_token()
    spans = info["chapters"]
    words = _ext_words(info.get("char_count"))
    return {
        "title": info["title"],
        "author": (_novel_titles().get(zid) or {}).get("author") or "",
        "intro": _ext_intro(zid, "%d \u7ae0 \u00b7 %s" % (len(spans), words)),
        "kind": _ext_kind(zid),
        "words": words,
        "tocUrl": "%s/ext/toc?id=%s&t=%s" % (EXT_BASE, zid, tok),
        "chapters": [
            {"title": c["t"],
             "url": "%s/ext/chapter?id=%s&idx=%d&t=%s"
                    % (EXT_BASE, zid, i, tok)}
            for i, c in enumerate(spans)],
    }


def _ext_chapter(params):
    zid = params.get("id") or ""
    if zid in _novel_deleted():
        return None
    try:
        idx = int(params.get("idx") or "0")
    except Exception:
        idx = 0
    try:
        got = _novel_chapter_slice(zid, idx)
    except Exception:
        return None
    if got is None:
        return None
    return {"title": got[0], "content": got[1]}


def _ext_source():
    tok = _ext_token()
    return [{
        "bookSourceName": "\u8d44\u6e90\u5e93 \u00b7 \u6211\u7684\u5c0f\u8bf4",
        "bookSourceGroup": "\u81ea\u5efa",
        "bookSourceUrl": EXT_BASE,
        "bookSourceType": 0,
        "bookSourceComment": "\u81ea\u5efa\u8d44\u6e90\u5e93\u5c0f\u8bf4\u4e66\u6e90",
        "customOrder": 0,
        "enabled": True,
        "enabledExplore": False,
        "searchUrl": (EXT_BASE + "/ext/search?key={{key}}"
                      "&page={{page}}&t=" + tok),
        "ruleSearch": {
            "bookList": "$.books",
            "name": "$.title",
            "author": "$.author",
            "intro": "$.intro",
            "kind": "$.kind",
            "lastChapter": "$.lastChapter",
            "wordCount": "$.words",
            "bookUrl": "$.tocUrl",
        },
        "ruleBookInfo": {
            "name": "$.title",
            "author": "$.author",
            "intro": "$.intro",
            "kind": "$.kind",
            "wordCount": "$.words",
            "tocUrl": "$.tocUrl",
        },
        "ruleToc": {
            "chapterList": "$.chapters",
            "chapterName": "$.title",
            "chapterUrl": "$.url",
        },
        "ruleContent": {
            "content": "$.content",
        },
    }]


def ext_handle(environ, start_response, params):
    if not _ext_check(params):
        return _json(start_response, "404 Not Found", {"ok": False})
    path = environ.get("PATH_INFO", "") or ""
    try:
        if path == "/ext/search":
            return _json(start_response, "200 OK", _ext_search(params))
        if path == "/ext/toc":
            data = _ext_toc(params)
            if data is None:
                return _json(start_response, "404 Not Found",
                             {"ok": False})
            return _json(start_response, "200 OK", data)
        if path == "/ext/chapter":
            data = _ext_chapter(params)
            if data is None:
                return _json(start_response, "404 Not Found",
                             {"ok": False})
            return _json(start_response, "200 OK", data)
        if path == "/ext/source.json":
            return _json(start_response, "200 OK", _ext_source())
    except Exception:
        return _json(start_response, "503 Service Unavailable",
                     {"ok": False})
    return _json(start_response, "404 Not Found", {"ok": False})



# ------------------------------------------------- cn video hosting
# Domestic data-plane hosting for the feed ZIP batch (magnet-style
# split): shoc keeps the control plane (catalog, marks, batch
# rotation, token), a domestic host mirrors the current batch ZIPs
# and serves member bytes to the browser. One unified token
# (credentials.json cn_token) covers manifest pull, pack download
# and browser-request verification on the domestic side. Reached
# from the internet via Caddy at /vidlib-api/cn/* (panel /web gate
# cannot serve the domestic host). The manifest is built live from
# zipmeta/batch.json, so batch rotation refreshes it with no extra
# step; sha256/entry counts are cached per pack in cn_cache.json.

CN_BASE = "https://shoc4.zin7.de/vidlib-api"
# Domestic cache data-plane (tx, 5Mbps egress, 720p default
# positioning): cache acceleration only; catalog/marks stay shoc.
CN_CACHE_BASE = "https://101.43.84.79/vidlib"
CN_CACHE_BASES = ["https://txs6.zin7.de/vidlib", CN_CACHE_BASE]
_cn_domestic = {"at": 0, "state": None}


def _cn_domestic_state():
    """Domestic cache health, cached 60s; handed to the feed page
    so playback prefers POST {base}/play for cached packs and
    falls back to the shoc stream otherwise."""
    now = time.time()
    if _cn_domestic["state"] is not None \
            and now - _cn_domestic["at"] < 60:
        return _cn_domestic["state"]
    # Outbound to tx: keep previous token during rotation transition
    # (tx still recognises it); drop cn_token_prev after tx updates.
    state = {"base": CN_CACHE_BASE, "bases": CN_CACHE_BASES,
             "shoc_base": "https://shoc4.zin7.de/web/vidlib/",
             "debi_base": "https://debi.zin7.de/web/vidlib/",
             "token": _cred("cn_token_prev") or _cn_token(),
             "ok": False, "packs": [], "batch_id": None}
    for _b in CN_CACHE_BASES:
        try:
            req = urllib.request.Request(_b + "/health")
            with urllib.request.urlopen(req, timeout=5) as resp:
                d = json.loads(resp.read().decode("utf-8"))
            state["ok"] = bool(d.get("ok"))
            state["packs"] = d.get("packs") or []
            state["batch_id"] = d.get("batch_id")
            if state["ok"]:
                break
        except Exception:
            continue
    _cn_domestic["at"] = now
    _cn_domestic["state"] = state
    return state


def _cn_token():
    tok = _cred("cn_token")
    if not tok:
        creds = _load_creds()
        tok = secrets.token_urlsafe(32)
        creds["cn_token"] = tok
        _save_creds(creds)
    return tok


def _cn_check(environ, params):
    given = (params.get("t") or environ.get("HTTP_X_CN_TOKEN")
             or "")
    auth = environ.get("HTTP_AUTHORIZATION") or ""
    if not given and auth.lower().startswith("bearer "):
        given = auth[7:].strip()
    if not given:
        return False
    # Rotation transition: accept current and previous unified token
    # until tx confirms the new value, then cn_token_prev is removed.
    for cand in (_cn_token(), _cred("cn_token_prev")):
        if cand and secrets.compare_digest(given, cand):
            return True
    return False


def _cn_cors(environ):
    origin = environ.get("HTTP_ORIGIN") or ""
    host = urllib.parse.urlparse(origin).hostname or ""
    if host == "zin7.de" or host.endswith(".zin7.de"):
        return [("Access-Control-Allow-Origin", origin),
                ("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS"),
                ("Access-Control-Allow-Headers",
                 "Authorization, Content-Type, Range, X-Cn-Token"),
                ("Access-Control-Expose-Headers",
                 "Content-Range, Accept-Ranges, Content-Length"),
                ("Vary", "Origin")]
    return []


def _hwd_secret():
    try:
        with open(os.environ.get(
                "HWD_SHARED_SECRET_FILE",
                "/srv/apphub/code/python/zhihu-core/.runtime/"
                "hwd-shared-secret")) as _f:
            return _f.read().strip()
    except OSError:
        return ""


def _stream_sig(rest, exp):
    import hmac as _hmac
    secret = _hwd_secret()
    if len(secret) < 32:
        return ""
    return _hmac.new(bytes.fromhex(secret),
                     ("%d|stream|%s" % (exp, rest)).encode("utf-8"),
                     hashlib.sha256).hexdigest()


def _stream_sig_ok(rest, params):
    try:
        exp = int(params.get("exp") or 0)
    except (TypeError, ValueError):
        return False
    if exp <= int(time.time()) or exp > int(time.time()) + 3600:
        return False
    given = params.get("sig") or ""
    expect = _stream_sig(rest, exp)
    return bool(expect) and secrets.compare_digest(given, expect)


def _cn_json(environ, start_response, status, obj):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    start_response(status,
                   [("Content-Type", "application/json; charset=utf-8"),
                    ("Content-Length", str(len(body))),
                    ("Cache-Control", "no-store")] + _cn_cors(environ))
    if environ.get("REQUEST_METHOD") == "HEAD":
        return [b""]
    return [body]


def _cn_pack_info(path, local, cache):
    key = _zip_key(path)
    size = os.path.getsize(local)
    mtime = int(os.path.getmtime(local))
    ent = cache.get(key) or {}
    if ent.get("size") != size or ent.get("mtime") != mtime \
            or not ent.get("sha256"):
        h = hashlib.sha256()
        with open(local, "rb") as f:
            while True:
                chunk = f.read(1048576)
                if not chunk:
                    break
                h.update(chunk)
        import zipfile as _zf
        with _zf.ZipFile(local) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
        vids = [n for n in names if n.rsplit(".", 1)[-1].lower()
                in ("mp4", "mov", "mkv", "webm", "m4v")]
        ent = {"size": size, "mtime": mtime, "sha256": h.hexdigest(),
               "entries": len(names), "videos": len(vids)}
        cache[key] = ent
        cache["_dirty"] = True
    return {"key": key, "name": path.rsplit("/", 1)[-1],
            "archive_path": path, "size": size,
            "sha256": ent["sha256"], "entries": ent["entries"],
            "videos": ent["videos"],
            "download_url": "%s/cn/pack/%s.zip?t=%s"
                            % (CN_BASE, key, _cn_token())}


def _cn_manifest():
    batch = _zip_batch() or {}
    cache_path = os.path.join(DATA_DIR, "zipmeta", "cn_cache.json")
    try:
        with open(cache_path, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    packs = []
    for path in batch.get("zips") or []:
        local = (batch.get("local") or {}).get(path)
        if local and os.path.isfile(local):
            packs.append(_cn_pack_info(path, local, cache))
    if cache.pop("_dirty", None):
        try:
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False)
        except Exception:
            pass
    return {"ok": True, "batch_id": batch.get("batch_id"),
            "generated_at": int(time.time()),
            "refresh": "live from batch.json; rotation auto-refreshes",
            "packs": packs,
            "total_size": sum(p["size"] for p in packs)}


def cn_handle(environ, start_response, params):
    method = environ.get("REQUEST_METHOD", "GET")
    path = environ.get("PATH_INFO", "") or ""
    if method == "OPTIONS":
        start_response("204 No Content", _cn_cors(environ))
        return [b""]
    if not _cn_check(environ, params):
        # POST /cn/verify carries the token in the JSON body instead.
        if path == "/cn/verify" and method == "POST":
            given = str(_read_json(environ).get("token") or "")
            ok = bool(given) and any(
                cand and secrets.compare_digest(given, cand)
                for cand in (_cn_token(), _cred("cn_token_prev")))
            return _cn_json(environ, start_response,
                            "200 OK" if ok else "401 Unauthorized",
                            {"ok": ok})
        return _cn_json(environ, start_response, "404 Not Found",
                        {"ok": False, "error": "unauthorized"})
    try:
        if path == "/cn/health" and method in ("GET", "HEAD"):
            batch = _zip_batch() or {}
            return _cn_json(environ, start_response, "200 OK",
                            {"ok": True, "batch_id": batch.get("batch_id"),
                             "packs": len(batch.get("zips") or [])})
        if path == "/cn/manifest.json" and method in ("GET", "HEAD"):
            return _cn_json(environ, start_response, "200 OK",
                            _cn_manifest())
        if path == "/cn/verify" and method == "POST":
            return _cn_json(environ, start_response, "200 OK",
                            {"ok": True})
        m = re.match(r"^/cn/pack/([0-9a-f]{12})\.zip$", path)
        if m and method in ("GET", "HEAD"):
            batch = _zip_batch() or {}
            for pth, local in (batch.get("local") or {}).items():
                if _zip_key(pth) == m.group(1) \
                        and os.path.isfile(local):
                    return _serve_file_range(environ, start_response,
                                             local, "application/zip")
            return _cn_json(environ, start_response, "404 Not Found",
                            {"ok": False, "error": "pack_not_found",
                             "hint": "batch rotated; pull manifest again"})
    except Exception:
        return _cn_json(environ, start_response,
                        "503 Service Unavailable",
                        {"ok": False, "error": "internal"})
    return _cn_json(environ, start_response, "404 Not Found",
                    {"ok": False, "error": "not_found"})


# ------------------------------------------------------- subsonic
# Phone music clients (Symfonium and friends) speak the Subsonic
# API. This is a browse / search / star subset over the single
# music library, exposed at /rest/* and reached from the internet
# via Caddy at /vidlib-api/subsonic/* (the panel /web gate cannot
# serve phone app clients). It carries the protocol's own
# credential from credentials.json (subsonic_user / subsonic_pass,
# import-only, same class as the book-source token and the WebDAV
# password). Until both are set, every request fails auth.
#
# Mark mapping (shared with the /music page tri-state marks):
#   star            -> like    (entries.mark = 1)
#   unstar          -> clear like only
#   setRating 1     -> dislike (entries.mark = 2)
#   setRating 0     -> clear dislike only
#   setRating 2..5  -> like    (entries.mark = 1)
# In song payloads a liked song reports starred=<mark time> and
# userRating 5; a disliked song reports userRating 1.
#
# ID scheme (defined here, nowhere else):
#   song   "s"  + entries.id            (e.g. s123)
#   artist "ar" + urlsafe_b64(artist)   (raw artist field, "" ok)
#   album  "al" + urlsafe_b64(artist + "\x00" + album)
#   root directory id is "root".

SUBSONIC_API_VERSION = "1.16.1"
SUBSONIC_PUBLIC_BASE = "https://debi.su7.dpdns.org/vidlib-api/subsonic"


def _sub_b64enc(text):
    return base64.urlsafe_b64encode(
        (text or "").encode("utf-8")).decode("ascii").rstrip("=")


def _sub_b64dec(text):
    pad = "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(
            (text + pad).encode("ascii")).decode("utf-8")
    except Exception:
        return None


def _sub_song_id(entry_id):
    return "s%d" % int(entry_id)


def _sub_artist_id(artist):
    return "ar" + _sub_b64enc(artist or "")


def _sub_album_id(artist, album):
    return "al" + _sub_b64enc((artist or "") + "\x00" + (album or ""))


def _sub_parse_id(raw):
    """-> (kind, value): song value is an int entry id; artist
    value is the raw artist name; album value is (artist, album)."""
    raw = (raw or "").strip()
    if raw in ("root", "0", ""):
        return ("root", None)
    if raw.startswith("s") and raw[1:].isdigit():
        return ("song", int(raw[1:]))
    if raw.startswith("ar"):
        name = _sub_b64dec(raw[2:])
        if name is not None:
            return ("artist", name)
    if raw.startswith("al"):
        joined = _sub_b64dec(raw[2:])
        if joined is not None and "\x00" in joined:
            artist, album = joined.split("\x00", 1)
            return ("album", (artist, album))
    if raw.isdigit():
        return ("song", int(raw))
    return (None, None)


def _sub_iso(ts):
    if not ts:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _sub_artist_name(raw):
    return raw or "未知歌手"


def _sub_album_name(raw):
    return raw or "未知专辑"


def _sub_creds():
    creds = _load_creds()
    return (creds.get("subsonic_user") or "",
            creds.get("subsonic_pass") or "")


def _sub_auth(params):
    """True when the request carries a valid Subsonic credential.
    Supports u+p (plain or enc:hex) and u+t+s (md5(pass+salt))."""
    user, password = _sub_creds()
    if not user or not password:
        return False
    given_user = params.get("u") or ""
    if not given_user or not secrets.compare_digest(
            given_user.encode("utf-8"), user.encode("utf-8")):
        return False
    token = params.get("t") or ""
    salt = params.get("s") or ""
    if token and salt:
        expect = hashlib.md5(
            (password + salt).encode("utf-8")).hexdigest()
        return secrets.compare_digest(token.lower(), expect)
    p = params.get("p") or ""
    if p:
        if p.startswith("enc:"):
            try:
                p = bytes.fromhex(p[4:]).decode("utf-8")
            except Exception:
                return False
        return secrets.compare_digest(
            p.encode("utf-8"), password.encode("utf-8"))
    return False


def _sub_auth_basic(environ):
    """True when the request carries an HTTP Basic credential matching
    the Subsonic credentials. Symfonium's "send basic auth" option puts
    the freshly typed credentials in the Authorization header while the
    query params may still hold stale values, so either channel may
    pass (any-pass); compared as UTF-8 bytes, constant time."""
    user, password = _sub_creds()
    if not user or not password:
        return False
    header = environ.get("HTTP_AUTHORIZATION") or ""
    if not header.lower().startswith("basic "):
        return False
    try:
        raw = base64.b64decode(header[6:].strip())
    except Exception:
        return False
    got_user, sep, got_pass = raw.partition(b":")
    if not sep:
        return False
    return (secrets.compare_digest(got_user, user.encode("utf-8"))
            and secrets.compare_digest(
                got_pass, password.encode("utf-8")))


def _sub_envelope(payload=None, error=None):
    resp = {"status": "ok" if error is None else "failed",
            "version": SUBSONIC_API_VERSION,
            "type": "vidlib",
            "serverVersion": "1.0.0",
            "openSubsonic": True}
    if error is not None:
        resp["error"] = {"code": error[0], "message": error[1]}
    if payload:
        resp.update(payload)
    return {"subsonic-response": resp}


def _sub_ok(start_response, payload=None):
    return _json(start_response, "200 OK", _sub_envelope(payload))


def _sub_fail(start_response, code, message, http="200 OK"):
    return _json(start_response, http,
                 _sub_envelope(error=(code, message)))


_SUB_MUSIC_COLS = (
    "SELECT e.id AS id, e.title AS title, e.tags AS tags, "
    "e.mark AS mark, e.mark_at AS mark_at, "
    "e.play_count AS play_count, e.created_at AS created_at, "
    "e.hash AS hash, f.ext AS ext, f.size AS size, "
    "f.duration AS duration, f.artist AS artist, "
    "f.album AS album, f.bit_rate AS bit_rate, "
    "f.status AS status "
    "FROM entries e JOIN files f ON f.hash = e.hash "
    "WHERE f.kind = 'music'")


def _sub_songs(where="", args=(), order="e.id DESC", limit=None):
    sql = _SUB_MUSIC_COLS
    if where:
        sql += " AND (" + where + ")"
    sql += " ORDER BY " + order
    if limit:
        sql += " LIMIT %d OFFSET %d" % (int(limit[0]), int(limit[1]))
    with _db() as conn:
        return conn.execute(sql, tuple(args)).fetchall()


def _sub_song_obj(r):
    artist = r["artist"] or ""
    album = r["album"] or ""
    obj = {
        "id": _sub_song_id(r["id"]),
        "parent": _sub_album_id(artist, album),
        "title": r["title"] or "",
        "album": _sub_album_name(album),
        "artist": _sub_artist_name(artist),
        "albumId": _sub_album_id(artist, album),
        "artistId": _sub_artist_id(artist),
        "isDir": False,
        "coverArt": _sub_song_id(r["id"]),
        "duration": int(r["duration"] or 0),
        "size": int(r["size"] or 0),
        "suffix": (r["ext"] or "").lower(),
        "contentType": _mime_for(r["ext"] or ""),
        "path": (r["title"] or "") + (
            "." + r["ext"] if r["ext"] else ""),
        "playCount": int(r["play_count"] or 0),
    }
    if r["bit_rate"]:
        obj["bitRate"] = int(round(r["bit_rate"] / 1000.0))
    created = _sub_iso(r["created_at"])
    if created:
        obj["created"] = created
    if r["mark"] == 1:
        starred = _sub_iso(r["mark_at"])
        if starred:
            obj["starred"] = starred
        obj["userRating"] = 5
    elif r["mark"] == 2:
        obj["userRating"] = 1
    return obj


def _sub_artist_rows():
    with _db() as conn:
        return conn.execute(
            "SELECT COALESCE(f.artist, '') AS artist, "
            "COUNT(*) AS n FROM entries e "
            "JOIN files f ON f.hash = e.hash "
            "WHERE f.kind = 'music' GROUP BY COALESCE(f.artist, '')"
        ).fetchall()


def _sub_album_rows():
    with _db() as conn:
        return conn.execute(
            "SELECT COALESCE(f.artist, '') AS artist, "
            "COALESCE(f.album, '') AS album, COUNT(*) AS n, "
            "COALESCE(SUM(f.duration), 0) AS dur, "
            "MAX(e.created_at) AS created FROM entries e "
            "JOIN files f ON f.hash = e.hash "
            "WHERE f.kind = 'music' "
            "GROUP BY COALESCE(f.artist, ''), COALESCE(f.album, '')"
        ).fetchall()


def _sub_artist_obj(artist):
    albums = [r for r in _sub_album_rows() if r["artist"] == artist]
    return {"id": _sub_artist_id(artist),
            "name": _sub_artist_name(artist),
            "albumCount": len(albums),
            "coverArt": _sub_artist_id(artist)}


def _sub_album_obj(artist, album, count, duration, created):
    return {"id": _sub_album_id(artist, album),
            "name": _sub_album_name(album),
            "artist": _sub_artist_name(artist),
            "artistId": _sub_artist_id(artist),
            "coverArt": _sub_album_id(artist, album),
            "songCount": int(count),
            "duration": int(duration or 0),
            "created": _sub_iso(created) or "1970-01-01T00:00:00Z"}


def _sub_index_groups():
    """Artists grouped by first letter of display name."""
    groups = {}
    for r in _sub_artist_rows():
        name = _sub_artist_name(r["artist"])
        letter = name[0].upper() if name else "#"
        if not letter.isalpha():
            letter = "#"
        groups.setdefault(letter, []).append(r["artist"])
    return [{"name": letter,
             "artist": [_sub_artist_obj(a)
                        for a in sorted(groups[letter],
                                        key=_sub_artist_name)]}
            for letter in sorted(groups)]


def _sub_dir_child_artist(artist):
    return {"id": _sub_artist_id(artist),
            "parent": "root",
            "title": _sub_artist_name(artist),
            "artist": _sub_artist_name(artist),
            "isDir": True,
            "coverArt": _sub_artist_id(artist)}


def _sub_dir_child_album(artist, album):
    return {"id": _sub_album_id(artist, album),
            "parent": _sub_artist_id(artist),
            "title": _sub_album_name(album),
            "album": _sub_album_name(album),
            "artist": _sub_artist_name(artist),
            "isDir": True,
            "coverArt": _sub_album_id(artist, album)}


def _sub_get_music_directory(params):
    kind, val = _sub_parse_id(params.get("id") or "")
    if kind == "root":
        children = [_sub_dir_child_artist(r["artist"])
                    for r in sorted(
                        _sub_artist_rows(),
                        key=lambda r: _sub_artist_name(r["artist"]))]
        return {"directory": {"id": "root", "name": "音乐",
                              "child": children}}
    if kind == "artist":
        children = []
        for r in _sub_album_rows():
            if r["artist"] == val and r["album"] != "":
                children.append(_sub_dir_child_album(val, r["album"]))
        children.sort(key=lambda c: c["title"])
        loose = _sub_songs(
            "COALESCE(f.artist, '') = ? AND COALESCE(f.album, '') = ''",
            (val,), order="e.title ASC")
        children += [_sub_song_obj(r) for r in loose]
        return {"directory": {"id": _sub_artist_id(val),
                              "parent": "root",
                              "name": _sub_artist_name(val),
                              "child": children}}
    if kind == "album":
        artist, album = val
        rows = _sub_songs(
            "COALESCE(f.artist, '') = ? AND COALESCE(f.album, '') = ?",
            (artist, album), order="e.title ASC")
        return {"directory": {"id": _sub_album_id(artist, album),
                              "parent": _sub_artist_id(artist),
                              "name": _sub_album_name(album),
                              "child": [_sub_song_obj(r) for r in rows]}}
    return None


def _sub_get_album(params):
    kind, val = _sub_parse_id(params.get("id") or "")
    if kind != "album":
        return None
    artist, album = val
    rows = _sub_songs(
        "COALESCE(f.artist, '') = ? AND COALESCE(f.album, '') = ?",
        (artist, album), order="e.title ASC")
    if not rows:
        return None
    obj = _sub_album_obj(artist, album, len(rows),
                         sum(r["duration"] or 0 for r in rows),
                         max(r["created_at"] or 0 for r in rows))
    obj["song"] = [_sub_song_obj(r) for r in rows]
    return {"album": obj}


def _sub_album_list(params):
    list_type = (params.get("type") or "recent").strip()
    try:
        size = max(1, int(params.get("size") or 10))
    except Exception:
        size = 10
    try:
        offset = max(0, int(params.get("offset") or 0))
    except Exception:
        offset = 0
    rows = list(_sub_album_rows())
    if list_type == "random":
        random.shuffle(rows)
    elif list_type == "alphabeticalByName":
        rows.sort(key=lambda r: (_sub_album_name(r["album"]),
                                 _sub_artist_name(r["artist"])))
    elif list_type == "alphabeticalByArtist":
        rows.sort(key=lambda r: (_sub_artist_name(r["artist"]),
                                 _sub_album_name(r["album"])))
    else:  # recent / newest / byYear fallback
        rows.sort(key=lambda r: -(r["created"] or 0))
    albums = [_sub_album_obj(r["artist"], r["album"], r["n"],
                             r["dur"], r["created"])
              for r in rows[offset:offset + size]]
    return albums


def _sub_search(params):
    q = (params.get("query") or "").strip()

    def _count(key, default=20):
        try:
            return max(0, int(params.get(key) or default))
        except Exception:
            return default

    result = {}
    if not q:
        return result
    like = "%" + q + "%"
    songs = _sub_songs(
        "(e.title LIKE ? OR f.artist LIKE ? OR f.album LIKE ? "
        "OR e.tags LIKE ?)", (like, like, like, like),
        order="e.id DESC",
        limit=(_count("songCount"), _count("songOffset", 0)))
    if songs:
        result["song"] = [_sub_song_obj(r) for r in songs]
    needle = q.lower()
    artists = [r["artist"] for r in _sub_artist_rows()
               if needle in _sub_artist_name(r["artist"]).lower()]
    artists.sort(key=_sub_artist_name)
    off = _count("artistOffset", 0)
    artists = artists[off:off + _count("artistCount")]
    if artists:
        result["artist"] = [_sub_artist_obj(a) for a in artists]
    albums = [r for r in _sub_album_rows()
              if needle in _sub_album_name(r["album"]).lower()
              or needle in _sub_artist_name(r["artist"]).lower()]
    albums.sort(key=lambda r: (_sub_album_name(r["album"]),
                               _sub_artist_name(r["artist"])))
    off = _count("albumOffset", 0)
    albums = albums[off:off + _count("albumCount")]
    if albums:
        result["album"] = [
            _sub_album_obj(r["artist"], r["album"], r["n"],
                           r["dur"], r["created"]) for r in albums]
    return result


def _sub_apply_mark(entry_id, mark):
    """Mirror of the /api/mark write semantics for one entry."""
    entry = get_entry(entry_id)
    if entry is None or entry["f_kind"] != "music":
        return False
    if int(entry["mark"] or 0) == mark:
        return True
    now = time.time()
    with _db() as conn:
        if mark == 2:
            conn.execute(
                "UPDATE entries SET mark = 2, mark_at = ?, "
                "seen_at = CASE WHEN seen_at IS NULL OR "
                "seen_at = 0 THEN ? ELSE seen_at END, "
                "updated_at = ? WHERE id = ?",
                (now, now, now, entry_id))
        else:
            conn.execute(
                "UPDATE entries SET mark = ?, mark_at = ?, "
                "updated_at = ? WHERE id = ?",
                (mark, now if mark else 0, now, entry_id))
    return True


def _sub_target_song_ids(params):
    ids = set()
    raws = []
    for key in ("id", "albumId", "artistId"):
        v = params.get(key)
        if v:
            raws += [x for x in v.split(",") if x]
    for raw in raws:
        kind, val = _sub_parse_id(raw)
        if kind == "song":
            ids.add(val)
        elif kind == "artist":
            rows = _sub_songs("COALESCE(f.artist, '') = ?", (val,),
                              order="e.id ASC")
            ids.update(r["id"] for r in rows)
        elif kind == "album":
            rows = _sub_songs(
                "COALESCE(f.artist, '') = ? "
                "AND COALESCE(f.album, '') = ?", val,
                order="e.id ASC")
            ids.update(r["id"] for r in rows)
    return sorted(ids)


def _sub_mark_action(params, action):
    ids = _sub_target_song_ids(params)
    if not ids:
        return False
    changed = False
    for entry_id in ids:
        entry = get_entry(entry_id)
        if entry is None or entry["f_kind"] != "music":
            continue
        cur = int(entry["mark"] or 0)
        if action == "star":
            new = 1
        elif action == "unstar":
            new = 0 if cur == 1 else cur
        else:  # setRating
            try:
                rating = int(params.get("rating") or 0)
            except Exception:
                rating = 0
            if rating == 1:
                new = 2
            elif rating == 0:
                new = 0 if cur == 2 else cur
            else:
                new = 1
        if new != cur:
            _sub_apply_mark(entry_id, new)
            changed = True
    if changed:
        _sync_mark_files()
    return True


def _sub_cover_hash(params):
    kind, val = _sub_parse_id(params.get("id") or "")
    rows = []
    if kind == "song":
        entry = get_entry(val)
        if entry is not None and entry["f_kind"] == "music":
            return entry["hash"]
        return None
    if kind == "artist":
        rows = _sub_songs("COALESCE(f.artist, '') = ?", (val,),
                          order="e.id ASC", limit=(1, 0))
    elif kind == "album":
        rows = _sub_songs(
            "COALESCE(f.artist, '') = ? AND COALESCE(f.album, '') = ?",
            val, order="e.id ASC", limit=(1, 0))
    if rows:
        return rows[0]["hash"]
    return None


def _sub_stream(environ, start_response, params):
    kind, val = _sub_parse_id(params.get("id") or "")
    if kind != "song":
        return _sub_fail(start_response, 70, "Song not found.")
    entry = get_entry(val)
    if entry is None or entry["f_kind"] != "music":
        return _sub_fail(start_response, 70, "Song not found.")
    with _db() as conn:
        conn.execute("UPDATE entries SET play_count = play_count + 1 "
                     "WHERE id = ?", (entry["id"],))
        conn.execute(
            "UPDATE entries SET seen_at = ? WHERE id = ? "
            "AND (seen_at IS NULL OR seen_at = 0)",
            (time.time(), entry["id"]))
    file_row = get_file(entry["hash"])
    if entry["f_status"] == "archived":
        url = ""
        try:
            url = _play_url(file_row)
        except Exception:
            url = ""
        if url:
            start_response("302 Found",
                           [("Location", url), ("Content-Length", "0")])
            return [b""]
        return _dav_stream_archived(environ, start_response, file_row)
    local = _local_path(file_row)
    if not os.path.exists(local):
        return _sub_fail(start_response, 70, "Song not found.")
    return _serve_file_range(environ, start_response, local,
                             _mime_for(file_row["ext"]))


def subsonic_handle(environ, start_response):
    params = {}
    for k, v in urllib.parse.parse_qs(
            environ.get("QUERY_STRING", "")).items():
        params[k] = v[0]
    if environ.get("REQUEST_METHOD") == "POST":
        ctype = environ.get("CONTENT_TYPE") or ""
        if "application/x-www-form-urlencoded" in ctype:
            try:
                length = int(environ.get("CONTENT_LENGTH") or 0)
            except Exception:
                length = 0
            length = max(0, min(length, 65536))
            if length:
                body = environ["wsgi.input"].read(length)
                for k, v in urllib.parse.parse_qs(
                        body.decode("utf-8", "replace")).items():
                    params[k] = v[0]
    path = environ.get("PATH_INFO", "") or ""
    name = path[len("/rest"):].strip("/")
    for suffix in (".view", ".json"):
        if name.endswith(suffix):
            name = name[:-len(suffix)]
    if not _sub_auth(params) and not _sub_auth_basic(environ):
        return _sub_fail(start_response, 40,
                         "Wrong username or password.",
                         http="401 Unauthorized")
    try:
        if name in ("ping", ""):
            return _sub_ok(start_response)
        if name == "getLicense":
            return _sub_ok(start_response, {"license": {
                "valid": True, "email": "vidlib@local",
                "licenseExpires": "2099-01-01T00:00:00Z",
                "trialExpires": "2099-01-01T00:00:00Z"}})
        if name == "getMusicFolders":
            return _sub_ok(start_response, {"musicFolders": {
                "musicFolder": [{"id": 1, "name": "音乐"}]}})
        if name == "getMusicDirectory":
            data = _sub_get_music_directory(params)
            if data is None:
                return _sub_fail(start_response, 70, "Not found.")
            return _sub_ok(start_response, data)
        if name == "getIndexes":
            return _sub_ok(start_response, {"indexes": {
                "shortcut": [], "index": _sub_index_groups(),
                "child": []}})
        if name == "getArtists":
            return _sub_ok(start_response, {"artists": {
                "ignoredArticles": "",
                "index": _sub_index_groups()}})
        if name == "getArtist":
            kind, val = _sub_parse_id(params.get("id") or "")
            if kind != "artist":
                return _sub_fail(start_response, 70, "Not found.")
            obj = _sub_artist_obj(val)
            obj["album"] = [
                _sub_album_obj(r["artist"], r["album"], r["n"],
                               r["dur"], r["created"])
                for r in _sub_album_rows() if r["artist"] == val]
            return _sub_ok(start_response, {"artist": obj})
        if name == "getAlbum":
            data = _sub_get_album(params)
            if data is None:
                return _sub_fail(start_response, 70, "Not found.")
            return _sub_ok(start_response, data)
        if name == "getAlbumList":
            return _sub_ok(start_response, {
                "albumList": {"album": _sub_album_list(params)}})
        if name == "getAlbumList2":
            return _sub_ok(start_response, {
                "albumList2": {"album": _sub_album_list(params)}})
        if name == "search2":
            return _sub_ok(start_response, {
                "searchResult2": _sub_search(params)})
        if name == "search3":
            return _sub_ok(start_response, {
                "searchResult3": _sub_search(params)})
        if name == "getSong":
            kind, val = _sub_parse_id(params.get("id") or "")
            rows = []
            if kind == "song":
                rows = _sub_songs("e.id = ?", (val,), limit=(1, 0))
            if not rows:
                return _sub_fail(start_response, 70, "Song not found.")
            return _sub_ok(start_response,
                           {"song": _sub_song_obj(rows[0])})
        if name in ("getStarred", "getStarred2"):
            rows = _sub_songs("e.mark = 1", order="e.mark_at DESC")
            key = "starred" if name == "getStarred" else "starred2"
            payload = {}
            if rows:
                payload["song"] = [_sub_song_obj(r) for r in rows]
            return _sub_ok(start_response, {key: payload})
        if name == "star":
            _sub_mark_action(params, "star")
            return _sub_ok(start_response)
        if name == "unstar":
            _sub_mark_action(params, "unstar")
            return _sub_ok(start_response)
        if name == "setRating":
            _sub_mark_action(params, "setRating")
            return _sub_ok(start_response)
        if name == "getCoverArt":
            hash_ = _sub_cover_hash(params)
            if hash_ is None:
                return _sub_fail(start_response, 70, "Not found.")
            thumb = os.path.join(THUMB_DIR, hash_ + ".jpg")
            if os.path.exists(thumb):
                with open(thumb, "rb") as fh:
                    data = fh.read()
                start_response("200 OK", [
                    ("Content-Type", "image/jpeg"),
                    ("Content-Length", str(len(data))),
                    ("Cache-Control", "public, max-age=86400")])
                return [data]
            start_response("200 OK", [
                ("Content-Type", "image/svg+xml"),
                ("Content-Length", str(len(_PLACEHOLDER_SVG)))])
            return [_PLACEHOLDER_SVG]
        if name in ("stream", "download"):
            return _sub_stream(environ, start_response, params)
        if name == "scrobble":
            return _sub_ok(start_response)
        if name == "getUser":
            return _sub_ok(start_response, {"user": {
                "username": params.get("u") or "",
                "scrobblingEnabled": False, "adminRole": False,
                "settingsRole": False, "downloadRole": True,
                "uploadRole": False, "playlistRole": False,
                "coverArtRole": True, "commentRole": False,
                "podcastRole": False, "streamRole": True,
                "jukeboxRole": False, "shareRole": False,
                "videoConversionRole": False, "folder": [1]}})
        if name == "getPlaylists":
            return _sub_ok(start_response,
                           {"playlists": {"playlist": []}})
        if name in ("getScanStatus", "startScan"):
            with _db() as conn:
                n = conn.execute(
                    "SELECT COUNT(*) AS n FROM entries e "
                    "JOIN files f ON f.hash = e.hash "
                    "WHERE f.kind = 'music'").fetchone()["n"]
            return _sub_ok(start_response, {"scanStatus": {
                "scanning": False, "count": int(n)}})
        if name == "getRandomSongs":
            try:
                size = max(1, int(params.get("size") or 10))
            except Exception:
                size = 10
            rows = _sub_songs(order="RANDOM()", limit=(size, 0))
            return _sub_ok(start_response, {"randomSongs": {
                "song": [_sub_song_obj(r) for r in rows]}})
    except Exception:
        return _sub_fail(start_response, 0, "Internal error.")
    return _sub_fail(start_response, 0, "Unknown endpoint.")


def _subsonic_admin_panel():
    user, password = _sub_creds()
    if user and password:
        state = "已设置（账号：%s）" % _esc(user)
    else:
        state = "尚未设置，接口会拒绝所有请求"
    body = (
        '<div class="panel"><h2>手机播放（Subsonic）</h2>'
        '<div class="kv">Symfonium 等 Subsonic 客户端从这里接入'
        '音乐库。服务器地址：<b>' + SUBSONIC_PUBLIC_BASE + '</b>'
        '（IPv6 不通时把域名换成 debi4.su7.dpdns.org）。'
        '账号状态：<b>' + state + '</b>。用户名、密码只写不回显，'
        '留空的字段保持不变，密码至少 8 位。</div>'
        '<p style="font-size:13px;line-height:1.8">Symfonium 填写对照：'
        '服务器地址就填上面的 <b>' + SUBSONIC_PUBLIC_BASE + '</b>；'
        '用户名填本区设置的用户名；密码填本区设置的密码'
        '（就是在本区设置的那个——只写不回显，忘了就在本区重设）。</p>'
        '<p>用户名 <input id="ss-user" type="text" autocomplete="off" '
        'style="width:150px"> 新密码 '
        '<input id="ss-pass" type="password" '
        'autocomplete="new-password" style="width:150px"> '
        '<button class="btn" id="ss-save" type="button">保存</button> '
        '<span id="ss-msg" style="color:#8b94a7"></span></p>'
        '<p style="color:#8b94a7;font-size:13px;line-height:1.7">'
        '标记口径（与音乐页共用同一套三态标记，双向同步）：'
        '星标 = 喜欢；评分 1 = 不喜欢；评分 0 = 清除不喜欢；'
        '评分 2-5 = 喜欢；取消星标 = 清除喜欢。'
        '歌曲在手机端显示为：喜欢 = 已星标 + 评分 5；'
        '不喜欢 = 评分 1。</p>'
        '<script>'
        'async function ssPost(u,b){const r=await fetch(u,'
        '{method:"POST",headers:{"Content-Type":"application/json"},'
        'body:JSON.stringify(b)});return r.json();}'
        'document.getElementById("ss-save").addEventListener('
        '"click",async function(){'
        'var u=document.getElementById("ss-user").value.trim();'
        'var p=document.getElementById("ss-pass").value;'
        'var d=await ssPost("api/admin/subsonic",'
        '{user:u,password:p});'
        'document.getElementById("ss-msg").textContent='
        'd.ok?"已保存，刷新页面查看状态。":(d.message||"保存失败");'
        '});'
        '</script></div>')
    return body


def _fmt_duration(sec):
    sec = int(sec or 0)
    if sec >= 3600:
        return "%d:%02d:%02d" % (sec // 3600, (sec % 3600) // 60, sec % 60)
    return "%d:%02d" % (sec // 60, sec % 60)


def _fmt_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%.0f %s" if unit == "B" or n >= 100
                    else "%.1f %s") % (n, unit)
        n /= 1024.0
    return "%.1f TB" % n


def _fmt_wchars(n):
    n = int(n or 0)
    if n >= 10000:
        return "%.1fw字" % (n / 10000.0)
    return "%d字" % n


def _staging_bytes():
    total = 0
    for name in os.listdir(STAGING_DIR):
        try:
            total += os.path.getsize(os.path.join(STAGING_DIR, name))
        except Exception:
            pass
    return total


def _disk_free():
    try:
        return shutil.disk_usage(DATA_DIR).free
    except Exception:
        return 0


def _check_capacity(extra_bytes):
    if _staging_bytes() + extra_bytes > STAGING_BUDGET:
        raise ValueError("暂存区预算不足（上限 %s），请等已上传的归档完成后再传。"
                         % _fmt_size(STAGING_BUDGET))
    if extra_bytes > _disk_free() - DISK_MIN_FREE:
        raise ValueError("服务器磁盘剩余空间不足。")


# --------------------------------------------------- files / entries

def get_file(hash_):
    if not re.fullmatch(r"[a-f0-9]{64}", hash_ or ""):
        return None
    with _db() as conn:
        return conn.execute("SELECT * FROM files WHERE hash = ?",
                            (hash_,)).fetchone()


def get_entry(entry_id):
    try:
        entry_id = int(entry_id)
    except Exception:
        return None
    with _db() as conn:
        return conn.execute(
            "SELECT e.*, f.ext AS f_ext, f.size AS f_size, "
            "f.duration AS f_duration, f.width AS f_width, "
            "f.height AS f_height, f.status AS f_status, "
            "f.gpath AS f_gpath, f.error AS f_error, "
            "f.kind AS f_kind, f.category AS f_category, "
            "f.artist AS f_artist, f.album AS f_album, "
            "f.bit_rate AS f_bit_rate "
            "FROM entries e JOIN files f ON f.hash = e.hash "
            "WHERE e.id = ?", (entry_id,)).fetchone()


def _folder_of(ts):
    return time.strftime("%Y-%m", time.localtime(ts))


def _unique_title(conn, folder, title, exclude_id=None):
    base = title
    candidate = base
    n = 2
    while True:
        row = conn.execute(
            "SELECT id FROM entries WHERE folder = ? AND title = ?",
            (folder, candidate)).fetchone()
        if row is None or (exclude_id is not None
                           and row["id"] == exclude_id):
            return candidate
        candidate = "%s (%d)" % (base, n)
        n += 1


def insert_entry(hash_, title, folder, tags="", source="",
                 library_id=None, orig_name=""):
    now = time.time()
    if library_id is None:
        f = get_file(hash_)
        library_id = _resolve_library_id(
            (f["kind"] if f else "video") or "video", None)
    with _db() as conn:
        title = _unique_title(conn, folder, title[:200])
        cur = conn.execute(
            "INSERT INTO entries(hash, title, folder, tags, source, "
            "library_id, orig_name, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (hash_, title, folder, (tags or "")[:200],
             (source or "")[:120], library_id,
             (orig_name or "")[:255], now, now))
        return cur.lastrowid


def _mark_filename(row):
    name = row["title"] or row["hash"]
    if row["ext"]:
        name += "." + row["ext"]
    return name


def _sync_mark_files():
    """Rewrite likes.txt / dislikes.txt in DATA_DIR from the DB:
    one line per marked entry, "<hash>  <original filename>",
    in the order the marks were made.  Best-effort export; the
    entries table stays the source of truth."""
    try:
        with _db() as conn:
            rows = conn.execute(
                "SELECT e.hash AS hash, e.title AS title, "
                "f.ext AS ext, e.mark AS mark FROM entries e "
                "JOIN files f ON f.hash = e.hash "
                "WHERE e.mark IN (1, 2) "
                "ORDER BY e.mark_at ASC, e.id ASC").fetchall()
        for mark, fname in ((1, "likes.txt"), (2, "dislikes.txt")):
            lines = ["%s  %s" % (r["hash"], _mark_filename(r))
                     for r in rows if r["mark"] == mark]
            path = os.path.join(DATA_DIR, fname)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write("".join(line + "\n" for line in lines))
            os.replace(tmp, path)
    except Exception:
        pass


# ------------------------------------------------- playnow (B2) feed
# The B2 playnow bucket is a second video source for the feed.
# Its videos are NEVER ingested into entries/files; state lives
# in playnow_state keyed by the 12-hex B2 catalog id.

_PN_CACHE_TTL = 300
_pn_cache = {"items": None, "at": 0}
_pn_last_upload_fire = 0.0


def _is_pn_id(v):
    return isinstance(v, str) and v.startswith("pn:") and len(v) > 3



# ---- playnow B2 backend (merged from b2test 2026-12-01; no loopback service) ----
import base64 as _pnb_base64
import struct as _pnb_struct
import zlib as _pnb_zlib
from collections import OrderedDict as _pnb_OrderedDict
_PNB_BUCKET = "playnow"
_PNB_BUCKET_ID = "5ee54c59ca1002dda5270410"
_PNB_CF_HOST = "b2cdn.zin7.de"
_PNB_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
_PNB_CRED_PATH = os.path.join(DATA_DIR, "b2_credentials.json")
_PNB_ZIPMETA_DIR = os.path.join(DATA_DIR, "pn_zipmeta")
_PNB_CATALOG_PATH = os.path.join(DATA_DIR, "pn_catalog.json")
_PNB_CATALOG_TTL_S = 300
_PNB_ZIP_CACHE_MB = 64
_pnb_zip_cache = _pnb_OrderedDict()
_pnb_zip_cache_bytes = {"n": 0}
_pnb_catalog_mem = {"items": None, "hash": None, "built_at": 0}
_pnb_auth = {"api_url": None, "auth_token": None, "download_url": None, "expires": 0}
def _pnb_load_creds():
    with open(_PNB_CRED_PATH) as f:
        return json.load(f)

def _pnb_authorize():
    """b2_authorize_account; cache token (valid ~24h)."""
    if _pnb_auth["auth_token"] and time.time() < _pnb_auth["expires"] - 300:
        return _pnb_auth
    creds = _pnb_load_creds()
    basic = _pnb_base64.b64encode(
        f"{creds['key_id']}:{creds['application_key']}".encode()
    ).decode()
    req = urllib.request.Request(
        "https://api.backblazeb2.com/b2api/v2/b2_authorize_account",
        headers={"Authorization": f"Basic {basic}"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    _pnb_auth.update(
        api_url=data["apiUrl"],
        auth_token=data["authorizationToken"],
        download_url=data["downloadUrl"],
        expires=time.time() + 23 * 3600,
    )
    return _pnb_auth

def _pnb_download_auth_token(file_name, bucket_id=None, valid_seconds=7 * 24 * 3600):
    """b2_get_download_authorization for one file (private bucket)."""
    auth = _pnb_authorize()
    creds = _pnb_load_creds()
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

def _pnb_cf_download_url(file_name, bucket, bucket_id):
    """CF-proxied B2 download URL (B2 egress free via Bandwidth Alliance)."""
    import urllib.parse

    token = _pnb_download_auth_token(file_name, bucket_id=bucket_id)
    enc = urllib.parse.quote(file_name, safe="/")
    return f"https://{_PNB_CF_HOST}/file/{bucket}/{enc}?Authorization={token}"

def _pnb_play_download_url(file_name):
    """Native B2 download URL for the video-playback bucket."""
    import urllib.parse

    auth = _pnb_authorize()
    token = _pnb_download_auth_token(file_name, bucket_id=_PNB_BUCKET_ID)
    base = auth["download_url"].rstrip("/")
    enc = urllib.parse.quote(file_name, safe="/")
    return f"{base}/file/{_PNB_BUCKET}/{enc}?Authorization={token}"

def _pnb_play_cf_url(file_name):
    """CF-proxied download URL for the video-playback bucket."""
    return _pnb_cf_download_url(file_name, _PNB_BUCKET, _PNB_BUCKET_ID)

def _pnb_fetch_range(url, start, end):
    """Fetch bytes [start, end) from a URL (Range request)."""
    headers = {
        "User-Agent": _PNB_UA,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Range": f"bytes={start}-{end - 1}",
    }
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()

def _pnb_parse_eocd(tail, zip_size):
    """Find + parse the End of Central Directory record in the tail bytes."""
    sig = b"PK\x05\x06"
    idx = tail.rfind(sig)
    while idx >= 0:
        if idx + 22 <= len(tail):
            (disk, cd_disk, n_disk, n_total, cd_size, cd_off, c_len) = _pnb_struct.unpack(
                "<HHHHIIH", tail[idx + 4 : idx + 22]
            )
            # the EOCD must end exactly at the end of the file
            if idx + 22 + c_len == len(tail):
                return {"count": n_total, "cd_size": cd_size, "cd_off": cd_off}
        idx = tail.rfind(sig, 0, idx)
    raise ValueError("EOCD not found")

def _pnb_decode_zip_name(raw, flags):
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

def _pnb_parse_central_dir(data):
    """Parse central-directory bytes -> list of entries (dicts)."""
    entries = []
    off = 0
    while off + 46 <= len(data):
        if data[off : off + 4] != b"PK\x01\x02":
            break
        (ver_made, ver_need, flags, method, mtime, mdate, crc, comp, uncomp,
         n_len, x_len, c_len, disk, iattr, eattr, lh_off) = _pnb_struct.unpack(
            "<HHHHHHIIIHHHHHII", data[off + 4 : off + 46]
        )
        raw = data[off + 46 : off + 46 + n_len]
        name = _pnb_decode_zip_name(raw, flags)
        entries.append({
            "name": name, "method": method, "comp": comp, "uncomp": uncomp,
            "lh_off": lh_off, "crc": crc,
        })
        off += 46 + n_len + x_len + c_len
    return entries

def _pnb_zip_metadata(zip_path, zip_size):
    """Per-ZIP metadata (cached on disk). Only reads the ZIP when new/changed."""
    os.makedirs(_PNB_ZIPMETA_DIR, exist_ok=True)
    meta_path = _pnb_zip_meta_path(zip_path)
    try:
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
        if meta.get("zip") == zip_path and (zip_size == 0 or meta.get("zip_size") == zip_size):
            return meta
    except (OSError, ValueError):
        pass
    # Build it once: EOCD -> central directory -> local headers (data offsets).
    url = _pnb_cf_download_url(zip_path, _PNB_BUCKET, _PNB_BUCKET_ID)
    tail_len = min(65557, zip_size)
    tail = _pnb_fetch_range(url, zip_size - tail_len, zip_size)
    eocd = _pnb_parse_eocd(tail, zip_size)
    cd = _pnb_fetch_range(url, eocd["cd_off"], eocd["cd_off"] + eocd["cd_size"])
    entries = _pnb_parse_central_dir(cd)
    videos = []
    for e in entries:
        if not e["name"].lower().endswith(".mp4"):
            continue
        # local header: 30 fixed bytes, then name + extra; data follows.
        lh = _pnb_fetch_range(url, e["lh_off"], e["lh_off"] + 64)
        if lh[:4] != b"PK\x03\x04":
            continue
        n_len, x_len = _pnb_struct.unpack("<HH", lh[26:30])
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

def _pnb_zip_meta_path(zip_path):
    h = hashlib.sha256(zip_path.encode("utf-8")).hexdigest()[:16]
    return os.path.join(_PNB_ZIPMETA_DIR, h + ".json")

def _pnb_list_files():
    """List files in the playnow bucket via the B2 API (name + size)."""
    auth = _pnb_authorize()
    out = []
    start = None
    while True:
        body = {"bucketId": _PNB_BUCKET_ID, "maxFileCount": 1000}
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

def _pnb_catalog_id(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]

def _pnb_build_catalog(listing):
    """Build the unified video catalog from a bucket listing."""
    items = []
    loose = [f for f in listing if f["name"].lower().endswith(".mp4")]
    zips = [f for f in listing if f["name"].lower().endswith(".zip")]
    for f in sorted(loose, key=lambda x: x["name"]):
        items.append({
            "id": _pnb_catalog_id("file:" + f["name"]),
            "file": f["name"], "zip": None, "inner": None,
            "size": f["size"], "src": "file",
        })
    for z in sorted(zips, key=lambda x: x["name"]):
        try:
            meta = _pnb_zip_metadata(z["name"], z["size"])
        except Exception:  # noqa: BLE001 - a bad ZIP just contributes nothing
            continue
        for v in meta["files"]:
            items.append({
                "id": _pnb_catalog_id("zip:" + z["name"] + "|" + v["name"]),
                "file": v["name"], "zip": z["name"], "inner": v["name"],
                "size": v["uncomp"], "src": "zip", "zip_size": z["size"],
            })
    return items

def _pnb_get_catalog(force=False):
    """Catalog (cached in memory 5 min; rebuilt only when the listing changes)."""
    now = time.time()
    if (not force and _pnb_catalog_mem["items"] is not None
            and now - _pnb_catalog_mem["built_at"] < _PNB_CATALOG_TTL_S):
        return _pnb_catalog_mem["items"]
    listing = _pnb_list_files()
    listing_hash = hashlib.sha256(
        json.dumps(sorted((f["name"], f["size"]) for f in listing)).encode()
    ).hexdigest()
    if not force and _pnb_catalog_mem["items"] is not None and _pnb_catalog_mem["hash"] == listing_hash:
        _pnb_catalog_mem["built_at"] = now
        return _pnb_catalog_mem["items"]
    # disk cache: same listing -> reuse, no ZIP metadata re-read at all
    try:
        with open(_PNB_CATALOG_PATH, encoding="utf-8") as f:
            disk = json.load(f)
        if (not force and disk.get("hash") == listing_hash
                and isinstance(disk.get("items"), list)):
            _pnb_catalog_mem.update({"items": disk["items"], "hash": listing_hash, "built_at": now})
            return disk["items"]
    except (OSError, ValueError):
        pass
    items = _pnb_build_catalog(listing)
    tmp = _PNB_CATALOG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"hash": listing_hash, "built_at": now, "items": items}, f, ensure_ascii=False)
    os.replace(tmp, _PNB_CATALOG_PATH)
    _pnb_catalog_mem.update({"items": items, "hash": listing_hash, "built_at": now})
    return items

def _pnb_get_zip_video_bytes(entry):
    """Decompressed bytes of one video inside a ZIP (LRU-cached, 64 MB cap)."""
    vid = entry["id"]
    if vid in _pnb_zip_cache:
        _pnb_zip_cache.move_to_end(vid)
        return _pnb_zip_cache[vid]
    # read only this ZIP's metadata (cached; rebuilt only if the ZIP changed)
    meta = _pnb_zip_metadata(entry["zip"], entry.get("zip_size") or 0)
    target = None
    for v in meta["files"]:
        if v["name"] == entry["inner"]:
            target = v
            break
    if target is None:
        raise ValueError("video not in ZIP metadata")
    url = _pnb_cf_download_url(entry["zip"], _PNB_BUCKET, _PNB_BUCKET_ID)
    comp = _pnb_fetch_range(url, target["offset"], target["offset"] + target["comp"])
    if target["method"] == 0:
        data = comp
    elif target["method"] == 8:
        data = _pnb_zlib.decompress(comp, -15)
    else:
        raise ValueError(f"unsupported ZIP method {target['method']}")
    _pnb_zip_cache[vid] = data
    _pnb_zip_cache.move_to_end(vid)
    _pnb_zip_cache_bytes["n"] += len(data)
    while (_pnb_zip_cache_bytes["n"] > _PNB_ZIP_CACHE_MB * 1000 * 1000
           and len(_pnb_zip_cache) > 1):
        _, old = _pnb_zip_cache.popitem(last=False)
        _pnb_zip_cache_bytes["n"] -= len(old)
    return data

def _pnb_resolve(bid):
    try:
        for it in _pnb_get_catalog():
            if it["id"] == bid:
                return it
    except Exception:
        pass
    return None

def _playnow_catalog():
    """B2 playnow catalog built in-process (merged b2test backend).
    Cached in-process for 300 s. On ANY failure return [] so
    the feed degrades to Drive-only instead of 500ing."""
    now = time.time()
    if _pn_cache["items"] is not None \
            and now - _pn_cache["at"] < _PN_CACHE_TTL:
        return _pn_cache["items"]
    items = []
    try:
        items = [it for it in _pnb_get_catalog()
                 if re.fullmatch(r"[0-9a-f]{12}", it.get("id") or "")]
    except Exception:
        items = []
    _pn_cache["items"] = items
    _pn_cache["at"] = now
    return items


def _pn_title(it):
    name = (it.get("inner") or it.get("file") or "").split("/")[-1]
    if name.lower().endswith(".mp4"):
        name = name[:-4]
    return name


def _playnow_state_map():
    try:
        with _db() as conn:
            rows = conn.execute(
                "SELECT bid, seen_at, mark, mark_at, play_pos, "
                "title FROM playnow_state").fetchall()
        return {r["bid"]: dict(r) for r in rows}
    except Exception:
        return {}


def _playnow_ensure(bid, title=""):
    """Make sure a playnow_state row exists (title filled when
    known) so later mark/seen/progress UPDATEs have a row."""
    try:
        with _db() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO playnow_state(bid, title) "
                "VALUES(?, ?)", (bid, title or ""))
            if title:
                conn.execute(
                    "UPDATE playnow_state SET title = ? WHERE "
                    "bid = ? AND (title IS NULL OR title = '')",
                    (title, bid))
    except Exception:
        pass


def _merge_feed_lists(a, b):
    """Proportionally interleave two ordered lists (Bresenham):
    the mix ratio follows the list sizes, the order inside each
    list is preserved."""
    if not a:
        return list(b)
    if not b:
        return list(a)
    out = []
    i = j = 0
    na, nb = len(a), len(b)
    while i < na or j < nb:
        if j >= nb or (i < na and (i + 1) * nb <= (j + 1) * na):
            out.append(a[i])
            i += 1
        else:
            out.append(b[j])
            j += 1
    return out


def _playnow_export_filename(title, bid):
    t = (title or "").strip() or bid
    return t if t.lower().endswith(".mp4") else t + ".mp4"


def _sync_playnow_export():
    """Rewrite playnow-likes/dislikes/seen.txt in DATA_DIR from
    playnow_state (same two-space format as likes.txt) and fire
    the B2 uploader at most once per 5 minutes. Best-effort:
    the DB stays the source of truth and the next run retries."""
    global _pn_last_upload_fire
    try:
        with _db() as conn:
            rows = conn.execute(
                "SELECT bid, title, seen_at, mark, mark_at "
                "FROM playnow_state ORDER BY mark_at ASC, "
                "bid ASC").fetchall()
        for mark, fname in ((1, "playnow-likes.txt"),
                            (2, "playnow-dislikes.txt")):
            lines = ["%s  %s" % (r["bid"], _playnow_export_filename(
                r["title"], r["bid"]))
                for r in rows if r["mark"] == mark]
            path = os.path.join(DATA_DIR, fname)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write("".join(line + "\n" for line in lines))
            os.replace(tmp, path)
        seen = [r for r in rows if r["seen_at"]]
        seen.sort(key=lambda r: (r["seen_at"] or 0))
        path = os.path.join(DATA_DIR, "playnow-seen.txt")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("".join(
                "%s  %s\n" % (r["bid"], _playnow_export_filename(
                    r["title"], r["bid"])) for r in seen))
        os.replace(tmp, path)
    except Exception:
        pass
    try:
        now = time.time()
        if now - _pn_last_upload_fire < 300:
            return
        script = os.path.join(DATA_DIR, "export_playnow.py")
        if not os.path.exists(script):
            return
        _pn_last_upload_fire = now
        subprocess.Popen(
            ["python3", script],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
    except Exception:
        pass


def delete_entry(entry_id):
    with _db() as conn:
        row = conn.execute("SELECT hash FROM entries WHERE id = ?",
                           (entry_id,)).fetchone()
        if row is None:
            return False
        conn.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
        left = conn.execute("SELECT COUNT(*) c FROM entries WHERE hash = ?",
                            (row["hash"],)).fetchone()["c"]
        if left == 0:
            conn.execute(
                "UPDATE files SET orphaned_at = ? WHERE hash = ? "
                "AND orphaned_at = 0", (time.time(), row["hash"]))
    _sync_mark_files()
    return True


def _local_path(file_row):
    return os.path.join(STAGING_DIR,
                        file_row["hash"] + "." + (file_row["ext"] or "mp4"))


_warm_lock = threading.Lock()
_warm_queue = queue.Queue()
_warm_pending = set()
_warm_started = False


def _cache_path(file_row):
    return os.path.join(
        CACHE_DIR,
        file_row["hash"] + "." + (file_row["ext"] or "mp4"))


def _cache_file(file_row):
    _prune_runtime_cache()
    p = _cache_path(file_row)
    return p if os.path.exists(p) else None


def _cache_enforce():
    """Threshold maintenance: while the cache is UNDER the budget
    nothing is touched at all. Only when over budget, evict LRU
    (oldest mtime first) in one batch down to 90% of the budget,
    so the cache does not hover at the line being nudged file by
    file."""
    try:
        files, total = [], 0
        for name in os.listdir(CACHE_DIR):
            if name.endswith(".tmp"):
                continue
            p = os.path.join(CACHE_DIR, name)
            try:
                st = os.stat(p)
            except Exception:
                continue
            files.append((st.st_mtime, st.st_size, p))
            total += st.st_size
        if total <= CACHE_BUDGET_BYTES:
            return
        target = CACHE_BUDGET_BYTES * 9 // 10
        files.sort()
        for _mt, size, p in files:
            if total <= target:
                break
            try:
                os.unlink(p)
                total -= size
            except Exception:
                pass
    except Exception:
        pass


def _cache_keep_local(file_row, local):
    """After archiving, keep a short video's local copy in the
    cache instead of deleting it: the feed's fast path."""
    try:
        if ((file_row["kind"] if "kind" in file_row.keys() else "video")
                != "video"):
            return False
        if (int(file_row["size"] or 0) <= SHORT_MAX_BYTES
                and os.path.exists(local)):
            os.replace(local, _cache_path(file_row))
            _cache_enforce()
            return True
    except Exception:
        pass
    return False


def _cache_download(file_row):
    tmp = _cache_path(file_row) + ".tmp"
    try:
        url = resolve_loopback_url(file_row)
        with urllib.request.urlopen(url, timeout=300) as resp, \
                open(tmp, "wb") as fh:
            shutil.copyfileobj(resp, fh, 262144)
        if os.path.getsize(tmp) == int(file_row["size"] or 0):
            os.replace(tmp, _cache_path(file_row))
        else:
            os.unlink(tmp)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass


def _warm_loop():
    """One background worker draining the warm queue sequentially
    (batched updates: no parallel Drive pulls competing with
    playback). Cache maintenance runs once per drained batch."""
    while True:
        file_row = _warm_queue.get()
        with _warm_lock:
            _warm_pending.discard(file_row["hash"])
        try:
            if not _cache_file(file_row):
                _cache_download(file_row)
        except Exception:
            pass
        if _warm_queue.empty():
            _cache_enforce()


def _cache_warm(file_row):
    """Queue an archived short video for background caching.
    Callers only enqueue; the single worker downloads in order."""
    global _warm_started
    if file_row["status"] != "archived":
        return
    if int(file_row["size"] or 0) > SHORT_MAX_BYTES:
        return
    if _cache_file(file_row):
        return
    h = file_row["hash"]
    with _warm_lock:
        if h in _warm_pending:
            return
        _warm_pending.add(h)
        start = not _warm_started
        _warm_started = True
    _warm_queue.put({"hash": h, "ext": file_row["ext"],
                     "size": file_row["size"],
                     "gpath": file_row["gpath"],
                     "status": "archived"})
    if start:
        threading.Thread(target=_warm_loop, daemon=True).start()


def ingest_staged_file(staged_path, display_name, folder=None, tags="",
                       source="", library_id=None):
    """Hash a fully-received staging file, dedupe, and register it.

    Returns (entry_id, file_hash, is_duplicate_file). The staging
    file is consumed: deleted for duplicates, renamed to its hash
    name for new files (until the worker archives it)."""
    if os.path.getsize(staged_path) == 0:
        os.unlink(staged_path)
        raise ValueError("空文件（0 字节），已忽略。")
    digest = _file_digest(staged_path)
    orig = display_name or "video.mp4"
    ext = ""
    if "." in orig:
        cand = orig.rsplit(".", 1)[1].lower()
        if re.fullmatch(r"[a-z0-9]{1,5}", cand):
            ext = cand
    title = os.path.splitext(orig)[0] or digest[:8]
    now = time.time()
    folder = folder or _folder_of(now)
    existing = get_file(digest)
    if existing is not None:
        os.unlink(staged_path)
        with _db() as conn:
            conn.execute(
                "UPDATE files SET dup_count = dup_count + 1, "
                "orphaned_at = 0, updated_at = ? WHERE hash = ?",
                (now, digest))
        entry_id = insert_entry(
            digest, title, folder, tags, source,
            library_id=_resolve_library_id(
                (existing["kind"] if "kind" in existing.keys()
                 else None) or _kind(existing["ext"]), library_id),
            orig_name=orig)
        return entry_id, digest, True
    if not ext:
        ext = "mp4"
    kind = _kind(ext)
    final = os.path.join(STAGING_DIR, digest + "." + ext)
    os.replace(staged_path, final)
    meta = {"duration": 0, "width": 0, "height": 0}
    category = ""
    audio = {"duration": 0.0, "bit_rate": 0, "title": "",
             "artist": "", "album": ""}
    if kind == "video":
        meta = _probe(final)
        _probe_cache[digest] = meta
        _make_thumb(final, digest)
    elif kind == "image":
        meta = _probe(final)
        _probe_cache[digest] = meta
        _make_image_thumb(final, digest)
    elif kind == "novel":
        try:
            _index_novel(final, digest)
        except Exception:
            pass
    elif kind == "file":
        category = _category_for_ext(ext)
    elif kind == "music":
        audio = _probe_audio(final)
        meta = {"duration": audio.get("duration") or 0,
                "width": 0, "height": 0}
        _make_cover_thumb(final, digest)
    size = os.path.getsize(final)
    with _db() as conn:
        conn.execute(
            "INSERT INTO files(hash, ext, size, duration, width, "
            "height, status, kind, category, artist, album, "
            "bit_rate, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,'local',?,?,?,?,?,?,?)",
            (digest, ext, size, meta.get("duration") or 0,
             meta.get("width") or 0, meta.get("height") or 0,
             kind, category, audio.get("artist") or "",
             audio.get("album") or "",
             audio.get("bit_rate") or 0, now, now))
    if kind == "music" and audio.get("title"):
        title = audio["title"]
    entry_id = insert_entry(
        digest, title, folder, tags, source,
        library_id=_resolve_library_id(kind, library_id),
        orig_name=orig)
    _ensure_worker()
    return entry_id, digest, False


# ------------------------------------------------------- web uploads

_uploads = {}
_uploads_lock = threading.Lock()
UPLOAD_CHUNK = 8 * 1024 * 1024


# Upload sessions are mirrored to STAGING_DIR as <uid>.sess.json
# so a service restart (deploy, crash) mid-batch no longer kills
# in-flight uploads: the .part bytes were always on disk, and now
# the session state (declared size, received chunk set, tags,
# target library) survives with them. Loaded lazily on first use
# after a restart; the in-memory dict stays the hot path.
def _sess_path(uid):
    return os.path.join(STAGING_DIR, uid + ".sess.json")


def _save_sess(uid, sess):
    try:
        data = dict(sess)
        data["got"] = sorted(sess.get("got") or [])
        tmp = _sess_path(uid) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, _sess_path(uid))
    except Exception:
        pass


def _load_sess(uid):
    with _uploads_lock:
        sess = _uploads.get(uid)
    if sess is not None:
        return sess
    try:
        with open(_sess_path(uid), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return None
    data["got"] = set(data.get("got") or [])
    data["path"] = os.path.join(STAGING_DIR, uid + ".part")
    if not os.path.exists(data["path"]):
        return None
    with _uploads_lock:
        _uploads[uid] = data
    return data


def _drop_sess_file(uid):
    try:
        os.unlink(_sess_path(uid))
    except Exception:
        pass


def _merge_chute(tags, relpath):
    """Append the folder-path tag derived from a relative path
    (the DAV chute convention), if any."""
    chute = ""
    if relpath:
        segs = [seg for seg in str(relpath).replace("\\", "/")
                .split("/") if seg][:-1]
        chute = "/".join(segs)[:120]
    if chute:
        tags = ((tags + ",") if tags else "") + chute
    return tags


def register_dup(digest, name, tags, source, library_id=None):
    """Create an entry for an already-stored file without any
    upload (the client-side precheck's fast path). Mirrors the
    duplicate branch of ingest_staged_file."""
    if get_file(digest) is None:
        return None
    title = os.path.splitext(name or "")[0] or digest[:8]
    now = time.time()
    with _db() as conn:
        conn.execute(
            "UPDATE files SET dup_count = dup_count + 1, "
            "orphaned_at = 0, updated_at = ? WHERE hash = ?",
            (now, digest))
    f = get_file(digest)
    return insert_entry(
        digest, title, _folder_of(now), tags, source,
        library_id=_resolve_library_id(
            (f["kind"] if f else "video") or "video", library_id),
        orig_name=name or "")


def _upload_check_one(item):
    """One precheck verdict for the batch upload check.

    Accepts {'hash'|'digest', size, name} dicts or a bare digest
    string. exists is true only when a stored file has this
    digest (and the given size, when provided, matches it)."""
    if isinstance(item, str):
        item = {"hash": item}
    if not isinstance(item, dict):
        return {"hash": "", "exists": False}
    digest = (item.get("hash") or item.get("digest")
              or "")
    if not isinstance(digest, str):
        digest = ""
    digest = digest.strip().lower()
    out = {"hash": digest, "exists": False}
    if re.fullmatch(r"[a-f0-9]{64}", digest) is None:
        return out
    f = get_file(digest)
    if f is None:
        return out
    try:
        want = int(item.get("size") or 0)
    except Exception:
        want = 0
    if want and int(f["size"] or 0) != want:
        return out
    title = None
    with _db() as conn:
        row = conn.execute(
            "SELECT title FROM entries WHERE hash = ? "
            "ORDER BY id LIMIT 1", (digest,)).fetchone()
        if row is not None:
            title = row["title"]
    out["exists"] = True
    out["file"] = {"size": int(f["size"] or 0),
                   "ext": f["ext"] or "",
                   "status": f["status"] or "",
                   "title": title}
    return out


def _upload_name_check_one(item, library_id=None):
    """One filename-phase precheck verdict.

    Scope: the entry must already live in the upload's
    destination scope -- the kind derived from the filename
    extension (the same _kind() the ingest path uses) and the
    library that _resolve_library_id(kind, library_id) yields,
    exactly as ingest would file it. A hit requires the stored
    original filename (entries.orig_name; legacy rows backfilled
    as title + "." + ext, the _mark_filename convention) AND
    the stored file size to both equal the candidate's. Other
    kinds / other libraries never match."""
    if not isinstance(item, dict):
        return {"name": "", "exists": False}
    name = (item.get("name") or "").strip()
    out = {"name": name, "exists": False}
    if not name:
        return out
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    out["name"] = base
    if not base:
        return out
    try:
        size = int(item.get("size") or 0)
    except Exception:
        size = 0
    if size <= 0:
        return out
    ext = base.rsplit(".", 1)[1].lower() if "." in base else ""
    kind = _kind(ext)
    lib = _resolve_library_id(kind, library_id)
    with _db() as conn:
        row = conn.execute(
            "SELECT e.id AS id, e.title AS title, "
            "f.size AS size, f.ext AS ext, f.status AS status "
            "FROM entries e JOIN files f ON f.hash = e.hash "
            "WHERE e.library_id = ? AND f.kind = ? AND f.size = ? "
            "AND (e.orig_name = ? OR "
            "(COALESCE(e.orig_name, '') = '' AND "
            "(e.title || CASE WHEN f.ext <> '' "
            "THEN '.' || f.ext ELSE '' END) = ?)) "
            "ORDER BY e.id LIMIT 1",
            (lib, kind, size, base, base)).fetchone()
    if row is None:
        return out
    out["exists"] = True
    out["entry"] = {"id": row["id"], "title": row["title"],
                    "size": int(row["size"] or 0),
                    "ext": row["ext"] or "",
                    "status": row["status"] or ""}
    return out


def upload_init(name, size, title, tags, source, relpath="",
                library_id=None):
    tags = _merge_chute(tags, relpath)
    size = int(size or 0)
    if size <= 0:
        raise ValueError("文件大小无效。")
    _check_capacity(size)
    uid = hashlib.sha256(
        ("%s:%s:%s" % (name, size, time.time())).encode()).hexdigest()[:20]
    part_path = os.path.join(STAGING_DIR, uid + ".part")
    with open(part_path, "wb"):
        pass
    sess = {"name": name, "size": size, "title": title,
            "tags": tags, "source": source,
            "path": part_path, "at": time.time(),
            "got": set(), "library_id": library_id}
    with _uploads_lock:
        _uploads[uid] = sess
    _save_sess(uid, sess)
    return uid


def upload_chunk(uid, offset, data):
    sess = _load_sess(uid)
    if sess is None:
        raise ValueError("上传会话不存在或已过期。")
    with open(sess["path"], "r+b") as fh:
        fh.seek(int(offset))
        fh.write(data)
    with _uploads_lock:
        sess["got"].add(int(offset) // UPLOAD_CHUNK)
    _save_sess(uid, sess)
    return len(data)


def upload_complete(uid):
    sess = _load_sess(uid)
    with _uploads_lock:
        _uploads.pop(uid, None)
    if sess is None:
        raise ValueError("上传会话不存在或已过期。")
    part = sess["path"]
    expected_chunks = -(-sess["size"] // UPLOAD_CHUNK)
    if len(sess["got"]) < expected_chunks:
        with _uploads_lock:
            _uploads[uid] = sess
        _save_sess(uid, sess)
        raise ValueError("分片不完整：收到 %d / %d 片，"
                         "请补传缺失分片后重试。"
                         % (len(sess["got"]), expected_chunks))
    actual = os.path.getsize(part)
    if actual != sess["size"]:
        raise ValueError("文件不完整：收到 %d / 应为 %d 字节。"
                         % (actual, sess["size"]))
    _drop_sess_file(uid)
    entry_id, digest, dup = ingest_staged_file(
        part, sess["name"], tags=sess["tags"], source=sess["source"],
        library_id=sess.get("library_id"))
    return {"entry_id": entry_id, "hash": digest, "duplicate": dup}


# ------------------------------------------------------------- worker

# ------------------------------------------- Drive direct verify
# Verifying an upload through AList means listing the whole
# /videos folder (1500+ objects and growing) once per check -
# several listings per archived file, each costing many seconds,
# and the listing still lags a just-finished upload, so files
# were re-uploaded or written off as unconfirmable. The Drive
# API answers the same question with one targeted name query,
# so verification goes straight there. AList keeps its link-
# source role (uploads and signed URLs) untouched.

_DRIVE = {"token": "", "at": 0.0}
_DRIVE_LOCK = threading.Lock()


class _DriveError(Exception):
    pass


def _drive_token():
    with _DRIVE_LOCK:
        if _DRIVE["token"] and time.time() - _DRIVE["at"] < 3000:
            return _DRIVE["token"]
        refresh = _cred("google_refresh_token")
        client_id = _cred("google_client_id")
        client_secret = _cred("google_client_secret")
        if not (refresh and client_id and client_secret):
            raise _DriveError("谷歌凭据未配置完整。")
        body = urllib.parse.urlencode({
            "client_id": client_id, "client_secret": client_secret,
            "refresh_token": refresh,
            "grant_type": "refresh_token"}).encode()
        req = urllib.request.Request(
            "https://oauth2.googleapis.com/token", data=body,
            headers={"Content-Type":
                     "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8",
                                                     "replace"))
        except Exception as exc:
            raise _DriveError("谷歌令牌刷新失败：%s" % str(exc)[:100])
        token = data.get("access_token")
        if not token:
            raise _DriveError("谷歌令牌刷新失败：无 access_token。")
        _DRIVE["token"] = token
        _DRIVE["at"] = time.time()
        return token


def _drive_list(q):
    """One Drive files.list call; returns the files array."""
    relay = _cred("drive_relay_url")
    rtoken = _cred("drive_relay_token")
    if relay and rtoken:
        req = urllib.request.Request(
            relay.rstrip("/") + "/api/drive/query",
            data=json.dumps({"q": q}).encode(),
            headers={"Authorization": rtoken,
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8",
                                                     "replace"))
            return data.get("files") or []
        except Exception as exc:
            raise _DriveError("Drive \u4e2d\u7ee7\u67e5\u8be2\u5931\u8d25\uff1a%s" % str(exc)[:100])
    params = urllib.parse.urlencode({
        "q": q, "fields": "files(id,name,size)", "spaces": "drive",
        "pageSize": "10"})
    url = "https://www.googleapis.com/drive/v3/files?" + params
    for attempt in (1, 2):
        req = urllib.request.Request(
            url, headers={"Authorization": "Bearer " + _drive_token()})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8",
                                                     "replace"))
            return data.get("files") or []
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 1:
                with _DRIVE_LOCK:
                    _DRIVE["token"] = ""
                continue
            raise _DriveError("Drive 查询失败：HTTP %s" % exc.code)
        except _DriveError:
            raise
        except Exception as exc:
            raise _DriveError("Drive 查询失败：%s" % str(exc)[:100])
    return []


def _drive_videos_dir():
    """Drive id of the /videos folder under the configured root
    folder, cached in kv. None when it cannot be determined;
    callers then query by the (globally unique) hash name alone."""
    cached = kv_get("drive_videos_dir_id")
    if cached:
        return cached
    root = _cred("google_root_folder_id")
    if not root:
        return None
    q = ("name = 'videos' and '%s' in parents and "
         "mimeType = 'application/vnd.google-apps.folder' "
         "and trashed = false" % root)
    try:
        files = _drive_list(q)
    except _DriveError:
        return None
    if not files:
        return None
    folder_id = files[0].get("id")
    if folder_id:
        kv_set("drive_videos_dir_id", folder_id)
    return folder_id


def _remote_size_drive(remote_path):
    """Targeted Drive lookup for one object: its size, or None
    when absent. Raises _DriveError when the API itself fails,
    so the caller can fall back to the AList listing."""
    _, _, name = remote_path.rpartition("/")
    base_q = "name = '%s' and trashed = false" % name
    folder = (_drive_videos_dir()
              if remote_path.startswith("/videos/") else None)
    files = []
    if folder:
        files = _drive_list(base_q + " and '%s' in parents" % folder)
        if not files:
            # A parent-constrained miss proves nothing while the
            # cached folder id could be stale; ask once more by
            # name alone and drop the cached id if that hits.
            files = _drive_list(base_q)
            if files:
                kv_set("drive_videos_dir_id", "")
    else:
        files = _drive_list(base_q)
    for item in files:
        if item.get("name") == name:
            try:
                return int(item.get("size") or 0)
            except Exception:
                return 0
    return None


def _remote_size_fast(remote_path):
    """Size of a remote object, or None when absent. Primary
    source is a targeted Drive API query; when the Drive API is
    unavailable (credentials, network), fall back to the old
    refreshed AList listing so archiving degrades instead of
    breaking."""
    return _remote_size(remote_path)



def _remote_size(remote_path):
    """Size of a remote object, or None when absent. Deliberately
    reads a refreshed folder listing: AList's fs/get resolves
    through a cached listing and reports a just-uploaded file as
    'object not found' until the cache catches up, which used to
    fail the post-upload check and re-upload the same file."""
    dir_path, _, name = remote_path.rpartition("/")
    for item in ALIST.fs_list(dir_path or "/"):
        if item.get("name") == name and not item.get("is_dir"):
            try:
                return int(item.get("size") or 0)
            except Exception:
                return 0
    return None


_mkdir_done = set()


def _archive_one(row):
    local = _local_path(row)
    remote = _target_gpath(row)
    dir_path = remote.rpartition("/")[0]
    if dir_path and dir_path not in _mkdir_done:
        try:
            ALIST.fs_mkdir(dir_path)
        except Exception:
            pass
        _mkdir_done.add(dir_path)
    # Idempotent: a matching object already on Drive (e.g. an
    # earlier attempt whose upload landed but whose bookkeeping
    # failed) is adopted, never uploaded again.
    remote_size = _remote_size_fast(remote)
    if remote_size is None:
        ALIST.upload_file(local, remote)
        for attempt in range(6):
            time.sleep((1, 2, 3, 5, 5, 5)[attempt])
            remote_size = _remote_size_fast(remote)
            if remote_size is not None:
                break
    if remote_size is None:
        raise AlistError("上传后仍无法在谷歌硬盘确认该文件。")
    if int(remote_size) != int(row["size"]):
        raise AlistError("归档校验失败：远端大小 %s 与本地 %s 不一致。"
                         % (remote_size, row["size"]))
    with _db() as conn:
        conn.execute(
            "UPDATE files SET status = 'archived', gpath = ?, error = '', "
            "updated_at = ? WHERE hash = ?",
            (remote, time.time(), row["hash"]))
    # Warm AList's listing cache for the target folder: without
    # this, fs/get by path reports "object not found" for minutes
    # after an upload lands (stale cached listing), which reads
    # as a playback failure on freshly added files.
    try:
        ALIST.fs_list(dir_path or "/")
    except Exception:
        pass
    if not _cache_keep_local(row, local):
        try:
            os.unlink(local)
        except Exception:
            pass


def _reap_orphans():
    """Delete Drive objects + rows for files with no entries left,
    after a grace period (protects against accidental deletes)."""
    cutoff = time.time() - ORPHAN_GRACE
    with _db() as conn:
        rows = conn.execute(
            "SELECT f.* FROM files f WHERE f.orphaned_at > 0 "
            "AND f.orphaned_at < ? AND NOT EXISTS "
            "(SELECT 1 FROM entries e WHERE e.hash = f.hash)",
            (cutoff,)).fetchall()
    for row in rows:
        try:
            if row["status"] == "archived" and row["gpath"]:
                dir_path, _, name = row["gpath"].rpartition("/")
                ALIST.fs_remove(dir_path or "/", [name])
            local = _local_path(row)
            if os.path.exists(local):
                os.unlink(local)
            cached = _cache_path(row)
            if os.path.exists(cached):
                os.unlink(cached)
            thumb = os.path.join(THUMB_DIR, row["hash"] + ".jpg")
            if os.path.exists(thumb):
                os.unlink(thumb)
            with _db() as conn:
                conn.execute("DELETE FROM files WHERE hash = ?",
                             (row["hash"],))
        except Exception:
            pass


def _maybe_backup_db():
    last = float(kv_get("last_backup_at", "0") or 0)
    if time.time() - last < 24 * 3600:
        return
    stamp = time.strftime("%Y%m%d")
    local_copy = os.path.join(BACKUP_DIR, "vidlib-%s.db" % stamp)
    try:
        src = _db()
        dst = sqlite3.connect(local_copy)
        with dst:
            src.backup(dst)
        dst.close()
        src.close()
        locals_ = sorted(f for f in os.listdir(BACKUP_DIR)
                         if f.startswith("vidlib-"))
        for old in locals_[:-3]:
            os.unlink(os.path.join(BACKUP_DIR, old))
        if ALIST.storage_ready():
            try:
                ALIST.fs_mkdir("/_vidlib_backups")
            except Exception:
                pass
            ALIST.upload_file(local_copy,
                              "/_vidlib_backups/vidlib-%s.db" % stamp)
            remote = ALIST.fs_list("/_vidlib_backups")
            names = sorted((e.get("name") or "") for e in remote
                           if (e.get("name") or "").startswith("vidlib-"))
            for old in names[:-7]:
                try:
                    ALIST.fs_remove("/_vidlib_backups", [old])
                except Exception:
                    pass
        kv_set("last_backup_at", str(time.time()))
    except Exception as exc:
        kv_set("last_backup_error", str(exc)[:200])


def _worker_loop(maintain=True):
    while True:
        try:
            now = time.time()
            for name in os.listdir(STAGING_DIR) if maintain else []:
                if name.endswith(".part") or ".sess.json" in name:
                    p = os.path.join(STAGING_DIR, name)
                    try:
                        if now - os.path.getmtime(p) > 24 * 3600:
                            os.unlink(p)
                    except Exception:
                        pass
            ready = False
            try:
                ready = ALIST.storage_ready()
            except Exception:
                ready = False
            if ready:
                with _db() as conn:
                    # Rescue files stuck in 'uploading' by a crash
                    # or restart mid-archive.
                    conn.execute(
                        "UPDATE files SET status = 'local' "
                        "WHERE status = 'uploading' AND updated_at < ?",
                        (time.time() - 900,))
                    cand = conn.execute(
                        "SELECT hash FROM files WHERE status = 'local' "
                        "ORDER BY created_at LIMIT 1").fetchone()
                    row = None
                    if cand:
                        # Claim atomically: a second worker that
                        # loses the race sees rowcount 0 and skips.
                        cur = conn.execute(
                            "UPDATE files SET status = 'uploading', "
                            "updated_at = ? WHERE hash = ? "
                            "AND status = 'local'",
                            (time.time(), cand["hash"]))
                        if cur.rowcount:
                            row = conn.execute(
                                "SELECT * FROM files WHERE hash = ?",
                                (cand["hash"],)).fetchone()
                if row:
                    try:
                        _archive_one(row)
                    except Exception as exc:
                        retries = int(row["retries"] or 0) + 1
                        new_status = "error" if retries >= 5 else "local"
                        with _db() as conn:
                            conn.execute(
                                "UPDATE files SET status = ?, retries = ?, "
                                "error = ?, updated_at = ? WHERE hash = ?",
                                (new_status, retries, str(exc)[:300],
                                 time.time(), row["hash"]))
                if maintain:
                    _reap_orphans()
                    _maybe_backup_db()
        except Exception:
            pass
        time.sleep(2)


def _ensure_worker():
    global _worker_started
    with _worker_lock:
        if _worker_started:
            return
        _worker_started = True
    # Three archivers in parallel (the per-file claim is atomic,
    # so workers cannot take the same file); only the primary
    # runs the periodic maintenance (orphan reaping, backups,
    # stale-part sweeping).
    threading.Thread(target=_worker_loop, args=(True,),
                     daemon=True).start()
    threading.Thread(target=_worker_loop, args=(False,),
                     daemon=True).start()
    threading.Thread(target=_worker_loop, args=(False,),
                     daemon=True).start()


# --------------------------------------------------------- play links

def _od_rel(file_row):
    return (file_row["gpath"] or "").strip().lstrip("/")


def resolve_play_url(file_row):
    return "/web/vidlib/odplay?path=" + urllib.parse.quote(_od_rel(file_row), safe="/")


_play_url_cache = {}


def _play_url(file_row):
    return resolve_play_url(file_row)


def resolve_loopback_url(file_row):
    return ("http://127.0.0.1:18124/odplay?path="
            + urllib.parse.quote(_od_rel(file_row), safe="/"))


ALIST = AlistClient()


def _od_fetch(rel, range_header=None, timeout=120):
    tok = ALIST.login()
    url = ALIST.base() + "/api/onedrive/get?name=" + urllib.parse.quote(rel, safe="/")
    headers = {"Authorization": tok or "", "Connection": "close"}
    if range_header:
        headers["Range"] = range_header
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code != 401:
            raise
    tok = ALIST.login(force=True)
    headers["Authorization"] = tok or ""
    req = urllib.request.Request(url, headers=headers, method="GET")
    return urllib.request.urlopen(req, timeout=timeout)

# ------------------------------------------------- vpsod ZIP feed
# ZIP archives in the vpsod OneDrive folder are a feed source:
# vidlib parses the central directory itself (range reads only),
# caches member metadata under DATA_DIR/zipmeta, and streams a
# member's bytes on demand (stored members map ranges directly,
# deflated members inflate sequentially from the member start).
ZIP_VIDEO_EXTS = ("mp4", "mov", "m4v", "webm", "mkv")
ZIP_DEFAULT_FALLBACK = "视频/抖音归档/Liked_Favorites.zip"


def _zip_settings_path():
    return os.path.join(DATA_DIR, "vidlib_zip.json")


def _zip_default_path():
    try:
        with open(_zip_settings_path(), encoding="utf-8") as f:
            return str(json.load(f).get("zip_path") or "").strip() or ZIP_DEFAULT_FALLBACK
    except Exception:
        return ZIP_DEFAULT_FALLBACK


def _zip_set_default(path):
    path = str(path or "").strip().strip("/")
    if not path.lower().endswith(".zip"):
        raise ValueError("路径需以 .zip 结尾")
    with open(_zip_settings_path(), "w", encoding="utf-8") as f:
        json.dump({"zip_path": path}, f, ensure_ascii=False)
    return path


def _zip_key(path):
    return hashlib.sha1(path.encode("utf-8")).hexdigest()[:12]


def _zip_probe_size(rel):
    resp = _od_fetch(rel, "bytes=0-0", timeout=60)
    try:
        cr = resp.headers.get("Content-Range") or ""
        resp.read()
    finally:
        resp.close()
    m = re.search(r"/(\d+)\s*$", cr)
    return int(m.group(1)) if m else 0


def _zip_read(rel, start, end):
    resp = _od_fetch(rel, "bytes=%d-%d" % (start, end), timeout=120)
    try:
        return resp.read()
    finally:
        resp.close()


def _zip_decode_name(raw, flags):
    if flags & 0x800:
        return raw.decode("utf-8", "replace")
    for enc in ("utf-8", "gbk", "cp437"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")



def _zip_meta_obs(path):
    """Rebuild member meta for a novel zip from the hwd obs-gw
    copy (zip=list). Local novel zips were deleted in the
    2026-12-10 migration; without this, _zip_meta raised for
    82/83 novel packages and toc/chapter/direct all 404ed."""
    obs = _novel_obs_map().get(path) or {}
    key = obs.get("obs_key") or ""
    tok = _obs_token()
    if not key or not tok:
        return None
    url = (_OBS_BASE + "/files/" + urllib.parse.quote(key)
           + "?zip=list")
    req = urllib.request.Request(
        url, headers={"Authorization": "Bearer " + tok})
    with urllib.request.urlopen(req, timeout=60) as resp:
        entries = json.load(resp).get("entries") or []
    members = [{"name": e["name"], "size": e.get("size") or 0,
                "csize": e.get("csize") or 0,
                "method": e.get("method") or 0,
                "lhoff": e.get("lho") or 0, "doff": -1}
               for e in entries
               if not e.get("name", "").endswith("/")]
    if not members:
        return None
    meta = {"path": path, "size": obs.get("size") or 0,
            "members": members}
    cache = os.path.join(DATA_DIR, "zipmeta",
                         _zip_key(path) + ".json")
    try:
        with open(cache, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
    except Exception:
        pass
    return meta


def _zip_meta(path):
    local = _zip_local_file(path)
    if local:
        return _zip_meta_local(path, local)
    key = _zip_key(path)
    meta_dir = os.path.join(DATA_DIR, "zipmeta")
    os.makedirs(meta_dir, exist_ok=True)
    cache = os.path.join(meta_dir, key + ".json")
    try:
        with open(cache, encoding="utf-8") as f:
            meta = json.load(f)
        if meta.get("path") == path and meta.get("size"):
            return meta
    except Exception:
        pass
    try:
        meta = _zip_meta_obs(path)
    except Exception:
        meta = None
    if meta:
        return meta
    # hwd unavailable and no cache: rebuild from the OD source
    # central directory (range reads only).
    size = (_novel_obs_map().get(path) or {}).get("size") or 0
    if not size:
        for z in _odzip_index(ODZIP_DIRS["novels"])["zips"]:
            if z["path"] == path:
                size = z["size"]
                break
    if not size:
        raise ValueError("zip not localized: " + path)
    tail_len = min(size, 1048576)
    tail = _zip_read(path, size - tail_len, size - 1)
    eocd = tail.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise ValueError("不是有效的 ZIP")
    cd_size, cd_off = struct.unpack_from("<II", tail, eocd + 12)
    cd = _zip_read(path, cd_off, cd_off + cd_size - 1)
    members = []
    pos = 0
    while pos + 46 <= len(cd) and cd[pos:pos + 4] == b"PK\x01\x02":
        flags, method = struct.unpack_from("<HH", cd, pos + 8)
        csize, usize = struct.unpack_from("<II", cd, pos + 20)
        nlen, elen, clen = struct.unpack_from("<HHH", cd, pos + 28)
        lhoff = struct.unpack_from("<I", cd, pos + 42)[0]
        name = _zip_decode_name(cd[pos + 46:pos + 46 + nlen], flags)
        if not name.endswith("/"):
            members.append({"name": name, "size": usize, "csize": csize,
                            "method": method, "lhoff": lhoff,
                            "doff": -1})
        pos += 46 + nlen + elen + clen
    meta = {"path": path, "size": size, "members": members}
    with open(cache, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    return meta


def _zip_data_offset(path, member):
    if member.get("doff", -1) >= 0:
        return member["doff"]
    head = _zip_read(path, member["lhoff"], member["lhoff"] + 29)
    nlen, elen = struct.unpack_from("<HH", head, 26)
    doff = member["lhoff"] + 30 + nlen + elen
    member["doff"] = doff
    try:
        cache = os.path.join(DATA_DIR, "zipmeta", _zip_key(path) + ".json")
        with open(cache, encoding="utf-8") as f:
            meta = json.load(f)
        for m in meta.get("members", []):
            if m.get("lhoff") == member["lhoff"] and m.get("name") == member.get("name"):
                m["doff"] = doff
        with open(cache, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
    except Exception:
        pass
    return doff


def _zip_state_set(zid, mark=None, seen_at=None):
    with _db() as conn:
        conn.execute("INSERT OR IGNORE INTO zip_state(zid) VALUES(?)", (zid,))
        if mark is not None:
            conn.execute("UPDATE zip_state SET mark = ? WHERE zid = ?",
                         (mark, zid))
        if seen_at is not None:
            conn.execute("UPDATE zip_state SET seen_at = ? WHERE zid = ?",
                         (seen_at, zid))
        conn.commit()

def _zip_state_map():
    with _db() as conn:
        rows = conn.execute(
            "SELECT zid, seen_at, mark, play_pos, title FROM zip_state").fetchall()
    return {r["zid"]: dict(r) for r in rows}


def _zip_ensure(zid, title=""):
    with _db() as conn:
        conn.execute("INSERT OR IGNORE INTO zip_state(zid, title) VALUES(?, ?)",
                     (zid, title or ""))
        if title:
            conn.execute("UPDATE zip_state SET title = ? WHERE zid = ? AND title = ''",
                         (title, zid))


def _is_zv_id(v):
    return isinstance(v, str) and v.startswith("zv:")



ZIP_ARCHIVE_DIR = "视频/抖音归档"
ZIP_CACHE_BUDGET = 1536 * 1024 * 1024  # lowered 2026-12-08: stop rebound past 6G free
ZIP_PICK_MAX = 800 * 1024 * 1024
ZIP_PICK_COUNT = 6
_zip_batch_state = {"busy": False}


def _zip_cache_dir():
    d = os.path.join(DATA_DIR, "zipcache")
    os.makedirs(d, exist_ok=True)
    return d


def _zip_batch_path():
    return os.path.join(DATA_DIR, "zipmeta", "batch.json")


def _zip_batch():
    try:
        with open(_zip_batch_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _zip_local_file(path):
    batch = _zip_batch() or {}
    local = (batch.get("local") or {}).get(path)
    if local and os.path.isfile(local):
        return local
    ib = _imgbatch() or {}
    local = (ib.get("local") or {}).get(path)
    if local and os.path.isfile(local):
        return local
    mb = _musbatch() or {}
    local = (mb.get("local") or {}).get(path)
    if local and os.path.isfile(local):
        return local
    nloc = _novel_local_map().get(path) or {}
    local = nloc.get("file") or ""
    if local and os.path.isfile(local):
        return local
    return None


def _zip_index(refresh=False):
    os.makedirs(os.path.join(DATA_DIR, "zipmeta"), exist_ok=True)
    cache = os.path.join(DATA_DIR, "zipmeta", "index.json")
    if not refresh:
        try:
            with open(cache, encoding="utf-8") as f:
                idx = json.load(f)
            if time.time() - idx.get("scanned_at", 0) < 86400:
                return idx
        except Exception:
            pass
    zips = []

    def walk(rel):
        try:
            items = ALIST.fs_list(rel, timeout=120)
        except Exception:
            return
        for item in items:
            child = rel + "/" + item["name"] if rel else item["name"]
            if item["is_dir"]:
                walk(child)
            elif item["name"].lower().endswith(".zip"):
                m = re.match(r"(\d{2})-", item["name"])
                zips.append({"path": child, "size": item.get("size") or 0,
                             "year": ("20" + m.group(1)) if m else ""})

    walk(ZIP_ARCHIVE_DIR)
    idx = {"scanned_at": time.time(), "zips": zips}
    with open(cache, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False)
    return idx


def _zip_download(path):
    local = os.path.join(_zip_cache_dir(), _zip_key(path) + ".zip")
    size = _zip_probe_size(path)
    if os.path.isfile(local) and os.path.getsize(local) == size and size:
        return local
    resp = _od_fetch(path, None, timeout=1800)
    tmp = local + ".part"
    try:
        with open(tmp, "wb") as f:
            while True:
                chunk = resp.read(1048576)
                if not chunk:
                    break
                f.write(chunk)
    finally:
        resp.close()
    os.replace(tmp, local)
    return local


def _zip_refresh_batch():
    """Pick a batch of archive ZIPs by year, download them into the
    local zipcache within budget, and build member metadata from the
    local files. Playback never probes OneDrive."""
    if _zip_batch_state["busy"]:
        return _zip_batch()
    _zip_batch_state["busy"] = True
    try:
        try:
            _fav_build(upload=True)
        except Exception:
            pass
        idx = _zip_index(refresh=True)
        years = {}
        for z in idx["zips"]:
            if z["year"] and z["size"] > 0:
                years.setdefault(z["year"], []).append(z)
        rng = random.Random()
        budget = ZIP_CACHE_BUDGET
        # Window-weighted pick: the last half-year / one-year /
        # two-year windows carry the main weight, earlier years get
        # a small quota, one earliest-year ZIP is guaranteed, and
        # ZIPs from recent batches are excluded (no repeats).
        old_batch = _zip_batch() or {}
        history = list(old_batch.get("history") or [])
        for pth in old_batch.get("zips") or []:
            if pth not in history:
                history.append(pth)
        recent_hist = set(history[-12:])
        picks = []
        if years:
            newest = max(int(y) for y in years)
            def weight(y):
                age = newest - int(y)
                if age <= 0:
                    return 4.0
                if age == 1:
                    return 3.0
                if age == 2:
                    return 2.0
                if age == 3:
                    return 0.8
                return 0.3
            # Mandatory window slots: half-year / one-year /
            # two-year windows each take their smallest pack.
            # A window whose smallest pack is oversize (>2GB) is
            # deferred to a later rotation instead of forcing it.
            for age in (0, 1, 2):
                y = str(newest - age)
                if y not in years:
                    continue
                z = min(years[y], key=lambda t: t["size"])
                if z["size"] > 2 * 1024 * 1024 * 1024:
                    continue
                if z["size"] <= budget and z not in picks:
                    picks.append(z)
                    budget -= z["size"]
            earliest = min(years)
            first = min(years[earliest], key=lambda t: t["size"])
            if first["size"] <= budget and first not in picks:
                picks.append(first)
                budget -= first["size"]
            pool = []
            for y, zs in years.items():
                for z in zs:
                    if z not in picks and z["path"] not in recent_hist:
                        pool.append((z, weight(y)))
            if not pool:
                pool = [(z, weight(y)) for y, zs in years.items()
                        for z in zs if z not in picks]
            while pool and len(picks) < ZIP_PICK_COUNT:
                total_w = sum(w for _z, w in pool)
                r = rng.random() * total_w
                acc = 0.0
                chosen = None
                for i, (z, w) in enumerate(pool):
                    acc += w
                    if r <= acc:
                        chosen = pool.pop(i)[0]
                        break
                if chosen is None:
                    chosen = pool.pop()[0]
                if chosen["size"] > budget:
                    continue
                picks.append(chosen)
                budget -= chosen["size"]
        local = {}
        for z in picks:
            try:
                have = _zip_local_file(z["path"])
                if not have:
                    free = shutil.disk_usage(DATA_DIR).free
                    if free < z["size"] + 200 * 1024 * 1024:
                        continue
                local[z["path"]] = _zip_download(z["path"])
            except Exception:
                pass
        batch = {"batch_id": int(time.time()), "created_at": time.time(),
                 "zips": [z["path"] for z in picks if z["path"] in local],
                 "local": local,
                 "history": (history + [z["path"] for z in picks
                                         if z["path"] in local])[-24:]}
        os.makedirs(os.path.join(DATA_DIR, "zipmeta"), exist_ok=True)
        with open(_zip_batch_path(), "w", encoding="utf-8") as f:
            json.dump(batch, f, ensure_ascii=False)
        keep = {os.path.basename(v) for v in local.values()}
        for _b in (_imgbatch(), _musbatch()):
            for v in ((_b or {}).get("local") or {}).values():
                keep.add(os.path.basename(v))
        for name in os.listdir(_zip_cache_dir()):
            if (name.endswith(".zip") or name.endswith(".part")) and name not in keep:
                try:
                    os.remove(os.path.join(_zip_cache_dir(), name))
                except OSError:
                    pass
        return batch
    finally:
        _zip_batch_state["busy"] = False


def _zip_meta_local(path, local):
    size = os.path.getsize(local)
    with open(local, "rb") as f:
        f.seek(max(0, size - 1048576))
        tail = f.read()
        base = size - len(tail)
        eocd = tail.rfind(b"PK\x05\x06")
        if eocd < 0:
            raise ValueError("不是有效的 ZIP")
        cd_size, cd_off = struct.unpack_from("<II", tail, eocd + 12)
        f.seek(cd_off)
        cd = f.read(cd_size)
    members = []
    pos = 0
    while pos + 46 <= len(cd) and cd[pos:pos + 4] == b"PK\x01\x02":
        flags, method = struct.unpack_from("<HH", cd, pos + 8)
        csize, usize = struct.unpack_from("<II", cd, pos + 20)
        nlen, elen, clen = struct.unpack_from("<HHH", cd, pos + 28)
        lhoff = struct.unpack_from("<I", cd, pos + 42)[0]
        name = _zip_decode_name(cd[pos + 46:pos + 46 + nlen], flags)
        if not name.endswith("/"):
            members.append({"name": name, "size": usize, "csize": csize,
                            "method": method, "lhoff": lhoff, "doff": -1})
        pos += 46 + nlen + elen + clen
    return {"path": path, "size": size, "members": members, "local": local}


def _zip_stream_local(local, member, start, end):
    with open(local, "rb") as f:
        f.seek(member["lhoff"])
        head = f.read(30)
        nlen, elen = struct.unpack_from("<HH", head, 26)
        doff = member["lhoff"] + 30 + nlen + elen
        if member["method"] == 0:
            f.seek(doff + start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = f.read(min(262144, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
            return
        f.seek(doff)
        cend = doff + member["csize"]
        decomp = zlib.decompressobj(-zlib.MAX_WBITS)
        produced = 0
        while f.tell() < cend:
            chunk = f.read(min(262144, cend - f.tell()))
            if not chunk:
                break
            out = decomp.decompress(chunk)
            if not out:
                continue
            seg_start = produced
            produced += len(out)
            if produced <= start:
                continue
            lo = max(0, start - seg_start)
            hi = min(len(out), end - seg_start + 1)
            if hi > lo:
                yield out[lo:hi]
            if produced > end:
                break


# ------------------------------------------------- MP4 virtual faststart
# Archive MP4s keep moov at the end, so browsers must fetch the tail
# before the first frame. For local stored members we serve a virtual
# faststart layout (moov moved before mdat, chunk offsets patched)
# without touching the ZIP.
_fs_cache = {}
_fs_warm_busy = [False]


def _fs_cache_put(key, info):
    _fs_cache[key] = info
    total = 0
    for v in _fs_cache.values():
        if v:
            total += len(v.get("full") or v.get("moov") or b"")
    while total > 100 * 1024 * 1024 and len(_fs_cache) > 1:
        old_key = next(iter(_fs_cache))
        old = _fs_cache.pop(old_key)
        if old:
            total -= len(old.get("full") or old.get("moov") or b"")


def _fs_warm(zids):
    if _fs_warm_busy[0]:
        return
    _fs_warm_busy[0] = True
    try:
        for zid in zids:
            try:
                meta, member = _zip_member(zid)
                if meta and member and meta.get("local"):
                    _fs_info(meta["local"], member)
            except Exception:
                pass
    finally:
        _fs_warm_busy[0] = False


def _fs_member_doff(local, member):
    with open(local, "rb") as f:
        f.seek(member["lhoff"])
        head = f.read(30)
        nlen, elen = struct.unpack_from("<HH", head, 26)
        return member["lhoff"] + 30 + nlen + elen


def _fs_patch_moov(moov, delta):
    out = bytearray(moov)

    def walk(start, end):
        pos = start
        while pos + 8 <= end:
            size = struct.unpack_from(">I", out, pos)[0]
            typ = bytes(out[pos + 4:pos + 8])
            hdr = 8
            if size == 1:
                size = struct.unpack_from(">Q", out, pos + 8)[0]
                hdr = 16
            elif size == 0:
                size = end - pos
            if size < hdr or pos + size > end:
                return
            if typ in (b"moov", b"trak", b"mdia", b"minf", b"stbl"):
                walk(pos + hdr, pos + size)
            elif typ == b"stco":
                count = struct.unpack_from(">I", out, pos + hdr + 4)[0]
                for i in range(count):
                    off = pos + hdr + 8 + i * 4
                    val = struct.unpack_from(">I", out, off)[0]
                    struct.pack_into(">I", out, off, val + delta)
            elif typ == b"co64":
                count = struct.unpack_from(">I", out, pos + hdr + 4)[0]
                for i in range(count):
                    off = pos + hdr + 8 + i * 8
                    val = struct.unpack_from(">Q", out, off)[0]
                    struct.pack_into(">Q", out, off, val + delta)
            pos += size

    walk(0, len(out))
    return bytes(out)


def _fs_info(local, member):
    ext = member["name"].rsplit(".", 1)[-1].lower() if "." in member["name"] else ""
    if ext not in ("mp4", "m4v", "mov"):
        return None
    if member["size"] > 67108864:
        return None
    key = (local, member["lhoff"], member["size"])
    if key in _fs_cache:
        return _fs_cache[key]
    info = None
    try:
        if member.get("method") != 0:
            data = b"".join(_zip_stream_local(local, member, 0,
                                              member["size"] - 1))
            if len(data) == member["size"]:
                pos = 0
                boxes = []
                while pos + 8 <= len(data):
                    size = struct.unpack_from(">I", data, pos)[0]
                    typ = data[pos + 4:pos + 8]
                    if size == 1:
                        size = struct.unpack_from(">Q", data, pos + 8)[0]
                    elif size == 0:
                        size = len(data) - pos
                    if size < 8 or pos + size > len(data):
                        break
                    boxes.append((typ, pos, size))
                    pos += size
                mdat = next((b for b in boxes if b[0] == b"mdat"), None)
                moov = next((b for b in boxes if b[0] == b"moov"), None)
                if mdat and moov and moov[1] > mdat[1]:
                    patched = _fs_patch_moov(
                        data[moov[1]:moov[1] + moov[2]], moov[2])
                    full = (data[:mdat[1]] + patched
                            + data[mdat[1]:mdat[1] + mdat[2]]
                            + data[moov[1] + moov[2]:])
                    info = {"full": full}
            _fs_cache_put(key, info)
            return info
        doff = _fs_member_doff(local, member)
        total = member["size"]
        boxes = []
        with open(local, "rb") as f:
            pos = 0
            while pos + 8 <= total:
                f.seek(doff + pos)
                head = f.read(16)
                if len(head) < 8:
                    break
                size = struct.unpack_from(">I", head, 0)[0]
                typ = head[4:8]
                if size == 1:
                    size = struct.unpack_from(">Q", head, 8)[0]
                elif size == 0:
                    size = total - pos
                if size < 8 or pos + size > total:
                    break
                boxes.append((typ, pos, size))
                pos += size
        mdat = next((b for b in boxes if b[0] == b"mdat"), None)
        moov = next((b for b in boxes if b[0] == b"moov"), None)
        if mdat and moov and moov[1] > mdat[1]:
            with open(local, "rb") as f:
                f.seek(doff + moov[1])
                moov_bytes = f.read(moov[2])
            if len(moov_bytes) == moov[2]:
                info = {"mdat_start": mdat[1], "mdat_size": mdat[2],
                        "moov_size": moov[2],
                        "moov": _fs_patch_moov(moov_bytes, moov[2])}
    except Exception:
        info = None
    _fs_cache_put(key, info)
    return info


def _fs_stream(local, member, info, start, end):
    if info.get("full") is not None:
        data = info["full"]
        pos = start
        while pos <= end:
            chunk = data[pos:min(end + 1, pos + 262144)]
            if not chunk:
                break
            yield chunk
            pos += len(chunk)
        return
    ms = info["mdat_start"]
    msz = info["mdat_size"]
    vsz = info["moov_size"]
    v = start
    while v <= end:
        if v < ms:
            seg_end = min(end, ms - 1)
            yield from _zip_stream_local(local, member, v, seg_end)
            v = seg_end + 1
        elif v < ms + vsz:
            seg_end = min(end, ms + vsz - 1)
            yield info["moov"][v - ms:seg_end - ms + 1]
            v = seg_end + 1
        elif v < ms + vsz + msz:
            seg_end = min(end, ms + vsz + msz - 1)
            yield from _zip_stream_local(local, member, v - vsz, seg_end - vsz)
            v = seg_end + 1
        else:
            yield from _zip_stream_local(local, member, v, end)
            v = end + 1


def _zip_export_marks():
    state = _zip_state_map()
    lines = {1: [], 2: [], "seen": []}
    for zid, st in sorted(state.items()):
        title = st.get("title") or ""
        if st.get("mark") == 1:
            lines[1].append("%s  %s" % (zid, title))
        elif st.get("mark") == 2:
            lines[2].append("%s  %s" % (zid, title))
        if st.get("seen_at"):
            lines["seen"].append("%s  %s" % (zid, title))
    for key, fname in ((1, "zip-likes.txt"), (2, "zip-dislikes.txt"),
                       ("seen", "zip-seen.txt")):
        local = os.path.join(DATA_DIR, fname)
        with open(local, "w", encoding="utf-8") as f:
            f.write("\n".join(lines[key]) + ("\n" if lines[key] else ""))
        ALIST.upload_file(local, ZIP_ARCHIVE_DIR + "/" + fname)
    return {"likes": len(lines[1]), "dislikes": len(lines[2]),
            "seen": len(lines["seen"])}


def _parse_likes(title):
    """标题里的点赞数：KB 为 1024 单位（1.7 KB / KB5 均按 ×1024）。"""
    t = str(title or "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*KB\b", t, re.I)
    if not m:
        m = re.search(r"\bKB(\d+(?:\.\d+)?)", t, re.I)
    if not m:
        m = re.search(r"(\d+(?:\.\d+)?)\s*B\b", t, re.I)
        if m:
            try:
                return int(round(float(m.group(1))))
            except ValueError:
                return 0
        return 0
    try:
        return int(round(float(m.group(1)) * 1024))
    except ValueError:
        return 0


def _parse_author(title):
    t = str(title or "").strip()
    m = re.match(r"^(.+?)\s*\.?\s*\d{2}-\d{2}[A-Za-z]?\b", t)
    if m:
        return m.group(1).strip(" .")
    parts = t.split()
    return parts[0][:30] if parts else ""


def _search_query(title, author=""):
    """抖音搜索词：用户名 + 标题正文，去掉日期码、点赞数等额外数据。"""
    t = str(title or "").strip()
    t = re.sub(r"\.(mp4|mov|m4v|webm|mkv)$", "", t, flags=re.I)
    author = str(author or "").strip()
    if author and t.startswith(author):
        t = t[len(author):]
    t = re.sub(r"\b\d{2}-\d{2}[A-Za-z]?\d*\b", " ", t)
    t = re.sub(r"\d+(?:\.\d+)?\s*(?:KB|B)\b", " ", t, flags=re.I)
    t = re.sub(r"\bKB\d+(?:\.\d+)?", " ", t, flags=re.I)
    t = re.sub(r"\b\d{12,}\b", " ", t)
    t = re.sub(r"\(\d+\)\s*$", "", t)
    t = re.sub(r"^\s*\d{1,2}月\d{1,2}日\s*", "", t)
    t = re.sub(r"^\s*\d{1,2}月\s+", "", t)
    t = re.sub(r"\s+", " ", t).strip(" .·-")
    return (author + " " + t).strip() if author else t


def _dk_name(title, author=""):
    return "n:" + re.sub(r"\s+", "", _search_query(title, author).lower())


def _dk_head(data, size):
    return "h:" + hashlib.sha256(data[:1048576]).hexdigest() + ":" + str(size)


def _drive_dks(r):
    author = r["artist"] or _parse_author(r["title"])
    keys = [_dk_name(r["title"], author)]
    cache = _cache_file(r)
    if cache:
        try:
            with open(cache, "rb") as f:
                keys.insert(0, _dk_head(f.read(1048576), r["size"] or 0))
        except OSError:
            pass
    return keys


def _zip_hhash_cache():
    path = os.path.join(DATA_DIR, "zipmeta", "hhash.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), path
    except Exception:
        return {}, path


def _zip_member_dks(path, member, zid, title, author, hcache, budget=None):
    keys = [_dk_name(title, author)]
    hk = hcache.get(zid)
    if not hk and (budget is None or budget[0] > 0):
        if budget is not None:
            budget[0] -= 1
        try:
            n = min(member["size"], 1048576)
            local = _zip_local_file(path)
            if local:
                head = b"".join(_zip_stream_local(local, member, 0, n - 1))
            elif member["method"] == 0:
                doff = _zip_data_offset(path, member)
                head = _zip_read(path, doff, doff + n - 1)
            else:
                head = b"".join(_zip_inflate_stream(path, member, 0, n - 1))
            hk = _dk_head(head, member["size"])
            hcache[zid] = hk
        except Exception:
            hk = None
    if hk:
        keys.insert(0, hk)
    return keys


_zip_hhash_busy = [False]


def _zip_hhash_fill_async(paths):
    if _zip_hhash_busy[0]:
        return
    _zip_hhash_busy[0] = True

    def run():
        try:
            hcache, hcache_path = _zip_hhash_cache()
            budget = [60]
            for path in paths:
                try:
                    meta = _zip_meta(path)
                except Exception:
                    continue
                key = _zip_key(path)
                for i, m in enumerate(meta["members"]):
                    if budget[0] <= 0:
                        break
                    ext = m["name"].rsplit(".", 1)[-1].lower() if "." in m["name"] else ""
                    if ext not in ZIP_VIDEO_EXTS:
                        continue
                    zid = "%s:%d" % (key, i)
                    if zid in hcache:
                        continue
                    title = m["name"].rsplit("/", 1)[-1]
                    _zip_member_dks(path, m, zid, title, _parse_author(title), hcache, budget)
            try:
                with open(hcache_path, "w", encoding="utf-8") as f:
                    json.dump(hcache, f)
            except OSError:
                pass
        finally:
            _zip_hhash_busy[0] = False

    threading.Thread(target=run, daemon=True).start()


def _zip_items():
    batch = _zip_batch()
    paths = (batch or {}).get("zips") or [_zip_default_path()]
    _localmap = (batch or {}).get("local") or {}
    if (not batch or any(pth not in _localmap for pth in paths)) and not _zip_batch_state["busy"]:
        threading.Thread(target=_zip_refresh_batch, daemon=True).start()
    state = _zip_state_map()
    _dup_zids = _dedupe.marked_zids(DATA_DIR) if _dedupe else set()
    hcache, hcache_path = _zip_hhash_cache()
    hcache_before = len(hcache)
    hbudget = [0]
    _zip_hhash_fill_async(paths)
    items = []
    for path in paths:
      try:
        meta = _zip_meta(path)
      except Exception:
        continue
      key = _zip_key(path)
      for i, m in enumerate(meta["members"]):
        ext = m["name"].rsplit(".", 1)[-1].lower() if "." in m["name"] else ""
        if ext not in ZIP_VIDEO_EXTS:
            continue
        zid = "%s:%d" % (key, i)
        if zid in _dup_zids:
            continue
        st = state.get(zid) or {}
        title = m["name"].rsplit("/", 1)[-1]
        items.append({
            "id": "zv:" + zid, "title": title, "tags": "",
            "author": _parse_author(title), "likes": _parse_likes(title), "search_query": _search_query(title, _parse_author(title)),
            "dks": _zip_member_dks(path, m, zid, title, _parse_author(title), hcache, hbudget),
            "source": "vpsod", "duration": 0, "size": m["size"],
            "ext": ext, "width": 0, "height": 0,
            "seen": bool(st.get("seen_at")), "pos": st.get("play_pos") or 0,
            "mark": st.get("mark") or 0, "thumb": "",
            "stream": "api/zipplay/" + zid,
            "cn_pack": key, "cn_member": m["name"],
            "short": m["size"] <= SHORT_MAX_BYTES,
            "cached": False, "is_zip": True, "local": bool(meta.get("local")),
        })
    if items and all(x["seen"] for x in items) and not _zip_batch_state["busy"]:
        threading.Thread(target=_zip_refresh_batch, daemon=True).start()
    if len(hcache) != hcache_before:
        try:
            with open(hcache_path, "w", encoding="utf-8") as f:
                json.dump(hcache, f)
        except OSError:
            pass
    return items


# ------------------------------------------------- favorites retention
# Liked ZIP videos keep their zip_state record across batches. At
# rotation the liked videos plus related ones from the outgoing
# batch (same author, or highly tag-similar titles, capped at
# FAV_RELATED_MULT x the liked count) are packed into a local
# favorites ZIP, uploaded to OneDrive, and stay watchable locally
# under the feed's favorites source.
FAV_PACK_DIR = "视频/收藏精选"
FAV_RELATED_MULT = 5
FAV_LOCAL_KEEP = 5
_fav_state = {"busy": False}


def _fav_dir():
    d = os.path.join(DATA_DIR, "favpack")
    os.makedirs(d, exist_ok=True)
    return d


def _fav_manifest():
    try:
        with open(os.path.join(_fav_dir(), "manifest.json"),
                  encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"packs": []}


def _fav_save_manifest(man):
    tmp = os.path.join(_fav_dir(), "manifest.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(man, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(_fav_dir(), "manifest.json"))


def _title_tokens(title):
    t = str(title or "")
    tags = set(re.findall(r"#(\S+)", t))
    t = re.sub(r"\.\w{2,4}$", "", t)
    t = re.sub(r"\d{15,}", " ", t)
    t = re.sub(r"\d{2}-\d{2}[A-Za-z]?", " ", t)
    author = _parse_author(title)
    if author:
        t = t.replace(author, " ", 1)
    t = re.sub(r"[^\w\u4e00-\u9fff]+", " ", t)
    grams = set()
    for w in t.split():
        if len(w) <= 2:
            grams.add(w)
        else:
            for i in range(len(w) - 1):
                grams.add(w[i:i + 2])
    grams.update("#" + x for x in tags)
    return grams


def _fav_batch_members(batch):
    local = (batch or {}).get("local") or {}
    state = _zip_state_map()
    members = []
    for path in (batch or {}).get("zips") or []:
        if path not in local:
            continue
        try:
            meta = _zip_meta(path)
        except Exception:
            continue
        key = _zip_key(path)
        for i, m in enumerate(meta["members"]):
            ext = m["name"].rsplit(".", 1)[-1].lower() if "." in m["name"] else ""
            if ext not in ZIP_VIDEO_EXTS:
                continue
            zid = "%s:%d" % (key, i)
            title = m["name"].rsplit("/", 1)[-1]
            st = state.get(zid) or {}
            members.append({
                "zid": zid, "title": title, "author": _parse_author(title),
                "size": m["size"], "ext": ext, "member": m["name"],
                "local": local[path], "mark": st.get("mark") or 0,
                "seen": bool(st.get("seen_at")),
                "pos": st.get("play_pos") or 0,
            })
    return members


def _fav_build(upload=False):
    if _fav_state["busy"]:
        return None
    _fav_state["busy"] = True
    try:
        batch = _zip_batch() or {}
        members = _fav_batch_members(batch)
        seeds = [m for m in members if m["mark"] == 1]
        if not seeds:
            return None
        batch_id = batch.get("batch_id") or 0
        signature = "%s|%s" % (batch_id,
                               ",".join(sorted(m["zid"] for m in seeds)))
        man = _fav_manifest()
        pack = None
        for p in man["packs"]:
            if p.get("batch_id") == batch_id:
                pack = p
                break
        pack_path = os.path.join(_fav_dir(), pack["name"]) if pack else ""
        if not (pack and pack.get("signature") == signature
                and os.path.exists(pack_path)):
            seed_authors = {m["author"] for m in seeds if m["author"]}
            seed_tokens = [_title_tokens(m["title"]) for m in seeds]
            related = []
            for m in members:
                if m["mark"] == 1 or m["mark"] == 2:
                    continue
                author_hit = bool(m["author"]) and m["author"] in seed_authors
                toks = _title_tokens(m["title"])
                sim = 0.0
                for stoks in seed_tokens:
                    union = toks | stoks
                    if union:
                        sim = max(sim, len(toks & stoks) / len(union))
                if author_hit or sim >= 0.30:
                    related.append((0 if author_hit else 1, -sim, m["zid"], m, sim))
            related.sort(key=lambda x: (x[0], x[1], x[2]))
            related = related[:FAV_RELATED_MULT * len(seeds)]
            pack_items = []
            for m in seeds:
                pack_items.append((m, "like", 1.0))
            for _tier, _ns, _zid, m, sim in related:
                pack_items.append((m, "author" if _tier == 0 else "tag", sim))
            import zipfile as _zf
            name = "fav-%s.zip" % batch_id
            pack_path = os.path.join(_fav_dir(), name)
            tmp_path = pack_path + ".tmp"
            with _zf.ZipFile(tmp_path, "w", _zf.ZIP_STORED) as out:
                for m, _reason, _sim in pack_items:
                    arc = m["zid"].replace(":", "_") + "." + m["ext"]
                    info = _zf.ZipInfo(arc)
                    info.compress_type = _zf.ZIP_STORED
                    with _zf.ZipFile(m["local"]) as zin:
                        with zin.open(m["member"]) as fin:
                            with out.open(info, "w") as fout:
                                shutil.copyfileobj(fin, fout, 262144)
            os.replace(tmp_path, pack_path)
            items = []
            for m, reason, sim in pack_items:
                items.append({
                    "zid": m["zid"], "title": m["title"],
                    "author": m["author"], "size": m["size"],
                    "ext": m["ext"], "reason": reason,
                    "score": round(float(sim), 3),
                })
            if pack is None:
                pack = {"name": name, "batch_id": batch_id}
                man["packs"].append(pack)
            pack.update({"name": name, "signature": signature,
                         "created_at": time.time(), "items": items,
                         "local": True})
            _fav_save_manifest(man)
        if upload and pack.get("uploaded_signature") != signature:
            try:
                ALIST.fs_mkdir(FAV_PACK_DIR)
            except Exception:
                pass
            ALIST.upload_file(pack_path, FAV_PACK_DIR + "/" + pack["name"])
            pack["uploaded_at"] = time.time()
            pack["uploaded_signature"] = signature
            _fav_save_manifest(man)
        man["packs"].sort(key=lambda p: p.get("created_at") or 0)
        local_packs = [p for p in man["packs"] if p.get("local")]
        for p in local_packs[:-FAV_LOCAL_KEEP]:
            try:
                os.remove(os.path.join(_fav_dir(), p["name"]))
            except OSError:
                pass
            p["local"] = False
        _fav_save_manifest(man)
        return pack
    finally:
        _fav_state["busy"] = False


def _fav_items():
    man = _fav_manifest()
    batch = _zip_batch() or {}
    members = _fav_batch_members(batch)
    seeds = [m for m in members if m["mark"] == 1]
    signature = "%s|%s" % (batch.get("batch_id") or 0,
                           ",".join(sorted(m["zid"] for m in seeds)))
    current = None
    for p in man["packs"]:
        if p.get("batch_id") == (batch.get("batch_id") or 0):
            current = p
    stale = bool(seeds) and (current is None
                             or current.get("signature") != signature)
    if stale and not man["packs"]:
        try:
            _fav_build()
            man = _fav_manifest()
        except Exception:
            pass
    elif stale:
        threading.Thread(target=_fav_build, daemon=True).start()
    state = _zip_state_map()
    items = []
    packs = [p for p in man["packs"] if p.get("local")
             and os.path.exists(os.path.join(_fav_dir(), p["name"]))]
    packs.sort(key=lambda p: -(p.get("created_at") or 0))
    for p in packs:
        for idx, it in enumerate(p.get("items") or []):
            st = state.get(it["zid"]) or {}
            items.append({
                "id": "zv:" + it["zid"], "title": it["title"], "tags": "",
                "author": it.get("author") or "",
                "likes": _parse_likes(it["title"]),
                "search_query": _search_query(it["title"], it.get("author") or ""),
                "dks": [], "source": "fav", "duration": 0,
                "size": it.get("size") or 0, "ext": it.get("ext") or "mp4",
                "width": 0, "height": 0,
                "seen": bool(st.get("seen_at")),
                "pos": st.get("play_pos") or 0,
                "mark": st.get("mark") or 0, "thumb": "",
                "stream": "api/favplay/%s/%d" % (p["name"], idx),
                "short": (it.get("size") or 0) <= SHORT_MAX_BYTES,
                "cached": True, "is_zip": True, "local": True,
            })
    return items


ODZIP_DIRS = {"music": "音乐", "images": "图片", "novels": "小说"}
ODZIP_EXTS = {
    "music": ("mp3", "flac", "m4a", "aac", "ogg", "wav", "wma", "ape"),
    "images": ("jpg", "jpeg", "png", "webp", "gif", "bmp"),
    "novels": ("txt", "md"),
}


def _odzip_index(rel_dir):
    os.makedirs(os.path.join(DATA_DIR, "zipmeta"), exist_ok=True)
    cache = os.path.join(DATA_DIR, "zipmeta",
                         "odidx-" + _zip_key(rel_dir) + ".json")
    old = None
    try:
        with open(cache, encoding="utf-8") as f:
            old = json.load(f)
        if time.time() - old.get("scanned_at", 0) < 86400:
            return old
    except Exception:
        pass
    zips = []

    def walk(rel, depth=0):
        try:
            items = ALIST.fs_list(rel, timeout=120)
        except Exception:
            return
        for item in items:
            child = rel + "/" + item["name"] if rel else item["name"]
            if item["is_dir"]:
                if depth < 2:
                    walk(child, depth + 1)
            elif item["name"].lower().endswith(".zip"):
                zips.append({"path": child, "size": item.get("size") or 0})

    walk(rel_dir)
    if not zips and old and old.get("zips"):
        return old
    if not zips:
        return {"scanned_at": 0, "zips": []}
    idx = {"scanned_at": time.time(), "zips": zips}
    with open(cache, "w", encoding="utf-8") as f:
        json.dump(idx, f, ensure_ascii=False)
    return idx


def _odzip_all_paths():
    paths = []
    try:
        paths += [z["path"] for z in _zip_index()["zips"]]
    except Exception:
        pass
    for rel_dir in ODZIP_DIRS.values():
        try:
            paths += [z["path"] for z in _odzip_index(rel_dir)["zips"]]
        except Exception:
            pass
    return paths


def _odzip_members(path, kind):
    meta = _zip_meta(path)
    key = _zip_key(path)
    exts = ODZIP_EXTS[kind]
    out = []
    for i, m in enumerate(meta["members"]):
        ext = m["name"].rsplit(".", 1)[-1].lower() if "." in m["name"] else ""
        if ext not in exts:
            continue
        out.append({"zid": "%s:%d" % (key, i),
                    "title": m["name"].rsplit("/", 1)[-1],
                    "cat": m["name"].rsplit("/", 1)[0] if "/" in m["name"] else "",
                    "size": m["size"], "ext": ext})
    return out


def _odzip_thumb(zid):
    meta, member = _zip_member(zid)
    if member is None:
        return None
    os.makedirs(THUMB_DIR, exist_ok=True)
    thumb = os.path.join(THUMB_DIR, "odzip-" + zid.replace(":", "_") + ".jpg")
    if os.path.isfile(thumb) and os.path.getsize(thumb) > 0:
        return thumb
    n = member["size"]
    if n > 30 * 1024 * 1024:
        return None
    local = _zip_local_file(meta["path"])
    if local:
        data = b"".join(_zip_stream_local(local, member, 0, n - 1))
    elif member["method"] == 0:
        doff = _zip_data_offset(meta["path"], member)
        data = _zip_read(meta["path"], doff, doff + n - 1)
    else:
        data = b"".join(_zip_inflate_stream(meta["path"], member, 0, n - 1))
    try:
        from PIL import Image
        import io as _io
        im = Image.open(_io.BytesIO(data)).convert("RGB")
        im.thumbnail((480, 480))
        im.save(thumb, "JPEG", quality=80)
        return thumb
    except Exception:
        return None




# ---- OD novel zip reading (same direct-read logic as music/images) ----

def _novel_zip_hash(zid):
    return "odzip-" + zid.replace(":", "_")


def _novel_zip_table():
    with _db() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS novel_zip_read ("
            "zid TEXT PRIMARY KEY, title TEXT DEFAULT '', "
            "chapter INTEGER DEFAULT 0, offset INTEGER DEFAULT 0, "
            "percent REAL DEFAULT 0, star INTEGER DEFAULT 0, "
            "updated_at REAL DEFAULT 0)")


_NOVEL_TEXT_MEM = {}
_NOVEL_TEXT_MEM_ORDER = []


def _novel_zip_text(zid):
    """Decoded text of an OD novel member. The zip stays zipped on
    disk (local mirror or OD); the member is inflated in memory
    only and never written out as extracted text. A two-book
    in-memory cache keeps chapter flips fast."""
    h = _novel_zip_hash(zid)
    if h in _NOVEL_TEXT_MEM:
        return _NOVEL_TEXT_MEM[h], h
    meta, member = _zip_member(zid)
    if member is None:
        raise ValueError("小说不存在。")
    if member["size"] > 96 * 1024 * 1024:
        raise ValueError("小说文件过大。")
    raw, _m = _imgbatch_member_bytes(zid)
    if raw is None:
        raise ValueError("正文暂不可用（读取失败）。")
    text, enc = _decode_txt(raw)
    if _novel_meta(h) is None:
        _store_novel_meta(h, text, enc, defer_ai=True)
    _NOVEL_TEXT_MEM[h] = text
    _NOVEL_TEXT_MEM_ORDER.append(h)
    while len(_NOVEL_TEXT_MEM_ORDER) > 2:
        old = _NOVEL_TEXT_MEM_ORDER.pop(0)
        _NOVEL_TEXT_MEM.pop(old, None)
    return text, h


# ---- local mirror of all novel zips + reading-state cloud export ----
_NOVEL_SYNC_BUSY = {"busy": False}
_NOVEL_EXPORT_STATE = {"busy": False, "dirty": False, "last": 0.0}


def _novel_local_dir():
    d = os.path.join(DATA_DIR, "novelzips")
    os.makedirs(d, exist_ok=True)
    return d


def _novel_local_index_path():
    return os.path.join(DATA_DIR, "zipmeta", "novel_local.json")


def _novel_local_map():
    try:
        with open(_novel_local_index_path(), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _novel_local_save(m):
    os.makedirs(os.path.dirname(_novel_local_index_path()), exist_ok=True)
    with open(_novel_local_index_path(), "w", encoding="utf-8") as fh:
        json.dump(m, fh, ensure_ascii=False)


def _novel_local_status():
    try:
        zips = _odzip_index(ODZIP_DIRS["novels"])["zips"]
    except Exception:
        zips = []
    m = _novel_local_map()
    local = 0
    nbytes = 0
    for z in zips:
        e = m.get(z["path"]) or {}
        f = e.get("file") or ""
        if f and os.path.isfile(f) and os.path.getsize(f) == z["size"]:
            local += 1
            nbytes += z["size"]
    return {"ok": True, "total": len(zips), "local": local,
            "bytes": nbytes, "busy": _NOVEL_SYNC_BUSY["busy"],
            "export_last": _NOVEL_EXPORT_STATE["last"]}


def _novel_local_sync():
    # Disabled 2026-12-10: novel zips live on hwd obs-gw (disposable
    # copies, OD is source); do not re-download the local mirror.
    return
    if _NOVEL_SYNC_BUSY["busy"]:
        return
    _NOVEL_SYNC_BUSY["busy"] = True
    try:
        zips = _odzip_index(ODZIP_DIRS["novels"])["zips"]
        m = _novel_local_map()
        want = {z["path"] for z in zips}
        for path in list(m.keys()):
            if path not in want:
                f = (m.pop(path) or {}).get("file") or ""
                if f and os.path.isfile(f):
                    os.remove(f)
        for z in zips:
            path = z["path"]
            size = z["size"]
            local = os.path.join(_novel_local_dir(),
                                 _zip_key(path) + ".zip")
            e = m.get(path) or {}
            if (os.path.isfile(local) and size
                    and os.path.getsize(local) == size
                    and e.get("sha256")):
                continue
            part = local + ".part"
            resp = _od_fetch(path, "bytes=0-%d" % (size - 1),
                             timeout=900)
            h = hashlib.sha256()
            try:
                with open(part, "wb") as fh:
                    while True:
                        chunk = resp.read(262144)
                        if not chunk:
                            break
                        h.update(chunk)
                        fh.write(chunk)
            finally:
                resp.close()
            if size and os.path.getsize(part) != size:
                os.remove(part)
                continue
            os.replace(part, local)
            m[path] = {"file": local, "size": size,
                       "sha256": h.hexdigest(), "synced_at": time.time()}
            _novel_local_save(m)
            time.sleep(0.2)
        _novel_local_save(m)
    finally:
        _NOVEL_SYNC_BUSY["busy"] = False
        _novel_probe_async()


def _novel_local_sync_async():
    if not _NOVEL_SYNC_BUSY["busy"]:
        threading.Thread(target=_novel_local_sync, daemon=True).start()




_NOVEL_PROBE_STATE = {"busy": False, "probed": 0, "total": 0,
                      "fallback": 0, "issues": 0, "done": False}


def _novel_probe_path():
    return os.path.join(DATA_DIR, "zipmeta", "novel_probe.json")


def _novel_probe_load():
    try:
        with open(_novel_probe_path(), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {"probed": {}}


def _novel_probe_save(d):
    os.makedirs(os.path.dirname(_novel_probe_path()), exist_ok=True)
    with open(_novel_probe_path(), "w", encoding="utf-8") as fh:
        json.dump(d, fh, ensure_ascii=False)


def _novel_probe_one(zid):
    meta, member = _zip_member(zid)
    if member is None:
        return {"issues": ["no_member"]}
    if member["size"] > 96 * 1024 * 1024:
        return {"issues": ["oversize"]}
    raw, _m = _imgbatch_member_bytes(zid)
    if raw is None:
        return {"issues": ["read_fail"]}
    text, enc = _decode_txt(raw)
    h = _novel_zip_hash(zid)
    _store_novel_meta(h, text, enc, defer_ai=True)
    issues = []
    mech = 0
    nch = 0
    with _db() as conn:
        row = conn.execute(
            "SELECT chapters, split_stats FROM novel_meta WHERE hash = ?",
            (h,)).fetchone()
    if row is not None:
        nch = len(json.loads(row["chapters"] or "[]"))
        mech = (json.loads(row["split_stats"] or "{}")
                .get("mechanical") or 0)
    if mech:
        issues.append("fallback")
    if nch < 3 and len(text) > 50000:
        issues.append("few_chapters")
    if text and text.count("�") / len(text) > 0.001:
        issues.append("encoding")
    return {"enc": enc, "ch": nch, "issues": issues}


def _novel_probe_run():
    if _NOVEL_PROBE_STATE["busy"]:
        return
    _NOVEL_PROBE_STATE["busy"] = True
    _NOVEL_PROBE_STATE["done"] = False
    try:
        report = _novel_probe_load()
        probed = report.setdefault("probed", {})
        while True:
            status = _novel_local_status()
            _NOVEL_PROBE_STATE["total"] = status["total"]
            todo = []
            for path in _novel_local_map():
                try:
                    members = _odzip_members(path, "novels")
                except Exception:
                    continue
                deleted = _novel_deleted()
                for m in members:
                    if m["zid"] not in probed \
                            and m["zid"] not in deleted:
                        todo.append(m["zid"])
            for zid in todo:
                try:
                    probed[zid] = _novel_probe_one(zid)
                except Exception:
                    probed[zid] = {"issues": ["probe_error"]}
                _NOVEL_PROBE_STATE["probed"] = len(probed)
                _novel_probe_save(report)
                time.sleep(0.05)
            _NOVEL_PROBE_STATE["fallback"] = sum(
                1 for v in probed.values()
                if "fallback" in (v.get("issues") or []))
            _NOVEL_PROBE_STATE["issues"] = sum(
                1 for v in probed.values() if v.get("issues"))
            if status["local"] >= status["total"] and not todo:
                break
            if not todo:
                time.sleep(15)
        report["updated_at"] = time.time()
        _novel_probe_save(report)
        _NOVEL_PROBE_STATE["done"] = True
        _novel_state_mark_dirty()
    finally:
        _NOVEL_PROBE_STATE["busy"] = False


def _novel_probe_async():
    if not _NOVEL_PROBE_STATE["busy"]:
        threading.Thread(target=_novel_probe_run, daemon=True).start()


def _novel_state_export():
    _novel_zip_table()
    with _db() as conn:
        rows = conn.execute(
            "SELECT zid, title, chapter, offset, percent, star, "
            "updated_at FROM novel_zip_read").fetchall()
        metas = conn.execute(
            "SELECT hash, encoding, char_count, chapters FROM novel_meta "
            "WHERE hash LIKE 'odzip-%'").fetchall()
    payload = {
        "exported_at": time.time(),
        "rows": [{"zid": r["zid"], "title": r["title"],
                  "chapter": r["chapter"], "offset": r["offset"],
                  "percent": r["percent"], "star": r["star"],
                  "updated_at": r["updated_at"]} for r in rows],
        "meta": {r["hash"]: {"encoding": r["encoding"],
                             "char_count": r["char_count"],
                             "chapters": json.loads(r["chapters"] or "[]")}
                 for r in metas},
    }
    tmp = os.path.join(DATA_DIR, "zipmeta", "reading-state.json")
    os.makedirs(os.path.dirname(tmp), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    ALIST.upload_file(tmp, "小说/reading-state.json")
    _NOVEL_EXPORT_STATE["last"] = time.time()
    return {"ok": True, "rows": len(rows),
            "bytes": os.path.getsize(tmp)}


def _novel_state_mark_dirty():
    _NOVEL_EXPORT_STATE["dirty"] = True
    if _NOVEL_EXPORT_STATE["busy"]:
        return
    _NOVEL_EXPORT_STATE["busy"] = True

    def _run():
        try:
            while _NOVEL_EXPORT_STATE["dirty"]:
                _NOVEL_EXPORT_STATE["dirty"] = False
                time.sleep(60)
                try:
                    _novel_state_export()
                except Exception:
                    pass
        finally:
            _NOVEL_EXPORT_STATE["busy"] = False

    threading.Thread(target=_run, daemon=True).start()


# ---- novel direct layer: hwd obs-gw holds disposable zip copies ----
# shoc stays control plane (catalog/offsets/progress); browser fetches
# the whole member txt from hwd via a short-ttl share link signed here.
# Main obs token lives only in DATA_DIR/obs_token.txt (0600).
_OBS_BASE = "https://139.9.100.221:9443"
_OBS_SHARE_CACHE = {}


def _obs_token():
    try:
        with open(os.path.join(DATA_DIR, "obs_token.txt"),
                  encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


def _novel_obs_map():
    try:
        with open(os.path.join(DATA_DIR, "zipmeta", "novel_obs.json"),
                  encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _novel_direct(zid):
    """Share-link URL for whole-book direct fetch, or None."""
    meta, member = _zip_member(zid)
    if member is None:
        return None
    obs = _novel_obs_map().get(meta["path"]) or {}
    key = obs.get("obs_key") or ""
    tok = _obs_token()
    if not key or not tok:
        return None
    now = time.time()
    cached = _OBS_SHARE_CACHE.get(key)
    if not cached or cached[1] < now + 300:
        try:
            j = _obs_post_json("/api/share-link",
                               {"path": key, "ttl": 3600})
            cached = (j["url"], float(j.get("expires") or now + 3600))
            _OBS_SHARE_CACHE[key] = cached
        except Exception:
            return None
    url = cached[0]
    if url.startswith("/"):
        url = _OBS_BASE + url
    sep = "&" if "?" in url else "?"
    return {"url": url + sep + "zip=entry&name="
            + urllib.parse.quote(member["name"]),
            "zip_url": url, "lhoff": member["lhoff"],
            "method": member["method"], "zsize": obs.get("size") or 0,
            "size": member["size"], "csize": member.get("csize") or 0}


_OBS_CONN = {"conn": None}
_OBS_CONN_LOCK = threading.Lock()


def _obs_conn():
    conn = _OBS_CONN["conn"]
    if conn is None:
        conn = http.client.HTTPSConnection(
            "139.9.100.221", 9443, timeout=60)
        _OBS_CONN["conn"] = conn
    return conn


def _obs_drop_conn():
    try:
        _OBS_CONN["conn"].close()
    except Exception:
        pass
    _OBS_CONN["conn"] = None


def _obs_post_json(path, payload):
    tok = _obs_token()
    body = json.dumps(payload).encode()
    with _OBS_CONN_LOCK:
        for attempt in (0, 1):
            try:
                conn = _obs_conn()
                conn.request("POST", path, body=body, headers={
                    "Authorization": "Bearer " + tok,
                    "Content-Type": "application/json"})
                resp = conn.getresponse()
                data = resp.read()
                if resp.status != 200:
                    raise ValueError("obs post %s" % resp.status)
                return json.loads(data)
            except Exception:
                _obs_drop_conn()
                if attempt:
                    raise


def _obs_range_chunks(key, start, end, query="", use_range=True):
    """Yield bytes of an obs file range over a reused HTTPS
    connection. zip=entry is never used server-side: it ignores
    Range and returns the whole decompressed member through the
    hwd 2Mbps uplink (measured 15-41s for a 3.5MB book), while
    file Range serves the compressed segment directly."""
    tok = _obs_token()
    if not tok:
        raise ValueError("obs token missing")
    path = "/files/" + urllib.parse.quote(key) + query
    with _OBS_CONN_LOCK:
        conn = None
        for attempt in (0, 1):
            try:
                conn = _obs_conn()
                headers = {"Authorization": "Bearer " + tok}
                if use_range:
                    headers["Range"] = "bytes=%d-%d" % (start, end)
                conn.request("GET", path, headers=headers)
                resp = conn.getresponse()
                break
            except Exception:
                _obs_drop_conn()
                conn = None
                if attempt:
                    raise
        if resp.status not in (200, 206):
            resp.read()
            raise ValueError("obs range %s" % resp.status)
        done = False
        try:
            while True:
                chunk = resp.read(16384)
                if not chunk:
                    done = True
                    break
                yield chunk
        finally:
            if not done:
                # Partial read: drop the connection rather than
                # draining megabytes nobody needs.
                _obs_drop_conn()


def _obs_member_text_prefix(meta, member, need_chars, encoding):
    """Decoded text of a zip member up to need_chars, fetched as
    a compressed file Range from obs and inflated locally,
    stopping as soon as the chapter end is covered. Returns
    None when the obs copy is unavailable."""
    obs = _novel_obs_map().get(meta["path"]) or {}
    key = obs.get("obs_key") or ""
    if not key or member["method"] not in (0, 8):
        return None
    start = member["lhoff"]
    end = start + 30 + 65536 + member["csize"]
    if obs.get("size"):
        end = min(end, obs["size"] - 1)
    buf = b""
    header = None
    decomp = (zlib.decompressobj(-zlib.MAX_WBITS)
              if member["method"] == 8 else None)
    decoder = codecs.getincrementaldecoder(
        encoding or "utf-8")(errors="replace")
    text = ""
    fed = 0
    for chunk in _obs_range_chunks(key, start, end):
        if header is None:
            buf += chunk
            if len(buf) < 30:
                continue
            nlen, elen = struct.unpack_from("<HH", buf, 26)
            header = 30 + nlen + elen
            chunk = buf[header:]
            buf = b""
            if not chunk:
                continue
        fed += len(chunk)
        if fed > member["csize"]:
            chunk = chunk[:len(chunk) - (fed - member["csize"])]
        raw = decomp.decompress(chunk) if decomp else chunk
        if raw:
            text += decoder.decode(raw)
            if text.startswith("\ufeff"):
                text = text[1:]
            if len(text) >= need_chars:
                return text
        if fed >= member["csize"]:
            break
    text += decoder.decode(b"", final=True)
    if text.startswith("\ufeff"):
        text = text[1:]
    return text


_NOVEL_BYTEOFF = {"map": None, "mtime": None}
_NOVEL_BYTEOFF_LOCK = threading.Lock()


def _novel_byteoff_map():
    path = os.path.join(DATA_DIR, "zipmeta", "novel_byteoff.json")
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return {}
    if _NOVEL_BYTEOFF["map"] is None or _NOVEL_BYTEOFF["mtime"] != mt:
        try:
            with open(path, encoding="utf-8") as fh:
                _NOVEL_BYTEOFF["map"] = json.load(fh)
            _NOVEL_BYTEOFF["mtime"] = mt
        except Exception:
            return {}
    return _NOVEL_BYTEOFF["map"]


def _novel_compute_byteoff(zid):
    """Chapter char offsets -> raw byte offsets, cached in
    zipmeta/novel_byteoff.json (shoc metadata). Computed once
    per book from the whole member; afterwards a chapter is a
    single obs entry Range of a few KB. Returns list or None."""
    h = _novel_zip_hash(zid)
    meta = _novel_meta(h) or {}
    spans = _novel_chapter_spans(meta)
    if not spans:
        return None
    raw, member = _imgbatch_member_bytes(zid)
    if raw is None:
        return None
    text, enc = _decode_txt(raw)
    bom = 0
    enc_name = enc
    if raw.startswith(b"\xef\xbb\xbf"):
        bom = 3
    elif raw.startswith(b"\xff\xfe"):
        bom, enc_name = 2, "utf-16-le"
    elif raw.startswith(b"\xfe\xff"):
        bom, enc_name = 2, "utf-16-be"
    offsets = []
    pos = 0
    byte_pos = bom
    for ch in spans:
        byte_pos += len(text[pos:ch["o"]].encode(enc_name, "replace"))
        offsets.append(byte_pos)
        pos = ch["o"]
    offsets.append(len(raw))
    # Validate against raw slices; mojibake-repaired books fail
    # here and stay on the prefix/whole-text path.
    for i in {0, len(spans) // 2, len(spans) - 1}:
        seg = raw[offsets[i]:offsets[i + 1]].decode(enc, "replace")
        if seg != text[spans[i]["o"]:spans[i]["e"]]:
            offsets = []
            break
    with _NOVEL_BYTEOFF_LOCK:
        m = dict(_novel_byteoff_map())
        m[zid] = offsets
        path = os.path.join(DATA_DIR, "zipmeta", "novel_byteoff.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(m, fh, ensure_ascii=False)
        os.replace(tmp, path)
        _NOVEL_BYTEOFF["map"] = m
        _NOVEL_BYTEOFF["mtime"] = os.path.getmtime(path)
    if h not in _NOVEL_TEXT_MEM:
        _NOVEL_TEXT_MEM[h] = text
        _NOVEL_TEXT_MEM_ORDER.append(h)
        while len(_NOVEL_TEXT_MEM_ORDER) > 2:
            old = _NOVEL_TEXT_MEM_ORDER.pop(0)
            _NOVEL_TEXT_MEM.pop(old, None)
    return offsets or None


def _novel_chapter_slice(zid, idx):
    """(title, chapter_text). Fast paths, in order: decoded-text
    memory cache; obs entry Range by cached byte offsets (only
    the chapter crosses the wire); compressed-prefix inflate for
    early chapters; whole member once (also builds byte offsets
    for every later jump)."""
    h = _novel_zip_hash(zid)
    meta = _novel_meta(h) or {}
    spans = _novel_chapter_spans(meta)
    if not spans or idx < 0 or idx >= len(spans):
        return None
    ch = spans[idx]
    if h in _NOVEL_TEXT_MEM:
        return ch["t"], _NOVEL_TEXT_MEM[h][ch["o"]:ch["e"]]
    try:
        zmeta, member = _zip_member(zid)
        obs = _novel_obs_map().get(zmeta["path"]) or {}
        if obs.get("obs_key") and member is not None:
            query = ("?zip=entry&name="
                     + urllib.parse.quote(member["name"])
                     + "&coff=%d&clen=%d&enc=%s" % (
                         ch["o"], ch["e"] - ch["o"],
                         urllib.parse.quote(
                             meta.get("encoding") or "utf-8")))
            seg = b"".join(_obs_range_chunks(
                obs["obs_key"], 0, 0, query,
                use_range=False)).decode("utf-8", "replace")
            title = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "",
                           ch["t"] or "")
            window = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "",
                            seg[:len(title) + 24])
            if seg and (len(seg) == ch["e"] - ch["o"]
                        or not title or title[:10] in window):
                return ch["t"], seg
    except Exception:
        pass
    offsets = _novel_byteoff_map().get(zid)
    if offsets and len(offsets) == len(spans) + 1:
        try:
            zmeta, member = _zip_member(zid)
            obs = _novel_obs_map().get(zmeta["path"]) or {}
            if obs.get("obs_key") and member is not None:
                query = ("?zip=entry&name="
                         + urllib.parse.quote(member["name"]))
                raw = b"".join(_obs_range_chunks(
                    obs["obs_key"], offsets[idx],
                    offsets[idx + 1] - 1, query))
                seg = raw.decode(meta.get("encoding") or "utf-8",
                                 "replace")
                title = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "",
                               ch["t"] or "")
                window = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "",
                                seg[:len(title) + 24])
                if not title or title[:10] in window:
                    return ch["t"], seg
        except Exception:
            pass
    if offsets is None and ch["e"] <= 300000:
        try:
            zmeta, member = _zip_member(zid)
            if member is not None:
                text = _obs_member_text_prefix(
                    zmeta, member, ch["e"], meta.get("encoding"))
                if text is not None and len(text) >= ch["e"]:
                    title = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "",
                                   ch["t"] or "")
                    window = re.sub(
                        r"[^0-9A-Za-z\u4e00-\u9fff]", "",
                        text[ch["o"]:ch["o"] + len(title) + 24])
                    if not title or title[:10] in window:
                        return ch["t"], text[ch["o"]:ch["e"]]
        except Exception:
            pass
    if offsets is None:
        try:
            _novel_compute_byteoff(zid)
        except Exception:
            pass
        if h in _NOVEL_TEXT_MEM:
            return ch["t"], _NOVEL_TEXT_MEM[h][ch["o"]:ch["e"]]
    text, _h = _novel_zip_text(zid)
    return ch["t"], text[ch["o"]:ch["e"]]



def _novel_openings_path():
    return os.path.join(DATA_DIR, "zipmeta", "novel_openings.json")


def _novel_openings():
    return _json_map("novel_openings.json")


def _novel_opening_pack_key(zid):
    """(pack_path, pack_size) for cache invalidation. Falls back
    to the zip key with size 0 when the obs map is unavailable."""
    key = zid.split(":", 1)[0]
    for p, obs in (_novel_obs_map() or {}).items():
        if _zip_key(p) == key:
            return (p, obs.get("size") or 0)
    return (key, 0)


def _novel_opening_clean(text, ch_title=""):
    lines = [ln.strip() for ln in (text or "").splitlines()]
    lines = [ln for ln in lines if ln]
    if lines and ch_title:
        t = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", ch_title)
        w = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", lines[0])
        if t and (w == t or t.startswith(w) or w.startswith(t[:10])):
            lines = lines[1:]
    return "\n".join(lines)[:NOVEL_OPENING_CHARS]


def _novel_openings_for(zids):
    """{zid: opening_text} for a page of books. Cached entries
    are returned as-is; missing ones are generated from the
    chapter-0 obs slice (one range read each, 6 in parallel)
    and saved in a single write."""
    cur = _novel_openings()
    out = {}
    missing = []
    for zid in zids:
        rec = cur.get(zid) or {}
        pack = _novel_opening_pack_key(zid)
        if rec.get("text") and pack and rec.get("pack") == pack[0] \
                and rec.get("psize") == pack[1]:
            out[zid] = rec["text"]
        else:
            missing.append((zid, pack, rec.get("text") or ""))
    if missing:
        from concurrent.futures import ThreadPoolExecutor

        def _gen(item):
            zid, pack, old = item
            try:
                got = _novel_chapter_slice(zid, 0)
            except Exception:
                got = None
            if got and got[1]:
                text = _novel_opening_clean(got[1], got[0])
                if text:
                    return zid, pack, text
            return zid, pack, old
        with ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(_gen, missing))
        dirty = {}
        for zid, pack, text in results:
            if text:
                out[zid] = text
                if pack:
                    dirty[zid] = {"text": text, "pack": pack[0],
                                  "psize": pack[1],
                                  "ts": int(time.time())}
        if dirty:
            try:
                path = _novel_openings_path()
                data = dict(cur) if isinstance(cur, dict) else {}
                data.update(dirty)
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
                os.replace(tmp, path)
            except Exception:
                pass
    return out


def _novel_opening_text(zid):
    return _novel_openings_for([zid]).get(zid) or ""


def _novel_zip_info(zid):
    h = _novel_zip_hash(zid)
    meta = _novel_meta(h) or {}
    text = ""
    if not meta.get("chapters"):
        text, h = _novel_zip_text(zid)
        meta = _novel_meta(h) or {}
    _meta, member = _zip_member(zid)
    title = (member or {}).get("name", "").rsplit("/", 1)[-1]
    for ext in (".txt", ".md"):
        if title.lower().endswith(ext):
            title = title[: -len(ext)]
    std = _novel_titles().get(zid) or {}
    if std.get("title"):
        title = std["title"]
    _novel_zip_table()
    with _db() as conn:
        rd = conn.execute(
            "SELECT chapter, offset, percent, star FROM novel_zip_read "
            "WHERE zid = ?", (zid,)).fetchone()
    return {"ok": True, "zid": zid, "title": title,
            "encoding": meta.get("encoding") or "",
            "char_count": meta.get("char_count") or len(text),
            "chapters": _novel_chapter_spans(meta),
            "direct": _novel_direct(zid),
            "read": ({"chapter": rd["chapter"], "offset": rd["offset"],
                      "percent": rd["percent"], "star": rd["star"]}
                     if rd else None)}


# ---- OD image random batch + star archive ----
IMGBATCH_TARGET_ITEMS = 240
IMGBATCH_MAX_ZIPS = 3
IMGBATCH_MAX_TOTAL = 1200 * 1024 * 1024
STAR_PACK_COUNT = 50
STAR_PACK_AGE = 7 * 86400
STAR_PACK_DIR = "图片/收藏精选"
_imgbatch_busy = {"busy": False}
_star_busy = {"busy": False}


def _imgbatch_path():
    return os.path.join(DATA_DIR, "zipmeta", "imgbatch.json")


def _imgbatch():
    try:
        with open(_imgbatch_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _imgbatch_save(batch):
    os.makedirs(os.path.dirname(_imgbatch_path()), exist_ok=True)
    with open(_imgbatch_path(), "w", encoding="utf-8") as f:
        json.dump(batch, f, ensure_ascii=False)


def _imgbatch_download(path, size):
    local = os.path.join(_zip_cache_dir(), "img-" + _zip_key(path) + ".zip")
    if os.path.isfile(local) and size and os.path.getsize(local) == size:
        return local
    part = local + ".part"
    resp = _od_fetch(path, "bytes=0-%d" % (size - 1), timeout=900)
    try:
        with open(part, "wb") as f:
            while True:
                chunk = resp.read(262144)
                if not chunk:
                    break
                f.write(chunk)
    finally:
        resp.close()
    if size and os.path.getsize(part) != size:
        raise ValueError("下载大小不一致: " + path)
    os.replace(part, local)
    return local


def _imgbatch_build():
    if _imgbatch_busy["busy"]:
        return
    _imgbatch_busy["busy"] = True
    try:
        old = _imgbatch() or {}
        history = list(old.get("history") or [])
        idx = _odzip_index(ODZIP_DIRS["images"])
        cands = [z for z in idx["zips"]
                 if 0 < (z.get("size") or 0) <= ZIP_PICK_MAX
                 and z["path"] not in history[-12:]]
        if not cands:
            cands = [z for z in idx["zips"] if 0 < (z.get("size") or 0) <= ZIP_PICK_MAX]
            history = []
        exts = ODZIP_EXTS["images"]
        scored = []
        for z in cands:
            try:
                meta = _zip_meta(z["path"])
            except Exception:
                continue
            key = _zip_key(z["path"])
            members = []
            for i, m in enumerate(meta["members"]):
                ext = m["name"].rsplit(".", 1)[-1].lower() if "." in m["name"] else ""
                if ext in exts:
                    members.append({"zid": "%s:%d" % (key, i),
                                    "title": m["name"].rsplit("/", 1)[-1],
                                    "zip": z["path"].rsplit("/", 1)[-1]})
            if not members:
                continue
            names = [mm["title"] for mm in members]
            seq = sum(1 for n in names
                      if re.search(r"[-_ ]\d{2,4}\.(jpe?g|png|webp)$", n, re.I))
            stems = {}
            for n in names:
                stem = re.sub(r"[-_ ]?\d+\.[^.]+$", "", n)
                stems[stem] = stems.get(stem, 0) + 1
            dup = (max(stems.values()) / len(names)) if stems else 0
            shot_like = 1 if (seq / len(names) > 0.5 or dup > 0.5) else 0
            scored.append((shot_like, z["size"], random.random(), z, members))
        scored.sort(key=lambda t: (t[0], t[1], t[2]))
        # One ZIP at a time, members in order. The queue head from
        # the previous build (already pre-downloaded) goes first.
        queue_old = list(old.get("queue") or [])
        chosen = None
        for _shot, _sz, _r, z, members in scored:
            if z["path"] in queue_old:
                chosen = (z, members)
                break
        if chosen is None and scored:
            chosen = (scored[0][3], scored[0][4])
        if chosen is None:
            return
        z, items = chosen
        queue = [t[3]["path"] for t in scored if t[3]["path"] != z["path"]][:5]
        local_map = {z["path"]: _imgbatch_download(z["path"], z["size"])}
        for path, local in (old.get("local") or {}).items():
            if path not in local_map and path not in queue:
                try:
                    os.unlink(local)
                except OSError:
                    pass
            elif path in queue:
                local_map[path] = local
        _imgbatch_save({
            "zips": [z["path"]],
            "local": local_map,
            "items": items,
            "queue": queue,
            "picked_at": time.time(),
            "history": (history + [z["path"]])[-12:],
        })
        # Pre-download the next ZIP so rotation is seamless.
        def _preload():
            try:
                b = _imgbatch() or {}
                q = b.get("queue") or []
                if not q:
                    return
                nxt = q[0]
                loc = b.get("local") or {}
                if nxt in loc and os.path.isfile(loc[nxt]):
                    return
                size = 0
                for t in scored:
                    if t[3]["path"] == nxt:
                        size = t[3]["size"]
                        break
                loc[nxt] = _imgbatch_download(nxt, size)
                b["local"] = loc
                _imgbatch_save(b)
            except Exception:
                pass
        threading.Thread(target=_preload, daemon=True).start()
    except Exception:
        pass
    finally:
        _imgbatch_busy["busy"] = False


_prewarm_busy = {"busy": False}


def _imgbatch_prewarm():
    if _prewarm_busy["busy"]:
        return
    _prewarm_busy["busy"] = True
    try:
        batch = _imgbatch() or {}
        for it in batch.get("items") or []:
            try:
                _odzip_thumb(it["zid"])
            except Exception:
                pass
    finally:
        _prewarm_busy["busy"] = False


def _imgbatch_ensure_async():
    batch = _imgbatch()
    if (not batch or not batch.get("items")) and not _imgbatch_busy["busy"]:
        threading.Thread(target=_imgbatch_build, daemon=True).start()


def _imgbatch_member_bytes(zid):
    meta, member = _zip_member(zid)
    if member is None:
        return None, None
    obs = _novel_obs_map().get(meta["path"]) or {}
    if obs.get("obs_key") and _obs_token() and member["method"] in (0, 8):
        try:
            start = member["lhoff"]
            end = start + 30 + 65536 + member["csize"]
            if obs.get("size"):
                end = min(end, obs["size"] - 1)
            buf = b""
            header = None
            decomp = (zlib.decompressobj(-zlib.MAX_WBITS)
                      if member["method"] == 8 else None)
            out = []
            fed = 0
            for chunk in _obs_range_chunks(obs["obs_key"], start, end):
                if header is None:
                    buf += chunk
                    if len(buf) < 30:
                        continue
                    nlen, elen = struct.unpack_from("<HH", buf, 26)
                    header = 30 + nlen + elen
                    chunk = buf[header:]
                    buf = b""
                    if not chunk:
                        continue
                fed += len(chunk)
                if fed > member["csize"]:
                    chunk = chunk[:len(chunk) - (fed - member["csize"])]
                out.append(decomp.decompress(chunk) if decomp else chunk)
                if fed >= member["csize"]:
                    break
            data = b"".join(out)
            if len(data) == member["size"]:
                return data, member
        except Exception:
            pass
    local = _zip_local_file(meta["path"])
    if local:
        return b"".join(_zip_stream_local(local, member, 0, member["size"] - 1)), member
    n = member["size"]
    if member["method"] == 0:
        doff = _zip_data_offset(meta["path"], member)
        return _zip_read(meta["path"], doff, doff + n - 1), member
    return b"".join(_zip_inflate_stream(meta["path"], member, 0, n - 1)), member


def _star_dir():
    d = os.path.join(DATA_DIR, "star_staging")
    os.makedirs(d, exist_ok=True)
    return d


def _star_table():
    with _db() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS star_archive ("
            "zid TEXT PRIMARY KEY, staged_at REAL DEFAULT 0, "
            "archived_at REAL DEFAULT 0, pack TEXT DEFAULT '')")


def _star_stage(zid):
    def work():
        try:
            _star_table()
            data, member = _imgbatch_member_bytes(zid)
            if data is None:
                return
            ext = member["name"].rsplit(".", 1)[-1].lower() if "." in member["name"] else "jpg"
            path = os.path.join(_star_dir(), zid.replace(":", "_") + "." + ext)
            with open(path, "wb") as f:
                f.write(data)
            with _db() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO star_archive(zid, staged_at, archived_at, pack) "
                    "VALUES(?, ?, 0, '')", (zid, time.time()))
            _star_pack_check()
        except Exception:
            pass
    threading.Thread(target=work, daemon=True).start()


def _star_unstage(zid):
    _star_table()
    with _db() as conn:
        row = conn.execute(
            "SELECT archived_at FROM star_archive WHERE zid = ?", (zid,)).fetchone()
        if row and not row["archived_at"]:
            conn.execute("DELETE FROM star_archive WHERE zid = ?", (zid,))
    for name in os.listdir(_star_dir()):
        if name.startswith(zid.replace(":", "_") + "."):
            try:
                os.unlink(os.path.join(_star_dir(), name))
            except OSError:
                pass


def _star_pack_check(force=False):
    if _star_busy["busy"]:
        return False
    _star_table()
    with _db() as conn:
        rows = conn.execute(
            "SELECT zid, staged_at FROM star_archive WHERE archived_at = 0 "
            "ORDER BY staged_at").fetchall()
    pending = []
    for r in rows:
        prefix = r["zid"].replace(":", "_") + "."
        for name in os.listdir(_star_dir()):
            if name.startswith(prefix):
                pending.append((r["zid"], r["staged_at"],
                                os.path.join(_star_dir(), name), name))
                break
    if not pending:
        return False
    oldest = min(x[1] for x in pending)
    if not force and len(pending) < STAR_PACK_COUNT and time.time() - oldest < STAR_PACK_AGE:
        return False
    _star_busy["busy"] = True
    try:
        import zipfile as _zf
        name = time.strftime("star-%Y%m%d-%H%M%S.zip", time.localtime())
        pack_path = os.path.join(_star_dir(), name)
        with _zf.ZipFile(pack_path, "w", _zf.ZIP_DEFLATED) as zf:
            for zid, _at, fpath, fname in pending:
                zf.write(fpath, fname)
        try:
            ALIST.fs_mkdir(STAR_PACK_DIR)
        except Exception:
            pass
        ALIST.upload_file(pack_path, STAR_PACK_DIR + "/" + name)
        now = time.time()
        with _db() as conn:
            for zid, _at, _fp, _fn in pending:
                conn.execute(
                    "UPDATE star_archive SET archived_at = ?, pack = ? WHERE zid = ?",
                    (now, name, zid))
        for _zid, _at, fpath, _fn in pending:
            try:
                os.unlink(fpath)
            except OSError:
                pass
        try:
            os.unlink(pack_path)
        except OSError:
            pass
        return True
    except Exception:
        return False
    finally:
        _star_busy["busy"] = False


def _star_summary():
    _star_table()
    with _db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM star_archive").fetchone()[0]
        pending = conn.execute(
            "SELECT COUNT(*) FROM star_archive WHERE archived_at = 0").fetchone()[0]
        row = conn.execute(
            "SELECT pack FROM star_archive WHERE archived_at > 0 "
            "ORDER BY archived_at DESC LIMIT 1").fetchone()
    return {"stars": total, "pending": pending,
            "last_pack": row["pack"] if row else ""}



def _imgbatch_dims():
    path = os.path.join(DATA_DIR, "zipmeta", "imgbatch_dims.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def _imgbatch_ar(zid, dims):
    if zid in dims:
        return dims[zid]
    thumb = os.path.join(THUMB_DIR, "odzip-" + zid.replace(":", "_") + ".jpg")
    ar = 1.333
    try:
        from PIL import Image
        with Image.open(thumb) as im:
            if im.height:
                ar = round(im.width / im.height, 3)
    except Exception:
        return ar
    dims[zid] = ar
    try:
        path = os.path.join(DATA_DIR, "zipmeta", "imgbatch_dims.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(dims, f)
    except Exception:
        pass
    return ar

def _imgbatch_state():
    _imgbatch_ensure_async()
    if not _imgbatch_busy["busy"] and not _prewarm_busy["busy"]:
        threading.Thread(target=_imgbatch_prewarm, daemon=True).start()
    batch = _imgbatch() or {}
    state = _zip_state_map()
    dims = _imgbatch_dims()
    items = []
    unseen = 0
    for it in batch.get("items") or []:
        st = state.get(it["zid"]) or {}
        seen = bool(st.get("seen_at"))
        if not seen:
            unseen += 1
        items.append({"zid": it["zid"], "title": it["title"], "zip": it["zip"],
                      "seen": seen, "star": st.get("mark") == 1,
                      "ar": _imgbatch_ar(it["zid"], dims)})
    _star_pack_check()
    if items and unseen == 0 and not _imgbatch_busy["busy"]:
        threading.Thread(target=_imgbatch_build, daemon=True).start()
    return {"ok": True, "busy": _imgbatch_busy["busy"],
            "zips": [z.rsplit("/", 1)[-1] for z in batch.get("zips") or []],
            "items": items, "total": len(items), "unseen": unseen,
            "star": _star_summary()}


def _zip_member(zid):
    key, _, idx = zid.partition(":")
    batch = _zip_batch()
    paths = list((batch or {}).get("zips") or [_zip_default_path()])
    ib = _imgbatch() or {}
    for p in ib.get("zips") or []:
        if p not in paths:
            paths.append(p)
    try:
        for z in _odzip_index(ODZIP_DIRS["novels"])["zips"]:
            if z["path"] not in paths:
                paths.append(z["path"])
    except Exception:
        pass
    if not any(_zip_key(p) == key for p in paths):
        for p in _odzip_all_paths():
            if p not in paths:
                paths.append(p)
    for path in paths:
        if _zip_key(path) != key:
            continue
        meta = _zip_meta(path)
        i = int(idx)
        if i < 0 or i >= len(meta["members"]):
            return None, None
        return meta, meta["members"][i]
    return None, None


def _zip_inflate_stream(path, member, start, end):
    """Yield decompressed bytes [start, end] of a deflated member,
    inflating sequentially from the member start."""
    doff = _zip_data_offset(path, member)
    cend = doff + member["csize"] - 1
    resp = _od_fetch(path, "bytes=%d-%d" % (doff, cend), timeout=300)
    decomp = zlib.decompressobj(-zlib.MAX_WBITS)
    produced = 0
    try:
        while True:
            chunk = resp.read(262144)
            if not chunk:
                break
            out = decomp.decompress(chunk)
            if not out:
                continue
            seg_start = produced
            produced += len(out)
            if produced <= start:
                continue
            lo = max(0, start - seg_start)
            hi = len(out) if end is None else min(len(out), end - seg_start + 1)
            if hi > lo:
                yield out[lo:hi]
            if end is not None and produced > end:
                break
    finally:
        resp.close()


# -------------------------------------------------------------- pages

def _esc(v):
    return html.escape(str(v if v is not None else ""), quote=True)


def _status_chip(status):
    if status == "archived":
        return ""
    label = {"local": "待归档", "uploading": "归档中",
             "error": "归档失败"}.get(status, status)
    return '<span class="chip">%s</span>' % label


BASE_CSS = """
* { box-sizing: border-box; }
body { margin: 0; font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
  background: #101319; color: #e8ebf1; }
a { color: inherit; }
.wrap { max-width: 1180px; margin: 0 auto; padding: 16px 14px 90px; }
.topbar { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin-bottom: 14px; }
.topbar h1 { font-size: 20px; margin: 0 10px 0 0; }
.topbar form { display: flex; gap: 8px; flex: 1; min-width: 240px; }
input[type=text], input[type=password], select, textarea {
  background: #1a1f2b; border: 1px solid #2c3446; color: #e8ebf1;
  border-radius: 9px; padding: 9px 11px; font-size: 14px; }
.topbar input[type=text] { flex: 1; }
button, .btn { background: #2f6fd0; color: #fff; border: 0; border-radius: 9px;
  padding: 9px 16px; font-size: 14px; cursor: pointer; text-decoration: none; display: inline-block; }
button.ghost, .btn.ghost { background: #232a3a; }
button.danger { background: #7a2e2e; }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr)); gap: 14px; }
@media (max-width: 560px) { .grid { grid-template-columns: repeat(3, 1fr); gap: 10px; } }
.card { background: #171c27; border: 1px solid #242c3f; border-radius: 13px; overflow: hidden;
  text-decoration: none; display: block; position: relative; }
.card .thumb { position: relative; aspect-ratio: 16/9; background: #0b0e14; }
.card .thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
.card .dur { position: absolute; right: 6px; bottom: 6px; background: rgba(0,0,0,.72);
  color: #fff; font-size: 11px; padding: 2px 6px; border-radius: 6px; }
.card .pick { position: absolute; top: 6px; left: 6px; width: 20px; height: 20px; accent-color: #2f6fd0; }
.card .t { font-size: 13.5px; line-height: 1.35; padding: 8px 9px 2px; display: -webkit-box;
  -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; min-height: 38px; }
.card .m { font-size: 11.5px; color: #8b94a7; padding: 0 9px 9px; }
.chip { background: #6b5410; color: #ffd97a; font-size: 10.5px; padding: 1px 6px; border-radius: 5px; }
.tag { color: #7ea6e0; }
.batchbar { position: fixed; left: 50%; transform: translateX(-50%); bottom: 16px;
  background: #1d2536; border: 1px solid #33405c; border-radius: 999px; padding: 9px 18px;
  display: none; gap: 12px; align-items: center; box-shadow: 0 8px 30px rgba(0,0,0,.5); z-index: 30; }
.batchbar.on { display: flex; }
.panel { background: #171c27; border: 1px solid #242c3f; border-radius: 13px; padding: 16px; margin-bottom: 14px; }
.panel h2 { font-size: 16px; margin: 0 0 10px; }
.kv { font-size: 13.5px; line-height: 1.9; color: #c6ccd9; }
.kv b { color: #fff; }
.msg { font-size: 13px; color: #9fd49a; }
.err { font-size: 13px; color: #ff9c9c; }
.empty { color: #8b94a7; text-align: center; padding: 50px 0; }
.progress { height: 8px; background: #232a3a; border-radius: 99px; overflow: hidden; }
.progress i { display: block; height: 100%; background: #2f6fd0; width: 0; }
code { background: #232a3a; padding: 1px 6px; border-radius: 5px; font-size: 12.5px; }
"""


def _page(title, body, extra_head="", base_href=""):
    base_tag = ('<base href="%s">' % _esc(base_href)) if base_href else ""
    return ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            "<title>%s · 资源库</title>%s<style>%s</style>%s</head>"
            "<body><div class=\"wrap\">%s</div></body></html>"
            % (_esc(title), base_tag, BASE_CSS, extra_head,
               body)).encode("utf-8")



FEED_PAGE = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>刷视频 · 资源库</title>__BASE_TAG__
<style>
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:#000;color:#fff;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;overflow:hidden}
a{color:#fff;text-decoration:none}
#topbar{position:fixed;top:0;left:0;right:0;z-index:25;height:calc(52px + env(safe-area-inset-top));padding-top:env(safe-area-inset-top);display:flex;align-items:center;background:linear-gradient(rgba(0,0,0,.42),rgba(0,0,0,.12) 72%,transparent);pointer-events:none}
#topbar .home{pointer-events:auto;width:44px;text-align:center;font-size:26px;line-height:1;text-shadow:0 1px 4px rgba(0,0,0,.7)}
#topbar .tabs{flex:1;display:flex;justify-content:center;align-items:center;gap:18px;min-width:0;pointer-events:auto}
#topbar .tabs button{background:none;border:0;padding:6px 0;font-size:15px;line-height:1.2;color:rgba(255,255,255,.72);cursor:pointer;position:relative;white-space:nowrap;text-shadow:0 1px 4px rgba(0,0,0,.7);font-family:inherit}
#topbar .tabs button.on{color:#fff;font-weight:700;font-size:16px}
#topbar .tabs button.on:after{content:"";position:absolute;left:50%;bottom:-2px;width:22px;height:3px;border-radius:2px;background:#fff;transform:translateX(-50%)}
@media(max-width:430px){#topbar .tabs{gap:13px}#topbar .tabs button{font-size:14px}#topbar .tabs button.on{font-size:15px}}
#topbar button.ico{pointer-events:auto;width:42px;height:42px;border:0;background:transparent;color:#fff;font-size:21px;cursor:pointer;text-shadow:0 1px 4px rgba(0,0,0,.7)}
#searchrow{position:fixed;top:calc(52px + env(safe-area-inset-top));left:10px;right:10px;z-index:26;display:none;gap:8px;align-items:center}
#searchrow.open{display:flex}
#searchrow input{flex:1;min-width:0;background:rgba(20,20,24,.92);border:1px solid rgba(255,255,255,.28);border-radius:999px;padding:10px 15px;color:#fff;font-size:15px;outline:none}
#searchrow button{flex:none;background:rgba(20,20,24,.92);border:1px solid rgba(255,255,255,.28);border-radius:999px;color:#fff;padding:9px 14px;font-size:14px;cursor:pointer}
#bar{position:fixed;top:calc(104px + env(safe-area-inset-top));left:10px;right:10px;z-index:24;display:none;gap:6px;align-items:center;flex-wrap:wrap;padding:10px;background:rgba(10,10,12,.9);border:1px solid rgba(255,255,255,.14);border-radius:12px;backdrop-filter:blur(8px)}
#bar.open{display:flex}
#bar select{background:#1c1e24;color:#eee;border:1px solid #34363e;border-radius:8px;padding:7px 4px;font-size:14px}
#bar button{background:#fe2c55;color:#fff;border:0;border-radius:8px;padding:7px 12px;font-size:14px;cursor:pointer}
#bar button.ico{background:#1c1e24;border:1px solid #34363e;padding:7px 9px;color:#eee}
#bar .routeseg{display:flex;background:#1c1e24;border:1px solid #34363e;border-radius:8px;overflow:hidden}
#bar .routeseg button{background:transparent;border:0;border-radius:0;color:#eee;padding:7px 10px;font-size:13px}
#bar .routeseg button.on{background:#fe2c55;color:#fff}
#feed{position:fixed;inset:0;overflow:hidden;background:#15151b;touch-action:none}
.slide{position:absolute;left:0;right:0;top:12px;bottom:12px;background:#000;overflow:hidden;border-radius:16px;will-change:transform;visibility:hidden}
.slide.on{visibility:visible}
.bgimg{position:absolute;inset:-6%;background-size:cover;background-position:center;filter:blur(30px) brightness(.5) saturate(1.25);z-index:0}
.slide video.fgvideo{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;z-index:1;background:transparent}
.slide video.fgvideo.portrait{object-fit:cover}
.actions{position:absolute;right:8px;bottom:calc(74px + env(safe-area-inset-bottom));z-index:5;display:flex;flex-direction:column;align-items:center;gap:18px}
.avatar{width:48px;height:48px;border-radius:50%;background:linear-gradient(135deg,#fe2c55,#25f4ee);display:flex;align-items:center;justify-content:center;font-size:20px;font-weight:700;color:#fff;position:relative;border:2px solid #fff}
.avatar .plus{position:absolute;bottom:-6px;left:50%;transform:translateX(-50%);width:18px;height:18px;border-radius:50%;background:#fe2c55;color:#fff;font-size:13px;line-height:18px;text-align:center}
.act{display:flex;flex-direction:column;align-items:center;gap:3px;background:none;border:none;color:#fff;cursor:pointer;padding:0}
.act svg{width:34px;height:34px;filter:drop-shadow(0 1px 3px rgba(0,0,0,.6))}
.act .em{font-size:29px;line-height:34px;filter:drop-shadow(0 1px 3px rgba(0,0,0,.6))}
.act span{font-size:12px;text-shadow:0 1px 3px rgba(0,0,0,.8)}
.act.liked svg{fill:#fe2c55;stroke:#fe2c55}
.act.dislike.on .em{filter:grayscale(1) brightness(1.4) drop-shadow(0 0 6px rgba(255,255,255,.5))}
.act.mutebtn .em{font-size:22px;line-height:26px}
.info{position:absolute;left:12px;right:76px;bottom:calc(34px + env(safe-area-inset-bottom));z-index:5}
.info .user{font-size:17px;font-weight:700;text-shadow:0 1px 4px rgba(0,0,0,.85)}
.info .seenflag{display:none;color:#4ade80;font-size:14px;margin-left:2px}
.info .seenflag.show{display:inline}
.info .cnbadge{display:none;color:rgba(134,239,172,.75);font-size:10px;font-weight:400;margin-left:6px;opacity:.65;white-space:nowrap;vertical-align:middle;pointer-events:none;text-shadow:0 1px 2px rgba(0,0,0,.8)}
.info .cnbadge.show{display:inline-block}
.info .cnbadge.fb{color:rgba(252,211,77,.7)}
.info .cap{font-size:14px;line-height:1.45;margin-top:6px;text-shadow:0 1px 4px rgba(0,0,0,.85);word-break:break-word;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.info .music{display:flex;align-items:center;gap:6px;margin-top:9px;font-size:13px;text-shadow:0 1px 4px rgba(0,0,0,.85)}
.info .music .disc{width:22px;height:22px;border-radius:50%;background:#222;border:2px solid #555;display:inline-flex;align-items:center;justify-content:center;font-size:11px;flex:none;animation:spin 6s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.info .music span:last-child{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.progress{position:absolute;left:0;right:0;bottom:0;height:26px;z-index:6;cursor:pointer;touch-action:none}
.progress .track{position:absolute;left:0;right:0;bottom:0;height:2px;background:rgba(255,255,255,.25)}
.progress .buf{position:absolute;left:0;right:0;bottom:0;height:2px;background:rgba(255,255,255,.45);transform-origin:left;transform:scaleX(0)}
.progress .fill{position:absolute;left:0;right:0;bottom:0;height:2px;background:#fe2c55;transform-origin:left;transform:scaleX(0)}
.progress .knob{position:absolute;bottom:-5px;width:12px;height:12px;border-radius:50%;background:#fe2c55;transform:translateX(-50%);display:none;box-shadow:0 0 0 2px rgba(255,255,255,.6)}
.progress.dragging .knob{display:block}
.progress.dragging .track,.progress.dragging .buf,.progress.dragging .fill{height:4px}
.timebubble{position:absolute;left:50%;bottom:44px;transform:translateX(-50%);z-index:7;background:rgba(0,0,0,.65);border-radius:8px;padding:5px 10px;font-size:13px;display:none;font-variant-numeric:tabular-nums}
.bigplay{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%);z-index:4;width:72px;height:72px;border-radius:50%;background:rgba(0,0,0,.45);display:none;align-items:center;justify-content:center;pointer-events:none}
.bigplay svg{width:34px;height:34px;fill:#fff}
.heartpop{position:absolute;left:50%;top:42%;transform:translate(-50%,-50%) scale(0);z-index:7;pointer-events:none;transition:transform .18s ease}
.heartpop.show{transform:translate(-50%,-50%) scale(1)}
.heartpop svg{width:92px;height:92px;fill:#fe2c55;filter:drop-shadow(0 2px 10px rgba(0,0,0,.5))}
.spinner{position:absolute;left:50%;top:50%;width:38px;height:38px;margin:-19px 0 0 -19px;border-radius:50%;border:3px solid rgba(255,255,255,.25);border-top-color:#fff;z-index:4;display:none;animation:spin .8s linear infinite;pointer-events:none}
.slide.endcard{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;text-align:center;color:#c9ccd4;font-size:15px;line-height:1.7;padding:24px}
.slide.endcard button{background:#fe2c55;color:#fff;border:0;border-radius:8px;padding:10px 18px;font-size:15px;cursor:pointer}
#toast{position:fixed;left:50%;bottom:120px;transform:translateX(-50%);background:rgba(20,20,24,.9);padding:8px 16px;border-radius:999px;font-size:13.5px;display:none;z-index:30;white-space:nowrap}
#loadpill{position:fixed;left:50%;bottom:calc(46px + env(safe-area-inset-bottom));transform:translateX(-50%);background:rgba(20,20,24,.82);padding:6px 12px;border-radius:999px;font-size:12.5px;display:none;z-index:29;white-space:nowrap}
@media(min-width:760px){#feed{max-width:540px;margin:0 auto}#topbar,#searchrow,#bar{max-width:540px;left:50%;right:auto;transform:translateX(-50%);width:100%}#searchrow{width:calc(100% - 20px)}#bar{width:calc(100% - 20px)}}
#sidenav{display:none}
@media(min-width:1024px){
body{background:#0b0b10}
#sidenav{display:flex;flex-direction:column;position:fixed;left:0;top:0;bottom:0;width:216px;z-index:30;background:#121218;border-right:1px solid rgba(255,255,255,.08);padding:22px 14px;gap:6px;box-sizing:border-box}
#sidenav .logo{font-size:20px;font-weight:800;padding:4px 10px 18px;color:#fff}
#sidenav button,#sidenav a{display:block;text-align:left;background:none;border:0;color:rgba(255,255,255,.78);font-size:15px;padding:11px 12px;border-radius:10px;cursor:pointer;font-family:inherit;text-decoration:none}
#sidenav button:hover,#sidenav a:hover{background:rgba(255,255,255,.07);color:#fff}
#sidenav button.on{background:rgba(255,255,255,.12);color:#fff;font-weight:700}
#sidenav .hint{margin-top:auto;color:rgba(255,255,255,.42);font-size:12px;line-height:1.7;padding:0 10px}
#feed{left:calc(216px + (100vw - 216px - 540px)/2);width:540px;right:auto;max-width:none;margin:0}
#topbar{left:216px;right:0;max-width:none;transform:none;width:auto}
#searchrow,#bar{left:calc(216px + (100vw - 216px)/2)}
}

#mobnav{display:none}
#pcarrows,#pcctrl,#pcpanel{display:none}
@media(max-width:1023px){
#mobnav{display:flex;position:fixed;left:0;right:0;bottom:0;z-index:28;height:calc(52px + env(safe-area-inset-bottom));padding-bottom:env(safe-area-inset-bottom);background:#000;border-top:1px solid rgba(255,255,255,.08);align-items:stretch}
#mobnav button,#mobnav a{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;background:none;border:0;color:rgba(255,255,255,.65);font-size:11px;font-family:inherit;cursor:pointer;text-decoration:none;padding:0}
#mobnav button.on{color:#fff;font-weight:700}
#mobnav .mi{font-size:19px;line-height:1}
#mobnav .pick{flex:none;width:46px;align-self:center;height:32px;margin:0 6px;border-radius:9px;background:linear-gradient(90deg,#25f4ee 0 12%,#fff 12% 88%,#fe2c55 88%);color:#000;font-size:18px;font-weight:800}
.slide{top:0;bottom:calc(52px + env(safe-area-inset-bottom));border-radius:0}
.actions{bottom:calc(84px + env(safe-area-inset-bottom))}
.info{bottom:calc(62px + env(safe-area-inset-bottom))}
#topbar a.ico{display:none}
.act svg{fill:#fff;stroke:#fff}
#toast{bottom:calc(120px + env(safe-area-inset-bottom))}
}
@media(min-width:1024px){
#feed{top:64px;bottom:76px;border-radius:18px;box-shadow:0 18px 60px rgba(0,0,0,.55)}
.slide{top:0;bottom:0;border-radius:18px}
#searchrow{display:flex;top:10px;left:calc(216px + (100vw - 216px)/2);transform:translateX(-50%);width:min(440px,38vw);right:auto;max-width:none}
#qcancel{display:none}
#bsearch{display:none}
#topbar .tabs{justify-content:flex-start;padding-left:18px}
#pcarrows{display:flex;flex-direction:column;position:fixed;right:26px;top:50%;transform:translateY(-50%);z-index:28;background:rgba(28,28,36,.92);border:1px solid rgba(255,255,255,.12);border-radius:999px;overflow:hidden}
#pcarrows button{width:46px;height:52px;background:none;border:0;color:#fff;font-size:20px;cursor:pointer}
#pcarrows button+button{border-top:1px solid rgba(255,255,255,.12)}
#pcctrl{display:flex;position:fixed;bottom:16px;left:calc(216px + (100vw - 216px)/2);transform:translateX(-50%);width:min(540px,calc(100vw - 280px));z-index:28;align-items:center;gap:6px;background:rgba(18,18,24,.92);border:1px solid rgba(255,255,255,.12);border-radius:14px;padding:8px 12px;box-sizing:border-box}
#pcctrl button{background:none;border:0;color:#fff;font-size:17px;cursor:pointer;padding:6px 8px;font-family:inherit}
#pcctrl .t{font-size:12.5px;color:rgba(255,255,255,.75);font-variant-numeric:tabular-nums;min-width:92px;text-align:center}
#pcctrl .sp{flex:1}
#pcpanel{position:fixed;right:86px;top:64px;bottom:76px;width:300px;z-index:27;background:#121218;border:1px solid rgba(255,255,255,.1);border-radius:16px;padding:16px;overflow:auto;box-sizing:border-box}
#pcpanel.open{display:block}
#pcpanel h3{margin:0 0 10px;font-size:15px}
#pcpanel .cap2{font-size:13.5px;line-height:1.7;color:rgba(255,255,255,.85);white-space:pre-wrap;word-break:break-word}
}


/* dyv4-desktop measured layout (2026-12-14): topbar56 sidebar160 search600 stage100vw-228/100vh-70 */
@media(min-width:1024px){
body{background:#161823}
#sidenav{top:56px;width:160px;background:#161823;border-right:0;padding:8px 10px 12px}
#sidenav .logo{display:none}
#sidenav button,#sidenav a{font-size:15px;padding:10px 12px;border-radius:8px}
#sidenav button.on{background:#2c2e38}
#topbar{left:0;height:56px;padding-top:0;background:#161823;pointer-events:auto}
#topbar .home{width:160px;text-align:left;padding-left:28px;font-size:20px;font-weight:700}
#topbar .tabs{justify-content:center;padding-left:0}
#searchrow{top:7px;left:50%;width:min(600px,calc(100vw - 460px));height:42px}
#searchrow input{height:42px;background:#393a44;border:1px solid #585961;border-radius:8px;padding:0 16px}
#feed{left:160px;top:56px;width:calc(100vw - 228px);bottom:12px;border-radius:16px;box-shadow:none}
.slide{border-radius:16px}
.slide video.fgvideo.portrait{object-fit:contain}
.actions{right:14px;bottom:110px;gap:22px;width:56px}
.info{left:16px;right:90px;bottom:64px}
#pcarrows{right:17px;background:#252632;border:0;border-radius:18px}
#pcarrows button{width:34px;height:35px;font-size:16px}
#pcarrows button+button{border-top:0}
#pcctrl{left:calc(160px + (100vw - 228px)/2);bottom:12px;width:calc(100vw - 228px);height:45px;background:rgba(0,0,0,.45);border:0;border-radius:0 0 16px 16px;padding:0 16px}
#pcpanel{right:84px;top:56px;bottom:12px}
#bar{left:calc(160px + (100vw - 228px)/2)}
}
</style></head>
<body>
<aside id="sidenav"><div class="logo">vidlib</div>
<button type="button" data-side-chan="guess_like">猜你喜欢</button>
<button type="button" data-side-chan="guess_dislike">猜你不喜欢</button>
<button type="button" data-side-chan="liked">喜欢</button>
<button type="button" data-side-chan="orig">原始</button>
<a href="./">资源库</a><a href="likes-zip">喜欢打包</a><a href="feed-monitor">实测监测</a>
<button type="button" id="side-search">搜索</button>
<button type="button" id="side-gear">筛选与设置</button>
<div class="hint">电脑版布局<br>滚轮 / 方向键切换<br>空格暂停</div></aside>
<div id="topbar">
  <a class="home" href="./" title="返回资源库">‹</a>
  <nav class="tabs" id="chanf" title="推荐频道"><button type="button" data-chan="guess_like" class="on">猜你喜欢</button><button type="button" data-chan="guess_dislike">猜你不喜欢</button><button type="button" data-chan="liked">喜欢</button><button type="button" data-chan="orig">原始</button></nav>
  <button id="bsearch" class="ico" title="搜索">⌕</button>
  <button id="gear" class="ico" title="筛选与设置">⚙</button>
  <a class="ico" href="likes-zip" title="喜欢视频打包下载" style="text-decoration:none">❤⬇</a>
</div>
<div id="searchrow">
  <input id="q" type="search" placeholder="搜索标题 / 标签 / 来源" enterkeyhint="search">
  <button id="qcancel" type="button">取消</button>
</div>
<div id="bar">
  <select id="mode"><option value="random">随机起点</option><option value="new">最新</option></select>
  <button id="randtoggle" type="button" title="随机顺序播放开关">随机顺序：开</button>
  <select id="seenf"><option value="unseen">未看</option><option value="all">全部</option><option value="seen">已看</option></select>
  <select id="markf"><option value="">标记:全部</option><option value="liked">❤ 喜欢</option><option value="disliked">不喜欢</option></select>
  <select id="srcf"><option value="vpsod">本地ZIP</option><option value="fav">收藏</option><option value="all">全部来源</option><option value="drive">视频库</option><option value="playnow">playnow</option></select>
  <select id="libf">__LIB_OPTIONS__</select>
  <div class="routeseg" id="routeseg" title="playnow 播放线路">
    <button data-r="vps" type="button">VPS 转发</button>
    <button data-r="smart" type="button">智能</button>
    <button data-r="direct" type="button">直连</button>
  </div>
  <input id="zippath" placeholder="默认 ZIP 路径（vpsod 内）" aria-label="默认 ZIP 路径" autocomplete="off" spellcheck="false">
  <button id="zipsave" type="button">设为默认ZIP</button>
  <button id="ziplist" type="button">ZIP列表</button>
  <button id="ziprefresh" type="button">刷新一批</button>
  <button id="go">筛选</button>
  <button id="bdetail" class="ico" title="详情">⤢</button>
  <button id="bfull" class="ico" title="全屏">⛶</button>
</div>
<div id="ziplistbox" style="display:none;position:fixed;inset:0;z-index:60;background:#101319;overflow:auto;padding:14px"></div>
<div id="feed"></div>
<div id="loadpill">下一条加载中…</div>
<div id="toast"></div>
<nav id="mobnav"><button type="button" data-mob="home" class="on"><span class="mi">⌂</span>首页</button><button type="button" data-mob="dir"><span class="mi">▦</span>目录</button><button type="button" data-mob="pick" class="pick" title="选片搜索">＋</button><button type="button" data-mob="liked"><span class="mi">♥</span>喜欢</button><a href="likes-zip"><span class="mi">◉</span>我的</a></nav>
<div id="pcarrows"><button type="button" id="pcup" title="上一条">⌃</button><button type="button" id="pcdown" title="下一条">⌄</button></div>
<div id="pcctrl"><button type="button" id="pcplay" title="播放/暂停">⏸</button><span class="t" id="pctime">0:00 / 0:00</span><span class="sp"></span><button type="button" id="pcmute" title="静音">🔊</button><button type="button" id="pcpanelbtn" title="详情">💬</button><button type="button" id="pcfull" title="全屏">⛶</button></div>
<aside id="pcpanel"><h3>详情</h3><div class="cap2" id="pcpanelbody"></div></aside>
<script>
(function(){var nav=document.getElementById("sidenav");if(!nav)return;
function sync(){var on=document.querySelector("#chanf button.on");var c=on?on.dataset.chan:"";
nav.querySelectorAll("[data-side-chan]").forEach(function(b){b.classList.toggle("on",b.dataset.sideChan===c);});}
nav.querySelectorAll("[data-side-chan]").forEach(function(b){b.addEventListener("click",function(){
var t=document.querySelector('#chanf button[data-chan="'+b.dataset.sideChan+'"]');if(t)t.click();setTimeout(sync,50);});});
document.getElementById("side-search").addEventListener("click",function(){document.getElementById("bsearch").click();});
document.getElementById("side-gear").addEventListener("click",function(){document.getElementById("gear").click();});
document.getElementById("chanf").addEventListener("click",function(){setTimeout(sync,50);});sync();})();
</script>

<script>
"use strict";
const $=id=>document.getElementById(id);
const feedEl=$("feed");
const recSess="s"+Date.now().toString(36)+Math.random().toString(36).slice(2,8);
let items=[],seed=Math.floor(Math.random()*1e9),offset=0,total=0,
    loading=false,done=false,endCardShown=false;
let cur=-1;
let muted=true;
try{const _m=localStorage.getItem("vidlibFeedMuted");if(_m!==null)muted=_m!=="0";}catch(e){}
function lsGet(k,d){try{const v=localStorage.getItem(k);return v===null?d:v;}catch(e){return d;}}
function lsSet(k,v){try{localStorage.setItem(k,v);}catch(e){}}
const blobs=new Map();let blobBytes=0;
let cnState=null;
function cnUsable(it){return !!(cnState&&cnState.ok&&it.cn_pack&&(cnState.packs||[]).indexOf(it.cn_pack)>=0);}
/* cn dual-address (2026-12-14): tx IPv6 + IPv4, probe both
   concurrently, faster ok wins and persists; play failure on the
   chosen address retries the other before cn counts as failed. */
function cnBases(){const b=(cnState&&cnState.bases&&cnState.bases.length)?cnState.bases.slice():[(cnState&&cnState.base)||"https://101.43.84.79/vidlib"];
  const pref=lsGet("vidlibCnBase","");
  if(pref&&b.indexOf(pref)>0){b.splice(b.indexOf(pref),1);b.unshift(pref);}
  return b;}
let cnProbeBusy=false;
async function probeCn(){
  if(cnProbeBusy||!cnState||!cnState.ok)return;cnProbeBusy=true;
  const bases=cnBases();
  const tries=bases.map(async b=>{
    const ctl=new AbortController();const k=setTimeout(()=>ctl.abort(),4000);
    const t0=performance.now();
    try{const r=await fetch(b+"/health",{cache:"no-store",signal:ctl.signal});
      if(!r.ok)throw new Error(r.status);
      return {b:b,ms:performance.now()-t0};}
    finally{clearTimeout(k);}});
  const settled=await Promise.allSettled(tries);
  const ok=settled.filter(x=>x.status==="fulfilled").map(x=>x.value)
    .sort((a,b)=>a.ms-b.ms);
  if(ok.length){cnState.base=ok[0].b;lsSet("vidlibCnBase",ok[0].b);}
  cnProbeBusy=false;}
/* Client-autonomous source decision (2026-12-13).
   Policy: foreign links first (cheap traffic) when fast enough;
   domestic direct is the anti-stall fallback only when the foreign
   source is predicted to stall or has failed. Scores are EWMA of
   measured first-byte time, throughput and failures, persisted. */
const SRC_PRIOR={cn:{ff:1200,mbps:4.5,fail:0,ok:0},
  shoc:{ff:3000,mbps:3.0,fail:0,ok:0},
  debi:{ff:3500,mbps:2.5,fail:0,ok:0}};
let srcScore=null;
try{srcScore=JSON.parse(localStorage.getItem("vidlibSrcScore")||"null");}catch(e){}
if(!srcScore||!srcScore.cn)srcScore=JSON.parse(JSON.stringify(SRC_PRIOR));
for(const k in SRC_PRIOR)if(!srcScore[k])srcScore[k]=JSON.parse(JSON.stringify(SRC_PRIOR[k]));
/* debi probe used to fail cross-origin and pile up ff penalty to ~9000,
   permanently excluding it; reset a never-succeeded debi score. */
if(srcScore.debi&&!srcScore.debi.ok&&srcScore.debi.ff>6000)srcScore.debi=JSON.parse(JSON.stringify(SRC_PRIOR.debi));
function saveScore(){try{localStorage.setItem("vidlibSrcScore",JSON.stringify(srcScore));}catch(e){}}
function noteSrc(src,ffMs,mbps,failed){
  const s=srcScore[src];if(!s)return;
  if(failed){s.fail=(s.fail||0)+1;s.ff=s.ff*0.7+9000*0.3;}
  else{s.ok=(s.ok||0)+1;
    if(ffMs>0)s.ff=s.ff*0.65+ffMs*0.35;
    if(mbps>0)s.mbps=s.mbps*0.65+mbps*0.35;
    s.fail=Math.max(0,(s.fail||0)-0.5);}
  s.at=Date.now();saveScore();}
function foreignOK(src){
  const s=srcScore[src];
  return s&&s.mbps>=2.2&&s.ff<=4500&&(s.fail||0)<2;}
/* Playback-bitrate bar (user ruling 2026-12-13): a foreign link
   only needs to roughly match the video's own bitrate; tx (cn)
   is the realtime anti-stall fallback, not the default. Ahead /
   prefetch items always go foreign first to save domestic traffic.
   shoc and debi compete on equal footing by measured score. */
function playMbps(it){
  return (it.size&&it.duration)?it.size*8/it.duration/1e6:1.0;}
function foreignEnough(src,it){
  const s=srcScore[src];
  return s&&s.mbps>=Math.max(0.8,playMbps(it)*1.15)
    &&s.ff<=6000&&(s.fail||0)<2;}
function foreignCands(it){
  const c=["shoc"];
  if(debiOK&&it.stream&&it.stream.indexOf("api/")==0)c.push("debi");
  return c.sort((a,b)=>(srcScore[b].mbps||0)-(srcScore[a].mbps||0));}
function bestForeign(it){
  const c=foreignCands(it);
  return c.find(x=>foreignEnough(x,it))||c[0];}
function decideSources(it,urgent){
  const avail=[];
  if(cnUsable(it))avail.push("cn");
  avail.push("shoc");
  if(debiOK&&it.stream&&it.stream.indexOf("api/")==0)avail.push("debi");
  const foreign=avail.filter(x=>x!=="cn")
    .sort((a,b)=>(srcScore[b].mbps||0)-(srcScore[a].mbps||0));
  let order,reason;
  if(!urgent){
    /* ahead/prefetch: foreign first, domestic only on failure.
       Exploration: a probed-ok debi with few real samples takes
       every other ahead fetch so it earns a measured score and
       real monitor samples instead of losing on prior alone. */
    order=foreign.concat(avail.indexOf("cn")>=0?["cn"]:[]);
    reason="ahead-foreign-first";
    if(debiOK&&foreign.indexOf("debi")>=0
        &&(srcScore.debi.ok||0)<20&&(probeSeq++%2===1)){
      order=["debi"].concat(foreign.filter(x=>x!=="debi"),
        avail.indexOf("cn")>=0?["cn"]:[]);
      reason="ahead-debi-explore";}
  }else if(foreign.some(x=>foreignEnough(x,it))){
    order=foreign.concat(avail.indexOf("cn")>=0?["cn"]:[]);
    reason="foreign-matches-bitrate";
  }else if(avail.indexOf("cn")>=0){
    order=["cn"].concat(foreign);reason="cn-anti-stall-fallback";
  }else{order=foreign;reason="foreign-only";}
  return {order:order,reason:reason};}
/* decision reporting, batched, idle-flushed */
const decisionQ=[];
let decisionTimer=null,lastChosen=null;
function reportDecision(it,chosen,reason,ffMs,mbps,err){
  if(lastChosen&&lastChosen!==chosen){
    decisionQ.push({type:"switch",source:chosen,from:lastChosen,
      to:chosen,reason:reason,item:String(it&&it.id||""),
      cooldown_sec:0,
      candidates:{cn:Math.round(srcScore.cn.ff)+"ms/"+srcScore.cn.mbps.toFixed(2)+"M",
        shoc:Math.round(srcScore.shoc.ff)+"ms/"+srcScore.shoc.mbps.toFixed(2)+"M",
        debi:Math.round(srcScore.debi.ff)+"ms/"+srcScore.debi.mbps.toFixed(2)+"M"},
      ts:Date.now()/1000});}
  lastChosen=chosen;
  decisionQ.push({type:"decision",source:chosen,chosen:chosen,
    reason:reason,item:String(it&&it.id||""),
    first_frame_ms:Math.round(ffMs||0),
    mbps:Math.round((mbps||0)*1000)/1000,error:err||"",
    score_cn:Math.round(srcScore.cn.ff),score_shoc:Math.round(srcScore.shoc.ff),score_debi:Math.round(srcScore.debi.ff),
    ts:Date.now()/1000});
  if(decisionQ.length>=10)flushDecisions(false);
  else{clearTimeout(decisionTimer);
    decisionTimer=setTimeout(()=>flushDecisions(false),8000);}}
function flushDecisions(beacon){
  if(!decisionQ.length)return;
  const batch=decisionQ.splice(0,50);
  const body=JSON.stringify({events:batch});
  if(beacon&&navigator.sendBeacon){
    if(navigator.sendBeacon("api/feed-monitor",
        new Blob([body],{type:"application/json"})))return;
    decisionQ.unshift.apply(decisionQ,batch);return;}
  fetch("api/feed-monitor",{method:"POST",keepalive:true,
    headers:{"Content-Type":"application/json"},body:body})
    .catch(()=>{});}
/* Active source probing (user ruling 2026-12-13): on feed open
   and every ~2 min the client concurrently probes shoc and debi
   with a 256KB Range read of a real stream item, measuring
   first-byte and throughput. Results feed the EWMA scores and are
   reported as probe events; a probed-ok debi joins prefetch
   competition (see decideSources exploration) so it produces
   real samples. Small reads, never blocks playback. */
let debiOK=false,probeAt=0,probeBusy=false,probeSeq=0;
function probeItem(){
  return items.find(it=>it.stream&&it.stream.indexOf("api/")===0
      &&it.stream.indexOf("zipplay")>=0)
    ||items.find(it=>it.stream&&it.stream.indexOf("api/")===0);}
function reportProbe(src,ok,ffMs,mbps,bytes,err){
  decisionQ.push({type:"probe",
    source:src==="debi"?"debi":"shoc-zip",
    reason:ok?"probe_ok":"probe_fail",
    first_frame_ms:Math.round(ffMs||0),
    mbps:Math.round((mbps||0)*1000)/1000,bytes:bytes||0,
    error:err||"",
    score_cn:Math.round(srcScore.cn.ff),
    score_shoc:Math.round(srcScore.shoc.ff),
    score_debi:Math.round(srcScore.debi.ff),
    ts:Date.now()/1000});
  clearTimeout(decisionTimer);
  decisionTimer=setTimeout(()=>flushDecisions(false),3000);}
async function probeOne(src,it){
  const base=(cnState&&cnState.debi_base)
    ||"https://debi.zin7.de/web/vidlib/";
  const bases=src==="debi"?[base,"https://debi4.zin7.de/web/vidlib/"]:[null];
  let lastErr="";
  for(const b of bases){
   const url=src==="debi"?b+it.stream:it.stream;
   const ctl=new AbortController();
   const killer=setTimeout(()=>ctl.abort(),20000);
   const t0=performance.now();let firstByte=0,got=0;
   try{
    const r=await fetch(url,{
      headers:src==="debi"?{}:{Range:"bytes=0-65535"},
      credentials:src==="debi"?"include":"same-origin",
      cache:"no-store",signal:ctl.signal});
    firstByte=performance.now()-t0;
    if(!r.ok)throw new Error(src+" "+r.status);
    const ct=r.headers.get("Content-Type")||"";
    if(ct.indexOf("text/html")>=0)throw new Error(src+" login-page");
    const reader=r.body&&r.body.getReader?r.body.getReader():null;
    if(reader){
      while(got<65536){
        const step=await reader.read();
        if(step.done)break;
        got+=step.value.length;}
      try{reader.cancel();}catch(e){}
    }else{got=(await r.blob()).size;}
    if(got<8192)throw new Error(src+" short "+got);
    const secs=Math.max(0.05,(performance.now()-t0)/1000);
    const mbps=got*8/secs/1e6;
    if(src==="debi"){debiOK=true;if(cnState)cnState.debi_base=b;}
    noteSrc(src,firstByte,mbps,false);
    reportProbe(src,true,firstByte,mbps,got,"");
    clearTimeout(killer);return;
   }catch(e){lastErr=String(e&&e.message||e).slice(0,40);
    if(got>=8192){const secs=Math.max(0.05,(performance.now()-t0)/1000);
      if(src==="debi")debiOK=true;
      noteSrc(src,firstByte,got*8/secs/1e6,false);
      reportProbe(src,true,firstByte,got*8/secs/1e6,got,"partial");
      clearTimeout(killer);return;}
   }finally{clearTimeout(killer);}}
  if(src==="debi")debiOK=false;
  noteSrc(src,0,0,true);
  reportProbe(src,false,0,0,0,lastErr);}
function probeSources(force){
  if(probeBusy||document.hidden)return;
  if(!force&&Date.now()-probeAt<110000)return;
  const it=probeItem();if(!it)return;
  probeAt=Date.now();probeBusy=true;
  (async()=>{await probeOne("debi",it);await probeOne("shoc",it);})()
    .finally(()=>{probeBusy=false;});}
setInterval(()=>probeSources(false),120000);
/* non-immediate scheduler: marks/seen/progress/cn-state/prefetch
   yield while the current video is buffering. */
const idleQ=[];
let idleTimer=null;
function playbackBusy(){
  const v=slideVideo(cur);
  if(!v||v.paused||v.ended)return false;
  if(v.readyState<3)return true;
  return bufferedAhead(v)<2.5;}
function scheduleIdle(fn,maxDelay){
  idleQ.push({fn:fn,deadline:Date.now()+(maxDelay||5000)});
  pumpIdle();}
function pumpIdle(){
  clearTimeout(idleTimer);
  const now=Date.now();
  while(idleQ.length&&(!playbackBusy()||idleQ[0].deadline<=now)){
    const job=idleQ.shift();
    try{job.fn();}catch(e){}}
  if(idleQ.length)idleTimer=setTimeout(pumpIdle,700);}
document.addEventListener("visibilitychange",()=>{
  if(document.hidden){
    while(idleQ.length){try{idleQ.shift().fn();}catch(e){}}
    flushDecisions(true);}});
function setCnBadge(sec,it){
  const b=sec?sec.querySelector(".cnbadge"):null;if(!b)return;
  if(it._cn==="direct"){b.textContent="● 国内";b.title="国内直连·720p";b.className="cnbadge show";}
  else if(it._cn==="fallback"||it._cn==="shoc"){b.textContent="● shoc";b.title="shoc 链接";b.className="cnbadge show fb";}
  else if(it._cn==="debi"){b.textContent="● debi";b.title="debi 链接";b.className="cnbadge show fb";}
  else if(cnUsable(it)){b.textContent="● 国内";b.title="国内缓存·720p";b.className="cnbadge show";}
  else{b.textContent="";b.className="cnbadge";}}
setInterval(()=>{scheduleIdle(async()=>{try{const d=await (await fetch("api/cn-state")).json();
  if(d&&d.cn){cnState=d.cn;probeCn();}probeSources(false);}catch(e){}},30000);},60000);
const inflight=new Map();
const BLOB_BUDGET=160*1024*1024;
const AHEAD=10;
const CACHE_NAME="vidlib-feed-v1";
let storeOK=("caches" in window);
function manifest(){try{return JSON.parse(localStorage.getItem("vidlibFeedCache")||"{}");}catch(e){return{};}}
function saveManifest(m){try{localStorage.setItem("vidlibFeedCache",JSON.stringify(m));}catch(e){}}
function regBlob(it,b){
  const u=URL.createObjectURL(b);
  if(!blobs.has(it.id))blobBytes+=it.size;
  blobs.set(it.id,u);
  const m=manifest();
  m[it.id]={size:it.size,at:Date.now(),stream:it.stream,origin:it._cn||(m[it.id]&&m[it.id].origin)||""};
  saveManifest(m);
  return u;}
async function fetchFromSource(it,src){
  const ctl=new AbortController();
  const ffBudget=Math.max(4000,Math.min(12000,srcScore[src].ff*3));
  const t0=performance.now();
  let firstByte=0,stallTimer=null;
  const armStall=()=>{clearTimeout(stallTimer);
    stallTimer=setTimeout(()=>ctl.abort(),9000);};
  const ffTimer=setTimeout(()=>{if(!firstByte)ctl.abort();},ffBudget);
  armStall();
  try{
    let r;
    if(src==="cn"){
      let cnErr=null;
      for(const cb of cnBases()){
        try{
          r=await fetch(cb+"/play",{method:"POST",signal:ctl.signal,
            headers:{"Content-Type":"application/json"},
            body:JSON.stringify({token:cnState.token,
              pack_key:it.cn_pack,member:it.cn_member})});
          if(r.ok){cnState.base=cb;lsSet("vidlibCnBase",cb);cnErr=null;break;}
          cnErr=new Error("cn "+r.status);r=null;
        }catch(e){cnErr=e;if(ctl.signal.aborted)throw e;}
      }
      if(!r)throw cnErr||new Error("cn unreachable");
    }else if(src==="debi"){
      const base=(cnState&&cnState.debi_base)||"https://debi.zin7.de/web/vidlib/";
      r=await fetch(base+it.stream,{credentials:"include",signal:ctl.signal});
    }else{
      r=await fetch(it.stream,{signal:ctl.signal});
    }
    firstByte=performance.now()-t0;clearTimeout(ffTimer);
    if(!r.ok)throw new Error(src+" "+r.status);
    const reader=r.body&&r.body.getReader?r.body.getReader():null;
    let blob;
    if(reader){
      const chunks=[];let got=0;
      while(true){
        const step=await reader.read();
        if(step.done)break;
        chunks.push(step.value);got+=step.value.length;armStall();}
      blob=new Blob(chunks,{type:r.headers.get("Content-Type")||"video/mp4"});
    }else{blob=await r.blob();}
    clearTimeout(stallTimer);
    const secs=Math.max(0.05,(performance.now()-t0)/1000);
    const mbps=blob.size*8/secs/1e6;
    noteSrc(src,firstByte,mbps,false);
    return {blob:blob,ff:firstByte,mbps:mbps};
  }catch(e){
    clearTimeout(ffTimer);clearTimeout(stallTimer);
    noteSrc(src,0,0,true);
    throw e;}}
function fetchShort(it,urgent){
  if(blobs.has(it.id))return Promise.resolve(blobs.get(it.id));
  if(inflight.has(it.id))return inflight.get(it.id);
  const p=(async()=>{
    if(storeOK){
      try{const c=await caches.open(CACHE_NAME);
        const hit=await c.match(it.stream);
        if(hit){const mo=(manifest()[it.id]||{}).origin;
          if(mo)it._cn=mo;
          return regBlob(it,await hit.blob());}
      }catch(e){storeOK=false;}}
    const dec=decideSources(it,urgent);
    let lastErr=null;
    for(const src of dec.order){
      try{
        const got=await fetchFromSource(it,src);
        it._cn=(src==="cn")?"direct":src;
        reportDecision(it,src,dec.reason,got.ff,got.mbps,"");
        const b=got.blob;
        if(storeOK){
          try{const c=await caches.open(CACHE_NAME);
            await c.put(it.stream,new Response(b.slice(0),{headers:{"Content-Type":b.type||"video/mp4"}}));
          }catch(e){}}
        return regBlob(it,b);
      }catch(e){
        lastErr=e;
        reportDecision(it,src,dec.reason+"-failed",0,0,String(e&&e.message||e).slice(0,40));
      }}
    throw lastErr||new Error("fetch failed");})();
  inflight.set(it.id,p);
  p.catch(()=>{}).finally(()=>inflight.delete(it.id));
  return p;}
const seenSent=new Set();
let progTimer=null,wakeLock=null,pendingSkip=-1,pendingAt=0;
let curSince=0,preloadTimer=null;
function fmtDur(s){s=Math.max(0,Math.round(s||0));const m=Math.floor(s/60);return m+":"+String(s%60).padStart(2,"0");}
function toast(t){const el=$("toast");el.textContent=t;el.style.display="block";setTimeout(()=>el.style.display="none",1800);}
let pillTimer=null;
function loadPill(){const el=$("loadpill");el.style.display="block";clearTimeout(pillTimer);pillTimer=setTimeout(()=>el.style.display="none",1200);}
function jpost(u,obj){
  const maxDelay=u.indexOf("progress")>=0?15000:5000;
  scheduleIdle(()=>{fetch(u,{method:"POST",keepalive:true,
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify(obj)}).catch(()=>{});},maxDelay);}
function syncMuteButtons(){
  const t=muted?"🔇":"🔊";
  document.querySelectorAll(".mutebtn .em").forEach(b=>{b.textContent=t;});}
function setMuted(m){
  muted=m;
  lsSet("vidlibFeedMuted",m?"1":"0");
  document.querySelectorAll("#feed video.fgvideo").forEach(x=>{x.muted=m;});
  syncMuteButtons();
  if(!m){const v=slideVideo(cur);if(v&&v.paused)v.play().catch(()=>{});}}
$("bdetail").onclick=()=>{
  if(cur>=0&&items[cur]){
    if(items[cur].source==="playnow"||items[cur].source==="vpsod"||items[cur].source==="fav"){toast("该来源没有详情页");return;}
    location.href="watch/"+items[cur].id;}};
$("bfull").onclick=()=>{
  const el=document.documentElement,v=slideVideo(cur);
  if(document.fullscreenElement)document.exitFullscreen();
  else if(el.requestFullscreen)el.requestFullscreen().catch(()=>{});
  else if(v&&v.webkitEnterFullscreen)v.webkitEnterFullscreen();};
$("gear").onclick=()=>{$("bar").classList.toggle("open");};
fetch("api/zip-default").then(r=>r.json()).then(d=>{if(d&&d.zip_path)$("zippath").value=d.zip_path;}).catch(()=>{});

$("ziprefresh").onclick=async()=>{try{await fetch("api/zip-batch/refresh",{method:"POST"});toast("正在抽样新一批 ZIP…");}catch(e){toast("刷新失败");}};
$("ziplist").onclick=async()=>{const box=$("ziplistbox");box.style.display="block";box.innerHTML="加载中…";try{const d=await (await fetch("api/zip-list")).json();let h="<button id=\"zipclose\">关闭</button><h3>当前批次（"+(d.batch.zips||[]).length+" 个 ZIP）</h3>";(d.items||[]).forEach(it=>{h+="<div style=\"padding:8px 0;border-bottom:1px solid #242a38\"><a href=\"#\" data-t=\""+it.title.replace(/"/g,"")+"\">"+it.title+"</a> · "+(it.seen?"已看":"未看")+(it.mark===1?" · ❤":it.mark===2?" · 不喜欢":"")+"</div>";});h+="<h3>归档 ZIP（按年）</h3>";Object.keys(d.years||{}).sort().forEach(y=>{h+="<div><b>"+y+"</b>："+d.years[y].map(z=>z.path.split("/").pop()+(z.cached?"（已缓存）":"")).join("、")+"</div>";});box.innerHTML=h;$("zipclose").onclick=()=>{box.style.display="none";};box.querySelectorAll("a[data-t]").forEach(a=>{a.onclick=e=>{e.preventDefault();box.style.display="none";$("srcf").value="vpsod";$("seenf").value="all";$("q").value=a.dataset.t;saveFilters();reset();};});}catch(e){box.innerHTML="加载失败";}};
$("zipsave").onclick=async()=>{const zp=$("zippath").value.trim();if(!zp){toast("先填 ZIP 路径");return;}try{const r=await fetch("api/zip-default",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({zip_path:zp})});const d=await r.json();if(d.ok){toast("默认 ZIP 已设 · "+d.videos+" 个视频");$("srcf").value="vpsod";saveFilters();reset();}else{toast(d.message||"设置失败");}}catch(e){toast("设置失败");}};
$("bsearch").onclick=()=>{
  const r=$("searchrow");r.classList.add("open");$("q").focus();};
$("qcancel").onclick=()=>{
  $("searchrow").classList.remove("open");
  if($("q").value){$("q").value="";clearSearch();}};
let pnRoute=lsGet("vidlibFeedRouteMode","vps");
if(pnRoute!=="vps"&&pnRoute!=="smart"&&pnRoute!=="direct")pnRoute="vps";
const PN_ROUTE_KEY="vidlibFeedRoute";
function pnLabels(){return {vps:"VPS 转发",smart:"智能",direct:"直连"};}
function pnCachedWinner(){
  try{const o=JSON.parse(localStorage.getItem(PN_ROUTE_KEY)||"null");
    if(o&&Date.now()-o.at<3600e3&&(o.winner==="vps"||o.winner==="direct"))return o.winner;}catch(e){}
  return null;}
function pnEffective(){
  if(pnRoute==="direct")return "direct";
  if(pnRoute==="smart"){const w=pnCachedWinner();if(w)return w;}
  return "vps";}
function pnStreamUrl(it){
  const bid=String(it.id).slice(3);
  if(pnEffective()==="direct")return "api/pndirect/"+bid;
  return "api/pnplay/"+bid;}
function refreshRouteSeg(){
  document.querySelectorAll("#routeseg button").forEach(b=>{
    b.classList.toggle("on",b.dataset.r===pnRoute);});}
document.querySelectorAll("#routeseg button").forEach(b=>{
  b.onclick=()=>{
    pnRoute=b.dataset.r;
    lsSet("vidlibFeedRouteMode",pnRoute);
    refreshRouteSeg();
    items.forEach((it,i)=>{if(it.source==="playnow"){const s=slideEl(i);if(s){s._state="idle";unload(i);}}});
    if(cur>=0){ensureLoaded(cur);preloadChain();}
    toast("线路："+pnLabels()[pnRoute]);};});
const HEART='<svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="1.8"><path d="M12 21s-7.5-4.7-9.5-9C1 8.5 3 5 6.5 5c2 0 3.5 1 4.5 2.5l1 1.2 1-1.2C14 6 15.5 5 17.5 5 21 5 23 8.5 21.5 12c-2 4.3-9.5 9-9.5 9z"/></svg>';
const SHARE='<svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="1.8"><path d="M4 12v7a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-7M12 3v13M7 8l5-5 5 5"/></svg>';
const PLAYICON='<svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>';
function slideEl(idx){return feedEl.children[idx]||null;}
function slideVideo(idx){const s=slideEl(idx);return s?s.querySelector("video.fgvideo"):null;}
function visibleOrder(){
  const out=[];
  Array.from(feedEl.children).forEach(s=>{
    if(s.style.display!=="none")out.push(+s.dataset.idx);});
  return out;}
function posOf(idx){return visibleOrder().indexOf(idx);}
function isEnd(idx){return idx===items.length&&endCardShown;}
function isBad(idx){const s=slideEl(idx);return !!(s&&s._state==="bad");}
function isReady(idx){
  if(isEnd(idx))return true;
  const s=slideEl(idx);if(!s)return false;
  const v=slideVideo(idx);
  if(s._state==="ready")return true;
  return !!(v&&v.readyState>=2&&v.videoWidth>0);}
function neighbor(from,dir){
  const order=visibleOrder();let p=order.indexOf(from);
  if(p<0)return -1;
  while(true){
    p+=dir;
    if(p<0||p>=order.length)return -1;
    const idx=order[p];
    if(isEnd(idx))return idx;
    if(!isBad(idx))return idx;}}
function render(dragY,animate){
  const order=visibleOrder();const cp=order.indexOf(cur);
  Array.from(feedEl.children).forEach(s=>{
    const idx=+s.dataset.idx;const p=order.indexOf(idx);
    if(p<0){s.classList.remove("on");return;}
    const d=p-cp;
    s.classList.toggle("on",Math.abs(d)<=1);
    s.style.transition=animate?"transform .32s cubic-bezier(.22,.61,.36,1)":"none";
    s.style.transform="translate3d(0,calc("+(d*100)+"% + "+(dragY||0)+"px),0)";});}
let navLockUntil=0;
function animateTo(target){
  navLockUntil=Date.now()+450;
  const old=cur;
  if(old>=0&&old!==target&&items[old]&&!items[old].seen&&!seenSent.has(items[old].id)){
    const os=slideEl(old);if(os)markSeen(os,items[old],true);}
  cur=target;pendingSkip=-1;
  render(0,true);
  activate(target);
  if(old>=0&&old!==target)deactivate(old);}
let lastManualAt=0;
function tryMove(dir,auto,force){
  if(cur<0)return;
  if(force){const t=neighbor(cur,dir);
    if(t<0){if(dir>0&&!done){loadMore();loadPill();}return;}
    animateTo(t);return;}
  if(!auto&&Date.now()<navLockUntil){render(0,true);return;}
  if(auto&&Date.now()-lastManualAt<600)return;
  if(!auto)lastManualAt=Date.now();
  const target=neighbor(cur,dir);
  if(target<0){render(0,true);if(dir>0&&!done){loadMore();loadPill();}return;}
  if(isEnd(target)||isReady(target)||dir<0){animateTo(target);return;}
  if(!auto&&pendingSkip===target&&Date.now()-pendingAt>2500){markBad(target);return;}
  preloadChain();
  render(0,true);
  pendingSkip=target;pendingAt=Date.now();if(!auto)loadPill();}
function fmtLikes(n){if(n>=10000){const w=(n/10000).toFixed(1);return (w.endsWith(".0")?w.slice(0,-2):w)+"万";}return String(n);}
function recRefreshQueue(){
  // Session correction: drop not-yet-shown queue so next page is
  // re-ranked with the fresh explicit signal.
  if(chanVal()==="orig"||cur<0)return;
  const keep=Math.min(items.length,cur+4);
  items=items.slice(0,keep);
  Array.from(feedEl.children).forEach(sec=>{
    if(+sec.dataset.idx>=keep)sec.remove();});
  offset=keep;done=false;
  setTimeout(loadMore,350);}
function toggleLike(it,likeBtn,dislikeBtn){
  const nm=it.mark===1?0:1;it.mark=nm;
  jpost("api/mark",{id:it.id,mark:nm,title:it.title,sess:recSess});recRefreshQueue();
  likeBtn.classList.toggle("liked",nm===1);
  if(nm===1)dislikeBtn.classList.remove("on");}
function toggleDislike(it,likeBtn,dislikeBtn,idx,sec){
  if(it.mark===2){
    it.mark=0;jpost("api/mark",{id:it.id,mark:0,title:it.title,sess:recSess});
    dislikeBtn.classList.remove("on");return;}
  it.mark=2;jpost("api/mark",{id:it.id,mark:2,title:it.title,sess:recSess});
  dislikeBtn.classList.add("on");
  likeBtn.classList.remove("liked");
  if(!it.seen)markSeen(sec,it,true);
  tryMove(1,true,true);recRefreshQueue();}
function markSeen(sec,it,ns){
  it.seen=ns;
  if(ns)seenSent.add(it.id);else seenSent.delete(it.id);
  jpost("api/seen",{id:it.id,seen:ns,title:it.title,sess:recSess});
  const fl=sec.querySelector(".seenflag");
  if(fl)fl.classList.toggle("show",ns);}
function buildSlide(it,idx){
  const sec=document.createElement("section");
  sec.className="slide";sec.dataset.idx=idx;sec._item=it;sec._state="idle";sec._lastProg=0;
  const bg=document.createElement("div");bg.className="bgimg";
  if(it.thumb)bg.style.backgroundImage='url("'+it.thumb+'")';
  sec.appendChild(bg);
  const v=document.createElement("video");
  v.className="fgvideo";v.preload="auto";v.playsInline=true;v.loop=true;v.muted=true;
  if(it.thumb)v.poster=it.thumb;
  sec.appendChild(v);
  const actions=document.createElement("div");actions.className="actions";
  const av=document.createElement("div");av.className="avatar";
  av.textContent=(it.source==="playnow"?"P":(it.title||"视").charAt(0)||"视");
  const plus=document.createElement("div");plus.className="plus";plus.textContent="+";
  av.appendChild(plus);actions.appendChild(av);
  const likeBtn=document.createElement("button");
  likeBtn.className="act like";likeBtn.innerHTML=HEART+"<span>"+(it.likes?fmtLikes(it.likes):"喜欢")+"</span>";
  if(it.mark===1)likeBtn.classList.add("liked");
  const dislikeBtn=document.createElement("button");
  dislikeBtn.className="act dislike";
  dislikeBtn.innerHTML='<span class="em">👎</span><span>不喜欢</span>';
  if(it.mark===2)dislikeBtn.classList.add("on");
  likeBtn.onclick=e=>{e.stopPropagation();toggleLike(it,likeBtn,dislikeBtn);};
  dislikeBtn.onclick=e=>{e.stopPropagation();toggleDislike(it,likeBtn,dislikeBtn,idx,sec);};
  actions.appendChild(likeBtn);actions.appendChild(dislikeBtn);
  const shareBtn=document.createElement("button");
  shareBtn.className="act";shareBtn.innerHTML=SHARE+"<span>分享</span>";
  shareBtn.onclick=e=>{e.stopPropagation();
    if(navigator.share){navigator.share({title:it.title,text:it.title}).catch(()=>{});}
    else toast("此浏览器不支持分享");};
  actions.appendChild(shareBtn);
  const muteBtn=document.createElement("button");
  muteBtn.className="act mutebtn";
  muteBtn.innerHTML='<span class="em">'+(muted?"🔇":"🔊")+'</span><span>声音</span>';
  muteBtn.onclick=e=>{e.stopPropagation();setMuted(!muted);};
  actions.appendChild(muteBtn);
  sec.appendChild(actions);
  const info=document.createElement("div");info.className="info";
  const srcName=it.author||(it.source==="playnow"?"playnow":(it.source==="vpsod"?"vpsod":(it.source||"视频库")));
  const user=document.createElement("div");user.className="user";
  if(it.author){const a=document.createElement("a");a.textContent="@"+srcName;a.href="https://www.douyin.com/jingxuan/search/"+encodeURIComponent(it.author);a.target="_blank";a.rel="noopener";a.style.color="inherit";a.style.textDecoration="none";a.onclick=e=>e.stopPropagation();user.appendChild(a);}else{user.textContent="@"+srcName;}
  const sflag=document.createElement("span");
  sflag.className="seenflag"+(it.seen?" show":"");sflag.textContent=" ✓";
  user.appendChild(sflag);
  const cnb=document.createElement("span");cnb.className="cnbadge";
  user.appendChild(cnb);
  const cap=document.createElement("div");cap.className="cap";
  if(it.search_query){const ta=document.createElement("a");ta.textContent=it.title;ta.href="https://www.douyin.com/jingxuan/search/"+encodeURIComponent(it.search_query);ta.target="_blank";ta.rel="noopener";ta.style.color="inherit";ta.style.textDecoration="none";ta.onclick=e=>e.stopPropagation();cap.appendChild(ta);}else{cap.textContent=it.title;}
  const music=document.createElement("div");music.className="music";
  music.innerHTML='<span class="disc">♪</span><span>原声 · '+srcName+'</span>';
  info.appendChild(user);info.appendChild(cap);info.appendChild(music);
  sec.appendChild(info);
  const prog=document.createElement("div");prog.className="progress";
  const track=document.createElement("div");track.className="track";
  const buf=document.createElement("div");buf.className="buf";
  const fill=document.createElement("div");fill.className="fill";
  const knob=document.createElement("div");knob.className="knob";
  prog.appendChild(track);prog.appendChild(buf);prog.appendChild(fill);prog.appendChild(knob);
  const tb=document.createElement("div");tb.className="timebubble";
  function updateProg(){
    if(v.duration>0){
      const r=v.currentTime/v.duration;
      fill.style.transform="scaleX("+r+")";knob.style.left=(r*100)+"%";
      try{if(v.buffered.length)
        buf.style.transform="scaleX("+(v.buffered.end(v.buffered.length-1)/v.duration)+")";}catch(e){}}}
  let dragging=false;
  function seekFromEvent(e){
    const r=prog.getBoundingClientRect();
    const ratio=Math.max(0,Math.min(1,(e.clientX-r.left)/r.width));
    if(v.duration>0){
      v.currentTime=ratio*v.duration;
      fill.style.transform="scaleX("+ratio+")";knob.style.left=(ratio*100)+"%";
      tb.textContent=fmtDur(ratio*v.duration)+" / "+fmtDur(v.duration);}
    return ratio;}
  function onDragMove(e){if(!dragging)return;e.preventDefault();seekFromEvent(e);}
  function onDragUp(e){
    if(!dragging)return;
    dragging=false;prog.classList.remove("dragging");tb.style.display="none";
    window.removeEventListener("pointermove",onDragMove);
    window.removeEventListener("pointerup",onDragUp);
    window.removeEventListener("pointercancel",onDragUp);
    if(v.duration>0)jpost("api/progress",{id:it.id,pos:v.currentTime,title:it.title});}
  prog.addEventListener("pointerdown",e=>{
    e.stopPropagation();e.preventDefault();
    if(!v.duration)return;
    dragging=true;prog.classList.add("dragging");tb.style.display="block";
    seekFromEvent(e);
    window.addEventListener("pointermove",onDragMove);
    window.addEventListener("pointerup",onDragUp);
    window.addEventListener("pointercancel",onDragUp);});
  sec.appendChild(prog);sec.appendChild(tb);
  const bigplay=document.createElement("div");bigplay.className="bigplay";
  bigplay.innerHTML=PLAYICON;sec.appendChild(bigplay);
  const spinner=document.createElement("div");spinner.className="spinner";sec.appendChild(spinner);
  const heartpop=document.createElement("div");heartpop.className="heartpop";
  heartpop.innerHTML='<svg viewBox="0 0 24 24"><path d="M12 21s-7.5-4.7-9.5-9C1 8.5 3 5 6.5 5c2 0 3.5 1 4.5 2.5l1 1.2 1-1.2C14 6 15.5 5 17.5 5 21 5 23 8.5 21.5 12c-2 4.3-9.5 9-9.5 9z"/></svg>';
  sec.appendChild(heartpop);
  setCnBadge(sec,it);
  sec._video=v;sec._bigplay=bigplay;sec._spinner=spinner;sec._heartpop=heartpop;
  sec._likeBtn=likeBtn;sec._dislikeBtn=dislikeBtn;
  v.addEventListener("timeupdate",()=>{
    updateProg();
    if(v.currentTime>=1&&!seenSent.has(it.id))markSeen(sec,it,true);});
  v.addEventListener("loadedmetadata",()=>{
    sec._lastProg=Date.now();
    if(v.videoHeight>v.videoWidth)v.classList.add("portrait");
    if(!it.duration&&v.duration>0)it.duration=v.duration;
    updateProg();});
  function markReady(){
    if(v.videoWidth===0&&v.readyState>=2){setTimeout(()=>{if(sec._state!=="bad"&&v.videoWidth===0&&v.readyState>=2)markBad(idx);},900);return;}
    sec._lastProg=Date.now();
    if(sec._state!=="bad")sec._state="ready";
    spinner.style.display="none";
    if(idx===pendingSkip&&cur!==idx){pendingSkip=-1;animateTo(idx);}}
  v.addEventListener("loadeddata",markReady);
  v.addEventListener("canplay",markReady);
  v.addEventListener("progress",()=>{sec._lastProg=Date.now();updateProg();if(idx===cur)preloadChain();});
  v.addEventListener("playing",()=>{
    markReady();bigplay.style.display="none";
    if(idx===cur)preloadChain();});
  v.addEventListener("pause",()=>{
    if(idx===cur&&sec._state==="ready")bigplay.style.display="flex";});
  v.addEventListener("play",()=>{
    if(idx!==cur){v.pause();return;}
    pauseOthers(idx);
    if(navigator.wakeLock&&!wakeLock)
      navigator.wakeLock.request("screen").then(w=>wakeLock=w).catch(()=>{});});
  v.addEventListener("ended",()=>{
    if(idx!==cur)return;
    if(!seenSent.has(it.id))markSeen(sec,it,true);
    tryMove(1,true);});
  v.addEventListener("waiting",()=>{
    if(idx===cur&&v.readyState<2)spinner.style.display="block";});
  v.addEventListener("error",()=>{
    if(!v.src)return;
    markBad(idx);});
  return sec;}
function markBad(idx){
  const sec=slideEl(idx);if(!sec||sec._state==="bad")return;
  sec._state="bad";
  if(sec._spinner)sec._spinner.style.display="none";
  const wasPending=pendingSkip===idx;
  if(wasPending)pendingSkip=-1;
  if(idx===cur){
    const t=neighbor(cur,1);
    if(t>=0){if(isReady(t)||isEnd(t))animateTo(t);else{ensureLoaded(t);pendingSkip=t;pendingAt=Date.now();}}
    else if(!done)loadMore();}
  else if(cur>=0){
    const t=neighbor(cur,1);
    if(t>=0){ensureLoaded(t);
      if(pendingSkip>=0||wasPending){if(isReady(t)||isEnd(t))animateTo(t);else{pendingSkip=t;pendingAt=Date.now();}}}}}
function srcKey(it){return String(it.id)+"|"+it.stream;}
function streamUrl(it){
  if(it.source==="playnow"){it.stream=pnStreamUrl(it);}
  return it.stream;}
function assignSrc(idx,url,isBlob){
  const it=items[idx],v=slideVideo(idx),sec=slideEl(idx);
  if(!v||!it)return;
  v.dataset.forId=srcKey(it);
  if(sec)sec._blobbed=!!isBlob;
  v.src=url;
  if(it.pos>5&&(!it.duration||it.pos<it.duration-10)){
    v.addEventListener("loadedmetadata",()=>{
      try{v.currentTime=it.pos;}catch(e){}},{once:true});}
  if(sec){sec._lastProg=Date.now();sec._loadStart=Date.now();}}
function ensureLoaded(idx){
  if(idx<0||idx>=items.length)return;
  const it=items[idx],v=slideVideo(idx),sec=slideEl(idx);
  if(!v||!sec||sec._state==="bad")return;
  const url=streamUrl(it);
  if(v.dataset.forId===srcKey(it)&&v.src){
    if(it.short&&blobs.has(it.id)&&!sec._blobbed){
      sec._state="loading";sec._lastProg=Date.now();sec._loadStart=Date.now();
      assignSrc(idx,blobs.get(it.id),true);
    }else if(v.readyState>=2)sec._state="ready";
    return;}
  sec._state="loading";sec._lastProg=Date.now();sec._loadStart=Date.now();
  if(idx===cur&&sec._spinner)sec._spinner.style.display="block";
  if(it.short&&blobs.has(it.id)){
    assignSrc(idx,blobs.get(it.id),true);
  }else{
    /* Foreign-first (shoc/debi equal competition): stream the best
       foreign link by Range for first frame. Ahead items never pull
       domestic traffic; the current item only falls back to tx when
       no foreign link matches the playback bitrate, and even then
       the foreign stream starts now while the cn blob swaps in. */
    const bf=bestForeign(it);
    const dbase=(cnState&&cnState.debi_base)||"https://debi.zin7.de/web/vidlib/";
    it._cn=bf;setCnBadge(sec,it);
    assignSrc(idx,bf==="debi"?dbase+it.stream:url);
    if(idx===cur)v.play().catch(()=>{});
    if(it.short&&!blobs.has(it.id)&&!inflight.has(it.id)){
      const urgent=idx===cur&&cnUsable(it)
        &&!foreignCands(it).some(x=>foreignEnough(x,it));
      const kick=()=>{fetchShort(it,urgent)
        .then(u=>onBlobReady(idx,u)).catch(()=>{});};
      if(urgent)kick();else scheduleIdle(kick,20000);}}
  clearTimeout(sec._watch);
  sec._watch=setTimeout(function check(){
    if(sec._state!=="loading")return;
    if(inflight.has(it.id)&&Date.now()-(sec._loadStart||0)<45000){
      sec._watch=setTimeout(check,1000);return;}
    if(v.readyState>=2){sec._state="ready";return;}
    if(v.readyState>=1&&v.videoWidth===0&&Date.now()-(sec._loadStart||0)>6000){markBad(idx);return;}
    if(v.error||v.networkState===3){markBad(idx);return;}
    if(Date.now()-(sec._lastProg||sec._loadStart||0)>(idx===cur?6000:12000)){markBad(idx);return;}
    if(Date.now()-(sec._loadStart||0)>(idx===cur?15000:25000)){markBad(idx);return;}
    sec._watch=setTimeout(check,1000);},1000);}
function unload(idx){
  const v=slideVideo(idx),sec=slideEl(idx);
  if(!v||!sec)return;
  if(sec._state==="bad")return;
  try{v.pause();}catch(e){}
  v.removeAttribute("src");delete v.dataset.forId;
  try{v.load();}catch(e){}
  sec._state="idle";
  if(sec._spinner)sec._spinner.style.display="none";}
function bufferedAhead(v){
  try{
    for(let i=0;i<v.buffered.length;i++){
      if(v.currentTime>=v.buffered.start(i)-0.5&&v.currentTime<=v.buffered.end(i))
        return v.buffered.end(i)-v.currentTime;}
  }catch(e){}
  return 0;}
function currentReadyForPreload(){
  const v=slideVideo(cur);if(!v)return true;
  if(v.readyState>=4)return true;
  if(v.readyState>=3&&bufferedAhead(v)>=2)return true;
  if(Date.now()-curSince>1200)return true;
  return false;}
function onBlobReady(idx,u){
  const it=items[idx],v=slideVideo(idx),sec=slideEl(idx);
  if(!it||!v||!sec||sec._state==="bad")return;
  if(idx===cur){
    if(v.src&&v.src.indexOf("blob:")===0)return;
    const t=v.currentTime||0;
    assignSrc(idx,u,true);
    if(t>0.5)v.addEventListener("loadedmetadata",()=>{try{v.currentTime=t;}catch(e){}},{once:true});
    v.play().catch(()=>{});
  }else{
    ensureLoaded(idx);
    if(idx===pendingSkip&&cur!==idx&&isReady(idx)){pendingSkip=-1;animateTo(idx);}
  }}
function pruneBlobs(order,cp){
  const keep=new Set();
  order.forEach((idx,p)=>{
    if(p>=cp-1&&p<=cp+AHEAD&&items[idx])keep.add(items[idx].id);});
  const m=manifest();
  for(const [id,u] of Array.from(blobs.entries())){
    if(keep.has(id))continue;
    try{URL.revokeObjectURL(u);}catch(e){}
    blobs.delete(id);
    blobBytes=Math.max(0,blobBytes-((m[id]&&m[id].size)||0));
  }}
function preloadChain(){
  clearTimeout(preloadTimer);
  const order=visibleOrder();const cp=order.indexOf(cur);
  order.forEach((idx,p)=>{
    if((p<cp-1||p>cp+AHEAD)&&!isEnd(idx))unload(idx);});
  pruneBlobs(order,cp);
  if(cur>=items.length-(AHEAD+1))loadMore();
  const n1=neighbor(cur,1);
  if(n1<0||isEnd(n1))return;
  ensureLoaded(n1);
  if(!isReady(n1)){preloadTimer=setTimeout(preloadChain,400);return;}
  let n=n1;
  for(let k=0;k<AHEAD;k++){
    n=neighbor(n,1);if(n<0||isEnd(n))break;
    const it=items[n];if(!it)continue;
    if(it.short&&!blobs.has(it.id)){
      if(playbackBusy()){preloadTimer=setTimeout(preloadChain,800);return;}
      if(inflight.has(it.id))return;
      if(blobBytes+it.size>BLOB_BUDGET)return;
      const idx=n;
      fetchShort(it).then(u=>{onBlobReady(idx,u);preloadChain();})
        .catch(()=>{preloadTimer=setTimeout(preloadChain,1500);});
      return;
    }
  }
  const cit=items[cur],cv=slideVideo(cur);
  if(cit&&cit.short&&!blobs.has(cit.id)&&cv&&cv.readyState<4&&!inflight.has(cit.id)&&!playbackBusy()){
    fetchShort(cit).then(u=>{onBlobReady(cur,u);preloadChain();})
      .catch(()=>{preloadTimer=setTimeout(preloadChain,1500);});
  }}
function pauseOthers(except){document.querySelectorAll("#feed video.fgvideo").forEach(v=>{const sec=v.closest(".slide");if(!sec||+sec.dataset.idx!==except){if(!v.paused)v.pause();}});}
function activate(idx){
  if(isEnd(idx)){
    Array.from(feedEl.children).forEach(s=>{const v=s.querySelector("video.fgvideo");if(v&&!v.paused)v.pause();});
    return;}
  const sec=slideEl(idx);if(!sec)return;
  const v=slideVideo(idx);if(!v)return;
  curSince=Date.now();
  pauseOthers(idx);
  ensureLoaded(idx);
  v.muted=muted;
  if(sec._bigplay)sec._bigplay.style.display="none";
  v.play().catch(()=>{});
  preloadChain();
  clearInterval(progTimer);
  progTimer=setInterval(()=>{const cv=slideVideo(cur);
    if(cv&&!cv.paused&&items[cur])jpost("api/progress",{id:items[cur].id,pos:cv.currentTime,title:items[cur].title});},10000);}
function deactivate(idx){
  const v=slideVideo(idx);if(!v)return;
  if(!v.paused){v.pause();
    if(items[idx])jpost("api/progress",{id:items[idx].id,pos:v.currentTime,title:items[idx].title});}}
let drag=null,lastTapAt=0,lastTapIdx=-1,tapTimer=null;
feedEl.addEventListener("pointerdown",e=>{
  if(Date.now()<navLockUntil)return;
  if(e.target.closest("a,button,input,select,.progress,#bar,#topbar,#searchrow"))return;
  drag={y0:e.clientY,y:e.clientY,t0:Date.now(),ly:e.clientY,lt:Date.now(),v:0,moved:false};
  feedEl.setPointerCapture(e.pointerId);});
feedEl.addEventListener("pointermove",e=>{
  if(!drag)return;
  const now=Date.now();
  drag.v=(e.clientY-drag.ly)/Math.max(1,now-drag.lt);
  drag.ly=e.clientY;drag.lt=now;drag.y=e.clientY;
  let dy=drag.y-drag.y0;
  const _vh=window.innerHeight||800;
  dy=Math.max(-_vh,Math.min(_vh,dy));
  if(Math.abs(dy)>8)drag.moved=true;
  const order=visibleOrder();const cp=order.indexOf(cur);
  if((cp<=0&&dy>0)||(cp>=order.length-1&&dy<0))dy*=0.35;
  render(dy,false);});
feedEl.addEventListener("pointerup",e=>{
  if(!drag)return;
  const dy=drag.y-drag.y0,vel=drag.v,moved=drag.moved;
  drag=null;
  if(!moved){
    render(0,true);
    const now=Date.now();
    if(now-lastTapAt<300&&lastTapIdx===cur){
      clearTimeout(tapTimer);lastTapAt=0;
      const sec=slideEl(cur);
      if(sec&&items[cur]){
        toggleLike(items[cur],sec._likeBtn,sec._dislikeBtn);
        sec._heartpop.classList.add("show");
        setTimeout(()=>sec._heartpop.classList.remove("show"),500);}
      return;}
    lastTapAt=now;lastTapIdx=cur;
    tapTimer=setTimeout(()=>{
      if(lastTapAt===now){
        const v=slideVideo(cur);if(!v)return;
        if(v.paused){v.play().catch(()=>{});}
        else v.pause();}},300);
    return;}
  if(dy<-70||vel<-0.45)tryMove(1,false);
  else if(dy>70||vel>0.45)tryMove(-1,false);
  else render(0,true);});
feedEl.addEventListener("pointercancel",()=>{drag=null;render(0,true);});
let wheelAcc=0,wheelAt=0,wheelLocked=false,wheelQuiet=null;
feedEl.addEventListener("wheel",e=>{
  e.preventDefault();
  if(wheelLocked){
    clearTimeout(wheelQuiet);
    wheelQuiet=setTimeout(()=>{wheelLocked=false;wheelAcc=0;},280);
    return;}
  const now=Date.now();
  if(now-wheelAt>600)wheelAcc=0;
  wheelAt=now;
  const unit=e.deltaMode===1?16:(e.deltaMode===2?(window.innerHeight||800):1);
  wheelAcc+=e.deltaY*unit;
  if(Math.abs(wheelAcc)>50){
    const d=wheelAcc>0?1:-1;wheelAcc=0;
    wheelLocked=true;
    clearTimeout(wheelQuiet);
    wheelQuiet=setTimeout(()=>{wheelLocked=false;},280);
    tryMove(d,false);}},{passive:false});
function addEndCard(){
  if(endCardShown)return;endCardShown=true;
  const sec=document.createElement("section");
  sec.className="slide endcard";sec.dataset.idx=items.length;sec._state="ready";
  const msg=document.createElement("div");
  msg.textContent=items.length?"— 刷完了 —":"没有符合条件的视频。";
  sec.appendChild(msg);
  if($("seenf").value==="unseen"){
    const b=document.createElement("button");
    b.textContent="看全部视频（随机）";
    b.onclick=()=>{$("seenf").value="all";saveFilters();reset();};
    sec.appendChild(b);}
  const b2=document.createElement("button");
  b2.textContent="再随机一轮";b2.onclick=()=>reset();
  sec.appendChild(b2);
  feedEl.appendChild(sec);}
async function loadMore(){
  if(loading||done)return;
  if(cur>=0&&items.length-cur>4&&playbackBusy()){
    setTimeout(loadMore,900);return;}
  loading=true;
  try{
    const qs=new URLSearchParams({mode:$("mode").value,
      seen:$("seenf").value,mark:$("markf").value,src:$("srcf").value,lib:$("libf").value,q:$("q").value.trim(),
      seed:seed,offset:offset,limit:12,channel:chanVal(),sess:recSess});
    const d=await (await fetch("api/feed?"+qs)).json();
    if(d.cn){cnState=d.cn;probeCn();}
    total=d.total;
    d.items.forEach(it=>{if(items.some(x=>x.id===it.id))return;items.push(it);
      const s=buildSlide(it,items.length-1);
      feedEl.appendChild(s);});
    offset+=d.items.length;
    if(items.length)probeSources(false);
    if(d.done)done=true;
    if(done)addEndCard();
    if(cur<0&&items.length){cur=0;render(0,false);activate(0);}
    else{render(0,false);
      if(cur>=0&&isBad(cur)){const t=neighbor(cur,1);
        if(t>=0){if(isReady(t)||isEnd(t))animateTo(t);else{ensureLoaded(t);pendingSkip=t;pendingAt=Date.now();}}}}
    applyClientSearch($("q").value.trim());
  }catch(e){toast("加载失败，检查网络");}
  loading=false;}
function reset(){
  items=[];offset=0;total=0;done=false;endCardShown=false;cur=-1;pendingSkip=-1;
  seed=Math.floor(Math.random()*1e9);seenSent.clear();
  pauseOthers(-1);
  feedEl.innerHTML="";
  loadMore();}
let serverQ="";
function applyClientSearch(needle){
  needle=(needle||"").trim().toLowerCase();
  let shown=0;
  Array.from(feedEl.children).forEach(sec=>{
    if(sec.classList.contains("endcard")){
      sec.style.display=needle?"none":"";return;}
    const it=items[+sec.dataset.idx];if(!it)return;
    const hay=(it.title+" "+(it.source||"")).toLowerCase();
    const hit=!needle||hay.indexOf(needle)>=0;
    sec.style.display=hit?"":"none";
    if(hit)shown++;});
  const order=visibleOrder();
  if(cur<0||order.indexOf(cur)<0){
    if(order.length){cur=order[0];render(0,false);activate(cur);}}
  else render(0,false);
  if(needle&&shown===0)toast("没有找到相关视频");}
let qTimer=null;
function runSearch(){serverQ=$("q").value.trim();reset();}
{const _qg=$("qgo");if(_qg)_qg.onclick=runSearch;}
$("q").addEventListener("input",()=>{
  const val=$("q").value.trim();
  clearTimeout(qTimer);
  if(!val){if(serverQ){serverQ="";reset();}else applyClientSearch("");return;}
  qTimer=setTimeout(runSearch,450);});
$("q").addEventListener("keydown",e=>{
  if(e.key==="Enter"){e.preventDefault();clearTimeout(qTimer);runSearch();}
  if(e.key==="Escape"){$("q").value="";clearSearch();}});
function clearSearch(){
  if(serverQ){serverQ="";reset();}
  else applyClientSearch("");}
function syncRandBtn(){
  const on=$("mode").value==="random";
  $("randtoggle").textContent=on?"随机顺序：开":"随机顺序：关";
  lsSet("vidlibFeedRandom",on?"1":"0");}
let curChan="guess_like";
function chanVal(){return curChan;}
function setChan(v){if(!["guess_like","guess_dislike","liked","orig"].includes(v))v="guess_like";curChan=v;document.querySelectorAll("#chanf button").forEach(b=>b.classList.toggle("on",b.dataset.chan===v));}
function saveFilters(){
  lsSet("vidlibFeedMode",$("mode").value);
  lsSet("vidlibFeedSeen",$("seenf").value);
  lsSet("vidlibFeedMark",$("markf").value);
  lsSet("vidlibFeedSrc",$("srcf").value);
  lsSet("vidlibFeedLib",$("libf").value);
  lsSet("vidlibFeedChan",chanVal());}
function restoreFilters(){
  const set=(id,key)=>{const v=lsGet(key,null);
    if(v!==null){const el=$(id);if(el)el.value=v;}};
  set("markf","vidlibFeedMark");
  if(lsGet("vidlibFeedChanV3",null)===null){lsSet("vidlibFeedChanV3","1");lsSet("vidlibFeedChan","guess_like");}
  setChan(lsGet("vidlibFeedChan","guess_like"));
  set("libf","vidlibFeedLib");
  $("mode").value=lsGet("vidlibFeedRandom","1")==="0"?"new":"random";
  syncRandBtn();}
$("go").onclick=()=>{saveFilters();reset();};
$("mode").onchange=()=>{syncRandBtn();saveFilters();reset();};
$("randtoggle").onclick=()=>{$("mode").value=$("mode").value==="random"?"new":"random";syncRandBtn();saveFilters();reset();};
$("seenf").onchange=()=>{saveFilters();reset();};
$("markf").onchange=()=>{saveFilters();reset();};
$("srcf").onchange=()=>{saveFilters();reset();};
$("chanf").onclick=e=>{const b=e.target.closest("button[data-chan]");if(!b||b.dataset.chan===curChan)return;setChan(b.dataset.chan);saveFilters();reset();};
$("libf").onchange=()=>{saveFilters();reset();};
document.addEventListener("keydown",e=>{
  if(e.repeat)return;
  if(e.ctrlKey||e.metaKey||e.altKey)return;
  const ae=document.activeElement;
  if(ae&&/INPUT|TEXTAREA|SELECT/.test(ae.tagName))return;
  const k=e.key;
  if(k==="ArrowDown"){e.preventDefault();tryMove(1,false);return;}
  if(k==="ArrowUp"){e.preventDefault();tryMove(-1,false);return;}
  const lk=k.toLowerCase();
  if(lk!=="z"&&lk!=="x")return;
  const sec=slideEl(cur);if(!sec)return;
  if(lk==="z"){const b=sec.querySelector(".act.like");if(b)b.click();}
  else{const b=sec.querySelector(".act.dislike");if(b)b.click();}});
document.addEventListener("visibilitychange",()=>{
  if(document.hidden)pauseOthers(-1);});
restoreFilters();
refreshRouteSeg();
syncMuteButtons();
loadMore();
</script>
<script>
(function(){
function curVideo(){var sl=document.querySelector(".slide.on");return sl?sl.querySelector("video"):null;}
function chanClick(c){var t=document.querySelector('#chanf button[data-chan="'+c+'"]');if(t)t.click();}
var mob=document.getElementById("mobnav");
if(mob){mob.addEventListener("click",function(e){var b=e.target.closest("[data-mob]");if(!b)return;
var k=b.dataset.mob;
if(k==="home")chanClick("guess_like");
else if(k==="liked")chanClick("liked");
else if(k==="dir")document.getElementById("gear").click();
else if(k==="pick")document.getElementById("bsearch").click();});}
function syncMob(){if(!mob)return;var on=document.querySelector("#chanf button.on");var c=on?on.dataset.chan:"";
mob.querySelectorAll("[data-mob]").forEach(function(b){b.classList.toggle("on",(b.dataset.mob==="home"&&c==="guess_like")||(b.dataset.mob==="liked"&&c==="liked"));});}
setInterval(syncMob,600);syncMob();
function key(k){if(document.activeElement&&document.activeElement.blur)document.activeElement.blur();
document.dispatchEvent(new KeyboardEvent("keydown",{key:k,bubbles:true}));}
var up=document.getElementById("pcup"),dn=document.getElementById("pcdown");
if(up)up.onclick=function(){key("ArrowUp");};
if(dn)dn.onclick=function(){key("ArrowDown");};
var pp=document.getElementById("pcplay");
if(pp)pp.onclick=function(){var v=curVideo();if(!v)return;if(v.paused)v.play();else v.pause();};
var pm=document.getElementById("pcmute");
if(pm)pm.onclick=function(){var sl=document.querySelector(".slide.on");var b=sl?sl.querySelector(".mutebtn"):null;if(b)b.click();};
var pf=document.getElementById("pcfull");
if(pf)pf.onclick=function(){document.getElementById("bfull").click();};
var panel=document.getElementById("pcpanel"),pb=document.getElementById("pcpanelbtn");
if(pb)pb.onclick=function(){panel.classList.toggle("open");};
function fmt(t){if(!isFinite(t)||t<0)t=0;var m=Math.floor(t/60),x=Math.floor(t%60);return m+":"+(x<10?"0":"")+x;}
setInterval(function(){var v=curVideo();if(!v)return;
if(pp)pp.textContent=v.paused?"▶":"⏸";
var te=document.getElementById("pctime");if(te)te.textContent=fmt(v.currentTime)+" / "+fmt(v.duration);
if(pm)pm.textContent=v.muted?"🔇":"🔊";
if(panel&&panel.classList.contains("open")){var sl=document.querySelector(".slide.on");
var info=sl?sl.querySelector(".info"):null;
document.getElementById("pcpanelbody").textContent=info?info.innerText:"";}},500);
})();
</script>
</body></html>
"""


def page_feed(base_href=""):
    base_tag = ('<base href="%s">' % _esc(base_href)) \
        if base_href else ""
    body = FEED_PAGE.replace("__BASE_TAG__", base_tag) \
        .replace("__LIB_OPTIONS__", _lib_options_html()).encode("utf-8")
    if _feedmon is not None:
        body = _feedmon.inject(body)
    return body


_ENTRY_COLS = (
    "SELECT e.id AS id, e.hash AS hash, e.title AS title, "
    "e.folder AS folder, e.tags AS tags, e.source AS source, "
    "e.play_pos AS play_pos, e.play_count AS play_count, "
    "e.seen_at AS seen_at, e.mark AS mark, e.mark_at AS mark_at, "
    "e.created_at AS created_at, e.library_id AS library_id, "
    "f.kind AS kind, f.category AS category, "
    "f.artist AS artist, f.album AS album, "
    "f.bit_rate AS bit_rate, "
    "f.ext AS ext, f.size AS size, "
    "f.duration AS duration, f.width AS width, f.height AS height, "
    "f.status AS status, f.gpath AS gpath, f.error AS error "
    "FROM entries e JOIN files f ON f.hash = e.hash ")


def _safe_lib(value):
    try:
        return int(value)
    except Exception:
        return None


def _validate_lib_name(name, exclude_id=None):
    if not name or len(name) > 30:
        return "库名长度需在 1-30 字。"
    if "/" in name or "\\" in name:
        return "库名不能含斜杠。"
    if _MONTH_RE.fullmatch(name):
        return "库名不能是日期形（YYYY-MM）。"
    for l in _libraries("video"):
        if l["name"] == name and l["id"] != exclude_id:
            return "已有同名库。"
    return ""


def _lib_options_html():
    parts = []
    for l in _libraries("video"):
        parts.append('<option value="%d"%s>%s%s</option>' % (
            l["id"], " selected" if l["is_default"] else "",
            _esc(l["name"]), "（默认）" if l["is_default"] else ""))
    return "".join(parts)


def page_hub(params, base_href=""):
    with _db() as conn:
        counts = {}
        for r in conn.execute(
                "SELECT f.kind AS kind, COUNT(*) AS c FROM entries e "
                "JOIN files f ON f.hash = e.hash GROUP BY f.kind"):
            counts[r["kind"] or "video"] = r["c"]
        music_recent = conn.execute(
            _ENTRY_COLS + " WHERE f.kind = 'music' "
            "ORDER BY e.id DESC LIMIT 1").fetchone()
        vlibs = conn.execute(
            "SELECT l.*, (SELECT COUNT(*) FROM entries e "
            "WHERE e.library_id = l.id) AS n FROM libraries l "
            "WHERE l.kind = 'video' ORDER BY l.is_default DESC, l.id"
        ).fetchall()
    libbits = "、".join(
        "%s（%d）" % (_esc(l["name"]), l["n"]) for l in vlibs) or "默认库"
    _mb = _musbatch() or {}
    music_local_n = len(_mb.get("items") or [])
    music_suffix = ""
    if _mb.get("zip"):
        music_suffix = " · 本地包 %s" % _esc(
            _mb["zip"].rsplit("/", 1)[-1])
    cards = (
        '<a class="card" href="wall?kind=video">'
        '<span class="t">🎬 视频</span>'
        '<div class="m">%d 条 · 主题库：%s</div></a>'
        '<a class="card" href="feed">'
        '<span class="t">▶ 刷视频</span>'
        '<div class="m">默认只刷默认库，页面里可切库</div></a>'
        '<a class="card" href="images">'
        '<span class="t">🖼 图片</span>'
        '<div class="m">%d 张 · 网格浏览 + 灯箱</div></a>'
        '<a class="card" href="novels">'
        '<span class="t">📖 小说</span>'
        '<div class="m">%d 本 · txt，带章节与阅读进度</div></a>'
        '<a class="card" href="files">'
        '<span class="t">📦 文件</span>'
        '<div class="m">%d 个 · 按类别规则归档</div></a>'
        '<a class="card" href="music">'
        '<span class="t">🎵 音乐</span>'
        '<div class="m">%d 首%s</div></a>'
        '<a class="card" href="upload">'
        '<span class="t">⬆ 上传</span>'
        '<div class="m">视频 / 图片 / 音乐 / txt 小说 / 任意文件</div></a>'
        '<a class="card" href="admin">'
        '<span class="t">⚙ 管理</span>'
        '<div class="m">主题库、文件类别、DAV、补传、清理</div></a>'
    ) % (counts.get("video", 0), libbits, counts.get("image", 0),
         counts.get("novel", 0), counts.get("file", 0),
         music_local_n, music_suffix)
    body = ('<div class="topbar"><h1>资源库</h1></div>'
            '<div class="grid">' + cards + "</div>")
    return _page("资源库", body, base_href=base_href)



def _vn_wrap(body, base_href):
    vn = base_href + "images/viewnow/"
    vn_json = json.dumps(vn)
    html = (
        '<div style="display:flex;gap:8px;margin-bottom:12px">'
        '<button type="button" id="tabvn" class="btn">收藏美图</button>'
        '<button type="button" id="tabown" class="btn ghost">资源库图片</button>'
        '<a class="btn ghost" href="images/batch">随机批次</a>'
        '<a class="btn ghost" href="images/od">OD 图片包</a></div>'
        '<div id="vnsec">'
        '<div id="vnfolders" style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px"></div>'
        '<div id="vncount" style="margin-bottom:10px;font-size:13px"></div>'
        '<div class="grid" id="vngrid"></div>'
        '<div id="vnempty" class="muted" style="display:none">暂无图片。</div>'
        '</div>'
        '<div id="vnLb" style="display:none;position:fixed;inset:0;'
        'background:rgba(5,6,10,.95);z-index:70;flex-direction:column;'
        'align-items:center;justify-content:center;padding:14px">'
        '<img id="vnLbImg" style="max-width:96vw;max-height:80vh;'
        'object-fit:contain;border-radius:10px">'
        '<div style="margin-top:12px;display:flex;gap:8px;align-items:center;'
        'flex-wrap:wrap;justify-content:center">'
        '<button type="button" id="vnPrev">← 上一张</button>'
        '<span id="vnCap" style="color:#c8cfdd;font-size:13px"></span>'
        '<button type="button" id="vnFav">收藏</button>'
        '<button type="button" id="vnFull">原图</button>'
        '<button type="button" id="vnNext">下一张 →</button>'
        '<button type="button" class="ghost" id="vnClose">关闭</button>'
        '</div></div>'
    )
    js = (
        '<script>const VN=' + vn_json + ';'
        'let vnItems=[],vnIdx=0,vnFolder="";'
        'const vnGrid=document.getElementById("vngrid");'
        'const vnLb=document.getElementById("vnLb");'
        'const vnImg=document.getElementById("vnLbImg");'
        'function vnPost(p,b){fetch(VN+p,{method:"POST",'
        'headers:{"Content-Type":"application/json"},'
        'body:JSON.stringify(b)}).catch(function(){});}'
        'async function vnLoad(){'
        'try{const st=await (await fetch(VN+"api/stats")).json();'
        'const fc=document.getElementById("vnfolders");'
        'let h=\'<button type="button" class="btn" data-f="">全部 \'+(st.total||0)+\'</button>\';'
        '(st.folders||[]).forEach(function(f){'
        'h+=\'<button type="button" class="btn ghost" data-f="\'+f.folder+\'">\'+f.folder+\' \'+f.count+\'</button>\';});'
        'fc.innerHTML=h;'
        'fc.querySelectorAll("button").forEach(function(b){'
        'b.onclick=function(){vnFolder=b.dataset.f;vnFetch();};});'
        '}catch(e){}'
        'vnFetch();}'
        'async function vnFetch(){'
        'const u=VN+"api/images?limit=120"+(vnFolder?("&folder="+encodeURIComponent(vnFolder)):"");'
        'const d=await (await fetch(u)).json();'
        'vnItems=d.items||[];'
        'document.getElementById("vncount").textContent="共 "+(d.total||0)+" 张";'
        'document.getElementById("vnempty").style.display=vnItems.length?"none":"block";'
        'vnGrid.innerHTML=vnItems.map(function(it,i){'
        'return \'<div class="card" data-i="\'+i+\'" style="cursor:pointer"><img class="thumb" loading="lazy" src="\'+VN+\'thumb/\'+it.id+\'" alt=""><span class="t">\'+(it.filename||\'\')+(it.is_fav?\' ★\':\'\')+\'</span></div>\';}).join("");'


        'vnGrid.querySelectorAll(".card").forEach(function(el){'
        'el.onclick=function(){vnOpen(parseInt(el.dataset.i,10));};});}'
        'function vnShow(){const it=vnItems[vnIdx];if(!it)return;'
        'vnImg.src=VN+"thumb/"+it.id;'
        'const pre=new Image();pre.onload=function(){vnImg.src=pre.src;};'
        'pre.src=VN+"preview/"+it.id;'
        'document.getElementById("vnCap").textContent="（"+(vnIdx+1)+" / "+vnItems.length+"）"+(it.filename||"");'
        'document.getElementById("vnFav").textContent=it.is_fav?"取消收藏":"收藏";'
        'vnPost("api/seen",{ids:[it.id]});}'
        'function vnOpen(i){vnIdx=i;vnLb.style.display="flex";vnShow();}'
        'function vnStep(d){if(!vnItems.length)return;'
        'vnIdx=(vnIdx+d+vnItems.length)%vnItems.length;vnShow();}'
        'document.getElementById("vnPrev").onclick=function(){vnStep(-1);};'
        'document.getElementById("vnNext").onclick=function(){vnStep(1);};'
        'document.getElementById("vnClose").onclick=function(){vnLb.style.display="none";};'
        'document.getElementById("vnFull").onclick=function(){'
        'const it=vnItems[vnIdx];if(it)vnImg.src=VN+"img/"+it.id;};'
        'document.getElementById("vnFav").onclick=function(){'
        'const it=vnItems[vnIdx];if(!it)return;'
        'it.is_fav=!it.is_fav;vnPost("api/fav",{ids:[it.id]});'
        'document.getElementById("vnFav").textContent=it.is_fav?"取消收藏":"收藏";};'
        'vnLb.addEventListener("click",function(ev){'
        'if(ev.target===vnLb)vnLb.style.display="none";});'
        'document.addEventListener("keydown",function(ev){'
        'if(vnLb.style.display!=="flex")return;'
        'if(ev.key==="ArrowLeft")vnStep(-1);'
        'if(ev.key==="ArrowRight")vnStep(1);'
        'if(ev.key==="Escape")vnLb.style.display="none";});'
        'document.getElementById("tabvn").onclick=function(){'
        'document.getElementById("vnsec").style.display="block";'
        'document.getElementById("ownsec").style.display="none";'
        'this.classList.remove("ghost");'
        'document.getElementById("tabown").classList.add("ghost");};'
        'document.getElementById("tabown").onclick=function(){'
        'document.getElementById("vnsec").style.display="none";'
        'document.getElementById("ownsec").style.display="block";'
        'this.classList.remove("ghost");'
        'document.getElementById("tabvn").classList.add("ghost");};'
        'vnLoad();'
        '</script>'
    )
    return html + '<div id="ownsec" style="display:none">' + body + '</div>' + js



_VN_FRONT_CACHE = {"t": 0.0, "html": None}


def _viewnow_frontend(base_href):
    """Serve viewnow's tuned frontend as the resource-library image page.

    Fetches viewnow's page.html from the local backend, rewrites its API
    base to the vidlib proxy path, and injects links back to the library.
    Returns bytes, or None when the backend is unreachable.
    """
    import time as _time
    import urllib.request as _ur
    now = _time.time()
    if _VN_FRONT_CACHE["html"] is not None and now - _VN_FRONT_CACHE["t"] < 60:
        html = _VN_FRONT_CACHE["html"]
    else:
        try:
            with _ur.urlopen("http://127.0.0.1:19662/", timeout=5) as r:
                html = r.read().decode("utf-8")
        except Exception:
            return None
        _VN_FRONT_CACHE["html"] = html
        _VN_FRONT_CACHE["t"] = now
    base = base_href + "images/viewnow/"
    html = html.replace(
        'var BASE = location.pathname.replace(/\/+$/, "") + "/";',
        "var BASE = " + json.dumps(base) + ";")
    nav = (
        '<div style="position:fixed;left:10px;bottom:10px;z-index:999;'
        'display:flex;gap:6px">'
        '<a href="' + base_href + '" style="background:#26262b;color:#eee;'
        'padding:6px 12px;border-radius:999px;font-size:13px;'
        'text-decoration:none;border:1px solid #3a3a40">\u2190 \u8d44\u6e90\u5e93</a>'
        '<a href="' + base_href + 'images/library" style="background:#26262b;'
        'color:#eee;padding:6px 12px;border-radius:999px;font-size:13px;'
        'text-decoration:none;border:1px solid #3a3a40">\u8d44\u6e90\u5e93\u56fe\u7247</a>'
        '<a href="' + base_href + 'images/batch" style="background:#26262b;'
        'color:#eee;padding:6px 12px;border-radius:999px;font-size:13px;'
        'text-decoration:none;border:1px solid #3a3a40">\u968f\u673a\u6279\u6b21</a></div>')
    if "</body>" in html:
        html = html.replace("</body>", nav + "</body>", 1)
    return html.encode("utf-8")


def page_images(params, base_href=""):
    try:
        page = max(1, int(params.get("page") or "1"))
    except Exception:
        page = 1
    q = (params.get("q") or "").strip()
    per = 60
    with _db() as conn:
        where = ["f.kind = 'image'"]
        args = []
        if q:
            where.append("(e.title LIKE ? OR e.tags LIKE ?)")
            like = "%" + q + "%"
            args += [like, like]
        total = conn.execute(
            "SELECT COUNT(*) FROM entries e JOIN files f "
            "ON f.hash = e.hash WHERE " + " AND ".join(where),
            args).fetchone()[0]
        rows = conn.execute(
            _ENTRY_COLS + " WHERE " + " AND ".join(where)
            + " ORDER BY e.id DESC LIMIT ? OFFSET ?",
            args + [per, (page - 1) * per]).fetchall()
    items = []
    cards = []
    for i, r in enumerate(rows):
        items.append({"i": i, "id": r["id"], "t": r["title"],
                      "f": "file/" + r["hash"]})
        cards.append(
            '<div class="card lbopen" data-i="%d" style="cursor:pointer">'
            '<img class="thumb" loading="lazy" src="%s" alt="">'
            '<span class="t">%s</span>'
            '<div class="m">%s · %s · <a href="watch/%d">详情</a></div></div>'
            % (i, _esc(base_href + "thumb/" + r["hash"]),
               _esc(r["title"]), r["folder"],
               _fmt_size(r["size"] or 0), r["id"]))
    pages = max(1, (total + per - 1) // per)
    pager = ""
    if pages > 1:
        bits = []
        for n in range(1, pages + 1):
            bits.append("<strong>%d</strong>" % n if n == page else
                        '<a href="?page=%d">%d</a>' % (n, n))
        pager = ('<div style="display:flex;gap:8px;justify-content:center;'
                 'margin:16px 0;font-size:14px">' + " ".join(bits) + "</div>")
    lb = (
        '<div id="lb" style="display:none;position:fixed;inset:0;'
        'background:rgba(5,6,10,.95);z-index:60;flex-direction:column;'
        'align-items:center;justify-content:center;padding:14px">'
        '<img id="lbimg" style="max-width:96vw;max-height:82vh;'
        'object-fit:contain;border-radius:10px">'
        '<div style="margin-top:12px;display:flex;gap:8px;'
        'align-items:center;flex-wrap:wrap;justify-content:center">'
        '<button type="button" id="lbprev">← 上一张</button>'
        '<span id="lbcap" style="color:#c8cfdd;font-size:13px"></span>'
        '<a class="btn" id="lbfull" target="_blank" rel="noopener">原图</a>'
        '<a class="btn ghost" id="lbwatch">详情</a>'
        '<button type="button" id="lbnext">下一张 →</button>'
        '<button type="button" class="ghost" id="lbclose">关闭</button>'
        '</div></div>')
    js = ('<script>const LB=' + json.dumps(items, ensure_ascii=False)
          + ';let lbi=0;const lb=document.getElementById("lb");'
          'function showLb(){const it=LB[lbi];if(!it)return;'
          'document.getElementById("lbimg").src=it.f;'
          'document.getElementById("lbcap").textContent='
          '"（"+(lbi+1)+" / "+LB.length+"）"+it.t;'
          'document.getElementById("lbfull").href=it.f;'
          'document.getElementById("lbwatch").href="watch/"+it.id;}'
          'function openLb(i){lbi=i;lb.style.display="flex";showLb();}'
          'document.querySelectorAll(".lbopen").forEach(function(el){'
          'el.addEventListener("click",function(ev){'
          'if(ev.target.tagName==="A")return;'
          'openLb(parseInt(el.dataset.i,10));});});'
          'function stepLb(d){if(!LB.length)return;'
          'lbi=(lbi+d+LB.length)%LB.length;showLb();}'
          'document.getElementById("lbprev").onclick=function(){stepLb(-1);};'
          'document.getElementById("lbnext").onclick=function(){stepLb(1);};'
          'document.getElementById("lbclose").onclick=function(){'
          'lb.style.display="none";};'
          'lb.addEventListener("click",function(ev){'
          'if(ev.target===lb)lb.style.display="none";});'
          'document.addEventListener("keydown",function(ev){'
          'if(lb.style.display!=="flex")return;'
          'if(ev.key==="ArrowLeft")stepLb(-1);'
          'if(ev.key==="ArrowRight")stepLb(1);'
          'if(ev.key==="Escape")lb.style.display="none";});'
          '</script>')
    body = (
        '<div class="topbar"><h1>图片</h1>'
        '<form class="search" method="get">'
        '<input type="search" name="q" value="%s" placeholder="搜索标题/标签">'
        '</form>'
        '<a class="btn ghost" href="./">← 资源库</a>'
        '<a class="btn ghost" href="upload">上传</a>'
        '<a class="btn" href="%simages">收藏美图</a></div>'
        '<div style="margin-bottom:12px;font-size:13px">共 %d 张</div>'
        '<div class="grid">%s</div>%s%s%s'
        % (_esc(q), base_href, total, "".join(cards) or
           '<div class="muted">暂无图片。</div>', pager, lb, js))
    return _page("资源库图片", body, base_href)


_MUSIC_PER_PAGE = 30

_MUSIC_CSS = (
    "<style>"
    ".muwrap{padding-bottom:124px}"
    ".mulist{display:flex;flex-direction:column;gap:8px}"
    ".murow{display:flex;gap:11px;align-items:center;background:#171c27;"
    "border:1px solid #242c3f;border-radius:11px;padding:9px 12px}"
    ".murow.playing{border-color:#2f6fd0}"
    ".mucover{width:46px;height:46px;border-radius:8px;object-fit:cover;"
    "background:#232a3a;flex:none}"
    ".mumain{flex:1;min-width:0}"
    ".mut{display:block;font-size:15px;color:#e8ebf1;white-space:nowrap;"
    "overflow:hidden;text-overflow:ellipsis}"
    ".mum{display:block;font-size:12.5px;color:#8b94a7;margin-top:2px;"
    "white-space:nowrap;overflow:hidden;text-overflow:ellipsis}"
    ".mubtn.on{color:#ff5d7a;border-color:#ff5d7a}"
    "#mubar{position:fixed;left:0;right:0;bottom:0;z-index:55;"
    "background:rgba(13,16,24,.97);border-top:1px solid #2a3350;"
    "padding:10px 14px}"
    "#munow{font-size:13.5px;color:#e8ebf1;white-space:nowrap;"
    "overflow:hidden;text-overflow:ellipsis;max-width:880px;"
    "margin:0 auto 7px}"
    "#museek{display:block;width:100%;max-width:880px;margin:0 auto}"
    ".murow2{display:flex;gap:8px;align-items:center;max-width:880px;"
    "margin:7px auto 0}"
    ".mutime{font-size:12px;color:#8b94a7;margin-left:auto}"
    "</style>")

_MUSIC_JS = r"""
function muShuffle(a){for(let i=a.length-1;i>0;i--){
const j=Math.floor(Math.random()*(i+1));const t=a[i];a[i]=a[j];a[j]=t;}
return a;}
function muBuildQueue(items,mode,startId){
const list=items.slice();
if(mode==="shuffle"){
const idx=list.findIndex(function(x){return x.id===startId;});
let head=null;
if(idx>=0){head=list.splice(idx,1)[0];}
muShuffle(list);
if(head)list.unshift(head);
return list;}
return list;}
function muQueuePos(queue,id){
return queue.findIndex(function(x){return x.id===id;});}
let MU={items:null,queue:[],pos:-1,mode:(function(){
try{return localStorage.getItem("mu_mode")||"seq";}
catch(e){return "seq";}})()};
const mau=document.getElementById("mplayer");
function muFmtT(s){s=Math.max(0,Math.floor(s||0));
const h=Math.floor(s/3600),m=Math.floor((s%3600)/60),x=s%60;
return (h?h+":":"")+(h?String(m).padStart(2,"0"):m)+":"+String(x).padStart(2,"0");}
async function muItems(){
if(MU.items)return MU.items;
const r=await fetch("api/music/list?q="+encodeURIComponent(MUQ));
const d=await r.json();
MU.items=(d&&d.items)?d.items:[];
return MU.items;}
function muMarkRow(){
const cur=MU.queue[MU.pos];
document.querySelectorAll(".murow").forEach(function(el){
el.classList.toggle("playing",
!!cur&&parseInt(el.dataset.id,10)===cur.id);});}
function muSyncBtn(){
document.getElementById("muplay").textContent=
mau.paused?"▶ 播放":"⏸ 暂停";
document.getElementById("mushuffle").textContent=
MU.mode==="shuffle"?"🔀 随机：开":"🔀 随机：关";}
async function muPlayAt(pos){
if(pos<0||pos>=MU.queue.length)return;
MU.pos=pos;
const it=MU.queue[pos];
document.getElementById("munow").textContent="加载中… "+it.t;
muMarkRow();
try{
const r=await fetch("api/play/"+it.id);
const d=await r.json();
if(!d.ok)throw new Error("bad");
mau.src=d.url;
await mau.play();
document.getElementById("munow").textContent=
it.t+(it.a?" · "+it.a:"");
}catch(e){
document.getElementById("munow").textContent="播放失败："+it.t;}
muSyncBtn();}
async function muStart(id){
const items=await muItems();
if(!items.length)return;
MU.queue=muBuildQueue(items,MU.mode,id||null);
let pos=0;
if(id){const p=muQueuePos(MU.queue,id);if(p>=0)pos=p;}
muPlayAt(pos);}
async function muShuffleAll(){
MU.mode="shuffle";
try{localStorage.setItem("mu_mode","shuffle");}catch(e){}
const items=await muItems();
if(!items.length){muSyncBtn();return;}
MU.queue=muBuildQueue(items,"shuffle",null);
muSyncBtn();
muPlayAt(0);}
function muStep(d){
if(!MU.queue.length)return;
const n=MU.pos+d;
if(n<0||n>=MU.queue.length)return;
muPlayAt(n);}
document.querySelectorAll(".play").forEach(function(b){
b.addEventListener("click",function(){
const id=parseInt(b.dataset.id,10);
const cur=MU.queue[MU.pos];
if(cur&&cur.id===id){
if(mau.paused)mau.play();else mau.pause();
muSyncBtn();return;}
muStart(id);});});
document.querySelectorAll(".like").forEach(function(b){
b.addEventListener("click",async function(){
const on=b.classList.contains("on");
const r=await fetch("api/mark",{method:"POST",
headers:{"Content-Type":"application/json"},
body:JSON.stringify({id:parseInt(b.dataset.id,10),mark:on?0:1})});
const d=await r.json();
if(d.ok){b.classList.toggle("on",!on);
if(!on){const row=b.closest(".murow");
const dis=row?row.querySelector(".dis"):null;
if(dis)dis.classList.remove("on");}}});});
document.querySelectorAll(".dis").forEach(function(b){
b.addEventListener("click",async function(){
const on=b.classList.contains("on");
const r=await fetch("api/mark",{method:"POST",
headers:{"Content-Type":"application/json"},
body:JSON.stringify({id:parseInt(b.dataset.id,10),mark:on?0:2})});
const d=await r.json();
if(d.ok){b.classList.toggle("on",!on);
if(!on){const row=b.closest(".murow");
const like=row?row.querySelector(".like"):null;
if(like)like.classList.remove("on");}}});});
document.getElementById("muplay").onclick=function(){
if(!MU.queue.length){muStart(null);return;}
if(mau.paused)mau.play();else mau.pause();
muSyncBtn();};
document.getElementById("munext").onclick=function(){muStep(1);};
document.getElementById("muprev").onclick=function(){muStep(-1);};
document.getElementById("mushuffle").onclick=async function(){
MU.mode=(MU.mode==="shuffle")?"seq":"shuffle";
try{localStorage.setItem("mu_mode",MU.mode);}catch(e){}
const cur=MU.queue[MU.pos];
if(cur&&MU.items){
MU.queue=muBuildQueue(MU.items,MU.mode,cur.id);
MU.pos=muQueuePos(MU.queue,cur.id);}
muSyncBtn();};
document.getElementById("mushuffleall").onclick=function(){
muShuffleAll();};
mau.addEventListener("ended",function(){
if(MU.pos+1<MU.queue.length)muPlayAt(MU.pos+1);
else muSyncBtn();});
mau.addEventListener("play",muSyncBtn);
mau.addEventListener("pause",muSyncBtn);
const museek=document.getElementById("museek");
let museeking=false;
museek.addEventListener("input",function(){museeking=true;});
museek.addEventListener("change",function(){
if(mau.duration)mau.currentTime=mau.duration*museek.value/1000;
museeking=false;});
mau.addEventListener("timeupdate",function(){
if(!museeking&&mau.duration)
museek.value=Math.floor(mau.currentTime/mau.duration*1000);
document.getElementById("mutime").textContent=
muFmtT(mau.currentTime)+" / "+muFmtT(mau.duration);});
muSyncBtn();
"""


def _music_where(q):
    where = ["f.kind = 'music'"]
    args = []
    if q:
        where.append("(e.title LIKE ? OR f.artist LIKE ? "
                     "OR f.album LIKE ? OR e.tags LIKE ?)")
        like = "%" + q + "%"
        args += [like, like, like, like]
    return where, args


def _music_list(q):
    """The full current filter/search result set for the music
    player queue (lightweight fields only)."""
    where, args = _music_where(q)
    with _db() as conn:
        rows = conn.execute(
            "SELECT e.id AS id, e.title AS t, f.artist AS a "
            "FROM entries e JOIN files f ON f.hash = e.hash "
            "WHERE " + " AND ".join(where)
            + " ORDER BY e.id DESC LIMIT 2000", args).fetchall()
    return [{"id": r["id"], "t": r["t"], "a": r["a"] or ""}
            for r in rows]





# ---- OD music zip rotation: one local ZIP at a time, favorites
# staged locally so they stay playable across rotations ----
_musbatch_busy = {"busy": False}

def _musbatch_path():
    return os.path.join(DATA_DIR, "zipmeta", "musbatch.json")

def _musbatch():
    try:
        with open(_musbatch_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None

def _musbatch_save(batch):
    os.makedirs(os.path.dirname(_musbatch_path()), exist_ok=True)
    with open(_musbatch_path(), "w", encoding="utf-8") as f:
        json.dump(batch, f, ensure_ascii=False)

def _mus_star_dir():
    d = os.path.join(DATA_DIR, "star_music")
    os.makedirs(d, exist_ok=True)
    return d

def _musbatch_build():
    if _musbatch_busy["busy"]:
        return
    _musbatch_busy["busy"] = True
    try:
        old = _musbatch() or {}
        history = list(old.get("history") or [])
        idx = _odzip_index(ODZIP_DIRS["music"])
        cands = [z for z in idx["zips"] if (z.get("size") or 0) > 0
                 and z["path"] not in history[-12:]]
        if not cands:
            cands = [z for z in idx["zips"] if (z.get("size") or 0) > 0]
            history = []
        if not cands:
            return
        queue_old = list(old.get("queue") or [])
        chosen = None
        for z in cands:
            if z["path"] in queue_old:
                chosen = z
                break
        if chosen is None:
            chosen = random.choice(cands)
        local = _imgbatch_download(chosen["path"], chosen["size"])
        meta = _zip_meta_local(chosen["path"], local)
        key = _zip_key(chosen["path"])
        exts = ODZIP_EXTS["music"]
        items = []
        for i, m in enumerate(meta["members"]):
            ext = m["name"].rsplit(".", 1)[-1].lower() if "." in m["name"] else ""
            if ext in exts:
                items.append({"zid": "%s:%d" % (key, i),
                              "title": m["name"].rsplit("/", 1)[-1],
                              "size": m["size"], "ext": ext})
        if not items:
            return
        queue = [z["path"] for z in cands if z["path"] != chosen["path"]]
        random.shuffle(queue)
        queue = queue[:3]
        local_map = {chosen["path"]: local}
        for path, lf in (old.get("local") or {}).items():
            if path in queue:
                local_map[path] = lf
            elif path != chosen["path"]:
                try:
                    os.unlink(lf)
                except OSError:
                    pass
        _musbatch_save({"zip": chosen["path"], "local": local_map,
                        "items": items, "queue": queue,
                        "picked_at": time.time(),
                        "history": (history + [chosen["path"]])[-24:]})
        def _preload():
            try:
                b = _musbatch() or {}
                q = b.get("queue") or []
                if not q:
                    return
                nxt = q[0]
                loc = b.get("local") or {}
                if nxt in loc and os.path.isfile(loc[nxt]):
                    return
                size = 0
                for z in idx["zips"]:
                    if z["path"] == nxt:
                        size = z["size"]
                        break
                loc[nxt] = _imgbatch_download(nxt, size)
                b["local"] = loc
                _musbatch_save(b)
            except Exception:
                pass
        threading.Thread(target=_preload, daemon=True).start()
    except Exception:
        pass
    finally:
        _musbatch_busy["busy"] = False

def _musbatch_state():
    batch = _musbatch()
    if (not batch or not batch.get("items")) and not _musbatch_busy["busy"]:
        threading.Thread(target=_musbatch_build, daemon=True).start()
        return {"ok": True, "building": True, "items": [], "unseen": 0,
                "total": 0, "zip": "", "stars": 0}
    state = _zip_state_map()
    items = []
    unseen = 0
    for it in batch.get("items") or []:
        st = state.get(it["zid"]) or {}
        seen = bool(st.get("seen_at"))
        if not seen:
            unseen += 1
        items.append({"zid": it["zid"], "title": it["title"],
                      "size": it["size"], "seen": seen,
                      "star": st.get("mark") == 1})
    if items and unseen == 0 and not _musbatch_busy["busy"]:
        threading.Thread(target=_musbatch_build, daemon=True).start()
    star_items = _mus_stars()
    have = {it["zid"] for it in items}
    for it in star_items:
        if it["zid"] not in have:
            items.append(it)
    stars = len(star_items)
    return {"ok": True, "items": items, "unseen": unseen,
            "total": len(items),
            "zip": (batch.get("zip") or "").rsplit("/", 1)[-1],
            "stars": stars}



def _mus_lyrics(zid):
    try:
        data, _m = _mus_member_range(zid, 0, 524287)
    except Exception:
        return ""
    if not data or len(data) < 10 or not data.startswith(b"ID3"):
        return ""
    ver = data[3]
    pos = 10
    while pos + 10 <= len(data):
        fid = data[pos:pos + 4]
        if not fid.strip(b"\x00"):
            break
        raw = data[pos + 4:pos + 8]
        if ver == 4:
            size = ((raw[0] & 127) << 21) | ((raw[1] & 127) << 14) | ((raw[2] & 127) << 7) | (raw[3] & 127)
        else:
            size = int.from_bytes(raw, "big")
        body = data[pos + 10:pos + 10 + size]
        if fid == b"USLT" and len(body) > 4:
            enc = body[0]
            rest = body[4:]
            if enc == 0:
                txt = rest.decode("latin-1", "ignore")
                parts = txt.split("\x00", 1)
            elif enc in (1, 2):
                txt = rest.decode("utf-16", "ignore")
                parts = txt.split("\x00", 1)
            else:
                txt = rest.decode("utf-8", "ignore")
                parts = txt.split("\x00", 1)
            return parts[-1].strip()
        pos += 10 + size
    return ""

def _mus_cover_dir():
    d = os.path.join(DATA_DIR, "muscover")
    os.makedirs(d, exist_ok=True)
    return d

def _mus_member_range(zid, start, end):
    meta, member = _zip_member(zid)
    if member is None:
        return None, None
    ext = member["name"].rsplit(".", 1)[-1].lower() if "." in member["name"] else ""
    star_path = os.path.join(_mus_star_dir(), zid.replace(":", "_") + "." + ext)
    if os.path.isfile(star_path):
        with open(star_path, "rb") as f:
            f.seek(start)
            return f.read(end - start + 1), member
    local = _zip_local_file(meta["path"])
    if not local:
        return None, member
    return b"".join(_zip_stream_local(local, member, start, end)), member

def _mus_sniff_image(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    return ""

def _mus_parse_id3_cover(data):
    if len(data) < 10 or not data.startswith(b"ID3"):
        return b"", ""
    ver = data[3]
    pos = 10
    while pos + 10 <= len(data):
        fid = data[pos:pos + 4]
        if not fid.strip(b"\x00"):
            break
        raw = data[pos + 4:pos + 8]
        if ver == 4:
            size = ((raw[0] & 127) << 21) | ((raw[1] & 127) << 14) | ((raw[2] & 127) << 7) | (raw[3] & 127)
        else:
            size = int.from_bytes(raw, "big")
        body = data[pos + 10:pos + 10 + size]
        if fid == b"APIC" and body:
            enc = body[0]
            z = body.find(b"\x00", 1)
            if z < 0:
                return b"", ""
            mime = body[1:z].decode("latin1", "ignore").lower()
            rest = body[z + 2:]
            if enc in (1, 2):
                dz = rest.find(b"\x00\x00")
                img = rest[dz + 2:] if dz >= 0 else b""
            else:
                dz = rest.find(b"\x00")
                img = rest[dz + 1:] if dz >= 0 else b""
            if img:
                if mime in ("image/jpg", "image/pjpeg"):
                    mime = "image/jpeg"
                return img, mime or _mus_sniff_image(img)
        pos += 10 + size
    return b"", ""

def _mus_parse_flac_cover(data):
    if not data.startswith(b"fLaC"):
        return b"", ""
    pos = 4
    while pos + 4 <= len(data):
        head = data[pos]
        last = bool(head & 128)
        btype = head & 127
        blen = int.from_bytes(data[pos + 1:pos + 4], "big")
        body = data[pos + 4:pos + 4 + blen]
        if btype == 6 and len(body) > 8:
            off = 4
            mlen = int.from_bytes(body[off:off + 4], "big"); off += 4
            mime = body[off:off + mlen].decode("latin1", "ignore").lower(); off += mlen
            dlen = int.from_bytes(body[off:off + 4], "big"); off += 4 + dlen + 16
            ilen = int.from_bytes(body[off:off + 4], "big"); off += 4
            img = body[off:off + ilen]
            if img:
                return img, mime or _mus_sniff_image(img)
        pos += 4 + blen
        if last:
            break
    return b"", ""

def _mus_parse_mp4_cover(data):
    pos = data.find(b"covr")
    if pos < 4:
        return b"", ""
    dpos = data.find(b"data", pos)
    if dpos < 4:
        return b"", ""
    size = int.from_bytes(data[dpos - 4:dpos], "big")
    img = data[dpos + 12:dpos - 4 + size] if size > 16 else b""
    if img:
        return img, _mus_sniff_image(img)
    return b"", ""

def _mus_extract_cover(zid):
    meta, member = _zip_member(zid)
    if member is None:
        return b"", ""
    ext = member["name"].rsplit(".", 1)[-1].lower() if "." in member["name"] else ""
    try:
        if ext in ("mp3",):
            head, _m = _mus_member_range(zid, 0, 9)
            if not head or not head.startswith(b"ID3"):
                return b"", ""
            tsize = ((head[6] & 127) << 21) | ((head[7] & 127) << 14) | ((head[8] & 127) << 7) | (head[9] & 127)
            data, _m = _mus_member_range(zid, 0, min(10 + tsize - 1, 16 * 1024 * 1024))
            return _mus_parse_id3_cover(data or b"")
        if ext in ("flac",):
            data, _m = _mus_member_range(zid, 0, min(member["size"] - 1, 8 * 1024 * 1024))
            return _mus_parse_flac_cover(data or b"")
        if ext in ("m4a", "mp4", "m4b", "aac"):
            if member["size"] > 96 * 1024 * 1024:
                return b"", ""
            data, _m = _mus_member_range(zid, 0, member["size"] - 1)
            return _mus_parse_mp4_cover(data or b"")
    except Exception:
        return b"", ""
    return b"", ""

def _mus_cover_fallback(title):
    t = (title or "音乐").strip()
    ch = "♪"
    for c in t:
        if c.isalnum():
            ch = c
            break
    h = hashlib.sha1(t.encode("utf-8")).hexdigest()
    c1 = "#" + h[:6]
    c2 = "#" + h[6:12]
    svg = ("<svg xmlns='http://www.w3.org/2000/svg' width='320' height='320'>"
           "<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>"
           "<stop offset='0' stop-color='%s'/><stop offset='1' stop-color='%s'/>"
           "</linearGradient></defs><rect width='320' height='320' fill='url(#g)'/>"
           "<text x='50%%' y='58%%' font-size='150' text-anchor='middle' "
           "fill='rgba(255,255,255,.92)' font-family='sans-serif'>%s</text></svg>"
           % (c1, c2, html.escape(ch)))
    return svg.encode("utf-8"), "image/svg+xml"


def _mus_id3_text(zid):
    out = {}
    try:
        head, _m = _mus_member_range(zid, 0, 9)
        if not head or not head.startswith(b"ID3"):
            return out
        tsize = ((head[6] & 127) << 21) | ((head[7] & 127) << 14) | ((head[8] & 127) << 7) | (head[9] & 127)
        data, _m = _mus_member_range(zid, 0, min(10 + tsize - 1, 1024 * 1024))
        if not data:
            return out
        ver = data[3]
        pos = 10
        while pos + 10 <= len(data):
            fid = data[pos:pos + 4].decode("latin1", "ignore")
            if not fid.strip("\x00"):
                break
            raw = data[pos + 4:pos + 8]
            size = (((raw[0] & 127) << 21) | ((raw[1] & 127) << 14) | ((raw[2] & 127) << 7) | (raw[3] & 127)) if ver == 4 else int.from_bytes(raw, "big")
            body = data[pos + 10:pos + 10 + size]
            if fid in ("TIT2", "TPE1", "TALB") and body:
                enc = body[0]
                codec = {0: "latin1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}.get(enc, "utf-8")
                out[fid] = body[1:].decode(codec, "ignore").strip("\x00 ")
            pos += 10 + size
    except Exception:
        pass
    return out

def _mus_norm(t):
    return re.sub(r"[^0-9a-z\u4e00-\u9fff\u3040-\u30ff]+", "", (t or "").lower())

def _mus_lookup_cover(zid, title):
    tags = _mus_id3_text(zid)
    name = tags.get("TIT2") or title
    name = re.sub(r"\.(mp3|m4a|flac|wav|ogg|aac)$", "", name, flags=re.I)
    clean = re.sub(r"[（(\[].*?[)）\]]", " ", name)
    clean = re.sub("[\u0022\u201c\u201d\u0027\u2018\u2019]", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    artist = tags.get("TPE1") or ""
    album = tags.get("TALB") or ""
    term = (clean + " " + artist).strip()
    if not term:
        return b""
    import urllib.parse, urllib.request
    best = None
    best_score = 0
    for country in ("JP", ""):
        q = {"term": term, "entity": "song", "limit": 8}
        if country:
            q["country"] = country
        url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(q)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                found = json.load(resp).get("results") or []
        except Exception:
            continue
        for r in found:
            if not r.get("artworkUrl100"):
                continue
            nt, na, nl = _mus_norm(clean), _mus_norm(artist), _mus_norm(album)
            rt = _mus_norm(r.get("trackName"))
            ra = _mus_norm(r.get("artistName"))
            rl = _mus_norm(r.get("collectionName"))
            score = 0
            if nt and rt and (nt == rt or nt in rt or rt in nt):
                score += 3
            if na and ra and (na == ra or na in ra or ra in na):
                score += 2
            if nl and rl and (nl == rl or nl in rl or rl in nl):
                score += 2
            if score > best_score:
                best_score = score
                best = r
        if best_score >= 5:
            break
    if not best or best_score < 5:
        return b""
    art = best["artworkUrl100"].replace("100x100", "320x320")
    try:
        req = urllib.request.Request(art, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.read()
    except Exception:
        return b""

def _mus_cover(zid):
    meta, member = _zip_member(zid)
    title = member["name"].rsplit("/", 1)[-1] if member else "音乐"
    key = zid.replace(":", "_")
    jpg = os.path.join(_mus_cover_dir(), key + ".jpg")
    none = os.path.join(_mus_cover_dir(), key + ".none")
    if os.path.isfile(jpg):
        with open(jpg, "rb") as f:
            return f.read(), "image/jpeg"
    if os.path.isfile(none):
        return _mus_cover_fallback(title)
    img, mime = _mus_extract_cover(zid)
    if not img:
        img = _mus_lookup_cover(zid, title)
        mime = "image/jpeg" if img else ""
    if not img:
        try:
            with open(none, "wb") as f:
                f.write(b"1")
        except OSError:
            pass
        return _mus_cover_fallback(title)
    try:
        from PIL import Image
        import io
        im = Image.open(io.BytesIO(img))
        im = im.convert("RGB")
        im.thumbnail((320, 320))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=82)
        data = out.getvalue()
    except Exception:
        data = img
        if mime != "image/jpeg":
            return data, mime or "image/jpeg"
    try:
        with open(jpg, "wb") as f:
            f.write(data)
    except OSError:
        pass
    return data, "image/jpeg"

def _mus_star_toggle(zid):
    state = _zip_state_map()
    st = state.get(zid) or {}
    if st.get("mark") == 1:
        prefix = zid.replace(":", "_") + "."
        try:
            for fn in os.listdir(_mus_star_dir()):
                if fn.startswith(prefix):
                    try:
                        os.unlink(os.path.join(_mus_star_dir(), fn))
                    except OSError:
                        pass
        except OSError:
            pass
        _zip_state_set(zid, mark=0)
        return {"ok": True, "star": False}
    try:
        meta, member = _zip_member(zid)
    except Exception:
        member = None
    if member is None:
        return {"ok": False}
    _zip_ensure(zid, member["name"].rsplit("/", 1)[-1])
    star_file = zid.replace(":", "_") + "." + member["name"].rsplit(".", 1)[-1].lower()
    path = os.path.join(_mus_star_dir(), star_file)
    data, _m = _imgbatch_member_bytes(zid)
    if data is None:
        return {"ok": False}
    with open(path, "wb") as f:
        f.write(data)
    _zip_state_set(zid, mark=1)
    return {"ok": True, "star": True}


def _mus_id3_title(path):
    try:
        with open(path, "rb") as f:
            data = f.read(1048576)
    except OSError:
        return ""
    if len(data) < 10 or not data.startswith(b"ID3"):
        return ""
    ver = data[3]
    pos = 10
    vals = {}
    while pos + 10 <= len(data):
        fid = data[pos:pos + 4]
        if not fid.strip(b"\x00"):
            break
        raw = data[pos + 4:pos + 8]
        if ver == 4:
            size = ((raw[0] & 127) << 21) | ((raw[1] & 127) << 14) | ((raw[2] & 127) << 7) | (raw[3] & 127)
        else:
            size = int.from_bytes(raw, "big")
        body = data[pos + 10:pos + 10 + size]
        if fid in (b"TIT2", b"TPE1") and body:
            codec = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}.get(body[0], "utf-8")
            vals[fid.decode("ascii")] = body[1:].decode(codec, "ignore").strip("\x00 ").strip()
        pos += 10 + size
    title = vals.get("TIT2") or ""
    artist = vals.get("TPE1") or ""
    ext = path.rsplit(".", 1)[-1] if "." in path else ""
    if artist and title:
        return "%s - %s.%s" % (artist, title, ext) if ext else "%s - %s" % (artist, title)
    if title:
        return "%s.%s" % (title, ext) if ext else title
    return ""

def _mus_stars():
    state = _zip_state_map()
    out = []
    for zid, st in state.items():
        if st.get("mark") != 1:
            continue
        try:
            meta, member = _zip_member(zid)
        except Exception:
            member = None
        if member is None:
            prefix = zid.replace(":", "_") + "."
            found = None
            for fn in os.listdir(_mus_star_dir()):
                if fn.startswith(prefix):
                    found = fn
                    break
            if not found:
                continue
            out.append({"zid": zid, "title": (st.get("title") or _mus_id3_title(os.path.join(_mus_star_dir(), found)) or zid.rsplit(":",1)[-1].rsplit("/",1)[-1]),
                        "size": os.path.getsize(os.path.join(_mus_star_dir(), found)),
                        "seen": True, "star": True})
            continue
        star_file = zid.replace(":", "_") + "." + member["name"].rsplit(".", 1)[-1].lower()
        if not os.path.isfile(os.path.join(_mus_star_dir(), star_file)):
            continue
        out.append({"zid": zid,
                    "title": member["name"].rsplit("/", 1)[-1],
                    "size": member["size"], "seen": True, "star": True})
    out.sort(key=lambda x: x["title"])
    return out

def page_music_batch(base_href=""):
    js = (
        '<script>'
        'let ap=null,mode=`batch`,items=[],curIdx=-1,autoNext=false,curZip=``;'
        'const H=document.getElementById(`head`),T=document.getElementById(`tracks`);'
        'function esc(s){return s.replace(/&/g,`&amp;`).replace(/</g,`&lt;`);}'
        'function fmt(n){return (n/1048576).toFixed(1)+` MB`;}'
        'function audioOf(m){return {name:m.title,artist:``,url:m.star?`api/musbatch/starfile/`+m.zid:`api/zipplay/`+m.zid,cover:`api/musbatch/cover/`+m.zid};}'
        'let prePool={};'
        'function preloadNext(){for(let k=1;k<=3;k++){const j=curIdx+k;if(j<0||j>=items.length)continue;const m=items[j];if(prePool[m.zid])continue;const a=new Audio();a.preload=`auto`;a.src=m.star?`api/musbatch/starfile/`+m.zid:`api/zipplay/`+m.zid;prePool[m.zid]=a;}for(const z in prePool){if(!items.some(function(x){return x.zid===z;})){prePool[z].removeAttribute(`src`);delete prePool[z];}}}'
        'function syncConsole(){const m=items[curIdx];document.getElementById(`playPauseBtn`).textContent=`⏸ 暂停`;if(!m)return;document.getElementById(`nowTitle`).textContent=m.title;document.getElementById(`starCurBtn`).textContent=m.star?`♥ 已收藏`:`♡ 收藏当前`;const lb=document.getElementById(`lyricsBox`);lb.textContent=`歌词加载中…`;fetch(`api/musbatch/lyrics/`+m.zid).then(function(r){return r.json();}).then(function(d){lb.textContent=(d&&d.lyrics)?d.lyrics:`（无内嵌歌词）`;}).catch(function(){lb.textContent=`（无内嵌歌词）`;});}'
        'function build(){if(ap){ap.destroy();}'
        'ap=new APlayer({container:document.getElementById(`aplayer`),fixed:false,mini:false,autoplay:false,theme:`#e60026`,loop:`all`,order:`list`,preload:`metadata`,listFolded:true,audio:items.map(audioOf)});'
        'ap.on(`play`,function(){curIdx=ap.list.index;preloadNext();render();syncConsole();const m=items[curIdx];if(m){fetch(`api/odbatch/seen`,{method:`POST`,headers:{"Content-Type":"application/json"},body:JSON.stringify({zids:[m.zid]})});if(`mediaSession` in navigator){navigator.mediaSession.metadata=new MediaMetadata({title:m.title,artist:`本地音乐`,album:`vidlib`,artwork:[{src:`api/musbatch/cover/`+m.zid,sizes:`320x320`,type:`image/jpeg`}]});document.getElementById(`headcover`).src=`api/musbatch/cover/`+m.zid;navigator.mediaSession.playbackState=`playing`;}}});'
        'ap.on(`pause`,function(){document.getElementById(`playPauseBtn`).textContent=`▶ 播放`;if(`mediaSession` in navigator)navigator.mediaSession.playbackState=`paused`;});'
        'if(`mediaSession` in navigator){navigator.mediaSession.setActionHandler(`play`,function(){ap.play();});navigator.mediaSession.setActionHandler(`pause`,function(){ap.pause();});navigator.mediaSession.setActionHandler(`previoustrack`,function(){ap.skipBack();});navigator.mediaSession.setActionHandler(`nexttrack`,function(){ap.skipForward();});navigator.mediaSession.setActionHandler(`seekto`,function(e){if(e.seekTime!=null)ap.seek(e.seekTime);});}'
        'ap.on(`ended`,function(){if(ap.list.index>=items.length-1&&mode===`batch`){autoNext=true;setTimeout(load,1500);}else{const idx=ap.list.index;setTimeout(function(){if(ap&&ap.list.index===idx&&ap.audio.paused){ap.skipForward();ap.play();}},800);}});'
        'render();}'
        'function render(){T.innerHTML=items.map(function(m,i){'
        'const on=i===curIdx;'
        'return `<tr data-i="`+i+`" style="cursor:pointer;`+(on?`background:#2a1620;`:``)+`">'
        '<td style="padding:9px 8px;color:`+(on?`#e60026`:`#8b94a7`)+`;width:36px;text-align:right">`+(on?`▶`:(i+1))+`</td>'
        '<td style="padding:6px 4px;width:52px"><img src="api/musbatch/cover/`+m.zid+`" loading="lazy" alt="" style="width:40px;height:40px;object-fit:cover;border-radius:6px;display:block;background:#232a3a"></td>'
        '<td style="padding:9px 8px;min-width:0"><div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:`+(on?`#fff`:`#e8ebf1`)+`">`+esc(m.title)+`</div></td>'
        '<td style="padding:9px 8px;color:#8b94a7;width:76px;font-size:12.5px">`+fmt(m.size)+`</td>'
        '<td data-heart="`+m.zid+`" title="收藏" style="padding:9px 8px;width:52px;text-align:center;cursor:pointer;font-size:18px;color:`+(m.star?`#e60026`:`#5b6478`)+`">`+(m.star?`♥`:`♡`)+`</td></tr>`;}).join(``);'
        'T.querySelectorAll(`tr[data-i]`).forEach(function(r){r.onclick=function(){ap.list.switch(+r.dataset.i);ap.play();};});'
        'T.querySelectorAll(`[data-heart]`).forEach(function(h){h.onclick=async function(e){e.stopPropagation();const zid=h.dataset.heart;const r=await (await fetch(`api/musbatch/star`,{method:`POST`,headers:{"Content-Type":"application/json"},body:JSON.stringify({zid:zid})})).json();const m=items.find(function(x){return x.zid===zid;});if(m)m.star=!!r.star;if(mode===`stars`&&!r.star){const idx=items.findIndex(function(x){return x.zid===zid;});if(idx>=0&&idx!==curIdx){items.splice(idx,1);if(idx<curIdx)curIdx--;build();return;}}render();const d=await (await fetch(`api/musbatch/state`)).json();if(mode===`batch`)H.textContent=d.zip+` · 共 `+d.total+` 首 · 未播 `+d.unseen+` · 收藏 `+d.stars;};});}'
        'async function load(){const d=await (await fetch(`api/musbatch/state`)).json();'
        'if(d.building){H.textContent=`正在准备本地音乐包…`;setTimeout(load,3000);return;}'
        'if(autoNext&&d.zip===curZip&&d.unseen===0){H.textContent=`本包播完，正在换下一包…`;setTimeout(load,3000);return;}items=d.items||[];curIdx=-1;curZip=d.zip;H.textContent=d.zip+` · 共 `+d.total+` 首 · 未播 `+d.unseen+` · 收藏 `+d.stars;if(items.length)document.getElementById(`headcover`).src=`api/musbatch/cover/`+items[0].zid;build();if(autoNext){autoNext=false;if(items.length)ap.play();}'
        'if(d.unseen===0&&d.total){H.textContent=`本包播完，正在换下一包…`;setTimeout(load,3000);}}'
        'async function showStars(){const d=await (await fetch(`api/musbatch/stars`)).json();items=d.items||[];curIdx=-1;H.textContent=`我喜欢的音乐 · 共 `+items.length+` 首`;if(items.length)document.getElementById(`headcover`).src=`api/musbatch/cover/`+items[0].zid;build();}'
        'document.getElementById(`playPauseBtn`).onclick=function(){if(!ap)return;if(ap.audio.paused){if(curIdx<0&&items.length)ap.list.switch(0);ap.play();}else ap.pause();};'
        'document.getElementById(`starCurBtn`).onclick=async function(){const m=items[curIdx];if(!m)return;const r=await (await fetch(`api/musbatch/star`,{method:`POST`,headers:{"Content-Type":"application/json"},body:JSON.stringify({zid:m.zid})})).json();m.star=!!r.star;syncConsole();render();};'
        'document.getElementById(`prevBtn`).onclick=function(){if(ap){ap.skipBack();ap.play();}};'
        'document.getElementById(`nextBtn`).onclick=function(){if(ap){ap.skipForward();ap.play();}};'
        'load();'
        '</script>')
    body = (
        '<div class="panel" style="display:flex;gap:18px;align-items:center">'
        '<img id="headcover" alt="" style="width:120px;height:120px;flex:none;border-radius:12px;object-fit:cover;background:linear-gradient(135deg,#e60026,#7a0c1d)">'
        '<div style="min-width:0;flex:1">'
        '<h2 id="nowTitle" style="margin:0 0 6px;font-size:20px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">未播放</h2>'
        '<div id="head" style="font-size:13px;color:#8b94a7;margin-bottom:12px">加载中…</div>'
        '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
        '<button type="button" id="prevBtn">⏮ 上一首</button>'
        '<button type="button" id="playPauseBtn" style="background:#e60026">▶ 播放</button>'
        '<button type="button" id="nextBtn">下一首 ⏭</button>'
        '<button type="button" id="starCurBtn">♡ 收藏当前</button>'
        ''
        '</div>'
        '</div></div>'
        '<div class="panel" style="padding:0;overflow:hidden">'
        '<div id="aplayer"></div>'
        '<div id="lyricsBox" style="white-space:pre-wrap;font-size:14px;line-height:1.7;color:#c6cdd9;max-height:220px;overflow:auto;padding:12px 16px;border-bottom:1px solid #242c3f">歌词将在播放时显示</div>'
        '<table style="width:100%;border-collapse:collapse;table-layout:fixed">'
        '<thead><tr style="color:#8b94a7;font-size:12.5px;text-align:left">'
        '<th style="padding:10px 8px;width:36px"></th><th style="padding:10px 8px;width:52px"></th><th style="padding:10px 8px">标题</th>'
        '<th style="padding:10px 8px;width:76px">大小</th><th style="padding:10px 8px;width:44px"></th></tr></thead>'
        '<tbody id="tracks"></tbody></table></div>'
        '<link rel="stylesheet" href="vendor/APlayer.min.css">'
        '<style>'
        '.aplayer{background:#171c27!important;color:#e8ebf1!important;box-shadow:none!important;border:0!important;border-bottom:1px solid #242c3f!important;border-radius:0!important}'
        '.aplayer .aplayer-info .aplayer-music .aplayer-title{color:#e8ebf1!important}'
        '.aplayer .aplayer-info .aplayer-music .aplayer-author{color:#8b94a7!important}'
        '.aplayer .aplayer-info .aplayer-controller .aplayer-time{color:#8b94a7!important}'
        '.aplayer .aplayer-info .aplayer-controller .aplayer-bar-wrap .aplayer-bar{background:#2c3446!important}'
        '#tracks tr:hover{background:#1d2536}'
        '</style>'
        '<script src="vendor/APlayer.min.js"></script>' + js)
    return _page("音乐", body, base_href=base_href)

def page_music_od(base_href=""):
    js = (
        '<script>'
        'const Z=document.getElementById(`zips`),T=document.getElementById(`tracks`),'
        'P=document.getElementById(`player`),N=document.getElementById(`now`);'
        'let cur=[];'
        'function fmt(n){return (n/1048576).toFixed(1)+` MB`;}'
        'async function loadMembers(p){T.innerHTML=`加载中…`;'
        'const d=await (await fetch(`api/odzip/members?kind=music&path=`+encodeURIComponent(p))).json();'
        'cur=d.members||[];'
        'T.innerHTML=cur.map(function(m,i){return `<div style="padding:8px 0;border-bottom:1px solid #333"><a href="#" data-i="`+i+`">`+m.title+`</a> · `+fmt(m.size)+`</div>`;}).join(``)||`无曲目`;'
        'T.querySelectorAll(`a[data-i]`).forEach(function(a){a.onclick=function(e){e.preventDefault();play(+a.dataset.i);};});}'
        'function play(i){const m=cur[i];if(!m)return;P.src=`api/zipplay/`+m.zid;N.textContent=`正在播放：`+m.title;P.play();}'
        'P.onended=function(){const i=cur.findIndex(function(m){return P.src.endsWith(m.zid);});if(i>=0&&i+1<cur.length)play(i+1);};'
        '(async function(){const d=await (await fetch(`api/odzip/list?kind=music`)).json();'
        'Z.innerHTML=(d.zips||[]).map(function(z){return `<button type="button" data-p="`+z.path+`">`+z.path.split(`/`).pop()+`</button>`;}).join(``);'
        'Z.querySelectorAll(`button`).forEach(function(b){b.onclick=function(){loadMembers(b.dataset.p);};});'
        'if(d.zips&&d.zips.length)loadMembers(d.zips[0].path);})();'
        '</script>')
    body = (
        '<div class="topbar"><h1>OD 音乐包</h1>'
        '<a class="btn ghost" href="music">← 音乐</a></div>'
        '<div id="zips" style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px"></div>'
        '<div id="now" style="margin-bottom:8px;font-size:14px">未播放</div>'
        '<audio id="player" controls preload="none" style="width:100%;margin-bottom:12px"></audio>'
        '<div id="tracks"></div>' + js)
    return _page("OD 音乐包", body, base_href=base_href)


def page_images_od(base_href=""):
    js = (
        '<script>'
        'const Z=document.getElementById(`zips`),G=document.getElementById(`grid`);'
        'async function loadMembers(p){G.innerHTML=`加载中…`;'
        'const d=await (await fetch(`api/odzip/members?kind=images&path=`+encodeURIComponent(p))).json();'
        'G.innerHTML=(d.members||[]).map(function(m){return `<div class="card" style="cursor:pointer" data-z="`+m.zid+`"><img class="thumb" loading="lazy" src="api/odzip/thumb/`+m.zid+`" alt=""><span class="t">`+m.title+`</span></div>`;}).join(``)||`无图片`;'
        'G.querySelectorAll(`[data-z]`).forEach(function(c){c.onclick=function(){const lb=document.getElementById(`lb`);document.getElementById(`lbimg`).src=`api/zipplay/`+c.dataset.z;lb.style.display=`flex`;};});}'
        '(async function(){const d=await (await fetch(`api/odzip/list?kind=images`)).json();'
        'Z.innerHTML=(d.zips||[]).map(function(z){return `<button type="button" data-p="`+z.path+`">`+z.path.split(`/`).pop()+`</button>`;}).join(``);'
        'Z.querySelectorAll(`button`).forEach(function(b){b.onclick=function(){loadMembers(b.dataset.p);};});'
        'if(d.zips&&d.zips.length)loadMembers(d.zips[0].path);})();'
        '</script>')
    body = (
        '<div class="topbar"><h1>OD 图片包</h1>'
        '<a class="btn ghost" href="images/batch">随机批次</a>'
        '<a class="btn ghost" href="images">← 图片</a></div>'
        '<div id="zips" style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px"></div>'
        '<div class="grid" id="grid"></div>'
        '<div id="lb" style="display:none;position:fixed;inset:0;background:rgba(5,6,10,.95);z-index:60;align-items:center;justify-content:center" onclick="this.style.display=`none`">'
        '<img id="lbimg" style="max-width:96vw;max-height:92vh" alt=""></div>' + js)
    return _page("OD 图片包", body, base_href=base_href)




_json_map_caches = {}


def _json_map(name):
    path = os.path.join(DATA_DIR, "zipmeta", name)
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return {}
    c = _json_map_caches.setdefault(name, {"mtime": None, "map": {}})
    if c["mtime"] != mt:
        try:
            c["map"] = json.load(open(path, encoding="utf-8"))
        except Exception:
            c["map"] = {}
        c["mtime"] = mt
    return c["map"]


def _novel_pinned():
    d = _json_map("novel_pinned.json")
    return set(d) if isinstance(d, list) else set()


def page_novel_detail(zid, base_href=""):
    if zid in _novel_deleted():
        body = ('<div class="topbar"><a class="btn ghost" '
                'href="novels">← 小说库</a></div>'
                '<p>该书已删除（软删除，可恢复）。</p>'
                '<button type="button" id="nvres">恢复本书</button>'
                '<script>document.getElementById("nvres").onclick='
                'async function(){await fetch("api/novelzip/restore",'
                '{method:"POST",headers:{"Content-Type":"application/json"},'
                'body:JSON.stringify({zids:[%s]})});'
                'location.href="novels";};</script>'
                % json.dumps(zid))
        return _page("小说详情", body, base_href=base_href)
    info = _novel_zip_info(zid)
    cat = {c["zid"]: c for c in _novel_catalog()}
    me = cat.get(zid) or {}
    tags_map = _json_map("novel_tags.json")
    tg = tags_map.get(zid) or {}
    intro = tg.get("summary") or ""
    if not intro:
        intro = ((_json_map("novel_intros.json").get(zid) or {})
                 .get("intro") or "")
    rd = info.get("read") or {}
    pct = rd.get("percent") or 0
    chs = info.get("chapters") or []
    badges = []
    for lab, val in (("完结状态", tg.get("completion")),
                     ("结局", tg.get("ending_type"))):
        if val:
            badges.append('<span class="dt-badge">%s · %s</span>'
                          % (lab, _esc(val)))
    if tg.get("meat_pct") is not None:
        badges.append('<span class="dt-badge">成人占比约 %d%%</span>'
                      % tg["meat_pct"])
    elif tg.get("meat_plot_ratio"):
        badges.append('<span class="dt-badge">肉剧比 · %s</span>'
                      % _esc(tg["meat_plot_ratio"]))
    if tg.get("writing_level"):
        badges.append('<span class="dt-badge">文笔 · %s</span>'
                      % _esc(tg["writing_level"]))
    if tg.get("refused"):
        badges.append('<span class="dt-badge">AI拒答 · 词频关键词'
                      '</span>')
    nm = _novel_norm_all().get(zid) or {}
    us = _novel_user().get(zid) or {}
    for lab, val in (("题材", "/".join(nm.get("genres") or [])),
                     ("时代", nm.get("era")),
                     ("视角", nm.get("pov")),
                     ("感情线", nm.get("meat")),
                     ("篇幅", nm.get("band_label"))):
        if val:
            badges.append('<span class="dt-badge">%s · %s</span>'
                          % (lab, _esc(val)))
    if not (tg.get("tags") or []):
        badges.append('<span class="dt-badge">未分类</span>')
    chips = "".join('<span class="dt-chip">%s</span>' % _esc(t)
                    for t in (tg.get("tags") or []))
    caut = tg.get("cautions") or []
    caut_chips = "".join(
        '<span class="dt-chip neg">%s</span>' % _esc(t)
        for t in caut)
    kw_parts = []
    st_chips = "".join('<span class="dt-chip">%s</span>' % _esc(t)
                       for t in (tg.get("style_tags") or []))
    if st_chips:
        kw_parts.append('<div class="dt-kw"><span class="dt-kwl">'
                        '文风</span>%s</div>' % st_chips)
    mt = tg.get("metrics") or {}
    if mt:
        kw_parts.append(
            '<div class="dt-kw"><span class="dt-kwl">数据</span>'
            '<span class="dt-chip">对话占比 %s%%</span>'
            '<span class="dt-chip">平均句长 %s 字</span>'
            '<span class="dt-chip">章均 %s 字</span></div>'
            % (mt.get("dlg_pct"), mt.get("avg_sent"),
               mt.get("avg_chap")))
    if chips:
        kw_parts.append('<div class="dt-kw"><span class="dt-kwl">'
                        '吸引点</span>%s</div>' % chips)
    if caut_chips:
        kw_parts.append('<div class="dt-kw"><span class="dt-kwl">'
                        '负面/小众</span>%s</div>' % caut_chips)
    caut_html = "".join(kw_parts)
    chap_links = "".join(
        '<a class="dt-chap" href="novels/read/%s?ch=%d">%s</a>'
        % (zid, i, _esc(c["t"])) for i, c in enumerate(chs))
    similar = _novel_similar(zid, 6)
    dup_group = None
    for g in _novel_dup_groups(
            [{"zid": c["zid"], "title": c["title"],
              "author": c.get("author") or "",
              "chars": c.get("chars") or 0,
              "nch": c.get("nch") or 0} for c in cat.values()]):
        if g["_dup_n"] > 1 and any(
                m["zid"] == zid for m in g["_dup_members"]):
            dup_group = g
            break
    def _cards(lst):
        return "".join(
            '<a class="dt-card" href="novels/detail/%s">'
            '<span class="dt-ct">%s</span>'
            '<span class="dt-cm">%s · %s · %d 章</span></a>'
            % (c["zid"], _esc(c["title"]),
               _esc(c.get("author") or c.get("cat") or ""),
               _fmt_wchars(c["chars"]), c["nch"]) for c in lst)
    rel_html = ""
    if similar:
        rel_html += ("<h2 class=\"dt-h\">相似推荐</h2>"
                     '<div class="dt-grid">%s</div>'
                     % _cards(similar))
    if dup_group:
        others = [m for m in dup_group["_dup_members"]
                  if m["zid"] != zid]
        if others:
            rel_html += ("<h2 class=\"dt-h\">同名其他版本（×%d）</h2>"
                         '<div class="dt-grid">%s</div>'
                         % (dup_group["_dup_n"], _cards(others)))
    star = 1 if rd.get("star") else 0
    css = ('<style>'
           '.dt-wrap{max-width:860px;margin:0 auto;padding:0 4px}'
           '.dt-head{background:#171d2b;border:1px solid #26304a;'
           'border-radius:14px;padding:16px;margin:10px 0}'
           '.dt-title{font-size:21px;line-height:1.4;margin:0 0 8px}'
           '.dt-meta{display:grid;grid-template-columns:1fr 1fr;'
           'gap:4px 14px;font-size:13px;color:#9fb0c8}'
           '.dt-badge{display:inline-block;border:1px solid #33415f;'
           'border-radius:999px;padding:3px 11px;margin:8px 6px 0 0;'
           'font-size:12.5px;color:#c8d6ee}'
           '.dt-chip{display:inline-block;background:#232d44;'
           'border-radius:8px;padding:3px 10px;margin:8px 6px 0 0;'
           'font-size:12.5px;color:#dbe4f2}'
           '.dt-sum{background:#141a28;border:1px solid #26304a;'
           'border-radius:14px;padding:18px;margin:12px 0;'
           'line-height:2.05;font-size:15.5px}'
           '.dt-sum p{margin:0 0 .85em}'
           '.dt-sum p:last-child{margin:0}'
           '.dt-open{background:#141a28;border:1px solid '
           '#26304a;border-radius:14px;padding:18px;'
           'margin:12px 0;line-height:2.0;font-size:15px;'
           'white-space:pre-wrap}'
           '.dt-kw{margin-top:8px}.dt-kwl{color:#93a5c0;'
           'font-size:12.5px;margin-right:8px}'
           '.dt-chip.neg{background:#3a2a2a;color:#e8b26a}'
           '.dt-acts{display:flex;gap:10px;margin:14px 0}'
           '.dt-acts a,.dt-acts button{min-height:44px;display:flex;'
           'align-items:center;padding:0 18px}'
           '.dt-bar{display:block;height:6px;background:#232d44;'
           'border-radius:3px;margin:10px 0;overflow:hidden}'
           '.dt-bar i{display:block;height:100%;background:#5b8def}'
           '.dt-h{font-size:16px;margin:20px 0 10px}'
           '.dt-chaps{display:grid;grid-template-columns:'
           'repeat(auto-fill,minmax(160px,1fr));gap:6px;'
           'max-height:340px;overflow-y:auto;padding:8px;'
           'background:#121826;border:1px solid #26304a;'
           'border-radius:12px}'
           '.dt-chap{font-size:12.5px;background:#1b2336;'
           'border-radius:8px;padding:8px 10px;text-decoration:none;'
           'color:#c8d6ee;white-space:nowrap;overflow:hidden;'
           'text-overflow:ellipsis}'
           '.dt-grid{display:grid;grid-template-columns:'
           'repeat(auto-fill,minmax(240px,1fr));gap:8px}'
           '.dt-card{display:block;background:#171d2b;border:1px '
           'solid #26304a;border-radius:12px;padding:12px;'
           'text-decoration:none}'
           '.dt-ct{display:block;color:#eef2f8;font-size:14.5px;'
           'margin-bottom:4px}'
           '.dt-cm{display:block;color:#93a5c0;font-size:12.5px}'
           '@media (max-width:560px){.dt-meta{grid-template-'
           'columns:1fr}.dt-chaps{grid-template-columns:1fr 1fr}}'
           '</style>')
    _ust = us.get("status") or ""
    if not _ust:
        if pct >= 99.5:
            _ust = "finished"
        elif pct:
            _ust = "reading"
        else:
            _ust = "unread"
    rate_row = (
        '<div class="dt-acts"><span class="muted">我的评分</span>'
        '<span>%s</span>'
        '<select id="nvstatus">%s</select></div>'
        % ("".join(
            '<button type="button" class="ghost nvrate-b" '
            'data-r="%d">%s</button>'
            % (r, "★" if r <= (us.get("rating") or 0) else "☆")
            for r in range(1, 6)),
           "".join(
            '<option value="%s"%s>%s</option>'
            % (k, " selected" if _ust == k else "",
               NOVEL_USER_STATUS_LABEL[k])
            for k in NOVEL_USER_STATUSES)))
    body = (
        '<div class="topbar"><a class="btn ghost" href="novels">'
        '← 小说库</a></div><div class="dt-wrap">'
        '<div class="dt-head"><h1 class="dt-title">%s</h1>'
        '<div class="dt-meta"><span>作者：%s</span>'
        '<span>分类：%s</span><span>字数：%s</span>'
        '<span>章节：%d 章</span><span>编码：%s</span>%s</div>'
        '<div>%s</div>%s%s</div>'
        '<div class="dt-sum">%s</div>'
        '<div class="dt-acts"><a class="btn" '
        'href="novels/read/%s">%s</a>'
        '<button type="button" class="ghost" id="dstar">%s</button>'
        '</div>%s'
        '<h2 class="dt-h">章节目录（%d 章）</h2>'
        '<div class="dt-chaps">%s</div>%s</div>%s'
        '<script>let STAR=%d;const SB=document.getElementById('
        '"dstar");SB.onclick=async function(){STAR=STAR?0:1;'
        'SB.textContent=STAR?"★ 已收藏":"☆ 收藏";await fetch('
        '"api/novelzip/star",{method:"POST",headers:'
        '{"Content-Type":"application/json"},body:JSON.stringify('
        '{zid:%s,star:STAR,title:%s})});};'
        'document.querySelectorAll(".nvrate-b").forEach(function(b){'
        'b.onclick=async function(){'
        'await fetch("api/novelzip/rate",{method:"POST",'
        'headers:{"Content-Type":"application/json"},'
        'body:JSON.stringify({zid:%s,rating:parseInt(b.dataset.r,10)})});'
        'location.reload();};});'
        'var NS=document.getElementById("nvstatus");'
        'if(NS){NS.onchange=async function(ev){'
        'await fetch("api/novelzip/status",{method:"POST",'
        'headers:{"Content-Type":"application/json"},'
        'body:JSON.stringify({zid:%s,status:ev.target.value})});'
        'location.reload();};}</script>'
        % (_esc(info["title"]), _esc(me.get("author") or "不详"),
           _esc(me.get("cat") or ""), _fmt_wchars(me.get("chars") or 0),
           len(chs), _esc(info.get("encoding") or ""),
           ('<span>已读 %.0f%%</span>' % pct) if pct else "",
           "".join(badges), caut_html,
           ('<span class="dt-bar"><i style="width:%.0f%%"></i>'
            '</span>' % min(100, pct)) if pct else "",
           ("".join("<p>%s</p>" % _esc(x + "。")
                    for x in intro.replace("。", "\n").split("\n")
                    if x.strip()) if intro else "暂无简介"), zid,
           "继续阅读" if pct else "开始阅读",
           "★ 已收藏" if star else "☆ 收藏",
           rate_row,
           len(chs), chap_links, rel_html, css, star,
           json.dumps(zid), json.dumps(info["title"]),
           json.dumps(zid), json.dumps(zid)))
    _opening = _novel_opening_text(zid)
    if _opening:
        _op_html = ('<h2 class="dt-h">开头预览</h2>'
                    '<div class="dt-open">%s</div>'
                    % _esc(_opening))
        body = body.replace('</div><div class="dt-acts">',
                            '</div>' + _op_html +
                            '<div class="dt-acts">', 1)
    return _page(info["title"], body, base_href=base_href)


def page_novelzip_reader(zid, base_href=""):
    if zid in _novel_deleted():
        body = ('<div class="topbar"><a class="btn ghost" '
                'href="novels">\u2190 \u5c0f\u8bf4\u5e93</a></div>'
                '<p>\u8be5\u4e66\u5df2\u5220\u9664\uff08\u8f6f\u5220\u9664\uff0c\u53ef\u6062\u590d\uff09\u3002</p>'
                '<button type="button" id="nvres">\u6062\u590d\u672c\u4e66</button>'
                '<script>document.getElementById("nvres").onclick='
                'async function(){await fetch("api/novelzip/restore",'
                '{method:"POST",headers:{"Content-Type":"application/json"},'
                'body:JSON.stringify({zids:[%s]})});'
                'location.reload();};</script>'
                % json.dumps(zid))
        return _page("\u5c0f\u8bf4\u9605\u8bfb", body, base_href=base_href)
    _cat = {c["zid"]: c for c in _novel_catalog()}
    _me = _cat.get(zid) or {}
    _chars = _me.get("chars") or 0
    _band, _band_label = _novel_length_band(_chars)
    _jump_html = ""
    if _band == "xlong":
        _jump_html = ('<input type="number" id="chjump" min="1" '
                      'style="width:76px" placeholder="章">'
                      '<button type="button" class="ghost" '
                      'id="chgo">跳章</button>')
    js = (
        '<script>'
        'const ZID=' + json.dumps(zid) + ';const BAND=' + json.dumps(_band) + ';const BANDLABEL=' + json.dumps(_band_label) + ';let CH=[],CUR=0,TOTAL=0,FS=19,STAR=0,BOOK=null,ENC="utf-8",DIRECT=null;'
        'try{FS=parseInt(localStorage.getItem("novelFont")||"19",10)||19;}catch(e){}'
        'const NOV=document.getElementById("novel");'
        'function applyFs(){NOV.style.fontSize=FS+"px";}'
        'document.getElementById("fdec").onclick=function(){FS=Math.max(14,FS-1);applyFs();try{localStorage.setItem("novelFont",FS);}catch(e){}};'
        'document.getElementById("finc").onclick=function(){FS=Math.min(30,FS+1);applyFs();try{localStorage.setItem("novelFont",FS);}catch(e){}};'
        'const SB=document.getElementById("starbtn");'
        'function showStar(){SB.textContent=STAR?"★ 已收藏":"☆ 收藏";}'
        'SB.onclick=async function(){STAR=STAR?0:1;showStar();await fetch("api/novelzip/star",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({zid:ZID,star:STAR,title:document.getElementById("bkTitle").textContent})});};'
        'function renderCh(i,txt,frac){NOV.innerHTML="";const h=document.createElement("h2");h.textContent=CH[i].t;h.style.fontSize="1.25em";NOV.appendChild(h);'
        'txt.split(/\\n+/).forEach(function(pa){if(!pa.trim())return;const p=document.createElement("p");p.textContent=pa;p.style.margin="0 0 .9em";p.style.textIndent="2em";NOV.appendChild(p);});'
        'if(frac&&frac>0){const y=frac*(document.documentElement.scrollHeight-window.innerHeight);window.scrollTo(0,Math.max(0,y));}else window.scrollTo(0,0);saveProg(frac||0);}'
        'async function loadCh(i,frac){if(i<0||i>=CH.length)return;CUR=i;'
        'document.getElementById("chsel").value=String(i);'
        'if(BOOK!==null){renderCh(i,BOOK.slice(CH[i].o,CH[i].e),frac);return;}'
        'const r=await fetch("api/novelzip/"+ZID+"/chapter?i="+i);'
        'const j=await r.json();if(!j.ok){NOV.textContent=j.message||"加载失败";return;}'
        'if(BOOK!==null){renderCh(i,BOOK.slice(CH[i].o,CH[i].e),frac);return;}'
        'renderCh(i,j.text,frac);}'
        'function setBadge(t,c){const b=document.getElementById("srcbadge");if(b){b.textContent=t;b.style.color=c;}}'
        'async function bgBook(){if(!DIRECT||!DIRECT.url){setBadge("本地","#e8b26a");return;}'
        'try{const cache=await caches.open("novel-books-v1");const hit=await cache.match("book:"+ZID);'
        'let buf;'
        'if(hit){buf=await hit.arrayBuffer();setBadge("直连·已缓存","#7ee2a0");}'
        'else{setBadge("直连下载中…","#93a5c0");'
        'let resp=null;'
        'if(DIRECT.zip_url&&DIRECT.csize&&window.DecompressionStream){try{'
        'const zr=await fetch(DIRECT.zip_url,{headers:{Range:"bytes="+DIRECT.lhoff+"-"+Math.min(DIRECT.zsize-1,DIRECT.lhoff+65536+DIRECT.csize)}});'
        'if(zr.ok){const zb=await zr.arrayBuffer();const dv=new DataView(zb);'
        'const hoff=30+dv.getUint16(26,true)+dv.getUint16(28,true);'
        'const comp=zb.slice(hoff,hoff+DIRECT.csize);'
        'if(DIRECT.method===8){buf=await new Response(new Blob([comp]).stream().pipeThrough(new DecompressionStream("deflate-raw"))).arrayBuffer();}'
        'else if(DIRECT.method===0){buf=comp;}'
        'if(buf&&buf.byteLength!==DIRECT.size)buf=null;}}catch(e){buf=null;}}'
        'if(!buf){resp=await fetch(DIRECT.url);if(!resp.ok)throw new Error(resp.status);'
        'const total=parseInt(resp.headers.get("Content-Length")||"0",10)||DIRECT.size||0;'
        'const reader=resp.body.getReader();const parts=[];let got=0,lastPct=-1;'
        'while(true){const rd=await reader.read();if(rd.done)break;parts.push(rd.value);got+=rd.value.length;'
        'if(total){const pct=Math.floor(got/total*100);if(pct!==lastPct){lastPct=pct;setBadge("直连下载中 "+pct+"%","#93a5c0");}}}'
        'buf=await new Blob(parts).arrayBuffer();'
        '}try{await cache.put("book:"+ZID,new Response(buf.slice(0)));}catch(e){}'
        'setBadge("直连","#7ee2a0");}'
        'BOOK=new TextDecoder(ENC||"utf-8").decode(buf);'
        '}catch(e){setBadge("本地","#e8b26a");}}'
        'let saving=false;'
        'async function saveProg(frac){if(saving||!CH.length)return;saving=true;'
        'try{const ch=CH[CUR];const off=Math.round(ch.o+(frac||0)*(ch.e-ch.o));const pct=TOTAL>0?Math.min(100,off/TOTAL*100):0;'
        'await fetch("api/novelzip/progress",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({zid:ZID,chapter:CUR,offset:off,percent:pct,title:document.getElementById("bkTitle").textContent})});}catch(e){}saving=false;}'
        'let tick=false;window.addEventListener("scroll",function(){if(tick)return;tick=true;setTimeout(function(){tick=false;const mx=document.documentElement.scrollHeight-window.innerHeight;saveProg(mx>0?window.scrollY/mx:0);},1800);});'
        'document.getElementById("prevch").onclick=function(){loadCh(CUR-1,0);};'
        'document.getElementById("nextch").onclick=function(){loadCh(CUR+1,0);};'
        'document.getElementById("chsel").onchange=function(ev){loadCh(parseInt(ev.target.value,10),0);};'
        'var CG=document.getElementById("chgo");'
        'if(CG){CG.onclick=function(){var v=parseInt(document.getElementById("chjump").value,10);if(!isNaN(v)&&v>=1&&v<=CH.length)loadCh(v-1,0);};}'
        '(async function(){applyFs();'
        'const r=await fetch("api/novelzip/"+ZID);const j=await r.json();'
        'if(!j.ok){NOV.textContent=j.message||"加载失败";return;}'
        'document.getElementById("bkTitle").textContent=j.title;document.title=j.title;'
        'CH=j.chapters;TOTAL=j.char_count||0;STAR=(j.read&&j.read.star)?1:0;showStar();ENC=j.encoding||"utf-8";DIRECT=j.direct||null;'
        'document.getElementById("nmeta").textContent="共 "+CH.length+" 章 · "+TOTAL+" 字 · "+BANDLABEL+" · 编码 "+(j.encoding||"");'
        'const sel=document.getElementById("chsel");'
        'var grp=null;'
        'CH.forEach(function(c,ix){if(BAND==="xlong"&&ix%100===0){grp=document.createElement("optgroup");grp.label="第"+(ix+1)+"-"+Math.min(CH.length,ix+100)+"章";sel.appendChild(grp);}const o=document.createElement("option");o.value=String(ix);o.textContent=c.t;(grp||sel).appendChild(o);});'
        'let start=0,frac=0;'
        'if(j.read){start=Math.min(j.read.chapter||0,CH.length-1);const c=CH[start];frac=c&&c.e>c.o?Math.max(0,Math.min(1,(j.read.offset-c.o)/(c.e-c.o))):0;}'
        'const qch=parseInt(new URLSearchParams(location.search).get("ch")||"",10);if(!isNaN(qch)&&qch>=0&&qch<CH.length){start=qch;frac=0;}'
        'if(BAND==="short"){fetch("api/novelzip/"+ZID+"/full").then(function(r){return r.json();}).then(function(j){if(j.ok&&j.text){BOOK=j.text;}loadCh(start,frac).then(function(){bgBook();});}).catch(function(){loadCh(start,frac).then(function(){bgBook();});});}'
        'else{loadCh(start,frac).then(function(){bgBook();});}})();'
        '</script>')
    body = (
        '<div class="topbar"><a class="btn ghost" href="novels/detail/' + zid + '">← 详情</a>'
        '<h1 id="bkTitle" style="font-size:17px">加载中…</h1>'
        '<span id="srcbadge" style="font-size:12px;color:#93a5c0"></span>'
        '<select id="chsel" style="max-width:44vw"></select>' + _jump_html +
        '<button type="button" class="ghost" id="fdec">A-</button>'
        '<button type="button" class="ghost" id="finc">A+</button>'
        '<button type="button" class="ghost" id="starbtn">☆ 收藏</button></div>'
        '<div id="nmeta" class="muted" style="margin-bottom:10px"></div>'
        '<div id="novel" style="font-size:19px;line-height:1.95;max-width:760px;margin:0 auto;color:#dfe5f0"></div>'
        '<div style="display:flex;gap:10px;justify-content:center;margin:22px 0">'
        '<button type="button" id="prevch">← 上一章</button>'
        '<button type="button" id="nextch">下一章 →</button></div>' + js)
    return _page("小说阅读", body, base_href=base_href)


def page_images_batch(base_href=""):
    js = (
        '<script>'
        'const G=document.getElementById(`grid`),H=document.getElementById(`head`);'
        'let items=[],seenQ=[],seenT=null,mode=`batch`;'
        'function esc(s){return String(s).replace(/&/g,`&amp;`).replace(/</g,`&lt;`);}'
        'function layout(){const W=G.clientWidth;if(!W)return;const gap=6,rowH=230;let row=[],rowW=0;function flush(last){if(!row.length)return;const avail=W-gap*(row.length-1);const scale=last?Math.min(1,avail/rowW):avail/rowW;row.forEach(function(c){const w=Math.floor(c.ar*rowH*scale);c.el.style.width=w+`px`;c.el.style.height=Math.floor(rowH*scale)+`px`;});row=[];rowW=0;}'
        'Array.prototype.forEach.call(G.children,function(el){const ar=parseFloat(el.dataset.ar||`1.333`);const w=ar*rowH;if(rowW+w+gap*row.length>W&&row.length)flush(false);row.push({el:el,ar:ar});rowW+=w;});flush(true);}'
        'let layoutT=null;function scheduleLayout(){clearTimeout(layoutT);layoutT=setTimeout(layout,120);}'
        'window.addEventListener(`resize`,scheduleLayout);'
        'function render(list){G.innerHTML=list.map(function(m){return `<div class="card" data-z="`+m.zid+`" data-ar="`+(m.ar||1.333)+`"><img class="thumb" loading="lazy" src="api/odzip/thumb/`+m.zid+`" alt="" title="`+esc(m.title)+`"><button class="starbtn" data-star="`+m.zid+`" title="收藏">`+(m.star?`★`:`☆`)+`</button>`+(m.seen?`<span class="seendot"></span>`:``)+`</div>`;}).join(``)||`暂无图片`;'
        'G.querySelectorAll(`[data-z]`).forEach(function(c){c.onclick=function(e){if(e.target.dataset.star)return;openLb(c.dataset.z);};observer.observe(c);});'
        'G.querySelectorAll(`[data-star]`).forEach(function(b){b.onclick=function(e){e.stopPropagation();toggleStar(b.dataset.star,b);};});layout();}'
        'async function load(){const d=await (await fetch(`api/odbatch/state`)).json();'
        'if(d.busy){H.textContent=`正在获取新批次…`;setTimeout(load,2000);return;}'
        'items=d.items||[];'
        'H.innerHTML=`本批：`+esc((d.zips||[]).join(`、`))+` · 未看 `+d.unseen+`/`+d.total+` · 收藏 `+d.star.stars+`（待打包 `+d.star.pending+`）`+(d.star.last_pack?` · 上包 `+esc(d.star.last_pack):``);'
        'render(items);}'
        'async function toggleStar(zid,btn){const it=items.find(function(x){return x.zid===zid;});const ns=!(it&&it.star);'
        'await fetch(`api/odbatch/star`,{method:`POST`,headers:{"Content-Type":"application/json"},body:JSON.stringify({zid:zid,star:ns})});'
        'if(it)it.star=ns;btn.textContent=ns?`★`:`☆`;loadHead();}'
        'async function loadHead(){const d=await (await fetch(`api/odbatch/state`)).json();H.innerHTML=`本批：`+esc((d.zips||[]).join(`、`))+` · 未看 `+d.unseen+`/`+d.total+` · 收藏 `+d.star.stars+`（待打包 `+d.star.pending+`）`+(d.star.last_pack?` · 上包 `+esc(d.star.last_pack):``);}'
        'function queueSeen(zid){const it=items.find(function(x){return x.zid===zid;});if(!it||it.seen)return;it.seen=true;seenQ.push(zid);clearTimeout(seenT);seenT=setTimeout(flushSeen,800);}'
        'async function flushSeen(){if(!seenQ.length)return;const zids=seenQ;seenQ=[];await fetch(`api/odbatch/seen`,{method:`POST`,headers:{"Content-Type":"application/json"},body:JSON.stringify({zids:zids})});'
        'const unseen=items.filter(function(x){return !x.seen;}).length;loadHead();'
        'if(mode===`batch`&&unseen===0&&items.length){H.textContent=`本批看完，正在换新批次…`;await fetch(`api/odbatch/rotate`,{method:`POST`});setTimeout(load,1500);}}'
        'const visible=new Set();'
        'const observer=new IntersectionObserver(function(es){es.forEach(function(e){const zid=e.target.dataset.z;if(e.isIntersecting)visible.add(zid);else if(visible.has(zid)&&e.boundingClientRect.bottom<=0){visible.delete(zid);queueSeen(zid);}});},{threshold:0});'
        'window.addEventListener(`scroll`,function(){if(window.innerHeight+window.scrollY>=document.documentElement.scrollHeight-80){visible.forEach(function(z){queueSeen(z);});}},{passive:true});'
        'let zoom=1,tx=0,ty=0,drag=null;'
        'function openLb(zid){const lb=document.getElementById(`lb`),im=document.getElementById(`lbimg`);zoom=1;tx=0;ty=0;im.style.transform=``;im.dataset.z=zid;im.src=`api/odzip/thumb/`+zid;lb.style.display=`flex`;const pre=new Image();pre.onload=function(){if(im.dataset.z===zid)im.src=pre.src;};pre.src=`api/odbatch/img/`+zid;queueSeen(zid);}'
        'document.addEventListener(`keydown`,function(e){if(e.key===`Escape`)document.getElementById(`lb`).style.display=`none`;});'
        'const lbimg=document.getElementById(`lbimg`);'
        'lbimg.addEventListener(`wheel`,function(e){e.preventDefault();zoom=Math.max(1,Math.min(20,zoom*(e.deltaY<0?1.15:1/1.15)));if(zoom===1){tx=0;ty=0;}lbimg.style.transform=`translate(`+tx+`px,`+ty+`px) scale(`+zoom+`)`;},{passive:false});'
        'lbimg.addEventListener(`pointerdown`,function(e){drag={x:e.clientX,y:e.clientY,tx:tx,ty:ty};});'
        'lbimg.addEventListener(`pointermove`,function(e){if(!drag||zoom<=1)return;tx=drag.tx+e.clientX-drag.x;ty=drag.ty+e.clientY-drag.y;lbimg.style.transform=`translate(`+tx+`px,`+ty+`px) scale(`+zoom+`)`;});'
        'lbimg.addEventListener(`pointerup`,function(){drag=null;});'
        'document.getElementById(`rotateBtn`).onclick=async function(){await fetch(`api/odbatch/rotate`,{method:`POST`});setTimeout(load,1500);};'
        'document.getElementById(`packBtn`).onclick=async function(){await fetch(`api/odbatch/starpack`,{method:`POST`});loadHead();};'
        'document.getElementById(`starsBtn`).onclick=async function(){if(mode===`stars`){mode=`batch`;load();return;}mode=`stars`;const d=await (await fetch(`api/odbatch/stars`)).json();items=d.items||[];H.textContent=`收藏共 `+items.length+` 张`;render(items);};'
        'load();'
        '</script>')
    body = (
        '<style>.starbtn{position:absolute;top:6px;right:6px;border:none;background:rgba(0,0,0,.45);color:#ffd54a;font-size:18px;border-radius:8px;cursor:pointer;padding:2px 7px;z-index:3}'
        '.seendot{position:absolute;top:8px;left:8px;width:9px;height:9px;border-radius:50%;background:#4ade80;z-index:3}'
        '#grid{display:flex;flex-wrap:wrap;gap:6px;align-items:flex-start}'
        '.card{position:relative;overflow:hidden;border-radius:8px;background:#1a1a1e;flex:0 0 auto}'
        '.card img.thumb{width:100%;height:100%;object-fit:cover;display:block}</style>'
        '<div class="topbar"><h1>图片随机批次</h1>'
        '<a class="btn ghost" href="images/favlib">收藏美图</a>'
        '<a class="btn ghost" href="images/od">OD 图片包</a></div>'
        '<div id="head" style="margin:8px 0;font-size:13px;opacity:.85">加载中…</div>'
        '<div style="display:flex;gap:6px;margin-bottom:12px">'
        '<button type="button" id="rotateBtn">换一批</button>'
        '<button type="button" id="starsBtn">只看收藏</button>'
        '<button type="button" id="packBtn">立即打包收藏</button></div>'
        '<div id="grid"></div>'
        '<div id="lb" style="display:none;position:fixed;inset:0;background:rgba(5,6,10,.95);z-index:60;align-items:center;justify-content:center;overflow:hidden" onclick="if(event.target===this)this.style.display=`none`">'
        '<img id="lbimg" style="max-width:96vw;max-height:92vh;touch-action:none" alt=""></div>' + js)
    return _page("图片随机批次", body, base_href=base_href)


def page_music(params, base_href=""):
    try:
        page = max(1, int(params.get("page") or "1"))
    except Exception:
        page = 1
    q = (params.get("q") or "").strip()
    per = _MUSIC_PER_PAGE
    where, args = _music_where(q)
    with _db() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM entries e JOIN files f "
            "ON f.hash = e.hash WHERE " + " AND ".join(where),
            args).fetchone()[0]
        rows = conn.execute(
            _ENTRY_COLS + " WHERE " + " AND ".join(where)
            + " ORDER BY e.id DESC LIMIT ? OFFSET ?",
            args + [per, (page - 1) * per]).fetchall()
    cards = []
    for r in rows:
        meta = " · ".join(x for x in (
            r["artist"] or "", r["album"] or "",
            _fmt_duration(r["duration"] or 0),
            _fmt_size(r["size"] or 0)) if x)
        cards.append(
            '<div class="murow" data-id="%d">'
            '<img class="mucover" loading="lazy" src="%s" alt="">'
            '<div class="mumain"><span class="mut">%s</span>'
            '<span class="mum">%s</span></div>'
            '<button type="button" class="ghost mubtn play" '
            'data-id="%d">▶</button>'
            '<button type="button" class="ghost mubtn like%s" '
            'data-id="%d" title="喜欢">❤</button>'
            '<button type="button" class="ghost mubtn dis%s" '
            'data-id="%d" title="不喜欢">👎</button>'
            '<a class="btn ghost" href="watch/%d">详情</a></div>'
            % (r["id"], _esc(base_href + "thumb/" + r["hash"]),
               _esc(r["title"]), _esc(meta), r["id"],
               " on" if (r["mark"] or 0) == 1 else "", r["id"],
               " on" if (r["mark"] or 0) == 2 else "", r["id"],
               r["id"]))
    pages = max(1, (total + per - 1) // per)
    pager = ""
    if pages > 1:
        bits = []
        for n in range(1, pages + 1):
            qq = ("&q=" + urllib.parse.quote(q)) if q else ""
            bits.append("<strong>%d</strong>" % n if n == page else
                        '<a href="?page=%d%s">%d</a>' % (n, qq, n))
        pager = ('<div style="display:flex;gap:8px;'
                 'justify-content:center;margin:16px 0;'
                 'font-size:14px">' + " ".join(bits) + "</div>")
    bar = (
        '<div id="mubar">'
        '<div id="munow">未播放</div>'
        '<input type="range" id="museek" min="0" max="1000" '
        'value="0">'
        '<div class="murow2">'
        '<button type="button" id="muprev">⏮ 上一首</button>'
        '<button type="button" id="muplay">▶ 播放</button>'
        '<button type="button" id="munext">下一首 ⏭</button>'
        '<button type="button" class="ghost" id="mushuffle">'
        '🔀 随机：关</button>'
        '<span class="mutime" id="mutime">0:00 / 0:00</span>'
        '</div></div>'
        '<audio id="mplayer" preload="none"></audio>')
    js = ('<script>const MUQ='
          + json.dumps(q, ensure_ascii=False)
          + ';' + _MUSIC_JS + '</script>')
    body = (
        '<div class="muwrap">'
        '<div class="topbar"><h1>音乐</h1>'
        '<form class="search" method="get">'
        '<input type="search" name="q" value="%s" '
        'placeholder="搜索歌名 / 歌手 / 专辑">'
        '</form>'
        '<button type="button" id="mushuffleall">'
        '🔀 随机播放全部</button>'
        '<a class="btn ghost" href="music/od">OD 音乐包</a>'
        '<a class="btn ghost" href="./">← 资源库</a>'
        '<a class="btn ghost" href="upload">上传</a></div>'
        '<div style="margin-bottom:12px;font-size:13px">'
        '共 %d 首</div>'
        '<div class="mulist">%s</div>%s</div>%s%s'
        % (_esc(q), total, "".join(cards) or
           '<div class="muted">暂无音乐。</div>', pager, bar, js))
    return _page("音乐", body, extra_head=_MUSIC_CSS,
                 base_href=base_href)


_NOVEL_RESTORE_JS = (
    '<script>document.querySelectorAll(".nvrestore")'
    '.forEach(function(b){b.onclick=async function(){'
    'await fetch("api/novelzip/restore",{method:"POST",'
    'headers:{"Content-Type":"application/json"},'
    'body:JSON.stringify({zids:[b.dataset.zid]})});'
    'location.reload();};});</script>')


_NOVEL_DELALL_JS = (
    '<script>'
    'var DA=document.getElementById("nvdelall");'
    'if(DA){DA.onclick=async function(){'
    'var qs=location.search.replace(/^[?]/,"");'
    'if(!/(^|&)(q|f|genre|era|pov|meat|comp|band|author)=[^&]+/.test(qs)){alert("请先用筛选或搜索限定范围，再删除当前筛选全部。");return;}'
    'var r=await fetch("api/novelzip/mark-deleted-filter",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({params:qs,preview:true})});'
    'var j=await r.json();'
    'if(!j.ok){alert(j.message||"失败");return;}'
    'if(!j.count){alert("当前筛选没有可删除的书。");return;}'
    'var ov=document.getElementById("nvdelov");'
    'if(ov)ov.remove();'
    'ov=document.createElement("div");'
    'ov.id="nvdelov";'
    'ov.style.cssText="position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:80;display:flex;align-items:center;justify-content:center";'
    'var box=document.createElement("div");'
    'box.style.cssText="background:#171c27;border:1px solid #3a4a6b;border-radius:12px;max-width:640px;width:92%;max-height:80vh;display:flex;flex-direction:column;padding:16px";'
    'var h=document.createElement("div");'
    'h.textContent="将标记删除 "+j.count+" 本（只加墓碑，可恢复，不删文件）：";'
    'h.style.cssText="font-size:15px;margin-bottom:10px";'
    'var list=document.createElement("div");'
    'list.style.cssText="overflow:auto;flex:1;font-size:13.5px;line-height:1.7;color:#c8d0de;white-space:pre-wrap";'
    'list.textContent=j.titles.join("\n");'
    'var row=document.createElement("div");'
    'row.style.cssText="display:flex;gap:10px;margin-top:14px";'
    'var ok=document.createElement("button");'
    'ok.textContent="确认删除";'
    'ok.style.cssText="padding:8px 16px";'
    'var cancel=document.createElement("button");'
    'cancel.textContent="取消";'
    'cancel.style.cssText="padding:8px 16px";'
    'cancel.onclick=function(){ov.remove();};'
    'ok.onclick=async function(){'
    'if(!confirm("再次确认：标记删除 "+j.count+" 本？只加墓碑，可恢复，不删文件。"))return;'
    'var r2=await fetch("api/novelzip/mark-deleted-filter",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({params:qs,confirm:true})});'
    'var j2=await r2.json();'
    'ov.remove();'
    'alert(j2.ok?("已标记删除 "+j2.marked+" 本。"):(j2.message||"失败"));'
    'location.reload();};'
    'row.appendChild(ok);row.appendChild(cancel);'
    'box.appendChild(h);box.appendChild(list);box.appendChild(row);'
    'ov.appendChild(box);'
    'document.body.appendChild(ov);'
    '};}'
    '</script>')

_NOVELS_PER_PAGE = 20

_NOVELS_CSS = (
    "<style>"
    ".nvlist{display:flex;flex-direction:column;gap:8px}"
    ".nvrow{display:block;background:#171c27;border:1px solid #242c3f;"
    "border-radius:11px;padding:11px 13px;text-decoration:none}"
    ".nvrow:hover{border-color:#3a4a6b}"
    ".nvt{display:block;font-size:15px;line-height:1.45;color:#e8ebf1}"
    ".nvm{display:block;font-size:12.5px;color:#8b94a7;"
    "margin-top:3px;line-height:1.65}"
    ".nvmain{display:block;text-decoration:none;color:inherit}"
    ".nvbar{display:block;height:4px;background:#242c3f;border-radius:2px;margin-top:7px;overflow:hidden}"
    ".nvbar i{display:block;height:100%;background:#2f6fd0}"
    ".nvtabs{display:flex;gap:8px;margin:10px 0 12px;flex-wrap:wrap}"
    ".nvtabs a{background:#232a3a;border-radius:8px;padding:7px 12px;text-decoration:none;font-size:13.5px;color:#c8d0de}"
    ".nvtabs a.cur{background:#2f6fd0;color:#fff}"
    ".nvstar{background:#232a3a;border:1px solid #2c3750;border-radius:8px;color:#e8c15a;padding:7px 11px;font-size:14px;cursor:pointer}"
    ".pager{display:flex;gap:8px;align-items:center;"
    "flex-wrap:wrap;margin-top:14px}"
    ".pager a{background:#232a3a;border-radius:8px;"
    "padding:7px 12px;text-decoration:none;font-size:13.5px}"
    ".pgcur{background:#2f6fd0;color:#fff;border-radius:8px;"
    "padding:7px 12px;font-size:13.5px}"
    ".nvflt{background:#171c27;border:1px solid #242c3f;"
    "border-radius:11px;padding:12px;margin-bottom:12px;display:flex;"
    "gap:10px;flex-wrap:wrap;align-items:center}"
    ".nvf-cb{font-size:13px;color:#c8d0de;white-space:nowrap}"
    ".nvflt select{max-width:150px}"
    ".nvdup{font-size:12.5px;color:#7ea6e0}"
    ".nvbatchbar{display:flex;gap:8px;margin-bottom:12px;"
    "align-items:center;flex-wrap:wrap}"
    ".nvrate-b{color:#e8c15a}"
    "</style>")


def _split_summary(stats):
    """One-line split composition for a novel, from its
    split_stats dict. 'AI 定界 N 章' leads when AI settled
    any title; a split settled by rules alone reads '纯规则'."""
    if not isinstance(stats, dict):
        return ""
    ai = stats.get("ai") or 0
    rule = stats.get("rule") or 0
    fixed = stats.get("fixed") or 0
    mech = stats.get("mechanical") or 0
    rec = stats.get("recovered") or 0
    if not (ai or rule or fixed or mech):
        return ""
    if rule and not (ai or fixed or mech) and not rec:
        return "纯规则"
    segs = []
    if ai:
        segs.append("AI 定界 %d 章" % ai)
    if rule:
        segs.append("规则 %d 章" % rule)
    if fixed:
        segs.append("固定 %d 章" % fixed)
    if mech:
        segs.append("机械 %d 段" % mech)
    if rec:
        segs.append("找回章首 %d 章" % rec)
    return " · ".join(segs)


NOVEL_DELETED_FILE = os.path.join(DATA_DIR, "zipmeta",
                                  "novel_deleted.json")
_novel_deleted_cache = {"mtime": None, "set": set()}


def _novel_deleted():
    """Tombstone set of novel zids removed at the software
    layer (source-damaged books). The zips themselves are
    never modified; deleting a book only adds its zid here,
    and removing the entry restores it."""
    try:
        mt = os.path.getmtime(NOVEL_DELETED_FILE)
    except OSError:
        return set()
    if _novel_deleted_cache["mtime"] != mt:
        try:
            data = json.load(open(NOVEL_DELETED_FILE,
                                  encoding="utf-8"))
            _novel_deleted_cache["set"] = set(
                (data.get("deleted") or {}).keys())
        except Exception:
            _novel_deleted_cache["set"] = set()
        _novel_deleted_cache["mtime"] = mt
    return _novel_deleted_cache["set"]


# ------------------------------------------------------------ Novel taxonomy
# Controlled-vocabulary normalization over novel_tags.json.
# Computed once per (tags, taxonomy, catalog) mtime and cached in
# memory; per-request work is a dict lookup. Tag-derived
# dimensions (genre, era, pov, meat, completion) are empty for
# untagged books: no tags are generated for them. The length band
# is factual metadata from the known char count, so it is set for
# every book, tagged or not.
# Personal dimensions (rating, read status) live separately in
# novel_user.json and never touch the content tags.

NOVEL_TAXONOMY_FILE = os.path.join(DATA_DIR, "zipmeta",
                                   "novel_taxonomy.json")
NOVEL_USER_FILE = os.path.join(DATA_DIR, "zipmeta", "novel_user.json")
_NOVEL_TAXONOMY_CACHE = {"mtime": None, "data": None}
_NOVEL_NORM_CACHE = {"key": None, "map": {}}
_NOVEL_USER_CACHE = {"mtime": None, "data": None}
NOVEL_ZID_RE = re.compile(r"[0-9a-f]+:\d+")
NOVEL_USER_STATUSES = ("unread", "reading", "finished")
NOVEL_USER_STATUS_LABEL = {"unread": "未读", "reading": "在读",
                           "finished": "已读"}
NOVEL_SHORT_MAX = 50000
NOVEL_OPENING_CHARS = 1000
NOVEL_OPENING_LIST_CHARS = 200


def _novel_taxonomy():
    try:
        mt = os.path.getmtime(NOVEL_TAXONOMY_FILE)
    except OSError:
        return {}
    c = _NOVEL_TAXONOMY_CACHE
    if c["mtime"] != mt:
        try:
            with open(NOVEL_TAXONOMY_FILE, encoding="utf-8") as f:
                c["data"] = json.load(f)
        except Exception:
            c["data"] = {}
        c["mtime"] = mt
    return c["data"] or {}


def _novel_length_band(chars):
    tx = _novel_taxonomy()
    for b in tx.get("length_bands") or []:
        lo = b.get("min") or 0
        hi = b.get("max")
        if chars >= lo and (hi is None or chars < hi):
            return b.get("key") or "", b.get("label") or ""
    if chars < 50000:
        return "short", "短篇"
    if chars < 200000:
        return "medium", "中篇"
    if chars < 1000000:
        return "long", "长篇"
    return "xlong", "超长篇"


def _novel_tokens(text):
    s = re.sub(r"\s+", "", text or "")
    toks = set()
    for m in re.finditer(r"[A-Za-z0-9]+", s):
        w = m.group(0).lower()
        if len(w) > 1:
            toks.add(w)
    cj = re.sub(r"[^\u4e00-\u9fff]", "", s)
    for i in range(len(cj) - 1):
        toks.add(cj[i:i + 2])
    return toks


def _novel_norm_all():
    tx = _novel_taxonomy()
    tags_map = _json_map("novel_tags.json")
    mtimes = []
    for name in ("novel_tags.json", "novel_catalog.json"):
        try:
            mtimes.append(os.path.getmtime(os.path.join(
                DATA_DIR, "zipmeta", name)))
        except OSError:
            mtimes.append(0)
    try:
        mtimes.append(os.path.getmtime(NOVEL_TAXONOMY_FILE))
    except OSError:
        mtimes.append(0)
    key = tuple(mtimes)
    if _NOVEL_NORM_CACHE["key"] == key:
        return _NOVEL_NORM_CACHE["map"]
    gsyn = tx.get("genre_synonyms") or {}
    esyn = tx.get("era_synonyms") or {}
    gimpl = tx.get("genre_implied_era") or {}
    cmap = tx.get("completion_map") or {}
    mmap = tx.get("meat_map") or {}
    pmark = tx.get("pov_markers") or {}
    first_marks = pmark.get("first") or ["第一人称"]
    group_marks = pmark.get("group") or ["群像"]
    cat = {c["zid"]: c for c in _novel_catalog()}
    out = {}
    for zid, c in cat.items():
        rec = tags_map.get(zid) or {}
        tags = rec.get("tags") or []
        style = rec.get("style_tags") or []
        genres = []
        for t in tags:
            g = gsyn.get(t)
            if not g:
                continue
            for one in (g if isinstance(g, list) else [g]):
                if one not in genres:
                    genres.append(one)
            if len(genres) >= 2:
                break
        genres = genres[:2]
        if tags and not genres:
            genres = ["其他"]
        era = ""
        for t in tags:
            if t in esyn:
                era = esyn[t]
                break
        if not era and genres:
            era = gimpl.get(genres[0], "")
        if any(m in tags or m in style for m in first_marks):
            pov = "第一人称"
        elif any(m in tags or m in style for m in group_marks):
            pov = "群像"
        elif tags:
            pov = "第三人称"
        else:
            pov = ""
        chars = ((rec.get("metrics") or {}).get("chars")
                 or c.get("chars") or 0)
        band, band_label = _novel_length_band(chars)
        out[zid] = {
            "genres": genres, "era": era, "pov": pov,
            "meat": mmap.get(rec.get("meat_plot_ratio") or "", ""),
            "completion": cmap.get(rec.get("completion") or "", ""),
            "band": band, "band_label": band_label,
            "chars": chars, "nch": c.get("nch") or 0,
            "tags": set(tags), "style": set(style),
            "tokens": _novel_tokens(rec.get("summary") or ""),
            "title": c.get("title") or "",
            "author": c.get("author") or "",
        }
    _NOVEL_NORM_CACHE["key"] = key
    _NOVEL_NORM_CACHE["map"] = out
    return out


def _novel_user():
    try:
        mt = os.path.getmtime(NOVEL_USER_FILE)
    except OSError:
        return {}
    c = _NOVEL_USER_CACHE
    if c["mtime"] != mt:
        try:
            with open(NOVEL_USER_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(
                    data.get("items"), dict):
                data = data["items"]
            c["data"] = data if isinstance(data, dict) else {}
        except Exception:
            c["data"] = {}
        c["mtime"] = mt
    return c["data"] or {}


def _novel_user_save(data):
    tmp = NOVEL_USER_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, NOVEL_USER_FILE)
    try:
        os.chmod(NOVEL_USER_FILE, 0o644)
    except OSError:
        pass
    _NOVEL_USER_CACHE["mtime"] = None
    _NOVEL_USER_CACHE["data"] = dict(data)


def _novel_user_set(zid, rating=None, status=None):
    if not NOVEL_ZID_RE.fullmatch(zid or ""):
        raise ValueError("zid 非法。")
    data = dict(_novel_user())
    cur = dict(data.get(zid) or {})
    if rating is not None:
        r = int(rating)
        if r < 1 or r > 5:
            raise ValueError("评分须为 1-5。")
        cur["rating"] = r
    if status is not None:
        if status not in NOVEL_USER_STATUSES:
            raise ValueError("状态非法。")
        cur["status"] = status
    if not cur:
        raise ValueError("无更新。")
    cur["updated_at"] = time.time()
    data[zid] = cur
    _novel_user_save(data)
    return cur


def _novel_deleted_map():
    try:
        with open(NOVEL_DELETED_FILE, encoding="utf-8") as f:
            data = json.load(f)
        d = data.get("deleted") or {}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _novel_deleted_write(deleted):
    tmp = NOVEL_DELETED_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"deleted": deleted}, f, ensure_ascii=False)
    os.replace(tmp, NOVEL_DELETED_FILE)
    try:
        os.chmod(NOVEL_DELETED_FILE, 0o644)
    except OSError:
        pass
    _novel_deleted_cache["mtime"] = None


def _novel_mark_deleted(zids, reason=""):
    if isinstance(zids, str):
        zids = [zids]
    deleted = _novel_deleted_map()
    now = time.strftime("%Y-%m-%dT%H:%M:%S+08:00", time.localtime())
    n = 0
    for zid in zids:
        zid = str(zid or "").strip()
        if not NOVEL_ZID_RE.fullmatch(zid):
            continue
        if zid not in deleted:
            deleted[zid] = {"reason": (reason or "分类清理标记删除")[:200],
                            "ts": now}
            n += 1
    if n:
        _novel_deleted_write(deleted)
    return n


def _novel_restore(zids):
    if isinstance(zids, str):
        zids = [zids]
    deleted = _novel_deleted_map()
    n = 0
    for zid in zids:
        zid = str(zid or "").strip()
        if zid in deleted:
            del deleted[zid]
            n += 1
    if n:
        _novel_deleted_write(deleted)
    return n


def _novel_deleted_items():
    items = []
    titles = _novel_titles()
    tags_map = _json_map("novel_tags.json")
    for zid, info in sorted(_novel_deleted_map().items()):
        std = titles.get(zid) or {}
        tg = tags_map.get(zid) or {}
        items.append({
            "zid": zid,
            "title": std.get("title") or zid,
            "author": std.get("author") or "",
            "chars": (tg.get("metrics") or {}).get("chars") or 0,
            "reason": (info or {}).get("reason") or "",
            "ts": (info or {}).get("ts") or ""})
    return items


_TITLE_PUNCT_RE = re.compile(
    r"[\s\u3000\u00a0\u2000-\u200b"
    r"!\"#$%&'()*+,\-./:;<=>?@\[\\\]^_`{|}~"
    r"\u3001\u3002\u3008-\u3011\u3014\u3015\u301d\u301e"
    r"\uff01\uff08\uff09\uff0c\uff0e\uff1a\uff1b\uff1f"
    r"\u201c\u201d\u2018\u2019\u00b7\u2026\u2014]")


def _novel_title_norm(title):
    return _TITLE_PUNCT_RE.sub("", title or "").lower()


def _novel_author_norm(author):
    return re.sub(r"\s+", "", author or "").lower()


def _novel_dup_key(item):
    tkey = _novel_title_norm(item.get("title") or "")
    akey = _novel_author_norm(item.get("author") or "")
    base = (tkey + "|" + akey) if akey else tkey
    return hashlib.md5(base.encode("utf-8")).hexdigest()[:12]


def _novel_dup_group(members):
    best = 0
    for i in range(1, len(members)):
        if (members[i].get("chars") or 0) > \
                (members[best].get("chars") or 0):
            best = i
    rep = dict(members[best])
    rep["_dup_n"] = len(members)
    rep["_dup_members"] = members
    rep["_dup_key"] = _novel_dup_key(rep)
    return rep


def _novel_dup_groups(items):
    buckets = {}
    order = []
    for it in items:
        tkey = _novel_title_norm(it.get("title") or "")
        akey = _novel_author_norm(it.get("author") or "")
        if not tkey:
            key = ("__notitle__", it.get("zid") or "")
        elif akey:
            key = ("a", tkey, akey)
        else:
            key = ("t", tkey)
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(it)
    groups = []
    for key in order:
        members = buckets[key]
        if key[0] == "t" and len(members) > 1:
            members = sorted(members,
                             key=lambda m: m.get("chars") or 0)
            subs = []
            cur = [members[0]]
            anchor = members[0].get("chars") or 0
            for m in members[1:]:
                ch = m.get("chars") or 0
                if anchor and anchor * 0.8 <= ch <= anchor * 1.25:
                    cur.append(m)
                else:
                    subs.append(cur)
                    cur = [m]
                    anchor = ch
            subs.append(cur)
            for sub in subs:
                groups.append(_novel_dup_group(sub))
        else:
            groups.append(_novel_dup_group(members))
    return groups


def _novel_similar(zid, limit=6):
    norm_all = _novel_norm_all()
    me = norm_all.get(zid)
    if not me:
        return []
    deleted = _novel_deleted()
    my_genres = set(me["genres"])
    my_tags = me["tags"]
    my_toks = me["tokens"]
    scored = []
    for other_zid, nm in norm_all.items():
        if other_zid == zid or other_zid in deleted:
            continue
        score = 0.0
        same_author = bool(me["author"]
                           and nm["author"] == me["author"])
        if same_author:
            score += 100.0
        g_union = my_genres | set(nm["genres"])
        g_inter = my_genres & set(nm["genres"])
        if g_union:
            score += 40.0 * len(g_inter) / len(g_union)
        t_union = my_tags | nm["tags"]
        t_inter = my_tags & nm["tags"]
        if t_union:
            score += 20.0 * len(t_inter) / len(t_union)
        k_union = my_toks | nm["tokens"]
        k_inter = my_toks & nm["tokens"]
        if k_union:
            score += 10.0 * len(k_inter) / len(k_union)
        if me["era"] and nm["era"] == me["era"]:
            score += 2.0
        if me["band"] and nm["band"] == me["band"]:
            score += 1.0
        if score > 0:
            scored.append((score, same_author, other_zid, nm))
    scored.sort(key=lambda x: (-x[0], x[3]["title"]))
    return [{"zid": z, "title": nm["title"],
             "author": nm["author"], "chars": nm["chars"],
             "nch": nm["nch"], "score": round(s, 1),
             "same_author": sa}
            for s, sa, z, nm in scored[:limit]]


NOVEL_TITLES_FILE = os.path.join(DATA_DIR, "zipmeta",
                                 "novel_titles.json")
_novel_titles_cache = {"mtime": None, "map": {}}


def _novel_titles():
    """Standardized display titles {zid: {title, author}}.
    Metadata only: the zip members keep their original
    names and text untouched."""
    try:
        mt = os.path.getmtime(NOVEL_TITLES_FILE)
    except OSError:
        return {}
    if _novel_titles_cache["mtime"] != mt:
        try:
            _novel_titles_cache["map"] = json.load(
                open(NOVEL_TITLES_FILE, encoding="utf-8"))
        except Exception:
            _novel_titles_cache["map"] = {}
        _novel_titles_cache["mtime"] = mt
    return _novel_titles_cache["map"]


def _novel_catalog(refresh=False):
    """Flat catalog of the local novel zips: one entry per
    book with title, category, char count and chapter count
    from novel_meta. The catalog is a pure inventory: every
    book is listed, tombstoned ones flagged "deleted".
    Deletion is a display-time filter only -- writing
    novel_deleted.json never invalidates this cache and
    never triggers a rebuild.

    Rebuild happens only when the cache file is missing or
    unreadable, or on an explicit refresh
    (novels?refresh=1, POST /api/novelzip/refresh-catalog).
    A rebuild that yields zero books -- or under half of the
    previous count, which means the OBS / OneDrive listing
    failed rather than books really disappearing -- never
    overwrites the good cache.
    """
    cpath = os.path.join(DATA_DIR, "zipmeta", "novel_catalog.json")
    old_items = []
    try:
        with open(cpath, encoding="utf-8") as f:
            old_items = json.load(f).get("items") or []
    except Exception:
        old_items = []
    if (old_items and not refresh
            and "deleted" in (old_items[0] or {})):
        return old_items
    meta = {}
    with _db() as conn:
        for r in conn.execute(
                "SELECT hash, char_count, chapters FROM "
                "novel_meta WHERE hash LIKE 'odzip-%'"):
            try:
                nch = len(json.loads(r["chapters"] or "[]"))
            except Exception:
                nch = 0
            meta[r["hash"]] = (r["char_count"] or 0, nch)
    items = []
    deleted = _novel_deleted()
    _obs = _novel_obs_map()
    if _obs:
        _ziplist = [{"path": p} for p in sorted(_obs)]
    else:
        _ziplist = _odzip_index(ODZIP_DIRS["novels"])["zips"]
    for z in _ziplist:
        for m in _odzip_members(z["path"], "novels"):
            zid = m["zid"]
            chars, nch = meta.get("odzip-" + zid.replace(":", "_"), (0, 0))
            title = m["title"]
            if title.lower().endswith(".txt"):
                title = title[:-4]
            std = _novel_titles().get(zid) or {}
            items.append({"zid": zid,
                          "title": std.get("title") or title,
                          "author": std.get("author") or "",
                          "cat": m.get("cat") or "",
                          "chars": chars, "nch": nch,
                          "deleted": zid in deleted})
    if not items:
        return old_items
    if old_items and len(items) * 2 < len(old_items):
        return old_items
    try:
        with open(cpath, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f, ensure_ascii=False)
    except Exception:
        pass
    return items



def _novel_build_items(refresh=False):
    """Enriched inventory rows for the novels list: one row
    per catalog entry, tombstoned ones included and flagged
    "deleted". Shared by page_novels and the filter-wide
    mark-deleted API."""
    items = []
    with _db() as conn:
        states = {}
        try:
            for r in conn.execute(
                    "SELECT zid, chapter, percent, star, "
                    "updated_at FROM novel_zip_read"):
                states[r["zid"]] = r
        except Exception:
            pass
    _tags_all = _json_map("novel_tags.json")
    norm_all = _novel_norm_all()
    user_all = _novel_user()
    for c in _novel_catalog(refresh=refresh):
        st = states.get(c["zid"])
        nm = norm_all.get(c["zid"]) or {}
        us = user_all.get(c["zid"]) or {}
        pct = (st["percent"] or 0) if st else 0
        ustatus = us.get("status") or ""
        if not ustatus:
            if pct >= 99.5:
                ustatus = "finished"
            elif st is not None and ((st["chapter"] or 0) or pct):
                ustatus = "reading"
            else:
                ustatus = "unread"
        items.append({
            "src": "od", "zid": c["zid"],
            "title": c["title"], "author": c.get("author") or "",
            "cat": c["cat"],
            "chars": c["chars"], "nch": c["nch"],
            "rchap": st["chapter"] if st else None,
            "pct": pct,
            "upd": (st["updated_at"] or 0) if st else 0,
            "meta_ts": (_tags_all.get(c["zid"]) or {}).get(
                "updated_at") or 0,
            "star": bool(st["star"]) if st else False,
            "mark": None,
            "genres": nm.get("genres") or [],
            "era": nm.get("era") or "",
            "pov": nm.get("pov") or "",
            "meat": nm.get("meat") or "",
            "completion": nm.get("completion") or "",
            "band": nm.get("band") or "",
            "band_label": nm.get("band_label") or "",
            "rating": us.get("rating") or 0,
            "ustatus": ustatus,
            "deleted": bool(c.get("deleted"))})
    _del = _novel_deleted()
    for _i in items:
        _i["deleted"] = _i["zid"] in _del
    return items


def _novel_apply_filters(items, params):
    """Apply the novels list search / tab / dimension
    filters to enriched rows. Shared by page_novels and
    the filter-wide mark-deleted API so the two can never
    disagree about which books a filter selects."""
    q = (params.get("q") or "").strip()
    flt = params.get("f") or "all"
    if flt not in ("all", "reading", "star", "unread", "finished",
                   "deleted"):
        flt = "all"
    genres_q = [g for g in (params.get("genre") or "").split(",") if g]
    era_q = (params.get("era") or "").strip()
    pov_q = (params.get("pov") or "").strip()
    meat_q = (params.get("meat") or "").strip()
    comp_q = (params.get("comp") or "").strip()
    band_q = (params.get("band") or "").strip()
    author_q = (params.get("author") or "").strip()
    sort_q = params.get("sort") or ""
    if sort_q not in ("chars_desc", "chars_asc"):
        sort_q = ""
    if flt == "deleted":
        items = [i for i in items if i.get("deleted")]
    else:
        items = [i for i in items if not i.get("deleted")]
    if q:
        items = [i for i in items
                 if q in i["title"] or q in i["cat"]
                 or q in i.get("author", "")]
    if flt == "reading":
        items = [i for i in items if i["ustatus"] == "reading"]
    elif flt == "star":
        items = [i for i in items if i["star"]]
    elif flt == "unread":
        items = [i for i in items if i["ustatus"] == "unread"]
    elif flt == "finished":
        items = [i for i in items if i["ustatus"] == "finished"]
    if genres_q:
        gs = set(genres_q)
        items = [i for i in items if gs & set(i["genres"])]
    if era_q:
        items = [i for i in items if i["era"] == era_q]
    if pov_q:
        items = [i for i in items if i["pov"] == pov_q]
    if meat_q:
        items = [i for i in items if i["meat"] == meat_q]
    if comp_q:
        items = [i for i in items if i["completion"] == comp_q]
    if band_q:
        items = [i for i in items if i["band"] == band_q]
    if author_q:
        items = [i for i in items if i["author"] == author_q]
    if sort_q == "chars_desc":
        items.sort(key=lambda i: (-(i["chars"] or 0), i["title"]))
    elif sort_q == "chars_asc":
        items.sort(key=lambda i: ((i["chars"] or 0), i["title"]))
    else:
        items.sort(key=lambda i: (-i["meta_ts"],
                                  0 if i["upd"] else 1,
                                  -i["upd"], i["title"]))
    return items


def page_novels(params, base_href=""):
    q = (params.get("q") or "").strip()
    flt = params.get("f") or "all"
    if flt not in ("all", "reading", "star", "unread", "finished", "deleted"):
        flt = "all"
    show_deleted = (params.get("show_deleted") or "") == "1"
    refresh = (params.get("refresh") or "") == "1"
    genres_q = [g for g in (params.get("genre") or "").split(",") if g]
    era_q = (params.get("era") or "").strip()
    pov_q = (params.get("pov") or "").strip()
    meat_q = (params.get("meat") or "").strip()
    comp_q = (params.get("comp") or "").strip()
    band_q = (params.get("band") or "").strip()
    author_q = (params.get("author") or "").strip()
    sort_q = params.get("sort") or ""
    if sort_q not in ("chars_desc", "chars_asc"):
        sort_q = ""
    expand = set(x for x in (params.get("expand") or "").split(",") if x)
    try:
        page = int(params.get("p") or 1)
    except Exception:
        page = 1
    per = 30
    if show_deleted:
        ditems = _novel_deleted_items()
        rows_html = []
        for d in ditems:
            meta = " · ".join(x for x in (
                d.get("author") or "",
                _fmt_wchars(d.get("chars") or 0),
                d.get("reason") or "", d.get("ts") or "") if x)
            rows_html.append(
                '<div class="nvrow"><span class="nvt">%s</span>'
                '<span class="nvm">%s</span>'
                '<div class="nvacts">'
                '<button type="button" class="nvrestore" '
                'data-zid="%s">恢复</button></div></div>'
                % (_esc(d["title"]), _esc(meta), d["zid"]))
        body = ('<div class="topbar"><h1>已删除的小说</h1>'
                '<a class="btn ghost" href="novels">← 小说库</a></div>'
                '<div class="muted">软删除：只加墓碑，不删文件；'
                '恢复后重新出现。</div>'
                '<div class="nvlist">%s</div>%s'
                % ("".join(rows_html) or
                   '<div class="muted">暂无已删除。</div>',
                   _NOVEL_RESTORE_JS))
        return _page("已删除的小说", body,
                     extra_head=_NOVELS_CSS, base_href=base_href)
    items = _novel_build_items(refresh=refresh)
    _tags_all = _json_map("novel_tags.json")
    _live = [i for i in items if not i.get("deleted")]
    n_deleted = sum(1 for i in items if i.get("deleted"))
    author_counts = {}
    for i in _live:
        if i["author"]:
            author_counts[i["author"]] = \
                author_counts.get(i["author"], 0) + 1
    authors_sorted = sorted(author_counts.items(),
                            key=lambda kv: (-kv[1], kv[0]))
    n_reading = sum(1 for i in _live if i["ustatus"] == "reading")
    n_star = sum(1 for i in _live if i["star"])
    n_unread = sum(1 for i in _live if i["ustatus"] == "unread")
    n_finished = sum(1 for i in _live if i["ustatus"] == "finished")
    items = _novel_apply_filters(items, params)
    total_books = len(items)
    groups = _novel_dup_groups(items)
    total_groups = len(groups)
    rows = []
    for g in groups:
        if len(g["_dup_members"]) == 1 or g["_dup_key"] in expand:
            for m in g["_dup_members"]:
                m["_dup_expanded"] = len(g["_dup_members"]) > 1
            rows.extend(g["_dup_members"])
        else:
            rows.append(g)
    total = len(rows)
    pages = max(1, (total + per - 1) // per)
    page = min(max(1, page), pages)
    chunk = rows[(page - 1) * per:page * per]

    def _furl(pagenum, over=None):
        qq = {"p": str(pagenum)}
        if flt != "all":
            qq["f"] = flt
        if q:
            qq["q"] = q
        if genres_q:
            qq["genre"] = ",".join(genres_q)
        if era_q:
            qq["era"] = era_q
        if pov_q:
            qq["pov"] = pov_q
        if meat_q:
            qq["meat"] = meat_q
        if comp_q:
            qq["comp"] = comp_q
        if band_q:
            qq["band"] = band_q
        if author_q:
            qq["author"] = author_q
        if sort_q:
            qq["sort"] = sort_q
        if expand:
            qq["expand"] = ",".join(sorted(expand))
        if over:
            for k, v in over.items():
                if v:
                    qq[k] = v
                else:
                    qq.pop(k, None)
        return base_href + "novels?" + urllib.parse.urlencode(qq)

    def _plink(n, label, ff=None):
        over = {}
        if ff is not None:
            over["f"] = ff
        return '<a href="%s">%s</a>' % (_furl(n, over), label)

    html_items = []
    for i in chunk:
        bits = []
        if i.get("author"):
            bits.append(i["author"])
        if i["cat"]:
            bits.append(i["cat"])
        bits.append(_fmt_wchars(i["chars"]))
        bits.append("%d 章" % i["nch"])
        if i.get("genres"):
            bits.append("/".join(i["genres"]))
        if i.get("era"):
            bits.append(i["era"])
        if i.get("band_label"):
            bits.append(i["band_label"])
        if i.get("completion"):
            bits.append(i["completion"])
        if i["rchap"] is not None and (i["rchap"] > 0
                                       or i["pct"] > 0):
            seg = "读到第 %d 章" % (i["rchap"] + 1)
            if i["pct"]:
                seg += " · 已读 %.0f%%" % i["pct"]
            bits.append(seg)
        if i.get("rating"):
            bits.append("评分 %d/5" % i["rating"])
        if i.get("ustatus") == "finished":
            bits.append("已读完")
        if i.get("_dup_expanded"):
            bits.append("同名版本")
        bar = ""
        if i["pct"]:
            bar = ('<span class="nvbar"><i style="width:%.0f%%">'
                   '</i></span>' % min(100, i["pct"]))
        if i["src"] == "lib":
            href = "read/%d" % i["eid"]
            stt = i["mark"]
            acts = ('<div class="nvacts">'
                    '<button type="button" class="nv-mark%s" '
                    'data-eid="%d" data-act="candidate">%s</button>'
                    '<button type="button" class="nv-mark ghost%s" '
                    'data-eid="%d" data-act="dropped">%s</button>'
                    '<span class="nvst"%s>笔记 · %s</span></div>'
                    % (" cur" if stt == "candidate" else "",
                       i["eid"],
                       "已收藏" if stt == "candidate" else "收藏",
                       " cur" if stt == "dropped" else "",
                       i["eid"],
                       "已拉黑" if stt == "dropped" else "黑名单",
                       "" if stt else ' style="display:none"',
                       _esc(_NOTE_STATUS_LABEL.get(stt, ""))))
        else:
            href = base_href + "novels/detail/" + i["zid"]
            acts = ('<div class="nvacts">'
                    '<input type="checkbox" class="nvcheck" '
                    'value="%s">'
                    '<button type="button" class="nvstar" '
                    'data-zid="%s" data-star="%d">%s</button></div>'
                    % (i["zid"], i["zid"], 1 if i["star"] else 0,
                       "★" if i["star"] else "☆"))
        if flt == "deleted":
            acts = ('<div class="nvacts">'
                    '<button type="button" class="nvrestore" '
                    'data-zid="%s">恢复</button></div>' % i["zid"])
        extra = ""
        tg = _tags_all.get(i["zid"]) or {}
        summ = tg.get("summary") or ""
        if summ:
            extra = ('<span class="nvx">%s</span>'
                     % _esc(summ[:72]))
        extra += ('<span class="nvopen" '
                  'data-zid="%s"></span>' % i["zid"])
        dup = ""
        if i.get("_dup_n", 1) > 1:
            if i["_dup_key"] in expand:
                dup = ('<a class="nvdup" href="%s">收起版本</a>'
                       % _furl(page, {"expand": ",".join(
                           sorted(expand - {i["_dup_key"]}))}))
            else:
                dup = ('<a class="nvdup" href="%s">×%d 版本</a>'
                       % (_furl(page, {"expand": ",".join(
                           sorted(expand | {i["_dup_key"]}))}),
                          i["_dup_n"]))
        html_items.append(
            '<div class="nvrow"><a class="nvmain" href="%s">'
            '<span class="nvt">%s</span>'
            '<span class="nvm">%s</span>%s%s</a>%s%s</div>'
            % (href, _esc(i["title"]),
               _esc(" · ".join(bits)), extra, bar, acts, dup))
    tabs = ('<style>.nvx{display:block;font-size:12.5px;color:#9fb4d8;margin-top:3px;line-height:1.55}.nvtest-h{font-size:15px;margin:14px 0 8px;color:#dfe5f0}.nvopen{display:block;font-size:12.5px;color:#b9c6da;margin-top:3px;line-height:1.55}</style><div class="nvtabs">'
            '<a href="%s"%s>全部 %d</a>'
            '<a href="%s"%s>继续阅读 %d</a>'
            '<a href="%s"%s>收藏 %d</a>'
            '<a href="%s"%s>未读 %d</a>'
            '<a href="%s"%s>已读完 %d</a>'
            '<a href="%s"%s>已删除 %d</a></div>'
            % (_plink(1, "", "all").split('"')[1],
               ' class="cur"' if flt == "all" else "", total_books,
               _plink(1, "", "reading").split('"')[1],
               ' class="cur"' if flt == "reading" else "",
               n_reading,
               _plink(1, "", "star").split('"')[1],
               ' class="cur"' if flt == "star" else "", n_star,
               _plink(1, "", "unread").split('"')[1],
               ' class="cur"' if flt == "unread" else "", n_unread,
               _plink(1, "", "finished").split('"')[1],
               ' class="cur"' if flt == "finished" else "",
               n_finished,
               _plink(1, "", "deleted").split('"')[1],
               ' class="cur"' if flt == "deleted" else "",
               n_deleted))

    def _opts(options, cur, all_label):
        out = []
        if all_label:
            out.append('<option value="">%s</option>' % all_label)
        for o in options:
            if isinstance(o, (list, tuple)):
                val, lab = o[0], o[1]
            else:
                val, lab = o, o
            out.append('<option value="%s"%s>%s</option>'
                       % (_esc(val), ' selected' if val == cur else "",
                          _esc(lab)))
        return "".join(out)

    tx = _novel_taxonomy()
    genre_boxes = "".join(
        '<label class="nvf-cb"><input type="checkbox" '
        'name="genre" value="%s"%s> %s</label>'
        % (_esc(g), " checked" if g in genres_q else "", _esc(g))
        for g in (tx.get("genres") or []))
    author_opts = ['<option value="">全部作者</option>']
    for a, n in authors_sorted:
        author_opts.append(
            '<option value="%s"%s>%s (%d)</option>'
            % (_esc(a), ' selected' if a == author_q else "",
               _esc(a), n))
    filter_html = (
        '<form class="nvflt" id="nvfilter" method="get">'
        '<input type="hidden" id="genreJoined" name="genre" '
        'value="" disabled>'
        '<input type="hidden" name="q" value="%s">'
        '<input type="hidden" name="f" value="%s">'
        '<span class="nvf-cb">题材：</span>%s'
        '<select name="era">%s</select>'
        '<select name="pov">%s</select>'
        '<select name="meat">%s</select>'
        '<select name="comp">%s</select>'
        '<select name="band">%s</select>'
        '<select name="author">%s</select>'
        '<select name="sort">%s</select>'
        '<button type="submit">筛选</button>'
        '<a class="btn ghost" href="novels">清除</a></form>'
        % (_esc(q), flt, genre_boxes,
           _opts(tx.get("eras") or [], era_q, "时代"),
           _opts(tx.get("povs") or [], pov_q, "视角"),
           _opts(tx.get("meats") or [], meat_q, "感情线"),
           _opts(tx.get("completions") or [], comp_q, "完结状态"),
           _opts([("short", "短篇 <5万"), ("medium", "中篇 5-20万"),
                  ("long", "长篇 20-100万"),
                  ("xlong", "超长篇 >100万")], band_q, "篇幅"),
           "".join(author_opts),
           _opts([("", "默认排序"), ("chars_desc", "字数从多到少"),
                  ("chars_asc", "字数从少到多")], sort_q, "")))
    if flt == "deleted":
        batch_html = (
            '<div class="nvbatchbar">'
            '<span class="muted">已删除 %d 本 · 只加墓碑，'
            '可恢复，不删文件。</span>'
            '<a class="btn ghost" href="novels">← 回小说库</a>'
            '</div>' % n_deleted) + _NOVEL_RESTORE_JS
    else:
        batch_html = (
            '<div class="nvbatchbar">'
            '<button type="button" id="nvall">全选本页</button>'
            '<button type="button" id="nvdel" class="danger">'
            '标记删除所选</button>'
            '<button type="button" id="nvdelall" class="danger">'
            '删除当前筛选全部</button>'
            '<span class="muted">勾选行尾复选框批量标记删除'
            '（软删除，可恢复，不删文件）</span>'
            '<a class="btn ghost" href="novels?show_deleted=1">'
            '已删除</a></div>')
    pager = ""
    if total:
        nav = []
        if page > 1:
            nav.append(_plink(page - 1, "← 上一页"))
        nums = sorted(set(
            [1, pages] + [n for n in range(page - 2, page + 3)
                          if 1 <= n <= pages]))
        last = 0
        for n in nums:
            if n - last > 1:
                nav.append('<span class="muted">…</span>')
            if n == page:
                nav.append('<span class="pgcur">%d</span>' % n)
            else:
                nav.append(_plink(n, "%d" % n))
            last = n
        if page < pages:
            nav.append(_plink(page + 1, "下一页 →"))
        pager = ('<div class="pager">%s</div>'
                 '<div class="muted" style="margin-top:6px">'
                 '第 %d / %d 页 · 共 %d 组 %d 本</div>'
                 % (" ".join(nav), page, pages, total_groups,
                    total_books))
    star_js = (
        '<script>document.querySelectorAll(".nvstar")'
        '.forEach(function(b){b.onclick=async function(){'
        'var st=b.dataset.star==="1"?0:1;'
        'b.dataset.star=String(st);'
        'b.textContent=st?"★":"☆";'
        'await fetch("api/novelzip/star",{method:"POST",'
        'headers:{"Content-Type":"application/json"},'
        'body:JSON.stringify({zid:b.dataset.zid,star:st})});'
        '};});</script>')
    extra_js = (
        '<script>'
        'var FF=document.getElementById("nvfilter");'
        'if(FF){FF.addEventListener("submit",function(ev){'
        'var gs=[];'
        'FF.querySelectorAll(\'input[name="genre"]:checked\')'
        '.forEach(function(c){gs.push(c.value);});'
        'var h=document.getElementById("genreJoined");'
        'if(gs.length){h.value=gs.join(",");h.disabled=false;}'
        'else{h.disabled=true;}'
        'FF.querySelectorAll(\'input[name="genre"][type="checkbox"]\')'
        '.forEach(function(c){c.disabled=true;});'
        '});}'
        'var AL=document.getElementById("nvall");'
        'if(AL){AL.onclick=function(){'
        'var cs=document.querySelectorAll(".nvcheck");'
        'var any=false;'
        'cs.forEach(function(c){if(!c.checked)any=true;});'
        'cs.forEach(function(c){c.checked=any;});};}'
        'var DL=document.getElementById("nvdel");'
        'if(DL){DL.onclick=async function(){'
        'var z=[];var ts=[];'
        'document.querySelectorAll(".nvcheck:checked")'
        '.forEach(function(c){z.push(c.value);'
        'var r=c.closest(".nvrow");'
        'if(r){var t=r.querySelector(".nvt");'
        'if(t)ts.push(t.textContent);}});'
        'if(!z.length){alert("先勾选要删除的书。");return;}'
        'var msg="标记删除 "+z.length+" 本？只加墓碑，'
        '可恢复，不删文件。\\n"+ts.slice(0,10).join("\\n");'
        'if(z.length>10)msg+="\\n……等 "+z.length+" 本";'
        'if(!confirm(msg))return;'
        'if(!confirm("再次确认：标记删除 "+z.length+" 本？'
        '只加墓碑，可恢复，不删文件。"))return;'
        'await fetch("api/novelzip/mark-deleted",{method:"POST",'
        'headers:{"Content-Type":"application/json"},'
        'body:JSON.stringify({zids:z})});'
        'location.reload();};}'
        'var OPs=document.querySelectorAll(".nvopen");'
        'if(OPs.length){var zs=[];'
        'OPs.forEach(function(s){zs.push(s.dataset.zid);});'
        'fetch("api/novelzip/openings?zids="+encodeURIComponent(zs.join(",")))'
        '.then(function(r){return r.json();})'
        '.then(function(j){if(!j.ok)return;'
        'OPs.forEach(function(s){var t=(j.openings||{})'
        '[s.dataset.zid];'
        'if(t){s.textContent="开头："+t.slice(0,200);}});})'
        '.catch(function(){});}'
        '</script>')
    extra_js += _NOVEL_DELALL_JS
    body = (
        '<div class="topbar"><h1>小说库</h1>'
        '<form class="search" method="get">'
        '<input type="search" name="q" value="%s" '
        'placeholder="搜索书名/分类">'
        '</form>'
        '<a class="btn ghost" href="./">← 资源库</a>'
        '<a class="btn ghost" href="notes">备注页</a>'
        '<a class="btn ghost" href="novels?refresh=1">刷新目录</a></div>'
        '%s%s<div class="nvlist">%s</div>%s%s%s%s'
        % (_esc(q), tabs, filter_html + batch_html,
           "".join(html_items) or
           '<div class="muted">暂无小说。</div>',
           pager, _NOVELS_MARK_JS, star_js, extra_js))
    return _page("小说库", body,
                 extra_head=_NOVELS_CSS + _MARK_CSS,
                 base_href=base_href)


# ------------------------------------------------------------ Novel notes
# Standalone notebook, deliberately NOT bound to the library:
# novel_notes has no foreign key to entries, so deleting a book
# never touches a note, and books that were never imported can
# be noted too. Statuses follow the user's four-pool frame.
# unrated is a legitimate permanent state: no badges, no
# progress bars, no nagging copy anywhere on the page. The
# candidate/reading caps are soft hints only, never a save gate.

_NOTE_STATUSES = (
    ("unrated", "未评估"),
    ("candidate", "候选"),
    ("reading", "在读"),
    ("favorite", "精品"),
    ("dropped", "不再推荐"),
)
_NOTE_STATUS_LABEL = dict(_NOTE_STATUSES)
_NOTE_LIKE_TAGS = ("人物塑造", "世界观", "节奏", "情绪体验")
_NOTE_CAPS = {"candidate": 30, "reading": 3}
_NOTES_PER_PAGE = 20

_NOTES_CSS = (
    "<style>"
    ".ntchips{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px}"
    ".ntchip{background:#232a3a;border-radius:999px;padding:6px 13px;"
    "text-decoration:none;font-size:13.5px;color:#c6ccd9}"
    ".ntchip.on{background:#2f6fd0;color:#fff}"
    ".ntcard{background:#171c27;border:1px solid #242c3f;"
    "border-radius:12px;padding:13px 15px;margin-bottom:10px}"
    ".ntcard .nt-t{font-size:16px;font-weight:600;color:#e8ebf1;"
    "line-height:1.45}"
    ".ntcard .nt-t a{color:#7ea6e0;text-decoration:none}"
    ".ntcard .nt-m{font-size:12.5px;color:#8b94a7;margin-top:3px;"
    "line-height:1.7}"
    ".ntcard .nt-note{font-size:14px;line-height:1.75;"
    "color:#d6dcea;margin-top:7px;white-space:pre-wrap;"
    "word-break:break-word}"
    ".ntst{display:inline-block;border-radius:5px;padding:1px 8px;"
    "font-size:12px;margin-left:8px;vertical-align:2px}"
    ".st-unrated{background:#2c3446;color:#aeb8cc}"
    ".st-candidate{background:#274b73;color:#a9ccff}"
    ".st-reading{background:#6b5410;color:#ffd97a}"
    ".st-favorite{background:#5d2a5e;color:#f0b6f5}"
    ".st-dropped{background:#4a2323;color:#ff9c9c}"
    ".ntlike{display:inline-block;background:#1d2b1f;"
    "color:#9fd49a;border-radius:5px;padding:1px 7px;"
    "font-size:12px;margin-right:5px}"
    ".ntacts{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}"
    ".ntacts button{padding:7px 13px;font-size:13px}"
    ".ntacts button.cur{outline:2px solid #7ea6e0}"
    ".ntform label{display:block;font-size:13px;color:#8b94a7;"
    "margin:10px 0 4px}"
    ".ntform input[type=text], .ntform textarea,"
    " .ntform select{width:100%}"
    ".ntform textarea{min-height:64px;resize:vertical}"
    ".ntlikes{display:flex;gap:14px;flex-wrap:wrap;margin-top:4px}"
    ".ntlikes label{display:inline-flex;gap:5px;"
    "align-items:center;margin:0;color:#d6dcea;font-size:14px}"
    "</style>")


def _note_get(note_id):
    try:
        nid = int(note_id)
    except Exception:
        return None
    with _db() as conn:
        return conn.execute(
            "SELECT * FROM novel_notes WHERE id = ?",
            (nid,)).fetchone()


def _note_clean_fields(data):
    status = (data.get("status") or "unrated").strip()
    if status not in _NOTE_STATUS_LABEL:
        status = "unrated"
    tags = data.get("like_tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",")]
    tags = [t for t in tags if t in _NOTE_LIKE_TAGS]
    return {
        "title": (data.get("title") or "").strip()[:200],
        "author": (data.get("author") or "").strip()[:100],
        "status": status,
        "note": (data.get("note") or "").strip()[:4000],
        "dislike_reason": (data.get("dislike_reason")
                           or "").strip()[:2000],
        "like_tags": json.dumps(tags, ensure_ascii=False),
        "like_text": (data.get("like_text") or "").strip()[:2000],
        "link": (data.get("link") or "").strip()[:1000],
    }


def _note_public(r):
    try:
        tags = json.loads(r["like_tags"] or "[]")
    except Exception:
        tags = []
    if not isinstance(tags, list):
        tags = []
    return {
        "id": r["id"], "title": r["title"],
        "author": r["author"], "status": r["status"],
        "status_label": _NOTE_STATUS_LABEL.get(
            r["status"], r["status"]),
        "note": r["note"],
        "dislike_reason": r["dislike_reason"],
        "like_tags": tags, "like_text": r["like_text"],
        "link": r["link"], "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }



def _note_read_id(link):
    """Entry id embedded in a reader-page link, else None. Lets the
    same book match its note even when the stored link carries a
    different host/prefix than the current visit."""
    clean = (link or "").split("?")[0].split("#")[0].rstrip("/")
    m = re.search(r"(?:^|/)read/(\d+)$", clean)
    return int(m.group(1)) if m else None


def _note_by_link(link):
    """Existing note for a link: exact match first, then same
    reader entry id. Manual notes without a link never match."""
    if not link:
        return None
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM novel_notes WHERE link = ? "
            "ORDER BY id LIMIT 1", (link,)).fetchone()
        if row is not None:
            return row
        rid = _note_read_id(link)
        if rid is None:
            return None
        for r in conn.execute(
                "SELECT * FROM novel_notes WHERE link != '' "
                "ORDER BY id").fetchall():
            if _note_read_id(r["link"]) == rid:
                return r
    return None


def _note_mark_map(entry_ids):
    """{entry_id: note status} for books that already have a note,
    matched through the reader link stored on the note."""
    want = set()
    for i in entry_ids:
        try:
            want.add(int(i))
        except Exception:
            pass
    out = {}
    if not want:
        return out
    with _db() as conn:
        for r in conn.execute(
                "SELECT * FROM novel_notes WHERE link != '' "
                "ORDER BY id").fetchall():
            rid = _note_read_id(r["link"])
            if rid in want and rid not in out:
                out[rid] = r["status"]
    return out


_MARK_CSS = (
    "<style>"
    ".nvmain{display:block;text-decoration:none}"
    ".nvacts{display:flex;gap:8px;align-items:center;"
    "margin-top:9px}"
    ".nv-mark{padding:6px 13px;font-size:13px}"
    ".nv-mark.cur{outline:2px solid #7ea6e0}"
    ".nvst{font-size:12.5px;color:#8b94a7}"
    ".nvtoast{position:fixed;left:50%;bottom:26px;"
    "transform:translateX(-50%);background:#2f6fd0;color:#fff;"
    "padding:9px 18px;border-radius:999px;font-size:14px;"
    "display:none;z-index:60;"
    "box-shadow:0 4px 18px rgba(0,0,0,.4)}"
    ".bsrow{display:flex;gap:8px;align-items:center;"
    "padding:9px 0;border-bottom:1px solid #242c3f}"
    ".bsrow:last-child{border-bottom:none}"
    ".bsinfo{flex:1;min-width:0}"
    ".bst{font-size:15px;color:#e8ebf1;line-height:1.4}"
    ".bs-mark{padding:6px 13px;font-size:13px}"
    ".bs-mark.cur{outline:2px solid #7ea6e0}"
    ".ntdet>summary{cursor:pointer;font-size:15.5px;"
    "font-weight:600;color:#e8ebf1;padding:2px 0}"
    ".ntdet .ntform{margin-top:6px}"
    ".nt-nedit{margin-top:7px;display:flex;gap:8px;"
    "align-items:center;flex-wrap:wrap}"
    ".nt-nbox{display:inline-flex;gap:8px;align-items:center}"
    ".nt-ninput{min-width:220px}"
    "</style>")

_NOVELS_MARK_JS = (
    '<script>'
    'function nvToast(t){let el=document.getElementById'
    '("nvtoast");if(!el){el=document.createElement("div");'
    'el.id="nvtoast";el.className="nvtoast";'
    'document.body.appendChild(el);}'
    'el.textContent=t;el.style.display="block";'
    'clearTimeout(el._t);'
    'el._t=setTimeout(function(){el.style.display="none";}'
    ',1800);}'
    'document.querySelectorAll(".nv-mark").forEach('
    'function(b){b.onclick=async function(){'
    'const eid=b.dataset.eid;'
    'const row=b.closest(".nvrow");'
    'const title=row.querySelector(".nvt").textContent;'
    'const link=new URL("read/"+eid,location.href).href;'
    'const r=await fetch("api/notes/mark",{method:"POST",'
    'headers:{"Content-Type":"application/json"},'
    'body:JSON.stringify({title:title,link:link,'
    'status:b.dataset.act})});'
    'const j=await r.json();'
    'if(!j.ok){nvToast(j.message||"失败");return;}'
    'row.querySelectorAll(".nv-mark").forEach(function(x){'
    'const on=x.dataset.act===j.status;'
    'x.classList.toggle("cur",on);'
    'x.textContent=on?(j.status==="candidate"?"已收藏"'
    ':"已拉黑"):(x.dataset.act==="candidate"?"收藏"'
    ':"黑名单");});'
    'const st=row.querySelector(".nvst");'
    'if(st){st.textContent="笔记 · "+j.status_label;'
    'st.style.display="";}'
    'nvToast(j.status==="candidate"?"已收藏到备注页"'
    ':"已加入黑名单");};});'
    '</script>')


def page_notes(params, base_href=""):
    q = (params.get("q") or "").strip()
    st = (params.get("st") or "").strip()
    if st not in _NOTE_STATUS_LABEL:
        st = ""
    try:
        page = int(params.get("p") or 1)
    except Exception:
        page = 1
    where = []
    args = []
    if st:
        where.append("status = ?")
        args.append(st)
    if q:
        where.append("(title LIKE ? OR note LIKE ?)")
        like = "%" + q + "%"
        args += [like, like]
    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    with _db() as conn:
        counts = {k: 0 for k, _ in _NOTE_STATUSES}
        for r in conn.execute(
                "SELECT status, COUNT(*) c FROM novel_notes "
                "GROUP BY status"):
            if r["status"] in counts:
                counts[r["status"]] = r["c"]
        total = conn.execute(
            "SELECT COUNT(*) c FROM novel_notes" + wsql,
            args).fetchone()["c"]
        pages = max(1, (total + _NOTES_PER_PAGE - 1)
                    // _NOTES_PER_PAGE)
        page = min(max(1, page), pages)
        rows = conn.execute(
            "SELECT * FROM novel_notes" + wsql
            + " ORDER BY updated_at DESC, id DESC"
            " LIMIT ? OFFSET ?",
            args + [_NOTES_PER_PAGE,
                    (page - 1) * _NOTES_PER_PAGE]).fetchall()

    def _nurl(stv, pv):
        parts = []
        if stv:
            parts.append("st=" + stv)
        if q:
            parts.append("q=" + urllib.parse.quote(q))
        if pv and pv > 1:
            parts.append("p=%d" % pv)
        return "notes" + ("?" + "&".join(parts) if parts else "")

    chips = ['<a class="ntchip%s" href="%s">全部（%d）</a>'
             % (" on" if not st else "", _nurl("", 0),
                sum(counts.values()))]
    for k, lab in _NOTE_STATUSES:
        chips.append('<a class="ntchip%s" href="%s">%s（%d）</a>'
                     % (" on" if st == k else "", _nurl(k, 0),
                        lab, counts[k]))

    hints = []
    for key in ("candidate", "reading"):
        cap = _NOTE_CAPS[key]
        if counts[key] > cap:
            hints.append("%s已有 %d 本（建议上限 %d）"
                         % (_NOTE_STATUS_LABEL[key],
                            counts[key], cap))
    hint_html = ""
    if hints:
        hint_html = ('<div class="muted" style="margin-bottom:10px">'
                     + "；".join(hints)
                     + "。只是温和提醒，不影响保存。</div>")

    cards = []
    for r in rows:
        pub = _note_public(r)
        title_html = _esc(pub["title"])
        if pub["link"]:
            title_html = ('<a href="%s" target="_blank" '
                          'rel="noopener">%s</a>'
                          % (_esc(pub["link"]), title_html))
        meta = []
        if pub["author"]:
            meta.append("作者 " + _esc(pub["author"]))
        meta.append("记于 " + time.strftime(
            "%Y-%m-%d", time.localtime(pub["created_at"] or 0)))
        if (pub["updated_at"] or 0) > (pub["created_at"] or 0) + 1:
            meta.append("改于 " + time.strftime(
                "%Y-%m-%d", time.localtime(pub["updated_at"] or 0)))
        segs = ['<div class="nt-t">%s'
                '<span class="ntst st-%s">%s</span></div>'
                '<div class="nt-m">%s</div>'
                % (title_html, _esc(pub["status"]),
                   _esc(pub["status_label"]),
                   " · ".join(meta))]
        segs.append(
            '<div class="nt-note" data-nv="%d"%s>%s</div>'
            % (pub["id"],
               "" if pub["note"] else ' style="display:none"',
               _esc(pub["note"])))
        segs.append(
            '<div class="nt-nedit">'
            '<button type="button" class="ghost nt-nbtn" '
            'data-id="%d">%s</button>'
            '<span class="nt-nbox" style="display:none">'
            '<input type="text" class="nt-ninput" '
            'data-id="%d" value="%s" placeholder="一句话备注">'
            '<button type="button" class="nt-nsave" '
            'data-id="%d">保存</button></span></div>'
            % (pub["id"],
               "改一句话备注" if pub["note"] else "＋ 一句话备注",
               pub["id"], _esc(pub["note"]), pub["id"]))
        if pub["like_tags"] or pub["like_text"]:
            seg = "".join('<span class="ntlike">%s</span>'
                          % _esc(t) for t in pub["like_tags"])
            if pub["like_text"]:
                seg += _esc(pub["like_text"])
            segs.append('<div class="nt-m" style="margin-top:7px">'
                        '喜欢的理由：%s</div>' % seg)
        if pub["dislike_reason"]:
            segs.append('<div class="nt-m" style="margin-top:4px">'
                        '不喜欢的原因：%s</div>'
                        % _esc(pub["dislike_reason"]))
        vbtns = []
        for v, lab in (("reading", "想继续"),
                       ("candidate", "暂时搁置"),
                       ("dropped", "不想再读")):
            vbtns.append(
                '<button type="button" class="ghost nt-verdict%s" '
                'data-id="%d" data-v="%s">%s</button>'
                % (" cur" if pub["status"] == v else "",
                   pub["id"], v, lab))
        segs.append(
            '<div class="ntacts">' + "".join(vbtns)
            + '<button type="button" class="ghost nt-edit" '
            'data-id="%d">编辑</button>'
            '<button type="button" class="ghost nt-del" '
            'data-id="%d">删除</button></div>' % (pub["id"],
                                                 pub["id"]))
        cards.append('<div class="ntcard">' + "".join(segs)
                     + '</div>')

    pager = ""
    if total:
        nav = []
        if page > 1:
            nav.append('<a href="%s">← 上一页</a>'
                       % _nurl(st, page - 1))
        nums = sorted(set(
            [1, pages] + [n for n in range(page - 2, page + 3)
                          if 1 <= n <= pages]))
        last = 0
        for n in nums:
            if n - last > 1:
                nav.append('<span class="muted">…</span>')
            if n == page:
                nav.append('<span class="pgcur">%d</span>' % n)
            else:
                nav.append('<a href="%s">%d</a>'
                           % (_nurl(st, n), n))
            last = n
        if page < pages:
            nav.append('<a href="%s">下一页 →</a>'
                       % _nurl(st, page + 1))
        pager = ('<div class="pager">%s</div>'
                 '<div class="muted" style="margin-top:6px">'
                 '第 %d / %d 页 · 共 %d 条</div>'
                 % (" ".join(nav), page, pages, total))

    status_opts = "".join(
        '<option value="%s">%s</option>' % (k, lab)
        for k, lab in _NOTE_STATUSES)
    like_boxes = "".join(
        '<label><input type="checkbox" class="nf-like" '
        'value="%s">%s</label>' % (t, t) for t in _NOTE_LIKE_TAGS)
    prefill_note = ""
    if (params.get("title") or params.get("link")):
        prefill_note = ('<div class="muted" style="margin-top:6px">'
                        '已从阅读页带入书名与链接，存不存随你。'
                        '</div>')

    form = (
        '<div class="ntform"><h2 id="nf-head">新增笔记</h2>'
        '<input type="hidden" id="nf-id">'
        '<label>书名（必填）</label>'
        '<input type="text" id="nf-title" value="%s" '
        'placeholder="书名">'
        '<label>作者</label>'
        '<input type="text" id="nf-author" placeholder="可选">'
        '<label>状态</label>'
        '<select id="nf-status">%s</select>'
        '<label>喜欢的理由（可多选）</label>'
        '<div class="ntlikes">%s</div>'
        '<label>喜欢的理由（补充）</label>'
        '<input type="text" id="nf-liketext" placeholder="可选">'
        '<label>不喜欢的原因</label>'
        '<input type="text" id="nf-dislike" placeholder="可选">'
        '<label>备注</label>'
        '<textarea id="nf-note" placeholder="随便记，不记也行">'
        '</textarea>'
        '<label>链接</label>'
        '<input type="text" id="nf-link" value="%s" '
        'placeholder="可选，如阅读页地址">'
        % (_esc(params.get("title") or ""), status_opts,
           like_boxes, _esc(params.get("link") or ""))
        + prefill_note
        + '<div style="display:flex;gap:8px;margin-top:12px;'
        'align-items:center">'
        '<button type="button" id="nf-save">保存</button>'
        '<button type="button" class="ghost" id="nf-cancel" '
        'style="display:none">取消编辑</button>'
        '<span class="msg" id="nf-msg"></span></div></div>')
    form = ('<details class="panel ntdet" id="nf-details"%s>'
            '<summary>手动添加（库里没有的书）</summary>'
            % (" open" if prefill_note else "")
            + form + '</details>')

    searchadd = (
        '<div class="panel"><h2>从书库搜索添加</h2>'
        '<div class="muted" style="margin-bottom:10px">'
        '先在书库里找到书，一键收藏或拉黑，自动记到这里，'
        '不用手填。</div>'
        '<div style="display:flex;gap:8px">'
        '<input type="search" id="bs-q" '
        'placeholder="输入书名关键词" style="flex:1">'
        '<button type="button" id="bs-go">搜索</button></div>'
        '<div id="bs-results" style="margin-top:6px"></div>'
        '<div id="bstoast" class="nvtoast"></div></div>')

    blind = (
        '<div class="panel"><h2>随机盲盒</h2>'
        '<div class="muted" style="margin-bottom:10px">'
        '从「未评估」和「候选」里随机抽一条，随手给它'
        '一个裁决，或者不理它。</div>'
        '<button type="button" id="bb-draw">随机抽一本</button>'
        '<div id="bb-box" style="margin-top:12px"></div></div>')

    js = (
        '<script>'
        'async function postJ(u,b){const r=await fetch(u,'
        '{method:"POST",headers:{"Content-Type":'
        '"application/json"},body:JSON.stringify(b)});'
        'return r.json();}'
        'function escHtml(s){const d=document.createElement'
        '("div");d.textContent=s||"";return d.innerHTML;}'
        'const nfMsg=document.getElementById("nf-msg");'
        'function nfReset(){'
        'document.getElementById("nf-id").value="";'
        'document.getElementById("nf-title").value="";'
        'document.getElementById("nf-author").value="";'
        'document.getElementById("nf-status").value="unrated";'
        'document.getElementById("nf-liketext").value="";'
        'document.getElementById("nf-dislike").value="";'
        'document.getElementById("nf-note").value="";'
        'document.getElementById("nf-link").value="";'
        'document.querySelectorAll(".nf-like").forEach('
        'function(c){c.checked=false;});'
        'document.getElementById("nf-head").textContent='
        '"新增笔记";'
        'document.getElementById("nf-save").textContent="保存";'
        'document.getElementById("nf-cancel").style.display'
        '="none";}'
        'document.getElementById("nf-cancel").onclick=nfReset;'
        'document.getElementById("nf-save").onclick='
        'async function(){'
        'const likes=[];'
        'document.querySelectorAll(".nf-like").forEach('
        'function(c){if(c.checked)likes.push(c.value);});'
        'const d={title:document.getElementById("nf-title")'
        '.value,author:document.getElementById("nf-author")'
        '.value,status:document.getElementById("nf-status")'
        '.value,like_tags:likes,'
        'like_text:document.getElementById("nf-liketext")'
        '.value,'
        'dislike_reason:document.getElementById("nf-dislike")'
        '.value,note:document.getElementById("nf-note").value,'
        'link:document.getElementById("nf-link").value};'
        'const idv=document.getElementById("nf-id").value;'
        'const j=idv?await postJ("api/notes/update",'
        'Object.assign({id:parseInt(idv,10)},d))'
        ':await postJ("api/notes",d);'
        'nfMsg.textContent=j.ok?"已保存。":'
        '("失败：" + (j.message || ""));'
        'if(j.ok)setTimeout(function(){location.href='
        '"notes";},600);};'
        'document.querySelectorAll(".nt-edit").forEach('
        'function(b){b.onclick=async function(){'
        'const r=await fetch("api/notes/get?id="+b.dataset.id);'
        'const j=await r.json();if(!j.ok||!j.note){'
        'alert(j.message||"读取失败");return;}'
        'const n=j.note;nfReset();'
        'document.getElementById("nf-id").value=String(n.id);'
        'document.getElementById("nf-title").value=n.title;'
        'document.getElementById("nf-author").value=n.author;'
        'document.getElementById("nf-status").value=n.status;'
        'document.querySelectorAll(".nf-like").forEach('
        'function(c){c.checked=n.like_tags.indexOf(c.value)'
        '>=0;});'
        'document.getElementById("nf-liketext").value='
        'n.like_text;'
        'document.getElementById("nf-dislike").value='
        'n.dislike_reason;'
        'document.getElementById("nf-note").value=n.note;'
        'document.getElementById("nf-link").value=n.link;'
        'document.getElementById("nf-head").textContent='
        '"编辑笔记";'
        'document.getElementById("nf-save").textContent='
        '"保存修改";'
        'document.getElementById("nf-cancel").style.display'
        '="";'
        'document.getElementById("nf-details").open=true;'
        'document.getElementById("nf-head").scrollIntoView();'
        '};});'
        'document.querySelectorAll(".nt-verdict").forEach('
        'function(b){b.onclick=async function(){'
        'const j=await postJ("api/notes/verdict",'
        '{id:parseInt(b.dataset.id,10),verdict:b.dataset.v});'
        'if(j.ok)location.reload();'
        'else alert(j.message||"失败");};});'
        'document.querySelectorAll(".nt-del").forEach('
        'function(b){let armed=false,t=null;'
        'b.onclick=async function(){'
        'if(!armed){armed=true;b.textContent="确认删除？";'
        'b.classList.add("danger");'
        't=setTimeout(function(){armed=false;'
        'b.textContent="删除";b.classList.remove("danger");'
        '},3000);return;}'
        'clearTimeout(t);'
        'const j=await postJ("api/notes/delete",'
        '{id:parseInt(b.dataset.id,10)});'
        'if(j.ok)location.reload();'
        'else alert(j.message||"删除失败");};});'
        'async function bbDraw(){'
        'const r=await fetch("api/notes/random");'
        'const j=await r.json();'
        'const box=document.getElementById("bb-box");'
        'if(!j.ok||!j.note){box.innerHTML='
        '"<div class=\\"muted\\">未评估和候选里暂时没有'
        '可抽的了。</div>";return;}'
        'const n=j.note;'
        'let h="<div class=\\"ntcard\\" style=\\"margin:0\\">'
        '<div class=\\"nt-t\\">"+escHtml(n.title)+'
        '"<span class=\\"ntst st-"+n.status+"\\">"+'
        'escHtml(n.status_label)+"</span></div>";'
        'if(n.author)h+="<div class=\\"nt-m\\">作者 "+'
        'escHtml(n.author)+"</div>";'
        'if(n.note)h+="<div class=\\"nt-note\\">"+'
        'escHtml(n.note)+"</div>";'
        'h+="<div class=\\"ntacts\\">'
        '<button type=\\"button\\" data-v=\\"reading\\">'
        '想继续</button>'
        '<button type=\\"button\\" class=\\"ghost\\" '
        'data-v=\\"candidate\\">暂时搁置</button>'
        '<button type=\\"button\\" class=\\"ghost\\" '
        'data-v=\\"dropped\\">不想再读</button></div></div>";'
        'box.innerHTML=h;'
        'box.querySelectorAll("button[data-v]").forEach('
        'function(b){b.onclick=async function(){'
        'const j2=await postJ("api/notes/verdict",'
        '{id:n.id,verdict:b.dataset.v});'
        'if(j2.ok)bbDraw();'
        'else alert(j2.message||"失败");};});}'
        'document.getElementById("bb-draw").onclick=bbDraw;'
        'document.querySelectorAll(".nt-nbtn").forEach('
        'function(b){b.onclick=function(){'
        'const card=b.closest(".ntcard");'
        'const box=card.querySelector(".nt-nbox");'
        'box.style.display="";'
        'box.querySelector(".nt-ninput").focus();};});'
        'document.querySelectorAll(".nt-nsave").forEach('
        'function(b){b.onclick=async function(){'
        'const card=b.closest(".ntcard");'
        'const inp=card.querySelector(".nt-ninput");'
        'const j=await postJ("api/notes/note",'
        '{id:parseInt(b.dataset.id,10),note:inp.value});'
        'if(!j.ok){alert(j.message||"保存失败");return;}'
        'const v=card.querySelector("[data-nv]");'
        'const t=inp.value.trim();'
        'v.textContent=t;v.style.display=t?"":"none";'
        'card.querySelector(".nt-nbtn").textContent='
        't?"改一句话备注":"＋ 一句话备注";'
        'card.querySelector(".nt-nbox").style.display'
        '="none";};});'
        'const BS={};let bsT=null;'
        'function bsToast(t){'
        'const el=document.getElementById("bstoast");'
        'el.textContent=t;el.style.display="block";'
        'clearTimeout(bsT);'
        'bsT=setTimeout(function(){'
        'el.style.display="none";},1800);}'
        'function bsRowState(row,st,lab){'
        'row.querySelectorAll(".bs-mark").forEach('
        'function(x){const on=x.dataset.act===st;'
        'x.classList.toggle("cur",on);'
        'x.textContent=on?(st==="candidate"?"已收藏"'
        ':"已拉黑"):(x.dataset.act==="candidate"?"收藏"'
        ':"黑名单");});'
        'let bd=row.querySelector(".ntst");'
        'if(st){if(!bd){bd=document.createElement("span");'
        'row.insertBefore(bd,row.querySelector(".bs-mark"));'
        '}bd.className="ntst st-"+st;bd.textContent=lab;}'
        'else if(bd){bd.remove();}}'
        'async function bsSearch(){'
        'const q=document.getElementById("bs-q").value.trim();'
        'const box=document.getElementById("bs-results");'
        'if(!q){box.innerHTML="";return;}'
        'const r=await fetch("api/notes/booksearch?q="+encodeURIComponent(q));'
        'const j=await r.json();'
        'box.innerHTML="";'
        'if(!j.ok){box.innerHTML="<div class=muted>搜索失败。</div>";return;}'
        'if(!j.books.length){box.innerHTML="<div class=muted>书库里没找到这本书，可以展开下面的手动添加。</div>";return;}'
        'j.books.forEach(function(bk){'
        'BS[bk.entry_id]=bk;'
        'const row=document.createElement("div");row.className="bsrow";'
        'const info=document.createElement("div");info.className="bsinfo";'
        'const t=document.createElement("div");t.className="bst";t.textContent=bk.title;'
        'const m=document.createElement("div");m.className="nt-m";m.textContent=bk.chars+" · "+bk.chapters+" 章";'
        'info.appendChild(t);info.appendChild(m);row.appendChild(info);'
        'if(bk.status){const bd=document.createElement("span");bd.className="ntst st-"+bk.status;bd.textContent=bk.status_label;row.appendChild(bd);}'
        'const b1=document.createElement("button");b1.type="button";b1.className="bs-mark"+(bk.status==="candidate"?" cur":"");b1.dataset.eid=bk.entry_id;b1.dataset.act="candidate";b1.textContent=bk.status==="candidate"?"已收藏":"收藏";b1.onclick=function(){bsMark(b1);};'
        'const b2=document.createElement("button");b2.type="button";b2.className="ghost bs-mark"+(bk.status==="dropped"?" cur":"");b2.dataset.eid=bk.entry_id;b2.dataset.act="dropped";b2.textContent=bk.status==="dropped"?"已拉黑":"黑名单";b2.onclick=function(){bsMark(b2);};'
        'row.appendChild(b1);row.appendChild(b2);box.appendChild(row);});}'
        'async function bsMark(b){'
        'const bk=BS[b.dataset.eid];if(!bk)return;'
        'const link=new URL("read/"+bk.entry_id,'
        'location.href).href;'
        'const j=await postJ("api/notes/mark",'
        '{title:bk.title,link:link,status:b.dataset.act});'
        'if(!j.ok){alert(j.message||"失败");return;}'
        'bk.status=j.status;'
        'bsRowState(b.closest(".bsrow"),j.status,'
        'j.status_label);'
        'bsToast(j.status==="candidate"'
        '?"已收藏到备注页":"已加入黑名单");}'
        'document.getElementById("bs-go").onclick=bsSearch;'
        'document.getElementById("bs-q").addEventListener('
        '"keydown",function(e){if(e.key==="Enter"){'
        'e.preventDefault();bsSearch();}});'
        '</script>')

    body = (
        '<div class="topbar"><h1>小说备注</h1>'
        '<form class="search" method="get">'
        '<input type="search" name="q" value="%s" '
        'placeholder="搜索书名/备注">'
        % _esc(q)
        + ('<input type="hidden" name="st" value="%s">'
           % _esc(st) if st else '')
        + '</form>'
        '<a class="btn ghost" href="./">← 资源库</a>'
        '<a class="btn ghost" href="novels">小说</a></div>'
        '<div class="ntchips">%s</div>%s%s%s%s%s%s%s'
        % ("".join(chips), hint_html, searchadd, blind, form,
           "".join(cards) or
           '<div class="muted">还没有笔记。从上方书库搜索添加，或展开手动添加。'
           '</div>',
           pager, js))
    return _page("小说备注", body, extra_head=_NOTES_CSS + _MARK_CSS,
                 base_href=base_href)


def page_reader(entry, base_href=""):
    body = (
        '<div class="topbar"><a class="btn ghost" href="novels">← 小说</a>'
        '<h1 id="bkTitle" style="font-size:17px">%s</h1>'
        '<select id="chsel" style="max-width:44vw"></select>'
        '<button type="button" class="ghost" id="fdec">A-</button>'
        '<button type="button" class="ghost" id="finc">A+</button>''<a class="btn ghost" id="noteLink" href="notes">记到备注页</a>' '<button type="button" class="ghost" id="mkFav">收藏</button>' '<button type="button" class="ghost" id="mkBan">黑名单</button></div>'
        '<div id="nmeta" class="muted" style="margin-bottom:10px"></div>'
        '<div id="novel" style="font-size:19px;line-height:1.95;'
        'max-width:760px;margin:0 auto;color:#dfe5f0"></div>'
        '<div style="display:flex;gap:10px;justify-content:center;'
        'margin:22px 0">'
        '<button type="button" id="prevch">← 上一章</button>'
        '<button type="button" id="nextch">下一章 →</button></div>'
        '<script>const EID=%d;let CH=[],CUR=0,TOTAL=0,READ=null,FS=19;'
        'try{FS=parseInt(localStorage.getItem("novelFont")||"19",10)||19;}'
        'catch(e){}'
        'const NOV=document.getElementById("novel");'
        'var NL=document.getElementById("noteLink");'
        'if(NL){NL.href="notes?title="+'
        'encodeURIComponent(document.getElementById("' 'bkTitle").textContent)+"&link="+'
        'encodeURIComponent(location.href.split("#")[0]' '.split("?")[0]);}'
                'var MKF=document.getElementById("mkFav"),'
        'MKB=document.getElementById("mkBan");'
        'function mkState(st){if(!MKF)return;'
        'MKF.textContent=st==="candidate"?"已收藏":"收藏";'
        'MKB.textContent=st==="dropped"?"已拉黑":"黑名单";'
        'MKF.style.outline=st==="candidate"'
        '?"2px solid #7ea6e0":"";'
        'MKB.style.outline=st==="dropped"'
        '?"2px solid #e07a7a":"";}'
        'async function mkSend(st){'
        'const link=location.href.split("#")[0]'
        '.split("?")[0];'
        'const j=await postJ2({title:document'
        '.getElementById("bkTitle").textContent,'
        'link:link,status:st});'
        'if(j&&j.ok)mkState(j.status);'
        'else alert((j&&j.message)||"失败");}'
        'async function postJ2(d){'
        'const r=await fetch("api/notes/mark",'
        '{method:"POST",headers:{"Content-Type":'
        '"application/json"},body:JSON.stringify(d)});'
        'return r.json();}'
        'if(MKF){MKF.onclick=function(){'
        'mkSend("candidate");};'
        'MKB.onclick=function(){mkSend("dropped");};'
        'fetch("api/notes/markstate?entry_id="+EID)'
        '.then(function(r){return r.json();})'
        '.then(function(j){if(j.ok)mkState(j.status||"");})'
        '.catch(function(){});}'
        'function applyFs(){NOV.style.fontSize=FS+"px";}'
        'document.getElementById("fdec").onclick=function(){'
        'FS=Math.max(14,FS-1);applyFs();'
        'try{localStorage.setItem("novelFont",FS);}catch(e){}};'
        'document.getElementById("finc").onclick=function(){'
        'FS=Math.min(30,FS+1);applyFs();'
        'try{localStorage.setItem("novelFont",FS);}catch(e){}};'
        'async function loadCh(i,frac){if(i<0||i>=CH.length)return;CUR=i;'
        'document.getElementById("chsel").value=String(i);'
        'const r=await fetch("api/novel/"+EID+"/chapter?i="+i);'
        'const j=await r.json();if(!j.ok)return;NOV.innerHTML="";'
        'const h=document.createElement("h2");h.textContent=CH[i].t;'
        'h.style.fontSize="1.25em";NOV.appendChild(h);'
        'j.text.split(/\\n+/).forEach(function(pa){if(!pa.trim())return;'
        'const p=document.createElement("p");p.textContent=pa;'
        'p.style.margin="0 0 .9em";p.style.textIndent="2em";'
        'NOV.appendChild(p);});'
        'if(frac&&frac>0){const y=frac*(document.documentElement.scrollHeight'
        '-window.innerHeight);window.scrollTo(0,Math.max(0,y));}'
        'else window.scrollTo(0,0);saveProg(frac||0);}'
        'let saving=false;'
        'async function saveProg(frac){if(saving||!CH.length)return;'
        'saving=true;'
        'try{const ch=CH[CUR];'
        'const off=Math.round(ch.o+(frac||0)*(ch.e-ch.o));'
        'const pct=TOTAL>0?Math.min(100,off/TOTAL*100):0;'
        'await fetch("api/novel/progress",{method:"POST",'
        'headers:{"Content-Type":"application/json"},'
        'body:JSON.stringify({entry_id:EID,chapter:CUR,offset:off,'
        'percent:pct})});}catch(e){}saving=false;}'
        'let tick=false;window.addEventListener("scroll",function(){'
        'if(tick)return;tick=true;setTimeout(function(){tick=false;'
        'const mx=document.documentElement.scrollHeight-window.innerHeight;'
        'saveProg(mx>0?window.scrollY/mx:0);},1800);});'
        'document.getElementById("prevch").onclick=function(){'
        'loadCh(CUR-1,0);};'
        'document.getElementById("nextch").onclick=function(){'
        'loadCh(CUR+1,0);};'
        'document.getElementById("chsel").onchange=function(ev){'
        'loadCh(parseInt(ev.target.value,10),0);};'
        '(async function(){applyFs();'
        'const r=await fetch("api/novel/"+EID);const j=await r.json();'
        'if(!j.ok){NOV.textContent=j.message||"加载失败";return;}'
        'CH=j.chapters;TOTAL=j.char_count||0;READ=j.read;'
        'document.getElementById("nmeta").textContent='
        '"共 "+CH.length+" 章 · "+TOTAL+" 字 · 编码 "+(j.encoding||"");'
        'const sel=document.getElementById("chsel");'
        'CH.forEach(function(c,ix){const o=document.createElement("option");'
        'o.value=String(ix);o.textContent=c.t;sel.appendChild(o);});'
        'let start=0,frac=0;'
        'if(READ){start=Math.min(READ.chapter||0,CH.length-1);'
        'const c=CH[start];'
        'frac=c&&c.e>c.o?Math.max(0,Math.min(1,'
        '(READ.offset-c.o)/(c.e-c.o))):0;}'
        'loadCh(start,frac);})();</script>'
        % (_esc(entry["title"]), entry["id"]))
    return _page(entry["title"], body, base_href=base_href)


_FILES_PER_PAGE = 20  # UI2-20261111: files paging, same size as novels

_FILES_CSS = (
    "<style>"
    ".pager{display:flex;gap:8px;align-items:center;"
    "flex-wrap:wrap;margin-top:14px}"
    ".pager a{background:#232a3a;border-radius:8px;"
    "padding:7px 12px;text-decoration:none;font-size:13.5px}"
    ".pgcur{background:#2f6fd0;color:#fff;border-radius:8px;"
    "padding:7px 12px;font-size:13.5px}"
    "</style>")


def page_files(params, base_href=""):
    cat = (params.get("cat") or "").strip()
    q = (params.get("q") or "").strip()
    cats = _file_categories()
    try:
        page = int(params.get("p") or params.get("page") or 1)
    except Exception:
        page = 1
    try:
        off = int(params.get("offset") or 0)
    except Exception:
        off = 0
    if off > 0:
        page = off // _FILES_PER_PAGE + 1
    with _db() as conn:
        counts = {}
        for r in conn.execute(
                "SELECT f.category AS category, COUNT(*) AS c "
                "FROM entries e JOIN files f ON f.hash = e.hash "
                "WHERE f.kind = 'file' GROUP BY f.category"):
            counts[r["category"] or "其他"] = r["c"]
        where = ["f.kind = 'file'"]
        args = []
        if cat:
            where.append("f.category = ?")
            args.append(cat)
        if q:
            where.append("(e.title LIKE ? OR e.tags LIKE ?)")
            like = "%" + q + "%"
            args += [like, like]
        total = conn.execute(
            "SELECT COUNT(*) c FROM entries e "
            "JOIN files f ON f.hash = e.hash WHERE "
            + " AND ".join(where), args).fetchone()["c"]
        pages = max(1, (total + _FILES_PER_PAGE - 1)
                    // _FILES_PER_PAGE)
        page = min(max(1, page), pages)
        rows = conn.execute(
            _ENTRY_COLS + " WHERE " + " AND ".join(where)
            + " ORDER BY e.id DESC LIMIT ? OFFSET ?",
            args + [_FILES_PER_PAGE,
                    (page - 1) * _FILES_PER_PAGE]).fetchall()
    total_all = sum(counts.values())
    chips = ['<a class="tag" href="files">全部（%d）</a>' % total_all]
    for c in cats:
        n = counts.get(c["name"], 0)
        chips.append('<a class="tag" href="files?cat=%s">%s（%d）</a>'
                     % (urllib.parse.quote(c["name"]), _esc(c["name"]), n))
    opts = "".join('<option value="%s">%s</option>'
                   % (_esc(c["name"]), _esc(c["name"])) for c in cats)
    lines = []
    for r in rows:
        cur = _esc(r["category"] or "其他")
        sel = ('<select class="recat" data-id="%d">%s</select>'
               % (r["id"], opts)).replace(
                   'value="%s"' % cur, 'value="%s" selected' % cur, 1)
        lines.append(
            '<div class="panel" style="display:flex;gap:10px;'
            'align-items:center;flex-wrap:wrap;margin-bottom:8px">'
            '<a href="watch/%d" style="font-weight:600;color:#e8ecf4;'
            'text-decoration:none">%s</a>'
            '<span class="muted">.%s · %s · %s</span>%s'
            '<a class="btn ghost" href="file/%s">下载</a></div>'
            % (r["id"], _esc(r["title"]), _esc(r["ext"]),
               _fmt_size(r["size"] or 0),
               time.strftime("%Y-%m-%d", time.localtime(
                   r["created_at"] or 0)), sel, r["hash"]))
    js = ('<script>document.querySelectorAll(".recat").forEach(function(el){'
          'el.addEventListener("change",async function(){'
          'const r=await fetch("api/files/recategorize",{method:"POST",'
          'headers:{"Content-Type":"application/json"},'
          'body:JSON.stringify({id:parseInt(el.dataset.id,10),'
          'category:el.value})});const j=await r.json();'
          'if(j.ok){location.reload();}'
          'else{alert(j.message||"改类失败");location.reload();}});});'
          '</script>')
    def _flink(n, label):
        u = "files?p=%d" % n
        if cat:
            u += "&cat=" + urllib.parse.quote(cat)
        if q:
            u += "&q=" + urllib.parse.quote(q)
        return '<a href="%s">%s</a>' % (u, label)

    info = ('<div class="muted" style="margin-bottom:10px">'
            '共 %d 项，本页显示 %d 项</div>' % (total, len(rows)))
    pager = ""
    if pages > 1:
        nav = []
        if page > 1:
            nav.append(_flink(page - 1, "← 上一页"))
        nums = sorted(set(
            [1, pages] + [n for n in range(page - 2, page + 3)
                          if 1 <= n <= pages]))
        last = 0
        for n in nums:
            if n - last > 1:
                nav.append('<span class="muted">…</span>')
            if n == page:
                nav.append('<span class="pgcur">%d</span>' % n)
            else:
                nav.append(_flink(n, "%d" % n))
            last = n
        if page < pages:
            nav.append(_flink(page + 1, "下一页 →"))
        pager = ('<div class="pager">%s</div>'
                 '<div class="muted" style="margin-top:6px">'
                 '第 %d / %d 页 · 共 %d 项</div>'
                 % (" ".join(nav), page, pages, total))
    body = (
        '<div class="topbar"><h1>文件</h1>'
        '<form class="search" method="get">'
        '<input type="search" name="q" value="%s" placeholder="搜索标题/标签">'
        '</form>'
        '<a class="btn ghost" href="./">← 资源库</a>'
        '<a class="btn ghost" href="upload">上传</a></div>'
        '<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px">'
        '%s</div>%s%s%s'
        % (_esc(q), "".join(chips), info,
           "".join(lines) or '<div class="muted">暂无文件。</div>',
           pager + js))
    return _page("文件", body, extra_head=_FILES_CSS,
                 base_href=base_href)


def page_wall(params, base_href=""):
    q = (params.get("q") or "").strip()
    dur = params.get("dur") or ""
    kind = params.get("kind") or ""
    markf = params.get("mark") or ""
    tag = (params.get("tag") or "").strip()
    page = max(1, int(params.get("page") or 1))
    where, args = [], []
    if q:
        where.append("(e.title LIKE ? OR e.tags LIKE ? OR e.source LIKE ?)")
        like = "%" + q + "%"
        args += [like, like, like]
    if tag:
        where.append("e.tags LIKE ?")
        args.append("%" + tag + "%")
    if dur == "0":
        where.append("f.duration > 0 AND f.duration < 60")
    elif dur == "1":
        where.append("f.duration >= 60 AND f.duration < 300")
    elif dur == "2":
        where.append("f.duration >= 300 AND f.duration < 1800")
    elif dur == "3":
        where.append("f.duration >= 1800")
    if markf == "liked":
        where.append("e.mark = 1")
    elif markf == "disliked":
        where.append("e.mark = 2")
    if kind in ("video", "image", "novel", "file"):
        where.append("f.kind = ?")
        args.append(kind)
    elif kind == "other":
        where.append("f.kind IN ('novel', 'file')")
    lib_param = (params.get("lib") or "").strip()
    lib_row = _library_by_id(lib_param) if lib_param else None
    if lib_row is not None and lib_row["kind"] == "video":
        where.append("e.library_id = ?")
        args.append(lib_row["id"])
    sql_where = (" WHERE " + " AND ".join(where)) if where else ""
    per = 60
    with _db() as conn:
        total = conn.execute(
            "SELECT COUNT(*) c FROM entries e JOIN files f "
            "ON f.hash = e.hash" + sql_where, args).fetchone()["c"]
        rows = conn.execute(
            _ENTRY_COLS + sql_where
            + " ORDER BY e.created_at DESC LIMIT ? OFFSET ?",
            args + [per, (page - 1) * per]).fetchall()
        tag_rows = conn.execute(
            "SELECT tags FROM entries WHERE tags != ''").fetchall()
    tagset = {}
    for r in tag_rows:
        for t in re.split(r"[,，\s]+", r["tags"] or ""):
            if t:
                tagset[t] = tagset.get(t, 0) + 1
    tag_links = " ".join(
        '<a class="tag" href="?tag=%s">#%s(%d)</a>'
        % (urllib.parse.quote(t), _esc(t), n)
        for t, n in sorted(tagset.items(), key=lambda kv: -kv[1])[:24])
    cards = []
    for r in rows:
        date = time.strftime("%Y-%m-%d",
                             time.localtime(r["created_at"] or 0))
        cards.append(
            '<div class="card">'
            '<input type="checkbox" class="pick" value="%d">'
            '<a href="watch/%d"><span class="thumb" style="display:block">'
            '<img loading="lazy" src="thumb/%s" alt="">'
            '<span class="dur">%s</span></span>'
            '<span class="t">%s %s</span></a>'
            '<div class="m">%s · %s%s</div></div>'
            % (r["id"], r["id"], r["hash"],
               _fmt_duration(r["duration"]), _esc(r["title"]),
               _status_chip(r["status"]),
               _fmt_size(r["size"]), date,
               {"image": " · 图片", "novel": " · 小说",
                "file": " · 文件(.%s)" % (r["ext"] or "?")}.get(
                    r["kind"] or _kind(r["ext"]), "")
               + ((" · " + _esc(r["tags"])) if r["tags"] else "")
               + (" · ❤ 喜欢" if (r["mark"] or 0) == 1 else
                  " · 不喜欢" if (r["mark"] or 0) == 2 else "")))
    pages = (total + per - 1) // per
    pager = ""
    if pages > 1:
        qs = urllib.parse.urlencode(
            {k: v for k, v in params.items() if k != "page" and v})
        links = []
        for p in range(1, pages + 1):
            if abs(p - page) <= 2 or p in (1, pages):
                links.append('<a href="?%spage=%d">%d</a>'
                             % ((qs + "&") if qs else "", p, p))
        pager = '<div style="margin-top:16px">%s</div>' % " ".join(links)
    lib_tabs = ""
    vlibs = _libraries("video")
    if len(vlibs) > 1:
        tbits = ['<a class="tag" href="?kind=video">全部库</a>']
        for l in vlibs:
            mark = (" <strong>· 当前</strong>"
                    if lib_row is not None and lib_row["id"] == l["id"]
                    else "")
            tbits.append('<a class="tag" href="?kind=video&lib=%d">%s</a>%s'
                         % (l["id"], _esc(l["name"]), mark))
        lib_tabs = ('<div style="display:flex;gap:6px;flex-wrap:wrap;'
                    'margin-bottom:12px">' + "".join(tbits) + "</div>")
    body = (
        '<div class="topbar"><h1>资源库</h1>'
        '<form method="get"><input type="text" name="q" value="%s" '
        'placeholder="搜索标题 / 标签 / 来源…">'
        '<select name="dur">'
        '<option value="">全部时长</option>'
        '<option value="0"%s>&lt;1分钟</option>'
        '<option value="1"%s>1–5分钟</option>'
        '<option value="2"%s>5–30分钟</option>'
        '<option value="3"%s>30分钟+</option></select>'
        '<select name="kind">'
        '<option value="">全部类型</option>'
        '<option value="video"%s>视频</option>'
        '<option value="image"%s>图片</option>'
        '<option value="novel"%s>小说</option>'
        '<option value="file"%s>文件</option></select>'
        '<select name="mark">'
        '<option value="">全部标记</option>'
        '<option value="liked"%s>❤ 喜欢</option>'
        '<option value="disliked"%s>不喜欢</option></select>'
        '<button type="submit">搜索</button></form>'
        '<a class="btn ghost" href="./">总览</a>''<a class="btn" href="feed">刷视频</a>'
        '<a class="btn" href="upload">上传</a>'
        '<a class="btn ghost" href="admin">管理</a></div>'
        '<div style="margin-bottom:8px;font-size:13px">共 %d 个条目 %s</div>%s'
        '<div class="grid">%s</div>%s'
        '<div class="batchbar" id="batchbar"><span id="batchn"></span>'
        '<button type="button" id="batchexport">导出下载列表</button>'
        '<button type="button" class="ghost" id="batchclear">清空</button></div>'
        '<script>'
        'const bar=document.getElementById("batchbar");'
        'function sync(){const c=[...document.querySelectorAll(".pick:checked")];'
        'bar.classList.toggle("on",c.length>0);'
        'document.getElementById("batchn").textContent="已选 "+c.length+" 个";'
        'return c.map(x=>x.value);}'
        'document.addEventListener("change",e=>{if(e.target.classList.contains("pick"))sync();});'
        'document.getElementById("batchclear").onclick=()=>{'
        'document.querySelectorAll(".pick:checked").forEach(x=>x.checked=false);sync();};'
        'document.getElementById("batchexport").onclick=async()=>{'
        'const ids=sync();if(!ids.length)return;'
        'const r=await fetch("api/batch-export",{method:"POST",'
        'headers:{"Content-Type":"application/json"},body:JSON.stringify({ids:ids})});'
        'const blob=await r.blob();const a=document.createElement("a");'
        'a.href=URL.createObjectURL(blob);a.download="download-list.txt";a.click();};'
        '</script>'
        % (_esc(q),
           ' selected' if dur == "0" else '', ' selected' if dur == "1" else '',
           ' selected' if dur == "2" else '', ' selected' if dur == "3" else '',
           ' selected' if kind == "video" else '',
           ' selected' if kind == "image" else '',
           ' selected' if kind == "novel" else '',
           ' selected' if kind == "file" else '',
           ' selected' if markf == "liked" else '',
           ' selected' if markf == "disliked" else '',
           total, ("· 标签：" + tag_links) if tag_links else "", lib_tabs,
           "".join(cards) or '<div class="empty">还没有视频。点右上角「上传」添加第一个。</div>',
           pager))
    return _page("视频", body, base_href=base_href)


def page_watch(entry, base_href=""):
    if entry is None:
        return None
    playable = (entry["f_ext"] or "") in PLAYABLE_EXTS
    kind = entry["f_kind"] or _kind(entry["f_ext"])
    if kind == "image":
        media_html = (
            '<img id="v" src="thumb/%s" alt="" '
            'style="width:100%%;border-radius:12px;background:#111">'
            % entry["hash"])
        note_html = ""
    elif kind == "novel":
        media_html = (
            '<div id="v" class="panel" style="text-align:center">'
            '<a class="btn" href="read/%d">📖 打开阅读</a>'
            '<div style="margin-top:8px;color:#9db2c8">txt 小说 · '
            '在线阅读带章节目录与进度记忆。</div></div>' % entry["id"])
        note_html = ""
    elif kind == "music":
        media_html = (
            '<div style="text-align:center">'
            '<img src="thumb/%s" alt="" '
            'style="max-width:240px;width:60%%;border-radius:12px;'
            'background:#111"></div>'
            '<audio id="v" controls preload="metadata" '
            'style="width:100%%;margin-top:10px"></audio>'
            % entry["hash"])
        note_html = ""
    elif kind == "file":
        media_html = (
            '<div id="v" class="panel" style="text-align:center;'
            'color:#9db2c8">这个文件（.%s）不支持在线预览，'
            '请用下方「下载」获取。</div>' % _esc(entry["f_ext"]))
        note_html = ""
    else:
        media_html = (
            '<video id="v" controls playsinline preload="metadata" '
            'poster="thumb/%s" '
            'style="width:100%%;background:#000;border-radius:12px"></video>'
            % entry["hash"])
        note_html = "" if playable else (
            '<div class="err" style="margin-top:10px">这个格式（%s）浏览器'
            '可能无法直接播放，可用下方「下载」。</div>'
            % _esc(entry["f_ext"]))
    tags_html = ""
    if entry["tags"]:
        tags_html = " · ".join(
            '<a class="tag" href="./?tag=%s">#%s</a>'
            % (urllib.parse.quote(t), _esc(t))
            for t in re.split(r"[,，\s]+", entry["tags"]) if t)
    body = (
        '<div class="topbar"><a class="btn ghost" href="./">← 返回</a>'
        '<h1 style="font-size:17px">%s</h1></div>'
        '%s'
        '%s'
        '<div class="panel" style="margin-top:14px"><div class="kv">'
        '时长 <b>%s</b> · 大小 <b>%s</b> · 分辨率 <b>%s</b><br>'
        '上传于 <b>%s</b> · 播放 <b>%d</b> 次 · 状态 <b>%s</b><br>'
        '%s'
        '来源：%s<br>'
        '<a class="btn" id="dl" href="#" target="_blank" rel="noopener">下载</a> '
        '<button class="ghost" id="rate">倍速 1×</button> '
        '<button class="danger" id="del">删除</button>'
        '</div></div>'
        '<div class="panel"><h2>编辑信息</h2>'
        '<form id="metaform"><div style="display:grid;gap:9px">'
        '<input type="text" id="m-title" value="%s" maxlength="200">'
        '<input type="text" id="m-tags" value="%s" placeholder="标签，逗号分隔" maxlength="200">'
        '<input type="text" id="m-source" value="%s" placeholder="来源" maxlength="120">'
        '<span><button type="submit">保存</button> <span class="msg" id="m-msg"></span></span>'
        '</div></form></div>'
        '<script>'
        'const EID=%d;const v=document.getElementById("v");'
        'let url="",lastSave=0;'
        'async function fresh(){const r=await fetch("api/play/"+EID);'
        'const d=await r.json();if(d.ok){url=d.url;'
        'document.getElementById("dl").href=d.url;return d;}}'
        'async function start(){const d=await fresh();if(!d)return;'
        'v.src=d.url;if(d.pos>5)v.currentTime=d.pos;}'
        'v.addEventListener("error",async()=>{const t=v.currentTime;'
        'const d=await fresh();if(d){v.src=d.url;v.currentTime=t;v.play().catch(()=>{});}},true);'
        'setInterval(async()=>{if(!v.paused){const t=v.currentTime;'
        'const d=await fresh();if(d&&d.url!==url){v.src=d.url;v.currentTime=t;}}},45*60*1000);'
        'v.addEventListener("timeupdate",()=>{const n=Date.now();'
        'if(n-lastSave>10000){lastSave=n;fetch("api/progress",{method:"POST",'
        'headers:{"Content-Type":"application/json"},'
        'body:JSON.stringify({id:EID,pos:v.currentTime})});}});'
        'document.getElementById("rate").onclick=e=>{'
        'const rates=[1,1.25,1.5,2,0.75];let i=rates.indexOf(v.playbackRate);'
        'i=(i+1)%%rates.length;v.playbackRate=rates[i];'
        'e.target.textContent="倍速 "+rates[i]+"×";};'
        'document.getElementById("del").onclick=async()=>{'
        'if(!confirm("删除这个条目？源文件会在没有其他条目引用时于一周后清理。"))return;'
        'const r=await fetch("api/entries/delete",{method:"POST",'
        'headers:{"Content-Type":"application/json"},body:JSON.stringify({id:EID})});'
        'if((await r.json()).ok)location.href="./";};'
        'document.getElementById("metaform").onsubmit=async e=>{e.preventDefault();'
        'const r=await fetch("api/meta",{method:"POST",headers:{"Content-Type":"application/json"},'
        'body:JSON.stringify({id:EID,title:document.getElementById("m-title").value,'
        'tags:document.getElementById("m-tags").value,source:document.getElementById("m-source").value})});'
        'document.getElementById("m-msg").textContent=(await r.json()).ok?"已保存":"保存失败";};'
        'start();'
        '</script>'
        % (_esc(entry["title"]), media_html, note_html,
           _fmt_duration(entry["f_duration"])
           if kind in ("video", "music") else "—",
           _fmt_size(entry["f_size"]),
           ("%dx%d" % (entry["f_width"], entry["f_height"]))
           if entry["f_width"] else "-",
           time.strftime("%Y-%m-%d %H:%M",
                         time.localtime(entry["created_at"] or 0)),
           int(entry["play_count"] or 0),
           {"archived": "已归档", "local": "待归档",
            "uploading": "归档中", "error": "归档失败"}.get(
                entry["f_status"], entry["f_status"]),
           ("标签：" + tags_html + "<br>") if tags_html else "",
           _esc(entry["source"] or "—"),
           _esc(entry["title"]), _esc(entry["tags"]), _esc(entry["source"]),
           entry["id"]))
    if kind != "video":
        body = body.replace(
            '<button class="ghost" id="rate">',
            '<button class="ghost" id="rate" style="display:none">')
    if kind == "music":
        _mfields = (
            '<input type="text" id="m-artist" value="%s" '
            'placeholder="歌手" maxlength="200">'
            '<input type="text" id="m-album" value="%s" '
            'placeholder="专辑" maxlength="200">'
            % (_esc(entry["f_artist"] or ""),
               _esc(entry["f_album"] or "")))
        body = body.replace(
            '<input type="text" id="m-tags"',
            _mfields + '<input type="text" id="m-tags"', 1)
        body = body.replace(
            'tags:document.getElementById("m-tags").value,',
            'tags:document.getElementById("m-tags").value,'
            'artist:(document.getElementById("m-artist")||{}).value,'
            'album:(document.getElementById("m-album")||{}).value,',
            1)
        body = body.replace(
            '<a class="btn" id="dl"',
            ('歌手：%s · 专辑：%s<br>'
             % (_esc(entry["f_artist"] or "—"),
                _esc(entry["f_album"] or "—")))
            + '<a class="btn" id="dl"', 1)
    return _page(entry["title"], body, base_href=base_href)


UPLOAD_PAGE = r"""<div class="topbar"><a class="btn ghost" href="./">← 返回</a><h1>上传文件</h1></div>
<div class="panel" id="dz"><div style="display:grid;gap:9px">
<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
<button type="button" id="pickf">选择文件</button>
<button type="button" id="pickd">选择文件夹</button>
<input type="file" id="files" multiple hidden>
<input type="file" id="dir" webkitdirectory hidden>
<span id="picked" style="font-size:13px;color:#8b94a7"></span>
</div>
<div style="color:#8b94a7;font-size:13px">也可以把文件或整个文件夹拖到这个面板里松手。文件夹上传会保留目录路径并自动变成标签（和 WebDAV 拖文件夹一致，如 trip/day1）；0 字节和系统文件（.DS_Store、Thumbs.db 等）会自动跳过。</div>
<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><span style="font-size:13px;color:#8b94a7">视频入库到</span><select id="libsel">__LIB_OPTIONS__</select><span style="font-size:12px;color:#8b94a7">（仅对视频生效；图片 / 音乐 / 小说 / 文件自动归类）</span></div>
<input type="text" id="tags" placeholder="标签（应用于本批，逗号分隔）" maxlength="200">
<input type="text" id="source" placeholder="来源（应用于本批）" maxlength="120">
<span><button id="go" type="button">开始上传</button> <span class="msg" id="msg"></span></span>
<div id="sum" style="display:none">
<div class="progress"><i id="sumbi"></i></div>
<div id="sumtx" style="font-size:13px;margin-top:5px"></div><div style="margin-top:6px"><button type="button" id="pausebtn" class="ghost">暂停全部</button></div><div id="alert" style="display:none;margin-top:8px;font-size:13.5px;color:#ffb86b;line-height:1.6"></div></div>
<div id="list-active" style="display:grid;gap:10px"></div>
<div id="list-queue" style="display:grid;gap:10px"></div>
<div id="queue-more" style="font-size:13px;color:#8b94a7;display:none"></div>
<details id="list-done-wrap" style="display:none">
<summary id="done-sum" style="font-size:13.5px;cursor:pointer;color:#c9ccd4"></summary>
<div id="list-done" style="display:grid;gap:10px;margin-top:8px"></div>
</details>
</div>
<p style="color:#8b94a7;font-size:12.5px;line-height:1.7">分片上传（8MB/片）：最多 4 个文件并行、每个文件 3 片并行，失败分片自动重试 3 次。入队后先按文件名+大小整批预检：同名同大小的直接跳过（不读文件内容）；没中的逐个计算哈希，算完一个就预检一个、命中同样跳过，没中的立刻开始上传（不等整批算完），已存在的文件一个分片都不传。速度为近几秒的实时速度，不是全程平均。文件先到服务器暂存区，后台算哈希去重、抽缩略图，再自动归档到谷歌硬盘并删除本地副本；同哈希重复上传只新增一个条目，不重复占谷歌空间。排队中的文件可点 ✕ 取消，上传中的也可中止（已传分片作废）。暂存区预算 __BUDGET__，归档跟不上时请稍后再传。</p></div>
<div class="panel"><h2>批量上传脚本</h2>
<p style="color:#8b94a7;font-size:13px;line-height:1.7">视频多、文件大时，网页上传容易卡：用脚本在电脑上跑，输入文件夹路径就自动传完——断点续传、失败重试、已存在的文件秒传跳过。需要 Python 3，不用装任何依赖。</p>
<p><a class="btn" href="api/upload-script" download>下载上传脚本</a></p>
<p style="color:#8b94a7;font-size:13px;line-height:1.7">用法：<code>python3 vidlib_upload.py</code>（Windows 用 <code>py vidlib_upload.py</code>），按提示输入文件夹路径；第一次运行会问上传令牌，在「管理 → 视频」页的「批量上传令牌」里。</p></div>
<script>
const CH=8*1024*1024,PARF=4,PARC=3;
const elActive=document.getElementById("list-active");
const elQueue=document.getElementById("list-queue");
const elDone=document.getElementById("list-done");
const elDoneWrap=document.getElementById("list-done-wrap");
const elDoneSum=document.getElementById("done-sum");
const elQMore=document.getElementById("queue-more");
function layout(){
  let qShown=0,qHidden=0,doneN=0,okN=0,dupN=0,canN=0;
  for(const j of jobs){
    if(j.state==="ok"||j.state==="cancel"){
      elDone.appendChild(j.row);j.row.style.display="";
      doneN++;if(j.state==="ok"){if(j.dup)dupN++;else okN++;}
      else canN++;}
    else if(j.state==="queue"){
      elQueue.appendChild(j.row);
      if(qShown<5){j.row.style.display="";qShown++;}
      else{j.row.style.display="none";qHidden++;}}
    else{elActive.appendChild(j.row);j.row.style.display="";}}
  elQMore.style.display=qHidden?"":"none";
  elQMore.textContent=qHidden?("…还有 "+qHidden+" 个文件排队中"):"";
  elDoneWrap.style.display=doneN?"":"none";
  elDoneSum.textContent="已结束 "+doneN+" 个（完成 "+okN+
    " · 已存在 "+dupN+" · 已取消 "+canN+"）";}
const jobs=[];let samples=[],timer=null,cursor=0,workers=0;
const JUNK=new Set([".ds_store","thumbs.db","desktop.ini","ehthumbs.db"]);
const FULL_HASH=32*1024*1024,SMP=1024*1024;
const batchDone=new Map();
async function digestOf(f){
  if(!(window.crypto&&crypto.subtle))throw new Error("no webcrypto");
  const hex=b=>[...new Uint8Array(b)].map(x=>x.toString(16).padStart(2,"0")).join("");
  if(f.size<=FULL_HASH)
    return hex(await crypto.subtle.digest("SHA-256",await f.arrayBuffer()));
  const pre=new TextEncoder().encode(String(f.size));
  const all=new Uint8Array(pre.length+3*SMP);
  all.set(pre,0);
  all.set(new Uint8Array(await f.slice(0,SMP).arrayBuffer()),pre.length);
  const midOff=Math.floor((f.size-SMP)/2);
  all.set(new Uint8Array(await f.slice(midOff,midOff+SMP).arrayBuffer()),pre.length+SMP);
  all.set(new Uint8Array(await f.slice(f.size-SMP).arrayBuffer()),pre.length+2*SMP);
  return hex(await crypto.subtle.digest("SHA-256",all));}
// ---- 先按文件名预检（整批一次，在哈希之前）----
// 文件入队后先按 (文件名, 大小) 在目标种类/库内查同名条目：
// 命中直接跳过，不读文件内容、不算哈希；没命中才进哈希队列。
// 同一批里同名同大小的重复项只让第一个按名跳过（seen 集合），
// 其余照常走哈希相位，避免批内互跳。查询失败整批回退哈希相位。
let namePending=[],nameBusy=false,nameSched=false;
function nameEnqueue(job){
  job.nameState="wait";
  job.stEl.textContent="等待按文件名预检…";
  namePending.push(job);
  if(!nameSched){nameSched=true;
    setTimeout(()=>{nameSched=false;flushNameCheck();},0);}}
async function flushNameCheck(){
  if(nameBusy)return;
  const batch=namePending.splice(0,namePending.length);
  if(!batch.length)return;
  nameBusy=true;
  const live=batch.filter(j=>!j.cancelled&&j.state!=="cancel");
  for(const j of live)j.stEl.textContent="按文件名预检中…";
  let results=null;
  try{const r=await jpost("api/uploads/check",{names:live.map(j=>({
      name:j.file.name,size:j.file.size})),
    library_id:document.getElementById("libsel").value});
    if(r&&r.ok&&Array.isArray(r.results))results=r.results;}
  catch(e){results=null;}
  nameBusy=false;
  const seen=new Set();
  for(let i=0;i<live.length;i++){
    const j=live[i];
    if(j.cancelled||j.state==="cancel")continue;
    const it=results?results[i]:null;
    const key=j.file.name+"|"+j.file.size;
    if(it&&it.exists&&!seen.has(key)){
      seen.add(key);markNameSkip(j);}
    else hashEnqueue(j);}
  layout();
  if(namePending.length)flushNameCheck();}
function markNameSkip(j){
  j.nameSkip=true;j.done=true;j.state="ok";j.dup=true;
  j.barEl.style.width="100%";hideX(j);
  j.stEl.textContent="同名已存在，跳过（按文件名）";
  const b=document.createElement("button");b.type="button";
  b.className="ghost";b.textContent="仍要上传";
  b.style.marginLeft="8px";
  b.onclick=()=>{b.remove();j.nameBtn=null;releaseNameSkip(j);};
  j.stEl.after(b);j.nameBtn=b;layout();}
function releaseNameSkip(j){
  j.nameSkip=false;j.done=false;j.state="queue";j.dup=false;
  j.barEl.style.width="0%";
  if(j.xBtn)j.xBtn.style.display="";
  hashEnqueue(j);layout();pump();}
// ---- 入队即算哈希 + 流水线预检 ----
// 名字没命中的文件一入队就计算摘要（并发 4，逐个显示进度，可取消）。
// 摘要算完一个就攒进预检缓冲：攒满 8 个、或 200ms 到时、或哈希队列
// 排空，任一先到就发一次批量预检——命中的立刻秒传跳过、没中的立刻
// 进上传队列开传，绝不等全批算完。批量预检失败时回退 runJob 逐个预检。
const HASHPAR=4,CHECK_BATCH=8,CHECK_MS=200;
let hashActive=0,hashWait=[],checkPending=[],checkBusy=false,checkTimer=null;
function hashEnqueue(job){
  job.hashState="wait";
  job.stEl.textContent="等待计算哈希…";
  hashWait.push(job);hashPump();}
function hashPump(){
  while(hashActive<HASHPAR&&hashWait.length){
    const job=hashWait.shift();
    if(job.cancelled||job.state==="cancel")continue;
    hashActive++;job.hashState="doing";
    job.stEl.textContent="计算哈希中…";
    hashOne(job);}}
async function hashOne(job){
  let digest=null;
  try{digest=await digestOf(job.file);}catch(e){digest=null;}
  hashActive--;job.hashState="done";job.digestCache=digest;
  if(job.cancelled||job.state==="cancel"){
    hashPump();scheduleCheck();return;}
  if(digest){
    job.stEl.textContent="哈希已算，预检中…";
    checkPending.push(job);scheduleCheck();}
  else{job.ready=true;job.stEl.textContent="排队";pump();}
  hashPump();
  if(!hashActive&&!hashWait.length)flushCheck();}
function scheduleCheck(){
  if(checkPending.length>=CHECK_BATCH){flushCheck();return;}
  if(checkPending.length&&!checkTimer){
    checkTimer=setTimeout(()=>{checkTimer=null;flushCheck();},
      CHECK_MS);}}
async function flushCheck(){
  if(checkBusy)return;
  if(checkTimer){clearTimeout(checkTimer);checkTimer=null;}
  if(!checkPending.length)return;
  const batch=checkPending.splice(0,checkPending.length);
  checkBusy=true;
  for(const j of batch)j.stEl.textContent="预检中…";
  let results=null;
  try{const r=await jpost("api/uploads/check",{items:batch.map(j=>({
    hash:j.digestCache,size:j.file.size,name:j.file.name}))});
    if(r&&r.ok&&Array.isArray(r.results))results=r.results;}
  catch(e){results=null;}
  checkBusy=false;
  if(!results){
    for(const j of batch){
      if(j.cancelled||j.state==="cancel")continue;
      j.ready=true;j.stEl.textContent="排队";}
    pump();if(checkPending.length)scheduleCheck();return;}
  const byHash=new Map();
  for(const it of results)if(it&&it.hash)byHash.set(it.hash,it);
  for(const j of batch){
    if(j.cancelled||j.state==="cancel")continue;
    const it=byHash.get(j.digestCache);
    if(it&&it.exists){
      j.stEl.textContent="已存在，跳过上传（秒传）";
      if(!(await fastRegister(j,j.digestCache))){
        j.ready=true;j.stEl.textContent="排队";}}
    else{j.prechecked=true;j.ready=true;
      j.stEl.textContent="排队";}}
  layout();pump();if(checkPending.length)scheduleCheck();}
let pausedAll=false,pauseReason="",consecFails=0,probeTimer=null;
function noteNetOk(){consecFails=0;}
function noteNetFail(){consecFails++;
  if(consecFails>=3&&!pausedAll)setPaused(true,"auto");}
function setPaused(on,reason){
  pausedAll=on;pauseReason=on?(reason||"manual"):"";
  const bn=document.getElementById("alert");
  const pb=document.getElementById("pausebtn");
  if(on){
    bn.style.display="";
    bn.textContent=pauseReason==="auto"
      ?"⚠ 检测到网络异常，已自动暂停。已传分片都保留在服务器上，不会丢进度；网络恢复后会自动继续，你也可以点「继续」立即试一次。"
      :"已手动暂停。已传分片保留在服务器上，点「继续」后从断点接着传。";
    pb.textContent="继续";
    if(pauseReason==="auto")startProbe();
  }else{
    bn.style.display="none";pb.textContent="暂停全部";
    stopProbe();
    for(const j of jobs)if(j._launchChunks)j._launchChunks();
    pump();}
  layout();}
async function probeOnce(){
  try{const c=await jpost("api/uploads/check",{digest:"0".repeat(64)});
    return !!(c&&c.ok);}catch(e){return false;}}
function startProbe(){stopProbe();let okCount=0;
  probeTimer=setInterval(async()=>{
    if(await probeOnce()){okCount++;
      if(okCount>=2)setPaused(false);}
    else okCount=0;},20000);}
function stopProbe(){if(probeTimer){clearInterval(probeTimer);
  probeTimer=null;}}
document.getElementById("pausebtn").onclick=()=>{
  if(pausedAll)setPaused(false);else setPaused(true,"manual");};
window.addEventListener("online",()=>{
  if(pausedAll&&pauseReason==="auto")
    probeOnce().then(ok=>{if(ok)setPaused(false);});});
function isJunk(name,size){const n=(name||"").toLowerCase();
  return size<=0||JUNK.has(n)||n.startsWith("._");}
function fmtB(b){if(b>=1048576)return (b/1048576).toFixed(2)+" MB";
  if(b>=1024)return (b/1024).toFixed(1)+" KB";return b+" B";}
function fmtS(b){return fmtB(b)+"/s";}
function fmtEta(s){if(!isFinite(s))return "";if(s<60)return "约 "+Math.ceil(s)+" 秒";
  if(s<3600)return "约 "+Math.ceil(s/60)+" 分钟";return "约 "+(s/3600).toFixed(1)+" 小时";}
function jpost(u,b){return fetch(u,{method:"POST",
  headers:{"Content-Type":"application/json"},body:JSON.stringify(b)}).then(r=>r.json());}
function jobLoaded(j){let t=j.acked;for(const v of j.liveMap.values())t+=v;
  return Math.min(j.file.size,t);}
function totals(){let l=0,s=0;for(const j of jobs){s+=j.file.size;
  l+=(j.done&&j.state!=="cancel")?j.file.size:jobLoaded(j);}return [l,s];}
function counts(){const c={ok:0,dup:0,fail:0,up:0,q:0,cancel:0};
  for(const j of jobs){
    if(j.state==="ok"){if(j.dup)c.dup++;else c.ok++;}
    else if(j.state==="fail")c.fail++;
    else if(j.state==="cancel")c.cancel++;
    else if(j.state==="queue")c.q++;else c.up++;}
  return c;}
function tick(){layout();const now=Date.now();const tt=totals();
  samples.push([now,tt[0]]);
  while(samples.length>2&&now-samples[0][0]>6000)samples.shift();
  let sp=0;if(samples.length>1){const o=samples[0],dt=(now-o[0])/1000;
  if(dt>=1)sp=(tt[0]-o[1])/dt;}
  document.getElementById("sumbi").style.width=(tt[1]?(tt[0]/tt[1]*100):0)+"%";
  const c=counts();
  let tx="已传 "+fmtB(tt[0])+" / "+fmtB(tt[1])+" · 当前速度 "+fmtS(sp);
  if(sp>0&&tt[0]<tt[1])tx+=" · 剩余 "+fmtB(tt[1]-tt[0])+" · "+fmtEta((tt[1]-tt[0])/sp);
  tx+="　完成 "+(c.ok+c.dup)+"（新 "+c.ok+" · 已存在 "+c.dup+"）";
  if(c.up)tx+=" · 上传中 "+c.up;
  if(c.q)tx+=" · 排队 "+c.q;
  if(c.fail)tx+=" · 失败 "+c.fail;
  if(c.cancel)tx+=" · 已取消 "+c.cancel;
  document.getElementById("sumtx").textContent=tx;
  for(const j of jobs){if(j.state==="up"){const p=j.file.size?jobLoaded(j)/j.file.size:0;
  j.barEl.style.width=(p*100)+"%";
  j.stEl.textContent=(pausedAll?"已暂停 · ":"上传中 ")+Math.round(p*100)+"% · "+fmtB(jobLoaded(j))+" / "+fmtB(j.file.size);}}}
function sendChunk(job,idx){const f=job.file,off=idx*CH,
  end=Math.min(f.size,off+CH),blob=f.slice(off,end);let tries=0;
  const attempt=()=>new Promise((res,rej)=>{const x=new XMLHttpRequest();
  job.xhrs.add(x);
  x.open("PUT","api/uploads/"+job.uid+"/chunk?offset="+off);
  x.upload.onprogress=e=>{job.liveMap.set(idx,e.loaded);};
  x.onload=()=>{job.xhrs.delete(x);try{const d=JSON.parse(x.responseText);
  if(d.ok)res();else rej(new Error(d.message||"分片被拒绝"));}
  catch(_){rej(new Error("分片响应异常"));}};
  x.onabort=()=>{job.xhrs.delete(x);rej(new Error("已取消"));};
  x.onerror=()=>{job.xhrs.delete(x);const er=new Error("网络错误");
  er.net=true;rej(er);};
  x.send(blob);});
  const go=()=>attempt().catch(e=>{if(job.cancelled)throw e;
  if(pausedAll&&e.net){const er=new Error("已暂停");er.paused=true;throw er;}
  tries++;
  if(tries<3)return new Promise(r=>setTimeout(r,1000)).then(go);throw e;});
  return go();}
async function fastRegister(job,digest){
  let reg=null;
  try{reg=await jpost("api/uploads/register",{digest:digest,
    name:job.file.name,tags:document.getElementById("tags").value,
    source:document.getElementById("source").value,
    relpath:job.rel,
    library_id:document.getElementById("libsel").value});}catch(e){reg=null;}
  if(reg&&reg.ok){
    job.done=true;job.state="ok";job.dup=true;
    job.barEl.style.width="100%";hideX(job);
    job.stEl.textContent="已存在，跳过上传（秒传）";
    batchDone.set(digest,true);
    layout();return true;}
  return false;}
async function runJob(job){const f=job.file;
  if(job.cancelled){job.state="cancel";job.done=true;
  job.stEl.textContent="已取消";return;}
  job.state="init";
  if(!job.prechecked){
    job.stEl.textContent="本地校验是否已存在…";
    let digest=job.digestCache;
    if(!digest){
      try{digest=await digestOf(f);}catch(e){digest=null;}
      job.digestCache=digest;}
    if(digest){
      let exists=batchDone.has(digest);
      if(!exists){
        try{const c=await jpost("api/uploads/check",{digest:digest});
          exists=!!(c&&c.ok&&c.exists);}catch(e){exists=false;}}
      if(exists){
        if(await fastRegister(job,digest))return;}}}
  job.stEl.textContent="初始化…";
  const base=job.rel.split("/").pop();
  let init;try{init=await jpost("api/uploads/init",{name:f.name,size:f.size,
  title:base.replace(/\.[^.]+$/,""),
  tags:document.getElementById("tags").value,
  source:document.getElementById("source").value,
  relpath:job.rel,
  library_id:document.getElementById("libsel").value});}catch(e){init=null;}
  if(!init){noteNetFail();job.state="queue";
  job.stEl.textContent="初始化遇网络异常，恢复后自动重试";layout();return;}
  if(!init.ok){job.state="fail";job.done=true;
  job.stEl.textContent="失败："+(init.message||"网络错误");showRetry(job);return;}
  job.uid=init.uid;job.state="up";job.acked=0;job.liveMap.clear();
  job.next=0;job.active=0;job.retryChunks=[];job.failed=null;
  job.sessionLost=false;job.phase="chunks";
  await waitChunks(job);
  await afterChunks(job);}
function launchChunks(job){
  const n=Math.ceil(job.file.size/CH);
  if(!job.failed&&!job.cancelled){
    while(job.active<PARC&&!pausedAll){
      let idx;
      if(job.retryChunks.length)idx=job.retryChunks.shift();
      else if(job.next<n)idx=job.next++;
      else break;
      job.active++;
      sendChunk(job,idx).then(()=>{job.active--;noteNetOk();
        job.acked+=Math.min(CH,job.file.size-idx*CH);
        job.liveMap.delete(idx);launchChunks(job);})
      .catch(e=>{job.active--;job.liveMap.delete(idx);
        if(job.cancelled){}
        else if(e.paused){job.retryChunks.push(idx);}
        else if(e.net){job.retryChunks.push(idx);noteNetFail();}
        else if((e.message||"").indexOf("会话不存在")>=0){
          job.sessionLost=true;job.failed=e;}
        else job.failed=e;
        launchChunks(job);});}}
  if(!job.active&&(job.failed||job.cancelled||
      (job.next>=n&&!job.retryChunks.length))){
    if(job._finChunks){const fin=job._finChunks;
      job._finChunks=null;fin();}}}
function waitChunks(job){
  return new Promise(fin=>{job._finChunks=fin;
    job._launchChunks=()=>launchChunks(job);launchChunks(job);});}
async function afterChunks(job){
  if(job.cancelled){job.state="cancel";job.done=true;
    job.stEl.textContent="已取消";layout();return;}
  if(job.failed){job.done=true;job.state="fail";
    job.stEl.textContent="失败："+job.failed.message+"（已传进度保留，可点继续）";
    showRetry(job);layout();return;}
  await finishJob(job);}
async function finishJob(job){
  job.phase="fin";job.state="fin";job.stEl.textContent="入库中…";
  let done;try{done=await jpost("api/uploads/"+job.uid+"/complete",{});}
  catch(e){done=null;}
  if(done&&done.ok){job.done=true;job.state="ok";
    job.dup=!!done.duplicate;
    if(job.digestCache)batchDone.set(job.digestCache,true);
    job.barEl.style.width="100%";hideX(job);
    job.stEl.textContent=done.duplicate?"内容已存在，已新增条目（不重复占空间）":"已入库，等待归档";
    layout();return;}
  if(!done&&job.digestCache){
    let landed=false;
    try{const c=await jpost("api/uploads/check",{digest:job.digestCache});
      landed=!!(c&&c.ok&&c.exists);}catch(e){landed=false;}
    if(landed){job.done=true;job.state="ok";
      job.barEl.style.width="100%";hideX(job);
      job.stEl.textContent="已入库（响应丢失后经校验确认）";
      layout();return;}}
  if(done&&done.message&&done.message.indexOf("会话")>=0){
    job.sessionLost=true;job.sessHeal=(job.sessHeal||0)+1;
    if(job.sessHeal<=2){
      job.stEl.textContent="服务器会话已失效，正在自动重新上传…";
      layout();const j=job;
      setTimeout(()=>{if(!j.cancelled)resumeJob(j);},600);return;}}
  if(!done)noteNetFail();
  job.done=true;job.state="fail";
  job.stEl.textContent="失败："+((done&&done.message)||"网络错误")+"（可点继续重试入库）";
  showRetry(job);layout();}
function resumeJob(job){
  if(job.retryBtn){job.retryBtn.remove();job.retryBtn=null;}
  job.done=false;job.cancelled=false;
  if(job.sessionLost||!job.uid){
    job.uid=null;job.sessionLost=false;job.failed=null;
    job.acked=0;job.next=0;job.retryChunks=[];job.liveMap.clear();
    job.barEl.style.width="0%";runJob(job);return;}
  if(job.phase==="fin"){job.failed=null;finishJob(job);return;}
  job.failed=null;job.state="up";
  job.stEl.textContent="继续上传…";
  (async()=>{await waitChunks(job);await afterChunks(job);})();}
function hideX(job){if(job.xBtn)job.xBtn.style.display="none";}
function showRetry(job){hideX(job);if(job.retryBtn)return;
  const b=document.createElement("button");b.type="button";
  b.className="ghost";b.textContent="继续";b.style.marginLeft="8px";
  b.onclick=()=>{b.remove();job.retryBtn=null;resumeJob(job);};
  job.stEl.after(b);job.retryBtn=b;}
function cancelJob(job){
  if(job.state==="queue"){job.cancelled=true;job.state="cancel";
  job.done=true;job.stEl.textContent="已取消";hideX(job);layout();}
  else if(job.state==="up"||job.state==="init"){job.cancelled=true;
  for(const x of[...job.xhrs])x.abort();
  job.stEl.textContent="取消中…";
  if(job._launchChunks)job._launchChunks();}}
async function worker(){workers++;
  for(;;){
    if(pausedAll)break;
    const j=jobs.find(x=>x.state==="queue"&&x.ready);
    if(!j)break;
    await runJob(j);}
  workers--;if(!workers){const c=counts();
  if((c.q||c.up)&&!pausedAll){
    document.getElementById("msg").textContent=
      "正在预检（文件名 / 哈希）…";}
  else{clearInterval(timer);timer=null;tick();
    document.getElementById("msg").textContent=
      (c.q||c.up)?"已暂停（进度保留）":"本批处理完";}}}
function pump(){document.getElementById("sum").style.display="";
  if(!timer){samples=[];timer=setInterval(tick,500);}
  let need=jobs.filter(j=>j.state==="queue").length;
  while(workers<PARF&&need>0){worker();need--;}}
function esc(t){return t.replace(/</g,"&lt;");}
function enqueue(pairs){
  let skipped=0,added=0;
  for(const pr of pairs){
    if(isJunk(pr.f.name,pr.f.size)){skipped++;continue;}
    const row=document.createElement("div");
    const dir=pr.rel.slice(0,pr.rel.length-pr.f.name.length);
    row.innerHTML="<div style='font-size:13.5px;margin-bottom:5px'>"+
    (dir?"<span style='color:#8b94a7'>"+esc(dir)+"</span>":"")+
    esc(pr.f.name)+" · "+fmtB(pr.f.size)+" · <span class='st'>排队</span></div>"+
    "<div class='progress'><i></i></div>";
    const xb=document.createElement("button");xb.type="button";
    xb.className="ghost";xb.textContent="✕";xb.title="取消";
    xb.style.marginLeft="8px";
    row.querySelector("div").appendChild(xb);
    elQueue.appendChild(row);
    const job={file:pr.f,rel:pr.rel,row:row,
    stEl:row.querySelector(".st"),barEl:row.querySelector("i"),
    xBtn:xb,acked:0,liveMap:new Map(),xhrs:new Set(),
    state:"queue",done:false,cancelled:false,dup:false,retryBtn:null,
    uid:null,next:0,active:0,retryChunks:[],failed:null,
    sessionLost:false,phase:"",digestCache:null,
    ready:false,prechecked:false,hashState:"",
    nameState:"",nameSkip:false,nameBtn:null,
    _finChunks:null,_launchChunks:null};
    xb.onclick=()=>cancelJob(job);
    jobs.push(job);added++;nameEnqueue(job);}
  if(skipped)document.getElementById("msg").textContent=
    "已跳过 "+skipped+" 个空文件 / 系统文件";
  if(added){layout();pump();}}
function pickedPairs(){
  const out=[];
  for(const f of document.getElementById("files").files)
    out.push({f:f,rel:f.webkitRelativePath||f.name});
  for(const f of document.getElementById("dir").files)
    out.push({f:f,rel:f.webkitRelativePath||f.name});
  return out;}
function pickedNote(){const p=pickedPairs();
  let s=0;for(const x of p)s+=x.f.size;
  document.getElementById("picked").textContent=
    p.length?("已选 "+p.length+" 个文件 · "+fmtB(s)):"";}
document.getElementById("pickf").onclick=()=>document.getElementById("files").click();
document.getElementById("pickd").onclick=()=>document.getElementById("dir").click();
document.getElementById("files").addEventListener("change",pickedNote);
document.getElementById("dir").addEventListener("change",pickedNote);
document.getElementById("go").onclick=()=>{
  const pairs=pickedPairs();
  if(!pairs.length){document.getElementById("msg").textContent="先选择文件或文件夹";return;}
  document.getElementById("msg").textContent="";
  document.getElementById("files").value="";
  document.getElementById("dir").value="";
  document.getElementById("picked").textContent="";
  enqueue(pairs);};
async function collectFromDrop(dt){
  const items=[...(dt.items||[])].filter(i=>i.kind==="file");
  const entries=items.map(i=>i.webkitGetAsEntry&&i.webkitGetAsEntry()).filter(Boolean);
  if(!entries.length)
    return [...dt.files].map(f=>({f:f,rel:f.webkitRelativePath||f.name}));
  const out=[];
  async function walk(en,path){
    if(en.isFile){const f=await new Promise(r=>en.file(r));
      out.push({f:f,rel:path+en.name});}
    else if(en.isDirectory){const rd=en.createReader();let batch;
      do{batch=await new Promise(r=>rd.readEntries(r));
        for(const c of batch)await walk(c,path+en.name+"/");
      }while(batch.length);}}
  for(const en of entries)await walk(en,"");
  return out;}
const dz=document.getElementById("dz");
dz.addEventListener("dragover",e=>{e.preventDefault();dz.style.outline="2px dashed #4f7cff";});
dz.addEventListener("dragleave",()=>{dz.style.outline="";});
dz.addEventListener("drop",async e=>{e.preventDefault();dz.style.outline="";
  const mg=document.getElementById("msg");
  mg.textContent="正在读取拖入的文件夹…";
  const pairs=await collectFromDrop(e.dataTransfer);
  mg.textContent="";
  enqueue(pairs);});
</script>
"""


def page_upload(base_href=""):
    body = UPLOAD_PAGE.replace(
        "__BUDGET__", _fmt_size(STAGING_BUDGET)).replace(
        "__LIB_OPTIONS__", _lib_options_html())
    return _page("上传", body, base_href=base_href)

def _admin_data():
    data = {"alist_ok": False, "alist_error": "", "storage": None,
            "counts": {}, "entries": 0, "staging": _staging_bytes(),
            "disk_free": _disk_free(),
            "alist_pass_set": bool(_cred("alist_pass", "ALIST_PASS")),
            "google_token_set": bool(_cred("google_refresh_token")),
            "google_client_set": bool(_cred("google_client_id")
                                      and _cred("google_client_secret")),
            "dav_set": bool(_load_creds().get("dav_pass_hash")),
            "last_backup": kv_get("last_backup_at", ""),
            "last_backup_error": kv_get("last_backup_error", ""),
            "queue": [], "video_libraries": [], "file_categories": [],
            "novels": [], "kind_counts": {}, "kind_status": {}}
    with _db() as conn:
        for r in conn.execute(
                "SELECT status, COUNT(*) c FROM files GROUP BY status"):
            data["counts"][r["status"]] = r["c"]
        data["entries"] = conn.execute(
            "SELECT COUNT(*) c FROM entries").fetchone()["c"]
        data["queue"] = [dict(r) for r in conn.execute(
            "SELECT hash, ext, status, error, retries FROM files "
            "WHERE status IN ('local', 'uploading', 'error') "
            "ORDER BY created_at LIMIT 50")]
        data["video_libraries"] = [dict(r) for r in conn.execute(
            "SELECT l.*, (SELECT COUNT(*) FROM entries e "
            "WHERE e.library_id = l.id) AS n FROM libraries l "
            "WHERE l.kind = 'video' ORDER BY l.is_default DESC, l.id")]
        data["file_categories"] = _file_categories()
        data["novels"] = [dict(r) for r in conn.execute(
            "SELECT e.id AS id, e.title AS title, "
            "m.char_count AS chars, m.chapters AS chaps, "
            "COALESCE(m.title_len, 0) AS title_len, "
            "COALESCE(m.split_stats, '') AS split_stats "
            "FROM entries e JOIN files f ON f.hash = e.hash "
            "LEFT JOIN novel_meta m ON m.hash = e.hash "
            "WHERE f.kind = 'novel' ORDER BY e.id")]
        data["kind_counts"] = {r["kind"]: r["c"] for r in conn.execute(
            "SELECT f.kind AS kind, COUNT(*) AS c "
            "FROM entries e JOIN files f "
            "ON f.hash = e.hash GROUP BY f.kind")}
        data["kind_status"] = {}
        for r in conn.execute(
                "SELECT kind, status, COUNT(*) AS c "
                "FROM files GROUP BY kind, status"):
            data["kind_status"].setdefault(
                r["kind"], {})[r["status"]] = r["c"]
    try:
        st = ALIST.drive_storage()
        data["alist_ok"] = True
        if st:
            data["storage"] = {"driver": st.get("driver"),
                               "status": st.get("status")}
    except Exception as exc:
        data["alist_error"] = str(exc)[:200]
    return data


def _admin_sections():
    d = _admin_data()
    counts = " · ".join("%s %d" % ({"archived": "已归档", "local": "待归档",
                                    "uploading": "归档中",
                                    "error": "失败"}.get(k, k), v)
                         for k, v in sorted(d["counts"].items())) or "暂无"
    last_backup = ("从未" if not d["last_backup"] else time.strftime(
        "%Y-%m-%d %H:%M", time.localtime(float(d["last_backup"]))))
    queue_rows = "".join(
        '<div class="kv">%s — %s%s %s</div>'
        % (_esc(r["hash"][:10] + "…" + ("." + r["ext"] if r["ext"] else "")),
           {"local": "待归档", "uploading": "归档中",
            "error": "失败"}.get(r["status"], r["status"]),
           ("（重试 %d）" % r["retries"]) if r["retries"] else "",
           ('<button type="button" class="ghost retry" data-h="%s">重试</button>'
            % r["hash"]) if r["status"] == "error" else "")
        + (('<div class="err">%s</div>' % _esc(r["error"]))
           if r["error"] else "")
        for r in d["queue"]) or '<div class="kv">队列为空。</div>'
    storage_line = "未连接"
    if d["storage"]:
        storage_line = "%s · 状态 %s" % (d["storage"]["driver"],
                                         d["storage"]["status"])
    lib_rows = []
    for l in d["video_libraries"]:
        dele = ('<button type="button" class="danger" data-del="%d">删除</button>'
                % l["id"]) if (not l["is_default"] and not l["n"]) else ""
        lib_rows.append(
            '<div style="display:flex;gap:8px;align-items:center;margin:6px 0">'
            '<input type="text" class="libname" data-id="%d" value="%s" '
            'style="flex:1">'
            '<span class="muted">%d 条%s</span>%s</div>'
            % (l["id"], _esc(l["name"]), l["n"],
               " · 默认库" if l["is_default"] else "", dele))
    cat_rows = []
    for c in d["file_categories"]:
        cat_rows.append(
            '<div style="display:flex;gap:8px;align-items:center;margin:6px 0">'
            '<input type="text" class="fcname" value="%s" style="width:130px">'
            '<input type="text" class="fcexts" value="%s" style="flex:1" '
            'placeholder="扩展名，空格分隔；留空 = 兜底类别">'
            '<button type="button" class="danger fcdel">删除行</button></div>'
            % (_esc(c["name"]), _esc(c["exts"])))
    ntl_rows = []
    for nv in d["novels"]:
        try:
            _nch = len(json.loads(nv["chaps"] or "[]"))
        except Exception:
            _nch = 0
        try:
            _st = json.loads(nv["split_stats"] or "")
        except Exception:
            _st = None
        _stline = ""
        if isinstance(_st, dict) and (
                _st.get("rule") or _st.get("ai")
                or _st.get("fixed") or _st.get("mechanical")):
            _seg = []
            if _st.get("rule"):
                _seg.append("规则 %d 章" % _st["rule"])
            if _st.get("ai"):
                _seg.append("AI %d 章" % _st["ai"])
            if _st.get("fixed"):
                _seg.append("固定 %d 章" % _st["fixed"])
            if _st.get("mechanical"):
                _seg.append("机械 %d 段" % _st["mechanical"])
            _txt = "上次切分定界：" + " · ".join(_seg)
            if _st.get("ai") and _st.get("model"):
                _txt += "（模型 %s）" % _st["model"]
            if _st.get("fallback"):
                _txt += "；回退：%s" % _st["fallback"]
            _stline = ('<div class="muted" '
                       'style="margin:-2px 0 6px">%s</div>'
                       % _esc(_txt))
        ntl_rows.append(
            '<div class="ntlitem"><div style="display:flex;'
            'gap:8px;align-items:center;margin:6px 0">'
            '<span class="ntltitle" style="flex:1">%s</span>'
            '<span class="muted">%d 章 · %s · 标题字数</span>'
            '<input type="number" class="ntlen" data-id="%d" '
            'value="%d" min="0" max="30" style="width:64px">'
            '<button type="button" class="ntlsave" data-id="%d">'
            '保存并重切</button></div>'
            % (_esc(nv["title"] or ""), _nch, _fmt_wchars(nv["chars"]),
               nv["id"], nv["title_len"] or 0, nv["id"])
            + _stline + '</div>')
    sec_videos = (
        '<div class="panel"><h2>视频主题库</h2>'
        + "".join(lib_rows)
        + '<div style="display:flex;gap:8px;margin-top:10px">'
        '<button type="button" id="libsave">保存名称</button>'
        '<input type="text" id="libnew" placeholder="新库名" style="flex:1">'
        '<button type="button" id="libadd">＋ 添加库</button></div>'
        '<div id="libmsg" class="muted"></div></div>'
        )
    sec_filecats = (
        '<div class="panel"><h2>文件类别规则</h2>'
        '<div id="fcrows">' + "".join(cat_rows) + '</div>'
        + '<div style="display:flex;gap:8px;margin-top:10px">'
        '<button type="button" id="fcadd">＋ 添加一行</button>'
        '<button type="button" id="fcsave">保存全部规则</button></div>'
        '<div class="muted">入库时按扩展名自上而下命中第一个类别；'
        '扩展名留空的一行是兜底类别（命不中进它）。改规则只影响新入库；'
        '已入库文件在「文件」页逐个改类。</div>'
        '<div id="fcmsg" class="muted"></div></div>')
    sec_ext = (
        '<div class="panel"><h2>\u624b\u673a\u4e66\u6e90'
        '\uff08\u641c\u4e66\u5927\u5e08 / \u9605\u8bfb\uff09</h2>'
        '<div class="kv">\u5bfc\u5165\u5730\u5740\uff1a<code>'
        + _esc(_ext_import_url()) +
        '</code></div>'
        '<p style="color:#8b94a7;font-size:13px;line-height:1.7">'
        '\u5728\u624b\u673a\u9605\u8bfb App \u91cc\u9009'
        '\u300c\u5bfc\u5165\u4e66\u6e90 \u2192 \u7f51\u7edc'
        '\u5bfc\u5165\u300d\uff0c\u7c98\u8d34\u4e0a\u9762'
        '\u7684\u5730\u5740\uff0c\u5373\u53ef\u628a\u8d44'
        '\u6e90\u5e93\u91cc\u7684\u5c0f\u8bf4\u5f53\u4f5c'
        '\u4e00\u4e2a\u4e66\u6e90\u641c\u7d22\u3001\u9605'
        '\u8bfb\u3002\u91cd\u7f6e\u4ee4\u724c\u540e\u65e7'
        '\u5730\u5740\u7acb\u5373\u5931\u6548\u3002</p>'
        '<p><button type="button" id="extreset">'
        '\u91cd\u7f6e\u4ee4\u724c</button> '
        '<span class="msg" id="extmsg"></span></p></div>')
    sec_js_videos = (
        '<script>'
        'async function postJ(u,b){const r=await fetch(u,{method:"POST",'
        'headers:{"Content-Type":"application/json"},body:JSON.stringify(b)});'
        'return r.json();}'
        'const lm=document.getElementById("libmsg");'
        'document.getElementById("libsave").onclick=async function(){'
        'const ren={};'
        'document.querySelectorAll(".libname").forEach(function(el){'
        'ren[el.dataset.id]=el.value;});'
        'const j=await postJ("api/admin/libraries",{renames:ren});'
        'lm.textContent=j.message||(j.ok?"已保存。":"失败");'
        'if(j.ok)setTimeout(function(){location.reload();},700);};'
        'document.getElementById("libadd").onclick=async function(){'
        'const v=document.getElementById("libnew").value.trim();if(!v)return;'
        'const j=await postJ("api/admin/libraries",{add_name:v});'
        'lm.textContent=j.message||"";if(j.ok)location.reload();};'
        'document.querySelectorAll("[data-del]").forEach(function(el){'
        'el.onclick=async function(){'
        'if(!confirm("删除这个空库？"))return;'
        'const j=await postJ("api/admin/libraries",'
        '{delete_id:parseInt(el.dataset.del,10)});'
        'lm.textContent=j.message||"";if(j.ok)location.reload();};});'
        '</script>')
    sec_js_filecats = (
        '<script>'
        'async function postJ(u,b){const r=await fetch(u,{method:"POST",'
        'headers:{"Content-Type":"application/json"},body:JSON.stringify(b)});'
        'return r.json();}'
        'const fcrows=document.getElementById("fcrows");'
        'const fm=document.getElementById("fcmsg");'
        'function bindDel(){document.querySelectorAll(".fcdel").forEach('
        'function(el){el.onclick=function(){'
        'el.parentElement.remove();};});}'
        'bindDel();'
        'document.getElementById("fcadd").onclick=function(){'
        'const dv=document.createElement("div");'
        'dv.style.cssText="display:flex;gap:8px;align-items:center;margin:6px 0";'
        'dv.innerHTML="<input type=\'text\' class=\'fcname\' '
        'style=\'width:130px\'>'
        '<input type=\'text\' class=\'fcexts\' style=\'flex:1\' '
        'placeholder=\'扩展名，空格分隔；留空 = 兜底类别\'>'
        '<button type=\'button\' class=\'danger fcdel\'>删除行</button>\";'
        'fcrows.appendChild(dv);bindDel();};'
        'document.getElementById("fcsave").onclick=async function(){'
        'const items=[];'
        'fcrows.querySelectorAll(":scope > div").forEach(function(row){'
        'const n=row.querySelector(".fcname"),e=row.querySelector(".fcexts");'
        'if(n&&e)items.push({name:n.value,exts:e.value});});'
        'const j=await postJ("api/admin/filecats",{items:items});'
        'fm.textContent=j.message||(j.ok?"已保存。":"失败");'
        'if(j.ok)setTimeout(function(){location.reload();},700);};'
        '</script>')
    sec_js_ext = (
        '<script>'
        'document.getElementById("extreset").onclick=async function(){'
        'if(!confirm("\u91cd\u7f6e\u540e\u65e7\u5bfc\u5165'
        '\u5730\u5740\u7acb\u5373\u5931\u6548\uff0c\u624b'
        '\u673a\u4e0a\u9700\u91cd\u65b0\u5bfc\u5165\u3002'
        '\u7ee7\u7eed\uff1f"))return;'
        'const j=await postJ("api/admin/ext-token",{});'
        'const m=document.getElementById("extmsg");'
        'm.textContent=j.ok?"\u5df2\u91cd\u7f6e\uff0c\u9875'
        '\u9762\u5237\u65b0\u4e2d\u2026":'
        '("\u5931\u8d25\uff1a"+(j.message||""));'
        'if(j.ok)setTimeout(function(){location.reload();},700);};'
        '</script>')
    sec_uptoken = (
        '<div class="panel"><h2>批量上传令牌</h2>'
        '<div class="kv">上传令牌：<code>'
        + _esc(_upload_token()) +
        '</code></div>'
        '<p style="color:#8b94a7;font-size:13px;line-height:1.7">'
        '给批量上传脚本用的令牌：第一次运行脚本时会问起，粘贴即可，'
        '脚本会记住它。重置后旧令牌立即失效，脚本下次运行时需重新输入。'
        '脚本下载见「上传」页。</p>'
        '<p><button type="button" id="uptokenreset">'
        '重置令牌</button> '
        '<span class="msg" id="uptokenmsg"></span></p></div>')
    sec_js_uptoken = (
        '<script>'
        'async function postJ(u,b){const r=await fetch(u,{method:"POST",'
        'headers:{"Content-Type":"application/json"},body:JSON.stringify(b)});'
        'return r.json();}'
        'document.getElementById("uptokenreset").onclick=async function(){'
        'if(!confirm("重置后旧令牌立即失效，脚本下次运行时需重新输入。'
        '继续？"))return;'
        'const j=await postJ("api/admin/upload-token",{});'
        'const m=document.getElementById("uptokenmsg");'
        'm.textContent=j.ok?"已重置，页面刷新中…":'
        '("失败："+(j.message||""));'
        'if(j.ok)setTimeout(function(){location.reload();},700);};'
        '</script>')
    _ai_key, _ai_model, _ai_on = _ai_title_config()
    _ai_batch = _ai_batch_size()
    _ai_stats_rows = []
    _ai_latest = None
    for nv in d["novels"]:
        try:
            _s = json.loads(nv["split_stats"] or "")
        except Exception:
            _s = None
        if not isinstance(_s, dict):
            _s = None
        _ai_stats_rows.append((nv, _s))
        if _s and (_s.get("ai") or 0) > 0:
            if _ai_latest is None or (_s.get("at") or 0) > (
                    _ai_latest[1].get("at") or 0):
                _ai_latest = (nv, _s)
    _ai_recent = "暂无"
    if _ai_latest is not None:
        _nv0, _s0 = _ai_latest
        _when0 = "时间未记录"
        if _s0.get("at"):
            _when0 = time.strftime("%Y-%m-%d %H:%M",
                                   time.localtime(_s0["at"]))
        _ai_recent = "《%s》 · %s · AI 定界 %d 章%s" % (
            _nv0["title"] or "", _when0, _s0.get("ai") or 0,
            (" · 模型 " + str(_s0["model"]))
            if _s0.get("model") else "")
    _ais_rows = []
    for nv, _s in _ai_stats_rows:
        if _s is None:
            _comp = "尚无切分记录"
            _badge = ""
            _when = ""
        else:
            _segs = []
            if _s.get("rule"):
                _segs.append("规则 %d" % _s["rule"])
            if _s.get("ai"):
                _segs.append("AI %d" % _s["ai"])
            if _s.get("fixed"):
                _segs.append("固定 %d" % _s["fixed"])
            if _s.get("mechanical"):
                _segs.append("机械 %d" % _s["mechanical"])
            _comp = " · ".join(_segs) if _segs else "无定界记录"
            if _s.get("model"):
                _comp += " · 模型 " + str(_s["model"])
            _badge = ('<span class="chip" style="background:#7a2e2e;'
                      'color:#ffc9c9">AI 定界</span> ') \
                if (_s.get("ai") or 0) > 0 else ""
            if (_s.get("ai_pending") or 0) > 0:
                _badge += ('<span class="chip" '
                           'style="background:#6b5510;'
                           'color:#ffe1a8">待分析 %d 章</span> '
                           % _s["ai_pending"])
            _when = ""
            if _s.get("at"):
                _when = " · " + time.strftime(
                    "%Y-%m-%d %H:%M", time.localtime(_s["at"]))
        _ais_rows.append(
            '<div class="aiitem"><div style="display:flex;'
            'gap:8px;align-items:center;margin:5px 0">'
            '<span class="aititle" style="flex:1">%s%s</span>'
            '<span class="muted">%s%s</span></div></div>'
            % (_badge, _esc(nv["title"] or ""),
               _esc(_comp), _esc(_when)))
    ai_block = (
        '<div style="border-top:1px solid #262c3d;'
        'margin-top:12px;padding-top:10px">'
        '<div class="kv">AI 标题定界（OpenRouter）：'
        'key <b>%s</b> · AI 定界 <b>%s</b></div>'
        % ("已配置" if _ai_key else "未配置",
           "已启用" if _ai_on else "未启用"))
    _ai_pend_books = sum(
        1 for _nv, _s in _ai_stats_rows
        if _s and (_s.get("ai_pending") or 0) > 0)
    _ai_pend_chs = sum(
        (_s.get("ai_pending") or 0)
        for _nv, _s in _ai_stats_rows if _s)
    ai_block += (
        '<div class="kv">状态总览：模型 <b>%s</b> · 批大小 '
        '<b>%d</b> · 并发 <b>%d</b> · 单批 max_tokens 上限 '
        '<b>%d</b>（硬顶 %d） · 单批响应字节顶 <b>%d</b></div>'
        '<div class="kv">最近一次 AI 切分：%s</div>'
        '<div class="kv">待分析：<b>%d 本 · %d 章</b>'
        '（导入时只切了规则；这些书被打开阅读或被手机书源'
        '拉目录时，才在后台补跑 AI）</div>'
        % (_esc(_ai_model), _ai_batch, _AI_MAX_WORKERS,
           _ai_max_tokens(_ai_batch), _AI_MAX_TOKENS_CAP,
           _ai_resp_bytes(_ai_batch), _esc(_ai_recent),
           _ai_pend_books, _ai_pend_chs))
    ai_block += (
        '<p style="color:#8b94a7;font-size:13px;line-height:1.7;'
        'margin:8px 0 2px">触发说明：导入新书只跑规则切分，'
        '不调用 AI；切分后仍留有可改善章节的书会被标为「待分析」。'
        '待分析的书第一次被打开阅读、或被手机书源拉目录时，'
        '后台才对那一本的待处理章节补跑 AI（找回章首走选界、'
        '其余走字数判定），完成后清标记；分析中页面照常显示'
        '旧标题，失败则保留标记、下次打开重试。管理页对某本书'
        '「保存并重切」是明确意图，立即全量跑完（含 AI）并清'
        '标记。平台没有后台定时调用。开关关闭或未配置 key 时，'
        '切分全程只用规则，待分析标记也不会被触发。</p>')
    ai_block += (
        '<div style="display:grid;gap:9px;max-width:520px;'
        'margin-top:8px">'
        '<input type="password" id="aiorkey" '
        'autocomplete="off" placeholder="填入 OpenRouter '
        'API key（只写不回显，留空不改）">'
        '<input type="text" id="aiormodel" value="%s" '
        'placeholder="模型名，如 google/gemini-2.5-flash">'
        '<label style="font-size:13px;color:#8b94a7">'
        '<input type="checkbox" id="aioren"%s> 启用 AI 定界'
        '（导入只切规则并标记待分析，阅读待分析的书时自动'
        '补跑；管理页手动重切立即全量跑 AI；失败自动回退'
        '规则）</label>'
        '<span><button type="button" id="aiorsave">'
        '保存 AI 设置</button> '
        '<span class="msg" id="aiormsg"></span></span>'
        '</div>'
        % (_esc(_ai_model), " checked" if _ai_on else ""))
    ai_block += (
        '<div style="border-top:1px solid #262c3d;'
        'margin-top:12px;padding-top:10px">'
        '<div style="display:flex;align-items:center;'
        'margin:6px 0"><b style="flex:1">全库切分构成</b>'
        '<button type="button" id="aistoggle" class="ghost">'
        '收起</button></div>'
        '<div id="aisbody">'
        '<div style="display:flex;gap:8px;align-items:center;'
        'margin:6px 0">'
        '<input type="text" id="aisearch" '
        'placeholder="搜索书名" style="flex:1">'
        '<span class="muted" id="aicount">共 %d 本</span></div>'
        '<div id="aisbox" style="max-height:40vh;'
        'overflow-y:auto">'
        % len(_ais_rows)
        + "".join(_ais_rows)
        + '</div></div></div></div>')
    sec_novels = (
        '<div class="panel"><h2>小说切分（标题字数）'
        '<button type="button" id="ntltoggle" class="ghost" '
        'style="float:right">收起</button></h2>'
        '<div id="ntlbody">'
        '<div style="display:flex;gap:8px;align-items:center;'
        'margin:6px 0">'
        '<input type="text" id="ntlsearch" '
        'placeholder="搜索书名" style="flex:1">'
        '<span class="muted" id="ntlcount">共 %d 本</span></div>'
        '<div id="ntlbox" style="max-height:50vh;overflow-y:auto">'
        % len(ntl_rows)
        + "".join(ntl_rows)
        + '</div>'
        + '<div class="muted">标题字数 0 = 自动：先用结构断点'
        '定界，定不出时按本书标题长度推断，再不行默认 4 字；'
        '填 N 时，标题与正文连排无标点则按「第X章」后固定 '
        'N 字定界。「第X章」后紧跟的顿号等标点不计入字数。'
        '保存后立即按新值重切该书。</div>'
        '<div id="ntlmsg" class="muted"></div>' + ai_block
        + '</div></div>')
    sec_js_novels = (
        '<script>'
        'document.querySelectorAll(".ntlsave").forEach(function(b){'
        'b.onclick=async function(){'
        'let inp=null;'
        'document.querySelectorAll(".ntlen").forEach(function(x){'
        'if(x.dataset.id===b.dataset.id)inp=x;});'
        'const j=await postJ("api/admin/novel/title-len",'
        '{entry_id:parseInt(b.dataset.id),'
        'title_len:parseInt((inp&&inp.value)||"0")});'
        'const m=document.getElementById("ntlmsg");'
        'm.textContent=j.ok?("已重切：" + j.chapters + " 章"):'
        '("失败：" + (j.message || ""));'
        'if(j.ok)setTimeout(function(){location.reload();},900);};});'
        'var ntg=document.getElementById("ntltoggle"),'
        'nbd=document.getElementById("ntlbody");'
        'if(ntg&&nbd)ntg.onclick=function(){'
        'var hid=nbd.style.display==="none";'
        'nbd.style.display=hid?"":"none";'
        'ntg.textContent=hid?"收起":"展开";};'
        'var nsr=document.getElementById("ntlsearch"),'
        'nct=document.getElementById("ntlcount"),'
        'nitems=document.querySelectorAll(".ntlitem");'
        'if(nsr)nsr.oninput=function(){'
        'var q=nsr.value.trim().toLowerCase(),vis=0;'
        'nitems.forEach(function(it){'
        'var t=it.querySelector(".ntltitle");'
        'var hit=!q||(t&&t.textContent.toLowerCase()'
        '.indexOf(q)>=0);'
        'it.style.display=hit?"":"none";if(hit)vis++;});'
        'if(nct)nct.textContent=q?(vis+" / "+nitems.length):'
        '("共 "+nitems.length+" 本");};'
        '</script>')
    sec_js_novels += (
        '<script>'
        'document.getElementById("aiorsave").onclick=async function(){'
        'const j=await postJ("api/admin/novel/ai-config",'
        '{openrouter_key:document.getElementById("aiorkey").value,'
        'model:document.getElementById("aiormodel").value,'
        'enabled:document.getElementById("aioren").checked});'
        'const m=document.getElementById("aiormsg");'
        'm.textContent=j.ok?"已保存，页面刷新中…":'
        '("失败：" + (j.message || ""));'
        'if(j.ok)setTimeout(function(){location.reload();},800);};'
        '</script>')
    sec_js_novels += (
        '<script>'
        'var atg=document.getElementById("aistoggle"),'
        'abd=document.getElementById("aisbody");'
        'if(atg&&abd)atg.onclick=function(){'
        'var hid=abd.style.display==="none";'
        'abd.style.display=hid?"":"none";'
        'atg.textContent=hid?"收起":"展开";};'
        'var asr=document.getElementById("aisearch"),'
        'act=document.getElementById("aicount"),'
        'aitems=document.querySelectorAll(".aiitem");'
        'if(asr)asr.oninput=function(){'
        'var q=asr.value.trim().toLowerCase(),vis=0;'
        'aitems.forEach(function(it){'
        'var t=it.querySelector(".aititle");'
        'var hit=!q||(t&&t.textContent.toLowerCase()'
        '.indexOf(q)>=0);'
        'it.style.display=hit?"":"none";if(hit)vis++;});'
        'if(act)act.textContent=q?(vis+" / "+aitems.length):'
        '("共 "+aitems.length+" 本");};'
        '</script>')
    sec_status = (
        '<div class="panel"><h2>状态</h2><div class="kv">'
        'AList：<b>%s</b>%s<br>谷歌硬盘存储：<b>%s</b><br>'
        '文件：<b>%s</b> · 条目：<b>%d</b><br>'
        '暂存区：<b>%s</b> / %s · 磁盘剩余 <b>%s</b><br>'
        'AList 密码：<b>%s</b> · 谷歌令牌：<b>%s</b> · 谷歌客户端：<b>%s</b> · WebDAV 密码：<b>%s</b><br>'
        '数据库备份：<b>%s</b>%s</div>'
        '<p><button type="button" id="backup">立即备份数据库</button> '
        '<span class="msg" id="bmsg"></span></p></div>'
        ) % ("已连接" if d["alist_ok"] else "不可达",
           ("（" + _esc(d["alist_error"]) + "）") if d["alist_error"] else "",
           storage_line, counts, d["entries"],
           _fmt_size(d["staging"]), _fmt_size(STAGING_BUDGET),
           _fmt_size(d["disk_free"]),
           "已配置" if d["alist_pass_set"] else "未配置",
           "已导入" if d["google_token_set"] else "未导入",
           "已导入" if d["google_client_set"] else "未导入",
           "已设置" if d["dav_set"] else "未设置",
           last_backup,
           ("<br><span class='err'>上次备份错误：" + _esc(d["last_backup_error"]) + "</span>")
           if d["last_backup_error"] else "",
        )
    sec_dav = (
        '<div class="panel"><h2>WebDAV（RaiDrive / rclone 挂载）</h2>'
        '<div class="kv">地址：<code>https://debi.su7.dpdns.org/dav/</code>'
        '（IPv4 可用 debi4 同地址）<br>用户名：<code>dav</code> · 密码：<b>%s</b></div>'
        '<p style="color:#8b94a7;font-size:13px;line-height:1.7">'
        '顶层是视频库名，库内按上传月份自动生成（YYYY-MM），根目录上传仍进默认库当月；文件名就是条目标题；改名、删除只动数据库条目，'
        '源文件按哈希存放在谷歌硬盘，删条目后无引用的源文件保留一周再清理。'
        '跨月份移动请在网页里改（WebDAV 内会拒绝）。</p>'
        '<div style="display:grid;gap:9px;max-width:420px">'
        '<input type="password" id="davpw" placeholder="设置 / 修改 WebDAV 密码（至少 8 位）" autocomplete="new-password">'
        '<span><button type="button" id="davset">保存 WebDAV 密码</button> '
        '<span class="msg" id="davmsg"></span></span></div></div>'
        ) % ("已设置" if d["dav_set"] else "未设置（WebDAV 暂不可用）",)
    sec_connect = (
        '<div class="panel"><h2>连接谷歌硬盘</h2>'
        '<p style="color:#8b94a7;font-size:13px;line-height:1.75;margin-top:0">'
        '令牌工具需要用你自己的谷歌 OAuth 客户端（它不再提供可用的默认客户端），一次性设置：'
        '① 在 Google Cloud 控制台新建项目，启用 Google Drive API；'
        '② 在「OAuth 同意屏幕」选外部用户并点「发布应用」（不发布的话令牌 7 天就过期）；'
        '③ 在「凭据」里创建 OAuth 客户端 ID（类型选 Web 应用），已授权的重定向 URI 填 '
        'https://alistgo.com/tool/google/callback，得到客户端 ID 和密钥；'
        '④ 打开 alistgo.com/tool/google/request，填入客户端 ID 和密钥，点获取令牌并登录授权'
        '（出现「尚未验证此应用」时点「高级 → 转至你的项目」，这是你自己的应用，正常），'
        '页面会给出 refresh token；'
        '⑤ 把令牌、客户端 ID、客户端密钥三样一起粘贴到下面（只导入、不回显）。'
        '根目录文件夹 ID 可选（留空 = 整个硬盘根目录，建议填一个专用文件夹的 ID）。</p>'
        '<div style="display:grid;gap:9px">'
        '<input type="password" id="gtoken" placeholder="Google refresh token（留空 = 不修改已保存的）" autocomplete="off">'
        '<input type="text" id="gcid" placeholder="OAuth 客户端 ID（留空 = 不修改已保存的）" autocomplete="off">'
        '<input type="password" id="gcsecret" placeholder="OAuth 客户端密钥（留空 = 不修改已保存的）" autocomplete="off">'
        '<input type="text" id="gfolder" placeholder="根目录文件夹 ID（可选）" value="%s">'
        '<span><button type="button" id="connect">保存并连接</button> '
        '<span class="msg" id="cmsg"></span></span></div></div>'
        ) % (_esc(_cred("google_root_folder_id")),)
    sec_queue = '<div class="panel"><h2>归档队列</h2>%s</div>' % queue_rows
    sec_js_settings = (
        '<script>'
        'async function jpost(u,b){const r=await fetch(u,{method:"POST",'
        'headers:{"Content-Type":"application/json"},body:JSON.stringify(b||{})});'
        'return r.json();}'
        'document.getElementById("connect").onclick=async()=>{'
        'const m=document.getElementById("cmsg");m.textContent="连接中…";'
        'const d=await jpost("api/admin/connect",{'
        'refresh_token:document.getElementById("gtoken").value,'
        'client_id:document.getElementById("gcid").value,'
        'client_secret:document.getElementById("gcsecret").value,'
        'root_folder_id:document.getElementById("gfolder").value});'
        'm.textContent=d.ok?("完成：" + (d.message||"")):("失败：" + (d.message||""));'
        'if(d.ok)setTimeout(()=>location.reload(),1200);};'
        'document.getElementById("davset").onclick=async()=>{'
        'const d=await jpost("api/admin/dav-password",{'
        'password:document.getElementById("davpw").value});'
        'document.getElementById("davmsg").textContent=d.ok?"已保存":("失败：" + (d.message||""));};'
        'document.getElementById("backup").onclick=async()=>{'
        'const d=await jpost("api/admin/backup",{});'
        'document.getElementById("bmsg").textContent=d.ok?"备份完成":"失败：" + (d.message||"");};'
        'document.querySelectorAll(".retry").forEach(b=>b.onclick=async()=>{'
        'await jpost("api/admin/retry",{hash:b.dataset.h});location.reload();});'
        '</script>'
    )
    sec_settings = (sec_status + sec_dav + sec_connect + sec_queue)
    return {"videos": sec_videos, "js_videos": sec_js_videos,
            "filecats": sec_filecats, "js_filecats": sec_js_filecats,
            "ext": sec_ext, "js_ext": sec_js_ext,
            "uptoken": sec_uptoken, "js_uptoken": sec_js_uptoken,
            "novels": sec_novels, "js_novels": sec_js_novels,
            "settings": sec_settings, "js_settings": sec_js_settings}


_ADMIN_TITLES = {"videos": "视频", "images": "图片",
                 "novels": "小说", "files": "文件",
                 "music": "音乐", "settings": "通用设置"}


def _admin_topbar(section=None):
    if section is None:
        return ('<div class="topbar"><a class="btn ghost" '
                'href="./">← 返回</a><h1>管理</h1></div>')
    return ('<div class="topbar"><a class="btn ghost" '
            'href="admin">← 管理</a><h1>管理 · %s</h1></div>'
            % _ADMIN_TITLES[section])


def page_admin(base_href=""):
    d = _admin_data()
    kc = d["kind_counts"]
    ks = d["kind_status"]
    pend_books = 0
    pend_chs = 0
    for nv in d["novels"]:
        try:
            _s = json.loads(nv["split_stats"] or "")
        except Exception:
            _s = None
        if isinstance(_s, dict):
            _p = _s.get("ai_pending") or 0
            if _p:
                pend_books += 1
                pend_chs += _p
    queue_n = sum(d["counts"].get(k, 0)
                  for k in ("local", "uploading", "error"))
    last_backup = ("从未" if not d["last_backup"] else
                   time.strftime("%Y-%m-%d %H:%M",
                                 time.localtime(
                                     float(d["last_backup"]))))
    cards = (
        ("admin/videos", "视频",
         "%d 个主题库 · %d 条视频"
         % (len(d["video_libraries"]), kc.get("video", 0))),
        ("admin/images", "图片",
         "共 %d 张 · 已归档 %d"
         % (kc.get("image", 0),
            ks.get("image", {}).get("archived", 0))),
        ("admin/novels", "小说",
         "共 %d 本 · 待分析 %d 本 · %d 章"
         % (len(d["novels"]), pend_books, pend_chs)),
        ("admin/files", "文件",
         "%d 个类别 · %d 个文件"
         % (len(d["file_categories"]), kc.get("file", 0))),
        ("admin/music", "音乐",
         "共 %d 首 · 已归档 %d"
         % (kc.get("music", 0),
            ks.get("music", {}).get("archived", 0))),
        ("admin/settings", "通用设置",
         "AList %s · 待归档 %d · 上次备份 %s"
         % ("已连接" if d["alist_ok"] else "不可达",
            queue_n, last_backup)),
    )
    body = (_admin_topbar()
            + '<div class="grid">'
            + "".join(
                '<a class="card" href="%s"><div class="t">%s</div>'
                '<div class="m">%s</div></a>' % c for c in cards)
            + '</div>')
    return _page("管理", body, base_href=base_href)


def page_admin_videos(base_href=""):
    s = _admin_sections()
    return _page("管理 · 视频",
                 _admin_topbar("videos") + s["videos"]
                 + s["uptoken"]
                 + s["js_videos"] + s["js_uptoken"],
                 base_href=base_href)


def page_admin_images(base_href=""):
    d = _admin_data()
    ks = d["kind_status"].get("image", {})
    labels = {"archived": "已归档", "local": "待归档",
              "uploading": "归档中", "error": "失败"}
    dist = " · ".join("%s %d" % (labels.get(k, k), v)
                      for k, v in sorted(ks.items())) or "暂无"
    body = (_admin_topbar("images")
            + '<div class="panel"><h2>图片</h2>'
            '<div class="kv">图片条目：<b>%d</b><br>'
            '文件状态：<b>%s</b></div>'
            '<p style="color:#8b94a7;font-size:13px;'
            'line-height:1.7">图片没有专属的管理项：上传与'
            '浏览在图片页完成，归档走全库统一管线（状态与'
            '队列在「通用设置」里看）。</p>'
            '<p><a class="btn" href="images">打开图片页</a>'
            '</p></div>'
            % (d["kind_counts"].get("image", 0), dist))
    return _page("管理 · 图片", body, base_href=base_href)


def page_admin_music(base_href=""):
    d = _admin_data()
    ks = d["kind_status"].get("music", {})
    labels = {"archived": "已归档", "local": "待归档",
              "uploading": "归档中", "error": "失败"}
    dist = " · ".join("%s %d" % (labels.get(k, k), v)
                      for k, v in sorted(ks.items())) or "暂无"
    with _db() as conn:
        agg = conn.execute(
            "SELECT COUNT(*) AS n, "
            "COALESCE(SUM(f.duration), 0) AS dur, "
            "COALESCE(SUM(f.size), 0) AS sz "
            "FROM entries e JOIN files f ON f.hash = e.hash "
            "WHERE f.kind = 'music'").fetchone()
    body = (_admin_topbar("music")
            + '<div class="panel"><h2>音乐</h2>'
            '<div class="kv">音乐条目：<b>%d</b><br>'
            '总时长：<b>%s</b> · 总占用：<b>%s</b><br>'
            '文件状态：<b>%s</b></div>'
            '<p style="color:#8b94a7;font-size:13px;'
            'line-height:1.7">单库：全部音乐按月归档到谷歌硬盘'
            '的「音乐」文件夹。上传与播放在音乐页完成，归档走'
            '全库统一管线（状态与队列在「通用设置」里看）。</p>'
            '<p><a class="btn" href="music">打开音乐页</a>'
            '</p></div>'
            % (agg["n"], _fmt_duration(agg["dur"] or 0),
               _fmt_size(agg["sz"] or 0), dist))
    return _page("管理 · 音乐", body + _subsonic_admin_panel(), base_href=base_href)


def page_admin_novels(base_href=""):
    s = _admin_sections()
    link = ('<div class="panel"><h2>小说备注页</h2>'
            '<div class="kv">独立的读书笔记：候选 / 在读 / '
            '精品 / 不再推荐。和书库不绑定，删书不影响笔记，'
            '没入库的书也能记。</div>'
            '<p><a class="btn" href="notes">打开备注页</a>'
            '</p></div>')
    return _page("管理 · 小说",
                 _admin_topbar("novels") + link + s["ext"]
                 + s["novels"] + s["js_ext"] + s["js_novels"],
                 base_href=base_href)


def page_admin_files(base_href=""):
    s = _admin_sections()
    return _page("管理 · 文件",
                 _admin_topbar("files") + s["filecats"]
                 + s["js_filecats"],
                 base_href=base_href)


def page_admin_settings(base_href=""):
    s = _admin_sections()
    return _page("管理 · 通用设置",
                 _admin_topbar("settings") + s["settings"]
                 + s["js_settings"],
                 base_href=base_href)


# ------------------------------------------------------------ WebDAV
# Virtual tree: /dav/ -> month folders -> entry files.
# Every verb resolves path -> entry -> file(hash) -> AList/staging.

_DAV_METHODS = {"PROPFIND", "GET", "HEAD", "PUT", "DELETE", "MOVE",
                "MKCOL", "LOCK", "UNLOCK", "OPTIONS", "PROPPATCH"}


def _dav_fix_path(raw):
    try:
        return raw.encode("latin-1").decode("utf-8")
    except Exception:
        return raw


def _dav_segments(path):
    parts = [p for p in path.split("/") if p != ""]
    if parts and parts[0] == "dav":
        parts = parts[1:]
    return parts


def _dav_library_by_name(name):
    if not name or _MONTH_RE.fullmatch(name):
        return None
    for l in _libraries("video"):
        if l["name"] == name:
            return l
    return None


def _dav_resolve(segments):
    """Split a DAV path into (library, rest): a leading library
    name picks that library; a leading month or anything else
    lands in the default library (legacy paths keep working)."""
    if segments:
        lib = _dav_library_by_name(segments[0])
        if lib is not None:
            return lib, list(segments[1:])
    return _default_library("video"), list(segments)


def _dav_href(environ, segments, is_col=None):
    scheme = environ.get("HTTP_X_FORWARDED_PROTO") or "https"
    host = environ.get("HTTP_HOST") or "debi.su7.dpdns.org"
    path = "/dav/" + "/".join(
        urllib.parse.quote(s, safe="") for s in segments)
    if is_col is None:
        is_col = (not segments or len(segments) == 1
                  or (len(segments) == 2
                      and bool(_MONTH_RE.fullmatch(segments[1] or ""))))
    if is_col:
        path += "/"
    return "%s://%s%s" % (scheme, host, path)


def _folder_exists(library_id, folder):
    if not re.fullmatch(r"\d{4}-\d{2}", folder or ""):
        return False
    if folder == _folder_of(time.time()):
        return True  # the current upload month always exists
    with _db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) c FROM entries WHERE folder = ? "
            "AND library_id = ?", (folder, library_id)).fetchone()
    return row["c"] > 0


def _dav_folders(library_id):
    with _db() as conn:
        return [r["folder"] for r in conn.execute(
            "SELECT DISTINCT e.folder AS folder FROM entries e "
            "JOIN files f ON f.hash = e.hash "
            "WHERE e.library_id = ? AND f.kind = 'video' "
            "ORDER BY e.folder DESC", (library_id,))]


def _dav_entries_in(library_id, folder):
    with _db() as conn:
        return conn.execute(
            _ENTRY_COLS + "WHERE e.folder = ? AND e.library_id = ? "
            "AND f.kind = 'video' ORDER BY e.title",
            (folder, library_id)).fetchall()


def _dav_find(library_id, folder, filename):
    for row in _dav_entries_in(library_id, folder):
        if (row["title"] + "." + (row["ext"] or "")) == filename:
            return row
    return None


def _http_date(ts):
    import email.utils
    return email.utils.formatdate(ts or 0, usegmt=True)


def _dav_response_xml(environ, items):
    """items: list of (segments, is_collection, size, mtime, ctype, etag)"""
    out = ['<?xml version="1.0" encoding="utf-8"?>',
           '<D:multistatus xmlns:D="DAV:">']
    quota = None
    for seg, is_col, size, mtime, ctype, etag in items:
        out.append("<D:response><D:href>%s</D:href>"
                   % _esc(_dav_href(environ, seg, is_col)))
        out.append("<D:propstat><D:prop>")
        out.append("<D:displayname>%s</D:displayname>"
                   % _esc(seg[-1] if seg else "dav"))
        if mtime:
            out.append("<D:getlastmodified>%s</D:getlastmodified>"
                       % _http_date(mtime))
            out.append("<D:creationdate>%s</D:creationdate>"
                       % time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                       time.gmtime(mtime)))
        if is_col:
            out.append("<D:resourcetype><D:collection/></D:resourcetype>")
            if quota is None:
                with _db() as conn:
                    used = conn.execute(
                        "SELECT COALESCE(SUM(size), 0) s FROM files"
                    ).fetchone()["s"]
                quota = (int(used), int(_disk_free()))
            out.append("<D:quota-used-bytes>%d</D:quota-used-bytes>"
                       % quota[0])
            out.append("<D:quota-available-bytes>%d</D:quota-available-bytes>"
                       % quota[1])
        else:
            out.append("<D:resourcetype/>")
            out.append("<D:getcontentlength>%d</D:getcontentlength>"
                       % (size or 0))
            if ctype:
                out.append("<D:getcontenttype>%s</D:getcontenttype>"
                           % _esc(ctype))
            if etag:
                out.append("<D:getetag>\"%s\"</D:getetag>" % _esc(etag))
        out.append("</D:prop><D:status>HTTP/1.1 200 OK</D:status>"
                   "</D:propstat></D:response>")
    out.append("</D:multistatus>")
    return "".join(out).encode("utf-8")


def _dav_send(start_response, status, body=b"", headers=None,
              content_type="text/plain; charset=utf-8"):
    hdrs = [("Content-Type", content_type),
            ("Content-Length", str(len(body)))]
    if headers:
        hdrs += headers
    start_response(status, hdrs)
    return [body]


def _dav_auth_ok(environ):
    creds = _load_creds()
    if not creds.get("dav_pass_hash"):
        return None  # not configured
    header = environ.get("HTTP_AUTHORIZATION") or ""
    if not header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:]).decode("utf-8", "replace")
    except Exception:
        return False
    user, _, password = decoded.partition(":")
    if user != "dav":
        return False
    return dav_password_check(password)


class _StreamBody:
    def __init__(self, resp, conn=None):
        self.resp = resp
        self.conn = conn

    def __iter__(self):
        return self

    def __next__(self):
        block = self.resp.read(65536)
        if not block:
            raise StopIteration
        return block

    def close(self):
        try:
            self.resp.close()
        except Exception:
            pass
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass


def _dav_stream_archived(environ, start_response, file_row):
    """Proxy a GET of an archived file: fetch the signed URL
    (loopback or Google direct), follow redirects keeping the
    Range header, retry once with a fresh link on 401."""
    range_hdr = environ.get("HTTP_RANGE") or ""
    last_error = None
    for _attempt in range(2):
        try:
            url = resolve_loopback_url(file_row)
        except Exception as exc:
            last_error = str(exc)[:150]
            if _attempt == 0:
                time.sleep(1.2)
                try:
                    ALIST.login(force=True)
                except Exception:
                    pass
                continue
            break
        current = url
        try:
            for _hop in range(6):
                parsed = urllib.parse.urlparse(current)
                if parsed.scheme == "https":
                    conn = http.client.HTTPSConnection(
                        parsed.hostname, parsed.port or 443, timeout=120)
                else:
                    conn = http.client.HTTPConnection(
                        parsed.hostname, parsed.port or 80, timeout=120)
                target = parsed.path or "/"
                if parsed.query:
                    target += "?" + parsed.query
                headers = {}
                if range_hdr:
                    headers["Range"] = range_hdr
                conn.request("GET", target, headers=headers)
                resp = conn.getresponse()
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.getheader("Location")
                    resp.read()
                    conn.close()
                    if not location:
                        break
                    current = urllib.parse.urljoin(current, location)
                    continue
                break
            else:
                raise AlistError("重定向次数过多")
        except Exception as exc:
            last_error = str(exc)[:150]
            continue
        if resp.status == 401 and _attempt == 0:
            try:
                resp.read()
            except Exception:
                pass
            conn.close()
            try:
                ALIST.login(force=True)
            except Exception:
                pass
            continue
        if resp.status not in (200, 206):
            detail = ""
            try:
                detail = resp.read(200).decode("utf-8", "replace")
            except Exception:
                pass
            conn.close()
            return _dav_send(start_response, "502 Bad Gateway",
                             ("上游取流失败 %s %s"
                              % (resp.status, detail)).encode("utf-8"))
        headers = []
        for name in ("Content-Type", "Content-Length", "Content-Range",
                     "Accept-Ranges", "ETag", "Last-Modified"):
            value = resp.getheader(name)
            if value:
                headers.append((name, value))
        if not any(k == "Accept-Ranges" for k, _ in headers):
            headers.append(("Accept-Ranges", "bytes"))
        status_line = ("206 Partial Content" if resp.status == 206
                       else "200 OK")
        start_response(status_line, headers)
        if environ.get("REQUEST_METHOD") == "HEAD":
            resp.close()
            conn.close()
            return [b""]
        return _StreamBody(resp, conn)
    return _dav_send(start_response, "502 Bad Gateway",
                     ("取流失败：%s" % (last_error or "未知")).encode("utf-8"))


def dav_handle(environ, start_response):
    method = environ.get("REQUEST_METHOD", "GET")
    path = _dav_fix_path(environ.get("PATH_INFO", "/dav") or "/dav")
    segments = _dav_segments(path)

    configured = _dav_auth_ok(environ)
    if configured is None:
        return _dav_send(
            start_response, "403 Forbidden",
            "WebDAV 密码尚未设置，请先在资源库管理页设置。".encode("utf-8"))
    if not configured:
        return _dav_send(
            start_response, "401 Unauthorized", b"unauthorized",
            headers=[("WWW-Authenticate", 'Basic realm="vidlib-dav"')])

    raw_segments = list(segments)

    # Library-aware resolution. The tree is now
    # /dav/<库名>/<YYYY-MM>/<文件>; legacy /dav/<YYYY-MM>/<文件>
    # and bare filenames resolve into the default library.
    dav_lib, rest = _dav_resolve(segments)
    if dav_lib is None:
        return _dav_send(start_response, "404 Not Found", b"not found")
    current_month = _folder_of(time.time())
    chute = ""

    if method == "PUT":
        # Normalize the PUT shapes down to (library, month,
        # filename, chute): root drops and folder-tree drops land
        # in the current month; the folder path of a tree drop is
        # kept as the entries' tag (as before).
        if not rest:
            return _dav_send(start_response, "409 Conflict",
                             "路径里缺少文件名。".encode("utf-8"))
        filename = rest[-1]
        lead = rest[:-1]
        if not lead:
            month = current_month
        elif len(lead) == 1 and _MONTH_RE.fullmatch(lead[0]):
            month = lead[0]
        elif _MONTH_RE.fullmatch(lead[0]):
            chute = "/".join(lead[1:])
            month = lead[0]
        else:
            chute = "/".join(lead)
            month = current_month
        segments = [month, filename]
    else:
        # Read shapes: a bare filename names a file in the current
        # month; folder-tree paths flatten to month + basename
        # (PROPFIND keeps the raw path for its virtual chute
        # listings below).
        if (len(rest) == 1
                and method in ("PROPFIND", "GET", "HEAD", "DELETE",
                               "MOVE")
                and not _MONTH_RE.fullmatch(rest[0])):
            rest = [current_month, rest[0]]
        if method in ("GET", "HEAD", "DELETE", "MOVE"):
            if len(rest) >= 2 and not _MONTH_RE.fullmatch(rest[0]):
                rest = [current_month, rest[-1]]
            elif len(rest) >= 3:
                rest = [rest[0], rest[-1]]
        segments = rest

    if method == "OPTIONS":
        return _dav_send(
            start_response, "200 OK", b"",
            headers=[("DAV", "1, 2"),
                     ("Allow", ", ".join(sorted(_DAV_METHODS))),
                     ("MS-Author-Via", "DAV")])

    if method == "PROPFIND":
        depth = environ.get("HTTP_DEPTH", "1")
        if depth not in ("0", "1"):
            return _dav_send(start_response, "403 Forbidden",
                             "只支持 Depth 0 / 1。".encode("utf-8"))
        items = []
        if len(raw_segments) == 0:
            items.append(([], True, 0, time.time(), "", ""))
            if depth == "1":
                for l in _libraries("video"):
                    items.append(([l["name"]], True, 0, 0, "", ""))
        elif len(rest) == 0:
            items.append(([dav_lib["name"]], True, 0,
                          time.time(), "", ""))
            if depth == "1":
                folders = _dav_folders(dav_lib["id"])
                if current_month not in folders:
                    folders.insert(0, current_month)
                for folder in folders:
                    items.append(([dav_lib["name"], folder], True,
                                  0, 0, "", ""))
        elif len(rest) == 1 and _MONTH_RE.fullmatch(rest[0]):
            folder = rest[0]
            if not _folder_exists(dav_lib["id"], folder):
                return _dav_send(start_response, "404 Not Found",
                                 b"not found")
            items.append(([dav_lib["name"], folder], True, 0,
                          time.time(), "", ""))
            if depth == "1":
                for row in _dav_entries_in(dav_lib["id"], folder):
                    name = row["title"] + "." + (row["ext"] or "")
                    items.append(([dav_lib["name"], folder, name],
                                  False, row["size"],
                                  row["created_at"],
                                  _mime_for(row["ext"]), row["hash"]))
        elif len(rest) >= 2:
            # File paths may be nested (folder-drop trees): the
            # file itself lives in a month folder, so resolve by
            # month + basename. Folder paths are virtual chute
            # collections whose members are the entries tagged
            # with the folder path.
            first_is_month = bool(_MONTH_RE.fullmatch(rest[0]))
            month = (rest[0] if first_is_month
                     else current_month)
            row = _dav_find(dav_lib["id"], month, rest[-1])
            if row is not None:
                items.append((raw_segments, False, row["size"],
                              row["created_at"],
                              _mime_for(row["ext"]),
                              row["hash"]))
            elif depth == "1" or path.endswith("/"):
                # A collection-shaped request (trailing slash, or
                # a listing): answer as the virtual chute folder.
                # A file-shaped Depth:0 check for a file that does
                # not exist keeps its plain 404 below - upload
                # clients depend on it before sending a PUT.
                if first_is_month:
                    tag = "/".join(rest[1:])
                else:
                    tag = "/".join(rest)
                items.append((raw_segments, True, 0, time.time(), "", ""))
                if depth == "1":
                    for entry in _dav_entries_in(dav_lib["id"], month):
                        if (entry["tags"] or "") == tag:
                            name = (entry["title"] + "."
                                    + (entry["ext"] or ""))
                            items.append((raw_segments + [name], False,
                                          entry["size"],
                                          entry["created_at"],
                                          _mime_for(entry["ext"]),
                                          entry["hash"]))
            else:
                return _dav_send(start_response, "404 Not Found",
                                 b"not found")
        body = _dav_response_xml(environ, items)
        return _dav_send(start_response, "207 Multi-Status", body,
                         content_type="application/xml; charset=utf-8")

    if method in ("GET", "HEAD"):
        if len(segments) != 2:
            return _dav_send(start_response, "404 Not Found", b"not found")
        row = _dav_find(dav_lib["id"], segments[0], segments[1])
        if row is None:
            return _dav_send(start_response, "404 Not Found", b"not found")
        file_row = get_file(row["hash"])
        if file_row is None:
            return _dav_send(start_response, "404 Not Found", b"not found")
        if file_row["status"] == "archived":
            return _dav_stream_archived(environ, start_response, file_row)
        local = _local_path(file_row)
        if not os.path.exists(local):
            return _dav_send(start_response, "404 Not Found", b"not found")
        return _serve_file_range(environ, start_response, local,
                                 _mime_for(file_row["ext"]))

    if method == "PUT":
        if len(segments) == 1:
            # Dropped on the drive root: files belong to the month
            # they arrive in, so the root means "this month".
            segments = [_folder_of(time.time()), segments[0]]
        if len(segments) != 2:
            return _dav_send(start_response, "409 Conflict",
                             "路径必须是 /dav/YYYY-MM/文件名。".encode("utf-8"))
        folder, filename = segments
        if not re.fullmatch(r"\d{4}-\d{2}", folder):
            return _dav_send(start_response, "409 Conflict",
                             "文件夹必须是 YYYY-MM 格式。".encode("utf-8"))
        if _kind(filename.rpartition(".")[2].lower()
                 if "." in filename else "") != "video":
            return _dav_send(
                start_response, "409 Conflict",
                "WebDAV 只收视频；图片 / 小说 / 其他文件请走网页上传。"
                .encode("utf-8"))
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except Exception:
            length = 0
        if length > 0:
            try:
                _check_capacity(length)
            except ValueError as exc:
                return _dav_send(start_response,
                                 "507 Insufficient Storage",
                                 str(exc).encode("utf-8"))
        tmp_path = os.path.join(
            STAGING_DIR,
            "dav-" + hashlib.sha256(
                (folder + "/" + filename).encode()).hexdigest()[:16]
            + ".part")
        stream = environ["wsgi.input"]
        remaining = length
        try:
            with open(tmp_path, "wb") as fh:
                while True:
                    if length > 0:
                        if remaining <= 0:
                            break
                        block = stream.read(min(262144, remaining))
                    else:
                        block = stream.read(262144)
                    if not block:
                        break
                    fh.write(block)
                    remaining -= len(block)
        except Exception as exc:
            return _dav_send(start_response, "500 Internal Server Error",
                             str(exc)[:150].encode("utf-8"))
        import sys
        print("DAVPUT %s clen=%r te=%r expect=%r got=%d"
              % (path, environ.get("CONTENT_LENGTH"),
                 environ.get("HTTP_TRANSFER_ENCODING"),
                 environ.get("HTTP_EXPECT"),
                 os.path.getsize(tmp_path)),
              file=sys.stderr, flush=True)
        if length > 0 and os.path.getsize(tmp_path) != length:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
            return _dav_send(start_response, "400 Bad Request",
                             "接收不完整。".encode("utf-8"))
        if os.path.getsize(tmp_path) == 0:
            # Clients (Explorer/RaiDrive) often PUT a 0-byte
            # placeholder before the real content. Acknowledge it
            # without registering anything - and never let it
            # replace a real entry of the same name.
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
            return _dav_send(start_response, "201 Created", b"")
        existing = _dav_find(dav_lib["id"], folder, filename)
        replaced = existing is not None
        if replaced:
            # Free the title first so the new entry takes the clean
            # name; the replaced file itself is orphan-reaped later.
            delete_entry(existing["id"])
        try:
            entry_id, digest, _dup = ingest_staged_file(
                tmp_path, filename, folder=folder, tags=chute,
                library_id=dav_lib["id"])
        except Exception as exc:
            return _dav_send(start_response, "500 Internal Server Error",
                             str(exc)[:200].encode("utf-8"))
        if replaced:
            return _dav_send(start_response, "204 No Content", b"",
                             headers=[("ETag", '"%s"' % digest)])
        return _dav_send(start_response, "201 Created", b"",
                         headers=[("ETag", '"%s"' % digest)])

    if method == "DELETE":
        if len(segments) != 2:
            return _dav_send(start_response, "404 Not Found", b"not found")
        row = _dav_find(dav_lib["id"], segments[0], segments[1])
        if row is None:
            return _dav_send(start_response, "404 Not Found", b"not found")
        delete_entry(row["id"])
        return _dav_send(start_response, "204 No Content", b"")

    if method == "MOVE":
        if len(segments) != 2:
            return _dav_send(start_response, "404 Not Found", b"not found")
        row = _dav_find(dav_lib["id"], segments[0], segments[1])
        if row is None:
            return _dav_send(start_response, "404 Not Found", b"not found")
        dest = environ.get("HTTP_DESTINATION") or ""
        parsed = urllib.parse.urlparse(dest)
        dest_path = _dav_fix_path(urllib.parse.unquote(parsed.path))
        dest_segments = _dav_segments(dest_path)
        dlib, drest = _dav_resolve(dest_segments)
        if drest and not re.fullmatch(r"\d{4}-\d{2}", drest[0]):
            drest = [_folder_of(time.time()), drest[-1]]
        elif len(drest) >= 3:
            drest = [drest[0], drest[-1]]
        if len(drest) != 2:
            return _dav_send(start_response, "400 Bad Request",
                             "Destination 无效。".encode("utf-8"))
        if dlib is None or dlib["id"] != dav_lib["id"]:
            return _dav_send(
                start_response, "403 Forbidden",
                "不支持跨库移动；换库请在网页里操作。".encode("utf-8"))
        if drest[0] != segments[0]:
            return _dav_send(
                start_response, "403 Forbidden",
                "不支持跨文件夹移动；改月份请在网页里操作。".encode("utf-8"))
        new_title = os.path.splitext(drest[1])[0]
        if not new_title:
            return _dav_send(start_response, "400 Bad Request",
                             "新文件名无效。".encode("utf-8"))
        overwrite = (environ.get("HTTP_OVERWRITE") or "T").upper() != "F"
        target = _dav_find(dav_lib["id"], drest[0], drest[1])
        if target is not None and target["id"] != row["id"]:
            if not overwrite:
                return _dav_send(start_response,
                                 "412 Precondition Failed",
                                 "目标已存在。".encode("utf-8"))
            delete_entry(target["id"])
            replaced = True
        else:
            replaced = False
        with _db() as conn:
            conn.execute("UPDATE entries SET title = ?, updated_at = ? "
                         "WHERE id = ?",
                         (new_title[:200], time.time(), row["id"]))
        return _dav_send(start_response,
                         "204 No Content" if replaced else "201 Created",
                         b"")

    if method == "PROPPATCH":
        # Explorer/RaiDrive set the source file's timestamps and
        # attributes after every copy. The store keeps its own
        # timestamps, so the update is acknowledged as a no-op -
        # answering 405 here makes clients retry and probe, which
        # is pure per-file overhead on a high-latency path.
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<D:multistatus xmlns:D="DAV:"><D:response>'
            '<D:href>%s</D:href><D:propstat><D:prop/>'
            '<D:status>HTTP/1.1 200 OK</D:status></D:propstat>'
            '</D:response></D:multistatus>'
            % _esc(_dav_href(environ, raw_segments))).encode("utf-8")
        return _dav_send(start_response, "207 Multi-Status", body,
                         content_type="application/xml; charset=utf-8")

    if method == "MKCOL":
        if len(segments) == 0:
            return _dav_send(
                start_response, "405 Method Not Allowed",
                "不能对根目录 MKCOL。".encode("utf-8"),
                headers=[("Allow", ", ".join(sorted(_DAV_METHODS)))])
        # Virtual: folder names never become DAV folders (the tree
        # is months only), but accepting the creation lets clients
        # move whole folder trees in - the files land in the target
        # month with the folder path kept as a tag (see the chute
        # normalization above).
        return _dav_send(start_response, "201 Created", b"")

    if method == "LOCK":
        token = "opaquelocktoken:" + secrets.token_hex(16)
        with _dav_locks_lock:
            _dav_locks[token] = (path, time.time() + 2 * 3600)
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<D:prop xmlns:D="DAV:"><D:lockdiscovery><D:activelock>'
            '<D:locktype><D:write/></D:locktype>'
            '<D:lockscope><D:exclusive/></D:lockscope>'
            '<D:depth>0</D:depth>'
            '<D:timeout>Second-7200</D:timeout>'
            '<D:locktoken><D:href>%s</D:href></D:locktoken>'
            '<D:lockroot><D:href>%s</D:href></D:lockroot>'
            '</D:activelock></D:lockdiscovery></D:prop>'
            % (token, _esc(_dav_href(environ, raw_segments)))).encode("utf-8")
        return _dav_send(start_response, "200 OK", body,
                         content_type="application/xml; charset=utf-8")

    if method == "UNLOCK":
        token_hdr = environ.get("HTTP_LOCK_TOKEN") or ""
        token = token_hdr.strip().strip("<>")
        with _dav_locks_lock:
            known = _dav_locks.pop(token, None)
        if known is None:
            return _dav_send(start_response, "400 Bad Request",
                             "未知锁。".encode("utf-8"))
        return _dav_send(start_response, "204 No Content", b"")

    return _dav_send(start_response, "405 Method Not Allowed",
                     b"method not supported",
                     headers=[("Allow", ", ".join(sorted(_DAV_METHODS)))])


# ------------------------------------------------------------- router

def _json(start_response, status, obj):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    start_response(status, [("Content-Type", "application/json; charset=utf-8"),
                            ("Content-Length", str(len(body)))])
    return [body]


def _read_json(environ):
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except Exception:
        length = 0
    raw = environ["wsgi.input"].read(length) if length > 0 else b""
    try:
        return json.loads(raw.decode("utf-8") or "{}")
    except Exception:
        return {}


_PLACEHOLDER_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' width='320' height='180'>"
    "<rect width='320' height='180' fill='#171c27'/>"
    "<polygon points='140,70 140,110 178,90' fill='#3a4a68'/></svg>"
).encode("utf-8")


class _RangeBody:
    def __init__(self, fh, start, length):
        self.fh = fh
        self.fh.seek(start)
        self.left = length

    def __iter__(self):
        return self

    def __next__(self):
        if self.left <= 0:
            raise StopIteration
        block = self.fh.read(min(512 * 1024, self.left))
        if not block:
            raise StopIteration
        self.left -= len(block)
        return block

    def close(self):
        try:
            self.fh.close()
        except Exception:
            pass


class _UpstreamBody:
    """Stream a urllib response back to WSGI in chunks."""

    def __init__(self, resp):
        self.resp = resp

    def __iter__(self):
        return self

    def __next__(self):
        block = self.resp.read(256 * 1024)
        if not block:
            raise StopIteration
        return block

    def close(self):
        try:
            self.resp.close()
        except Exception:
            pass


def _serve_file_range(environ, start_response, path, content_type):
    size = os.path.getsize(path)
    range_hdr = environ.get("HTTP_RANGE") or ""
    start, end, status = 0, size - 1, "200 OK"
    m = re.match(r"bytes=(\d*)-(\d*)", range_hdr)
    if m:
        if m.group(1):
            start = int(m.group(1))
        if m.group(2):
            end = int(m.group(2)) if m.group(1) else size - int(m.group(2))
            if not m.group(1):
                start = max(0, size - int(m.group(2)))
                end = size - 1
        end = min(end, size - 1)
        status = "206 Partial Content"
    length = max(0, end - start + 1)
    headers = [("Content-Type", content_type),
               ("Accept-Ranges", "bytes"),
               ("Content-Length", str(length))]
    if status.startswith("206"):
        headers.append(("Content-Range",
                        "bytes %d-%d/%d" % (start, end, size)))
    start_response(status, headers)
    if environ.get("REQUEST_METHOD") == "HEAD":
        return [b""]
    return _RangeBody(open(path, "rb"), start, length)



def _viewnow_proxy(environ, start_response, rest):
    qs = environ.get("QUERY_STRING", "")
    url = "http://127.0.0.1:19662/" + rest + (("?" + qs) if qs else "")
    method = environ.get("REQUEST_METHOD", "GET")
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except Exception:
        length = 0
    body = environ["wsgi.input"].read(length) if length > 0 else None
    headers = {}
    if environ.get("CONTENT_TYPE"):
        headers["Content-Type"] = environ["CONTENT_TYPE"]
    if environ.get("HTTP_RANGE"):
        headers["Range"] = environ["HTTP_RANGE"]
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        resp = urllib.request.urlopen(req, timeout=30)
    except urllib.error.HTTPError as e:
        resp = e
    except Exception:
        return _json(start_response, "502 Bad Gateway",
                     {"ok": False, "error": "viewnow upstream unavailable"})
    code = resp.getcode() or 200
    import http.client as _hc
    status = "%d %s" % (code, _hc.responses.get(code, "OK"))
    out = []
    for h in ("Content-Type", "Content-Length", "Content-Range",
              "Accept-Ranges", "Cache-Control"):
        v = resp.headers.get(h)
        if v:
            out.append((h, v))
    start_response(status, out)
    return _UpstreamBody(resp)


def application(environ, start_response):
    setup_testing_defaults(environ)
    _ensure_worker()
    method = environ.get("REQUEST_METHOD", "GET")
    path = environ.get("PATH_INFO", "/") or "/"
    prefix = environ.get("HTTP_X_FORWARDED_PREFIX") or ""
    base_href = (prefix + "/") if prefix else "/"
    query = urllib.parse.parse_qs(environ.get("QUERY_STRING", ""))
    params = {k: v[0] for k, v in query.items()}

    # WebDAV lives outside the /web proxy (Caddy routes /dav here
    # directly); it carries its own Basic credential.
    if path == "/dav" or path.startswith("/dav/"):
        return dav_handle(environ, start_response)

    # Phone reader book source: own token, reached via Caddy at
    # /vidlib-api/* (prefix stripped before it gets here).
    if path == "/ext" or path.startswith("/ext/"):
        return ext_handle(environ, start_response, params)

    # debi relay: thin forwarding layer on debi (standby vidlib off)
    # calls back here with the unified token server-side; browser
    # reaches debi via its panel gate. Whitelist feed paths only.
    # Signed direct stream (2026-12-15): hwd play-resolve mints
    # short-lived HMAC URLs so playback bytes go browser->shoc/debi
    # directly, never relayed through hwd. Reached via nginx
    # /vidlib-api/stream/* (prefix stripped). Stream paths only.
    if path.startswith("/stream/"):
        rest = path[len("/stream/"):]
        if method == "OPTIONS":
            start_response("204 No Content", _cn_cors(environ))
            return [b""]
        if not _stream_sig_ok(rest, params):
            return _json(start_response, "404 Not Found", {"ok": False})
        if not rest.startswith(("api/zipplay/", "api/favplay/",
                                "api/pnplay/", "api/pndirect/")) \
                and not re.fullmatch(r"(thumb|file)/[A-Za-z0-9_-]+",
                                     rest):
            return _json(start_response, "404 Not Found", {"ok": False})
        environ["vidlib.signed_stream_exp"] = params.get("exp")
        _orig_sr = start_response
        def start_response(status, headers, exc_info=None):
            return _orig_sr(status, list(headers) + _cn_cors(environ),
                            exc_info)
        path = "/" + rest
        environ["PATH_INFO"] = path

    if path.startswith("/cn/relay/"):
        if not _cn_check(environ, params):
            return _json(start_response, "404 Not Found", {"ok": False})
        rest = path[len("/cn/relay/"):]
        # feed-hwd (2026-12-15): whitelist extended to the feed
        # surface only (monitor ingest, zip batch/default/list,
        # fav/pn streams, thumbs, file). thumb/file are single
        # hash segments -- no slash, no traversal.
        if rest not in ("api/feed", "api/cn-state", "api/mark",
                        "api/seen", "api/progress",
                        "api/feed-monitor", "api/zip-list",
                        "api/zip-default", "api/zip-batch/refresh") \
                and not rest.startswith(("api/zipplay/",
                                         "api/favplay/",
                                         "api/pnplay/",
                                         "api/pndirect/")) \
                and not re.fullmatch(r"(thumb|file)/[A-Za-z0-9_-]+",
                                     rest):
            return _json(start_response, "404 Not Found", {"ok": False})
        path = "/" + rest
        environ["PATH_INFO"] = path

    # Domestic video hosting: unified token, via Caddy at
    # /vidlib-api/cn/* (prefix stripped before it gets here).
    if path == "/cn" or path.startswith("/cn/"):
        return cn_handle(environ, start_response, params)

    # Script uploads: own token, reached via Caddy at
    # /vidlib-api/up/* (prefix stripped before it gets here).
    # Reuses the /api/uploads/* handlers below with token auth.
    if path == "/up" or path.startswith("/up/"):
        if not _upload_check(environ, params):
            return _json(start_response, "404 Not Found", {"ok": False})
        path = "/api/uploads/" + path[4:]
        environ["PATH_INFO"] = path

    # Phone music clients (Subsonic): the protocol's own
    # credential, reached via Caddy at /vidlib-api/subsonic/*
    # (prefix stripped before it gets here).
    if path == "/rest" or path.startswith("/rest/"):
        return subsonic_handle(environ, start_response)

    if path == "/odplay" and method == "GET":
        rel = ALIST._rel((query.get("path") or [""])[0])
        if not rel or ".." in rel.split("/"):
            return _err(start_response, "400 Bad Request", "path 非法。")
        try:
            data = ALIST.api("POST", "/api/onedrive/url", {"name": rel}) or {}
            url = data.get("url") or ""
        except Exception as exc:
            return _err(start_response, "502 Bad Gateway", "OneDrive 读取失败：%s" % str(exc)[:120])
        if not url:
            return _err(start_response, "502 Bad Gateway", "OneDrive 读取失败")
        start_response("302 Found", [("Location", url), ("Cache-Control", "no-store")])
        return [b""]

    if path == "/api/session":
        return _json(start_response, "200 OK",
                     {"ok": True, "authenticated": True,
                      "via": "platform", "username": "platform"})

    if path == "/api/hwd-token" and method == "GET":
        # Mint a 1h feed-hwd token for the hwd integration API
        # (browser -> https://139.9.100.221/feed-api/). Same HMAC
        # format/secret as u3magnet/zhihu hwd tokens; panel session
        # already authenticated this request. Secret never logged.
        base = "https://139.9.100.221/feed-api"
        secret = ""
        if os.environ.get("VIDLIB_HWD", "1") != "0":
            try:
                with open(os.environ.get(
                        "HWD_SHARED_SECRET_FILE",
                        "/srv/apphub/code/python/zhihu-core/.runtime/"
                        "hwd-shared-secret")) as _f:
                    secret = _f.read().strip()
            except OSError:
                secret = ""
        if len(secret) < 32:
            return _json(start_response, "200 OK",
                         {"ok": True, "enabled": False})
        import hmac as _hmac
        exp = int(time.time()) + 3600
        scope_b64 = base64.urlsafe_b64encode(
            b"feed-hwd").decode("ascii").rstrip("=")
        sig = _hmac.new(bytes.fromhex(secret),
                        ("%d|feed-hwd" % exp).encode("utf-8"),
                        hashlib.sha256).hexdigest()
        return _json(start_response, "200 OK",
                     {"ok": True, "enabled": True, "base": base,
                      "token": "v1.%d.%s.%s" % (exp, scope_b64, sig),
                      "expires_at": exp})

    if path.startswith("/images/viewnow/"):
        return _viewnow_proxy(environ, start_response,
                              path[len("/images/viewnow/"):])

    if path == "/" and method == "GET":
        body = page_hub(params, base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/wall" and method == "GET":
        body = page_wall(params, base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/images/library" and method == "GET":
        body = page_images(params, base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/images/favlib" and method == "GET":
        body = _viewnow_frontend(base_href)
        if body is None:
            body = page_images(params, base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/images" and method == "GET":
        body = page_images_batch(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/novels" and method == "GET":
        body = page_novels(params, base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/notes" and method == "GET":
        body = page_notes(params, base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/files" and method == "GET":
        body = page_files(params, base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/music/od" and method == "GET":
        body = page_music_od(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/images/od" and method == "GET":
        body = page_images_od(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/novels/od" and method == "GET":
        body = page_novels(params, base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path.startswith("/novels/detail/") and method == "GET":
        body = page_novel_detail(path[len("/novels/detail/"):],
                                 base_href)
        start_response("200 OK", [("Content-Type",
                                   "text/html; charset=utf-8"),
                                  ("Content-Length",
                                   str(len(body)))])
        return [body]
    if path.startswith("/novels/read/") and method == "GET":
        body = page_novelzip_reader(path[len("/novels/read/"):], base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/images/batch" and method == "GET":
        body = page_images_batch(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path.startswith("/vendor/") and method == "GET":
        name = os.path.basename(path)
        vpath = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "vendor", name)
        if name in ("APlayer.min.js", "APlayer.min.css") and os.path.isfile(vpath):
            with open(vpath, "rb") as f:
                data = f.read()
            ctype = ("text/javascript" if name.endswith(".js")
                     else "text/css")
            start_response("200 OK", [("Content-Type", ctype + "; charset=utf-8"),
                                      ("Content-Length", str(len(data))),
                                      ("Cache-Control", "public, max-age=86400")])
            return [data]
        return _json(start_response, "404 Not Found", {"ok": False})

    if path == "/api/musbatch/state" and method == "GET":
        return _json(start_response, "200 OK", _musbatch_state())

    if path == "/api/musbatch/rotate" and method == "POST":
        threading.Thread(target=_musbatch_build, daemon=True).start()
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/musbatch/star" and method == "POST":
        data = _read_json(environ)
        return _json(start_response, "200 OK",
                     _mus_star_toggle(str(data.get("zid") or "")))

    if path == "/api/musbatch/stars" and method == "GET":
        return _json(start_response, "200 OK",
                     {"ok": True, "items": _mus_stars()})

    if path.startswith("/api/musbatch/lyrics/") and method == "GET":
        zid = path[len("/api/musbatch/lyrics/"):]
        return _json(start_response, "200 OK", {"ok": True, "lyrics": _mus_lyrics(zid)})

    if path.startswith("/api/musbatch/cover/") and method == "GET":
        zid = path[len("/api/musbatch/cover/"):]
        data, mime = _mus_cover(zid)
        start_response("200 OK", [("Content-Type", mime),
                                  ("Content-Length", str(len(data))),
                                  ("Cache-Control", "public, max-age=86400")])
        return [data]

    if path.startswith("/api/musbatch/starfile/") and method == "GET":
        zid = path[len("/api/musbatch/starfile/"):]
        try:
            meta, member = _zip_member(zid)
        except Exception:
            member = None
        fpath = ""
        ext = ""
        if member is not None:
            ext = member["name"].rsplit(".", 1)[-1].lower()
            star_file = zid.replace(":", "_") + "." + ext
            fpath = os.path.join(_mus_star_dir(), star_file)
        else:
            prefix = zid.replace(":", "_") + "."
            try:
                for fn in os.listdir(_mus_star_dir()):
                    if fn.startswith(prefix):
                        fpath = os.path.join(_mus_star_dir(), fn)
                        ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
                        break
            except OSError:
                pass
        if not fpath or not os.path.isfile(fpath):
            return _json(start_response, "404 Not Found", {"ok": False})
        size = os.path.getsize(fpath)
        range_hdr = environ.get("HTTP_RANGE") or ""
        start, end = 0, size - 1
        status = "200 OK"
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_hdr.strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                start_response("416 Range Not Satisfiable",
                               [("Content-Range", "bytes */%d" % size)])
                return [b""]
            status = "206 Partial Content"
        with open(fpath, "rb") as f:
            f.seek(start)
            data = f.read(end - start + 1)
        out = [("Content-Type", _mime_for(ext)),
               ("Accept-Ranges", "bytes"),
               ("Content-Length", str(len(data)))]
        if status.startswith("206"):
            out.append(("Content-Range", "bytes %d-%d/%d" % (start, end, size)))
        start_response(status, out)
        return [data]

    if path == "/music/library" and method == "GET":
        body = page_music_batch(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/music" and method == "GET":
        body = page_music_batch(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path.startswith("/read/") and method == "GET":
        entry = get_entry(path[len("/read/"):])
        if entry is None or entry["f_kind"] != "novel":
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b"not found"]
        body = page_reader(entry, base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path.startswith("/watch/") and method == "GET":
        entry = get_entry(path[len("/watch/"):])
        if entry is None:
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b"not found"]
        body = page_watch(entry, base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if _likeszip is not None:
        _lz = _likeszip.handle(globals(), environ, start_response,
                               path, method, params, base_href)
        if _lz is not None:
            return _lz

    if _dedupe is not None:
        _dd = _dedupe.handle(globals(), environ, start_response,
                             path, method, params, base_href)
        if _dd is not None:
            return _dd

    if path == "/api/rec-stats" and method == "GET":
        return _json(start_response, "200 OK",
                     {"ok": True,
                      "rec": _rec.stats(DATA_DIR) if _rec else None})

    if path == "/api/feed-monitor" and method == "POST":
        if _feedmon is None:
            return _json(start_response, "503 Service Unavailable",
                         {"ok": False})
        n = _feedmon.ingest(DATA_DIR, _read_json(environ),
                            environ.get("HTTP_USER_AGENT", ""))
        return _json(start_response, "200 OK", {"ok": True, "n": n})

    if path == "/api/feed-monitor/summary" and method == "GET":
        if _feedmon is None:
            return _json(start_response, "503 Service Unavailable",
                         {"ok": False})
        return _json(start_response, "200 OK",
                     _feedmon.summary(DATA_DIR, params.get("days", 7)))

    if path == "/api/feed-monitor/events" and method == "GET":
        if _feedmon is None:
            return _json(start_response, "503 Service Unavailable",
                         {"ok": False})
        return _json(start_response, "200 OK",
                     _feedmon.events(DATA_DIR, params.get("days", 7),
                                     params.get("limit", 200)))

    if path in ("/feed-monitor", "/feed-monitor/") and method == "GET":
        if _feedmon is None:
            start_response("503 Service Unavailable",
                           [("Content-Type", "text/plain")])
            return [b"monitor unavailable"]
        body = _feedmon.page_html(DATA_DIR, params.get("days", 7))
        start_response("200 OK",
                       [("Content-Type", "text/html; charset=utf-8"),
                        ("Cache-Control", "no-cache"),
                        ("Content-Length", str(len(body)))])
        return [body]

    if path in ("/feed", "/feed/") and method == "GET":
        body = page_feed(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Cache-Control", "no-cache"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/upload" and method == "GET":
        body = page_upload(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/admin" and method == "GET":
        body = page_admin(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/admin/videos" and method == "GET":
        body = page_admin_videos(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/admin/images" and method == "GET":
        body = page_admin_images(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/admin/novels" and method == "GET":
        body = page_admin_novels(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/admin/files" and method == "GET":
        body = page_admin_files(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/admin/music" and method == "GET":
        body = page_admin_music(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/admin/settings" and method == "GET":
        body = page_admin_settings(base_href)
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path.startswith("/thumb/"):
        hash_ = path[len("/thumb/"):]
        thumb = os.path.join(THUMB_DIR, hash_ + ".jpg")
        if os.path.exists(thumb):
            with open(thumb, "rb") as fh:
                data = fh.read()
            start_response("200 OK", [("Content-Type", "image/jpeg"),
                                      ("Content-Length", str(len(data))),
                                      ("Cache-Control", "public, max-age=86400")])
            return [data]
        start_response("200 OK", [("Content-Type", "image/svg+xml"),
                                  ("Content-Length", str(len(_PLACEHOLDER_SVG)))])
        return [_PLACEHOLDER_SVG]

    if path.startswith("/file/") and method == "GET":
        file_row = get_file(path[len("/file/"):])
        if file_row is None:
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b"not found"]
        if file_row["status"] == "archived":
            cached = _cache_file(file_row)
            if cached:
                return _serve_file_range(environ, start_response, cached,
                                         _mime_for(file_row["ext"]))
            return _dav_stream_archived(environ, start_response, file_row)
        local = _local_path(file_row)
        if not os.path.exists(local):
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b"not found"]
        return _serve_file_range(environ, start_response, local,
                                 _mime_for(file_row["ext"]))

    if path.startswith("/api/pnplay/") and method == "GET":
        # playnow (B2) video proxy, served in-process: loose files
        # stream from B2 via Cloudflare (Range forwarded); videos
        # inside ZIPs are extracted from the bucket ZIP and served
        # from the in-memory cache (Range-aware).
        bid = path[len("/api/pnplay/"):]
        if not re.fullmatch(r"[0-9a-f]{12}", bid or ""):
            start_response("404 Not Found",
                           [("Content-Type", "text/plain")])
            return [b"not found"]
        entry = _pnb_resolve(bid)
        if entry is None:
            start_response("404 Not Found",
                           [("Content-Type", "text/plain")])
            return [b"not found"]
        if entry.get("src") == "zip":
            try:
                data = _pnb_get_zip_video_bytes(entry)
            except Exception:
                start_response("502 Bad Gateway",
                               [("Content-Type", "text/plain")])
                return [b"zip video failed"]
            total = len(data)
            range_hdr = environ.get("HTTP_RANGE") or ""
            m = re.match(r"bytes=(\d*)-(\d*)", range_hdr)
            if m and (m.group(1) or m.group(2)):
                st = int(m.group(1)) if m.group(1) else 0
                en = int(m.group(2)) if m.group(2) else total - 1
                en = min(en, total - 1)
                if st > en:
                    start_response("416 Range Not Satisfiable",
                                   [("Content-Range", "bytes */%d" % total)])
                    return [b""]
                body = data[st:en + 1]
                start_response("206 Partial Content", [
                    ("Content-Type", "video/mp4"),
                    ("Accept-Ranges", "bytes"),
                    ("Content-Length", str(len(body))),
                    ("Content-Range", "bytes %d-%d/%d" % (st, en, total)),
                    ("Cache-Control", "no-store")])
                return [body]
            start_response("200 OK", [
                ("Content-Type", "video/mp4"),
                ("Accept-Ranges", "bytes"),
                ("Content-Length", str(total)),
                ("Cache-Control", "no-store")])
            return [data]
        try:
            url = _pnb_play_cf_url(entry["file"])
        except Exception:
            start_response("502 Bad Gateway",
                           [("Content-Type", "text/plain")])
            return [b"playnow upstream unavailable"]
        headers = {"Accept": "video/mp4", "User-Agent": _PNB_UA,
                   "Accept-Language": "en-US,en;q=0.9",
                   "Accept-Encoding": "identity"}
        range_hdr = environ.get("HTTP_RANGE") or ""
        if range_hdr:
            headers["Range"] = range_hdr
        req = urllib.request.Request(url, headers=headers)
        try:
            resp = urllib.request.urlopen(req, timeout=120)
        except urllib.error.HTTPError as e:
            try:
                body = e.read()
            except Exception:
                body = b""
            start_response("%d %s" % (e.code, e.reason or "Error"),
                           [("Content-Type", "text/plain"),
                            ("Content-Length", str(len(body)))])
            return [body]
        except Exception:
            start_response("502 Bad Gateway",
                           [("Content-Type", "text/plain")])
            return [b"playnow upstream unavailable"]
        out = [("Content-Type",
                resp.headers.get("Content-Type", "video/mp4")),
               ("Accept-Ranges", "bytes"),
               ("Cache-Control", "no-store")]
        for h in ("Content-Length", "Content-Range"):
            if resp.headers.get(h):
                out.append((h, resp.headers.get(h)))
        start_response("%d %s" % (resp.status, resp.reason or "OK"),
                       out)
        return _UpstreamBody(resp)

    if path.startswith("/api/pndirect/") and method == "GET":
        # Direct route: 302 to the native B2 download URL. ZIP
        # entries cannot be served by B2 directly, so they fall
        # back to the in-process pnplay proxy.
        bid = path[len("/api/pndirect/"):]
        if not re.fullmatch(r"[0-9a-f]{12}", bid or ""):
            start_response("404 Not Found",
                           [("Content-Type", "text/plain")])
            return [b"not found"]
        entry = _pnb_resolve(bid)
        if entry is None:
            start_response("404 Not Found",
                           [("Content-Type", "text/plain")])
            return [b"not found"]
        if entry.get("src") == "zip":
            _exp = environ.get("vidlib.signed_stream_exp")
            if _exp:
                _rest = "api/pnplay/" + bid
                _loc = ("https://shoc4.zin7.de/vidlib-api/stream/"
                        + _rest + "?exp=%s&sig=%s"
                        % (_exp, _stream_sig(_rest, int(_exp))))
            else:
                _loc = "/web/vidlib/api/pnplay/" + bid
            start_response("302 Found", [("Location", _loc)])
            return [b""]
        try:
            url = _pnb_play_download_url(entry["file"])
        except Exception:
            start_response("502 Bad Gateway",
                           [("Content-Type", "text/plain")])
            return [b"direct failed"]
        start_response("302 Found", [("Location", url)])
        return [b""]

    if path == "/api/odzip/list" and method == "GET":
        kind = (params.get("kind") or "").strip()
        if kind not in ODZIP_DIRS:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "kind 无效"})
        try:
            idx = _odzip_index(ODZIP_DIRS[kind])
            if kind == "novels":
                _novel_local_sync_async()
            return _json(start_response, "200 OK",
                         {"ok": True, "zips": idx["zips"]})
        except Exception as exc:
            return _json(start_response, "500 Internal Server Error",
                         {"ok": False, "message": str(exc)[:200]})

    if path == "/api/odzip/members" and method == "GET":
        kind = (params.get("kind") or "").strip()
        zpath = (params.get("path") or "").strip()
        if kind not in ODZIP_DIRS or not zpath:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "参数无效"})
        try:
            return _json(start_response, "200 OK",
                         {"ok": True, "members": _odzip_members(zpath, kind)})
        except Exception as exc:
            return _json(start_response, "500 Internal Server Error",
                         {"ok": False, "message": str(exc)[:200]})

    if path.startswith("/api/odzip/thumb/") and method == "GET":
        zid = path[len("/api/odzip/thumb/"):]
        thumb = _odzip_thumb(zid)
        if not thumb:
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b"not found"]
        with open(thumb, "rb") as fh:
            data = fh.read()
        start_response("200 OK", [("Content-Type", "image/jpeg"),
                                  ("Cache-Control", "private, max-age=86400"),
                                  ("Content-Length", str(len(data)))])
        return [data]





    if path == "/api/novelzip/probe" and method == "POST":
        _novel_probe_async()
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/novelzip/probestatus" and method == "GET":
        return _json(start_response, "200 OK",
                     dict(_NOVEL_PROBE_STATE, ok=True))

    if path == "/api/novelzip/localstatus" and method == "GET":
        return _json(start_response, "200 OK", _novel_local_status())

    if path == "/api/novelzip/sync" and method == "POST":
        _novel_local_sync_async()
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/novelzip/export" and method == "POST":
        try:
            return _json(start_response, "200 OK", _novel_state_export())
        except Exception as exc:
            return _json(start_response, "503 Service Unavailable",
                         {"ok": False, "message": str(exc)[:200]})

    if path == "/api/novelzip/states" and method == "GET":
        _novel_zip_table()
        with _db() as conn:
            rows = conn.execute(
                "SELECT zid, title, chapter, percent, star, updated_at "
                "FROM novel_zip_read ORDER BY updated_at DESC").fetchall()
        return _json(start_response, "200 OK", {"ok": True, "rows": [
            {"zid": r["zid"], "title": r["title"], "chapter": r["chapter"],
             "percent": r["percent"], "star": r["star"]} for r in rows]})

    m = re.fullmatch(r"/api/novelzip/([0-9a-f]+:\d+)", path)
    if m and method == "GET":
        if m.group(1) in _novel_deleted():
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "该书已删除"})
        try:
            return _json(start_response, "200 OK", _novel_zip_info(m.group(1)))
        except Exception as exc:
            return _json(start_response, "503 Service Unavailable",
                         {"ok": False, "message": str(exc)[:200]})

    m = re.fullmatch(r"/api/novelzip/([0-9a-f]+:\d+)/full", path)
    if m and method == "GET":
        zid = m.group(1)
        if zid in _novel_deleted():
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "该书已删除"})
        try:
            info = _novel_zip_info(zid)
            if (info.get("char_count") or 0) >= NOVEL_SHORT_MAX:
                return _json(start_response, "400 Bad Request",
                             {"ok": False,
                              "message": "仅短篇支持整本加载。"})
            text, _h = _novel_zip_text(zid)
            return _json(start_response, "200 OK",
                         {"ok": True, "text": text})
        except Exception as exc:
            return _json(start_response, "503 Service Unavailable",
                         {"ok": False, "message": str(exc)[:200]})

    m = re.fullmatch(r"/api/novelzip/([0-9a-f]+:\d+)/chapter", path)
    if m and method == "GET":
        zid = m.group(1)
        if zid in _novel_deleted():
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "该书已删除"})
        try:
            try:
                idx = int(params.get("i") or "0")
            except Exception:
                idx = 0
            got = _novel_chapter_slice(zid, idx)
            if got is None:
                return _json(start_response, "404 Not Found",
                             {"ok": False, "message": "章节不存在。"})
            return _json(start_response, "200 OK", {
                "ok": True, "index": idx, "title": got[0],
                "text": got[1]})
        except Exception as exc:
            return _json(start_response, "503 Service Unavailable",
                         {"ok": False, "message": str(exc)[:200]})

    if path == "/api/novelzip/progress" and method == "POST":
        data = _read_json(environ)
        zid = str(data.get("zid") or "")
        if not re.fullmatch(r"[0-9a-f]+:\d+", zid):
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "参数无效。"})
        _novel_zip_table()
        with _db() as conn:
            conn.execute(
                "INSERT INTO novel_zip_read(zid, title, chapter, offset, "
                "percent, updated_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(zid) DO UPDATE SET "
                "title=CASE WHEN excluded.title != '' THEN excluded.title "
                "ELSE novel_zip_read.title END, "
                "chapter=excluded.chapter, offset=excluded.offset, "
                "percent=excluded.percent, updated_at=excluded.updated_at",
                (zid, str(data.get("title") or "")[:200],
                 int(data.get("chapter") or 0), int(data.get("offset") or 0),
                 max(0.0, min(100.0, float(data.get("percent") or 0))),
                 time.time()))
        _novel_state_mark_dirty()
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/novelzip/rate" and method == "POST":
        data = _read_json(environ)
        zid = str(data.get("zid") or "")
        try:
            cur = _novel_user_set(zid, rating=data.get("rating"))
        except Exception as exc:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": str(exc)[:200]})
        return _json(start_response, "200 OK",
                     {"ok": True, "user": cur})

    if path == "/api/novelzip/status" and method == "POST":
        data = _read_json(environ)
        zid = str(data.get("zid") or "")
        try:
            cur = _novel_user_set(zid, status=data.get("status"))
        except Exception as exc:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": str(exc)[:200]})
        return _json(start_response, "200 OK",
                     {"ok": True, "user": cur})

    if path == "/api/novelzip/mark-deleted" and method == "POST":
        data = _read_json(environ)
        zids = data.get("zids") or []
        if isinstance(zids, str):
            zids = [zids]
        n = _novel_mark_deleted(zids, str(data.get("reason") or ""))
        return _json(start_response, "200 OK",
                     {"ok": True, "marked": n})

    if path == "/api/novelzip/restore" and method == "POST":
        data = _read_json(environ)
        zids = data.get("zids") or []
        if isinstance(zids, str):
            zids = [zids]
        n = _novel_restore(zids)
        return _json(start_response, "200 OK",
                     {"ok": True, "restored": n})

    if path == "/api/novelzip/mark-deleted-filter" and method == "POST":
        data = _read_json(environ)
        _qs = data.get("params") or ""
        if isinstance(_qs, dict):
            _params = {k: (v[0] if isinstance(v, list) else v)
                       for k, v in _qs.items()}
        else:
            _params = {k: v[0] for k, v in
                       urllib.parse.parse_qs(str(_qs)).items()}
        _fkeys = ("q", "f", "genre", "era", "pov", "meat", "comp",
                  "band", "author")
        if not any((_params.get(k) or "").strip() for k in _fkeys):
            return _json(start_response, "400 Bad Request",
                         {"ok": False,
                          "message": "请先用筛选或搜索限定范围。"})
        _fitems = _novel_apply_filters(_novel_build_items(), _params)
        if data.get("preview"):
            return _json(start_response, "200 OK",
                         {"ok": True, "count": len(_fitems),
                          "titles": [i["title"] for i in _fitems]})
        if not data.get("confirm"):
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "缺少二次确认。"})
        _n = _novel_mark_deleted([i["zid"] for i in _fitems],
                                 "筛选全部标记删除")
        return _json(start_response, "200 OK",
                     {"ok": True, "marked": _n,
                      "count": len(_fitems)})

    if path == "/api/novelzip/refresh-catalog" and method == "POST":
        _items = _novel_catalog(refresh=True)
        return _json(start_response, "200 OK",
                     {"ok": True, "count": len(_items)})

    if path == "/api/novelzip/openings" and method == "GET":
        zids = [z for z in (params.get("zids") or "")
                .split(",") if z][:40]
        try:
            return _json(start_response, "200 OK",
                         {"ok": True, "openings":
                          _novel_openings_for(zids)})
        except Exception as exc:
            return _json(start_response,
                         "503 Service Unavailable",
                         {"ok": False,
                          "message": str(exc)[:200]})

    m = re.fullmatch(r"/api/novelzip/([0-9a-f]+:\d+)/opening",
                     path)
    if m and method == "GET":
        if m.group(1) in _novel_deleted():
            return _json(start_response, "404 Not Found",
                         {"ok": False,
                          "message": "该书已删除"})
        try:
            return _json(start_response, "200 OK",
                         {"ok": True, "opening":
                          _novel_opening_text(m.group(1))})
        except Exception as exc:
            return _json(start_response,
                         "503 Service Unavailable",
                         {"ok": False,
                          "message": str(exc)[:200]})

    if path == "/api/novelzip/star" and method == "POST":
        data = _read_json(environ)
        zid = str(data.get("zid") or "")
        if not re.fullmatch(r"[0-9a-f]+:\d+", zid):
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "参数无效。"})
        _novel_zip_table()
        with _db() as conn:
            conn.execute(
                "INSERT INTO novel_zip_read(zid, title, star, updated_at) "
                "VALUES(?,?,?,?) ON CONFLICT(zid) DO UPDATE SET "
                "star=excluded.star, "
                "title=CASE WHEN excluded.title != '' THEN excluded.title "
                "ELSE novel_zip_read.title END, "
                "updated_at=excluded.updated_at",
                (zid, str(data.get("title") or "")[:200],
                 1 if data.get("star") else 0, time.time()))
        _novel_state_mark_dirty()
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/odbatch/state" and method == "GET":
        try:
            return _json(start_response, "200 OK", _imgbatch_state())
        except Exception as exc:
            return _json(start_response, "500 Internal Server Error",
                         {"ok": False, "message": str(exc)[:200]})

    if path == "/api/odbatch/rotate" and method == "POST":
        threading.Thread(target=_imgbatch_build, daemon=True).start()
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/odbatch/seen" and method == "POST":
        data = _read_json(environ)
        now = time.time()
        with _db() as conn:
            for zid in data.get("zids") or []:
                conn.execute(
                    "INSERT INTO zip_state(zid, seen_at) VALUES(?, ?) "
                    "ON CONFLICT(zid) DO UPDATE SET seen_at = "
                    "CASE WHEN zip_state.seen_at = 0 THEN excluded.seen_at "
                    "ELSE zip_state.seen_at END", (str(zid), now))
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/odbatch/star" and method == "POST":
        data = _read_json(environ)
        zid = str(data.get("zid") or "")
        star = bool(data.get("star"))
        if not zid:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "参数无效"})
        _zip_ensure(zid)
        with _db() as conn:
            conn.execute("UPDATE zip_state SET mark = ?, mark_at = ? WHERE zid = ?",
                         (1 if star else 0, time.time() if star else 0, zid))
        if star:
            _star_stage(zid)
        else:
            _star_unstage(zid)
        return _json(start_response, "200 OK", {"ok": True, "star": star})

    if path == "/api/odbatch/starpack" and method == "POST":
        threading.Thread(target=lambda: _star_pack_check(force=True),
                         daemon=True).start()
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/odbatch/stars" and method == "GET":
        _star_table()
        with _db() as conn:
            rows = conn.execute(
                "SELECT a.zid AS zid, s.title AS title FROM star_archive a "
                "LEFT JOIN zip_state s ON s.zid = a.zid WHERE s.mark = 1 "
                "ORDER BY a.staged_at DESC").fetchall()
        items = [{"zid": r["zid"], "title": r["title"] or r["zid"],
                  "seen": True, "star": True} for r in rows]
        return _json(start_response, "200 OK", {"ok": True, "items": items})

    if path.startswith("/api/odbatch/img/") and method == "GET":
        zid = path[len("/api/odbatch/img/"):]
        data, member = _imgbatch_member_bytes(zid)
        if data is None:
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b"not found"]
        ext = member["name"].rsplit(".", 1)[-1].lower() if "." in member["name"] else ""
        ctype = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                 "webp": "image/webp", "gif": "image/gif",
                 "bmp": "image/bmp"}.get(ext, "application/octet-stream")
        start_response("200 OK", [("Content-Type", ctype),
                                  ("Cache-Control", "private, max-age=86400"),
                                  ("Content-Length", str(len(data)))])
        return [data]

    if path.startswith("/api/favplay/") and method == "GET":
        rest = path[len("/api/favplay/"):]
        pack_name, _, idx_s = rest.partition("/")
        pack_name = os.path.basename(pack_name)
        pack_path = os.path.join(_fav_dir(), pack_name)
        man = _fav_manifest()
        pack = None
        for p in man["packs"]:
            if p.get("name") == pack_name:
                pack = p
                break
        try:
            idx = int(idx_s)
        except Exception:
            idx = -1
        if pack is None or idx < 0 or idx >= len(pack.get("items") or []) \
                or not os.path.exists(pack_path):
            start_response("404 Not Found",
                           [("Content-Type", "text/plain")])
            return [b"not found"]
        it = pack["items"][idx]
        arc = it["zid"].replace(":", "_") + "." + (it.get("ext") or "mp4")
        meta = _zip_meta_local(pack_path, pack_path)
        member = None
        for m in meta["members"]:
            if m["name"] == arc:
                member = m
                break
        if member is None:
            start_response("404 Not Found",
                           [("Content-Type", "text/plain")])
            return [b"not found"]
        size = member["size"]
        range_hdr = environ.get("HTTP_RANGE") or ""
        start, end = 0, size - 1
        status = "200 OK"
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_hdr.strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                start_response("416 Range Not Satisfiable",
                               [("Content-Range", "bytes */%d" % size)])
                return [b""]
            status = "206 Partial Content"
        ext = member["name"].rsplit(".", 1)[-1].lower()
        out = [("Content-Type", _mime_for(ext)),
               ("Accept-Ranges", "bytes"),
               ("Cache-Control", "no-store"),
               ("Content-Length", str(end - start + 1))]
        if status.startswith("206"):
            out.append(("Content-Range",
                        "bytes %d-%d/%d" % (start, end, size)))
        start_response(status, out)
        info = _fs_info(pack_path, member)
        if info:
            return _fs_stream(pack_path, member, info, start, end)
        return _zip_stream_local(pack_path, member, start, end)

    if path.startswith("/api/zipplay/") and method == "GET":
        zid = path[len("/api/zipplay/"):]
        meta, member = _zip_member(zid)
        if member is None:
            start_response("404 Not Found",
                           [("Content-Type", "text/plain")])
            return [b"not found"]
        size = member["size"]
        range_hdr = environ.get("HTTP_RANGE") or ""
        start, end = 0, size - 1
        status = "200 OK"
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_hdr.strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                start_response("416 Range Not Satisfiable",
                               [("Content-Range", "bytes */%d" % size)])
                return [b""]
            status = "206 Partial Content"
        ext = member["name"].rsplit(".", 1)[-1].lower()
        out = [("Content-Type", _mime_for(ext)),
               ("Accept-Ranges", "bytes"),
               ("Cache-Control", "no-store"),
               ("Content-Length", str(end - start + 1))]
        if status.startswith("206"):
            out.append(("Content-Range",
                        "bytes %d-%d/%d" % (start, end, size)))
        start_response(status, out)
        if meta.get("local"):
            info = _fs_info(meta["local"], member)
            if info:
                return _fs_stream(meta["local"], member, info, start, end)
            return _zip_stream_local(meta["local"], member, start, end)
        if member["method"] == 0:
            doff = _zip_data_offset(meta["path"], member)
            resp = _od_fetch(meta["path"],
                             "bytes=%d-%d" % (doff + start, doff + end),
                             timeout=300)
            return _UpstreamBody(resp)
        return _zip_inflate_stream(meta["path"], member, start, end)

    if path == "/api/zip-default" and method == "GET":
        return _json(start_response, "200 OK",
                     {"ok": True, "zip_path": _zip_default_path()})

    if path == "/api/zip-default" and method == "POST":
        data = _read_json(environ)
        try:
            saved = _zip_set_default(data.get("zip_path"))
            meta = _zip_meta(saved)
            count = sum(1 for m in meta["members"]
                        if m["name"].rsplit(".", 1)[-1].lower() in ZIP_VIDEO_EXTS)
        except Exception as exc:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": str(exc)[:200]})
        return _json(start_response, "200 OK",
                     {"ok": True, "zip_path": saved, "videos": count})

    if path == "/api/zip-list" and method == "GET":
        try:
            idx = _zip_index()
        except Exception:
            idx = {"zips": []}
        batch = _zip_batch() or {}
        cached = set((batch.get("local") or {}).keys())
        years = {}
        for z in idx.get("zips") or []:
            years.setdefault(z.get("year") or "其他", []).append(
                {"path": z["path"], "size": z.get("size") or 0,
                 "cached": z["path"] in cached})
        items = []
        try:
            items = _zip_items()
        except Exception:
            items = []
        return _json(start_response, "200 OK",
                     {"ok": True, "years": years,
                      "batch": {"zips": batch.get("zips") or [],
                                "busy": _zip_batch_state["busy"],
                                "created_at": batch.get("created_at") or 0},
                      "items": items})

    if path == "/api/zip-batch/refresh" and method == "POST":
        threading.Thread(target=_zip_refresh_batch, daemon=True).start()
        return _json(start_response, "200 OK", {"ok": True, "busy": True})

    if path == "/api/zip-export" and method == "POST":
        try:
            return _json(start_response, "200 OK",
                         {"ok": True, **_zip_export_marks()})
        except Exception as exc:
            return _json(start_response, "502 Bad Gateway",
                         {"ok": False, "message": str(exc)[:200]})

    if path == "/api/music/list" and method == "GET":
        return _json(start_response, "200 OK",
                     {"ok": True, "items": _music_list(
                         (params.get("q") or "").strip())})

    if path.startswith("/api/play/") and method == "GET":
        entry = get_entry(path[len("/api/play/"):])
        if entry is None:
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "视频不存在。"})
        with _db() as conn:
            conn.execute("UPDATE entries SET play_count = play_count + 1 "
                         "WHERE id = ?", (entry["id"],))
            conn.execute(
                "UPDATE entries SET seen_at = ? WHERE id = ? "
                "AND (seen_at IS NULL OR seen_at = 0)",
                (time.time(), entry["id"]))
        file_row = get_file(entry["hash"])
        if entry["f_status"] == "archived":
            try:
                url = _play_url(file_row)
            except Exception:
                # AList link resolution is down hard; hand the
                # player the app relay instead of a dead end.
                url = "file/" + entry["hash"]
            return _json(start_response, "200 OK",
                         {"ok": True, "url": url, "archived": True,
                          "pos": entry["play_pos"] or 0})
        return _json(start_response, "200 OK",
                     {"ok": True, "url": "file/" + entry["hash"],
                      "archived": False, "pos": entry["play_pos"] or 0})

    m = re.fullmatch(r"/api/novel/(\d+)", path)
    if m and method == "GET":
        entry = get_entry(int(m.group(1)))
        if entry is None or entry["f_kind"] != "novel":
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "小说不存在。"})
        meta = _novel_meta(entry["hash"]) or {}
        # Opening the reader counts as reading the book: a
        # pending mark starts the deferred AI pass in the
        # background; this response still serves the current
        # titles, with an unobtrusive analysing hint while
        # the pass runs.
        analyzing = _maybe_ai_trigger(entry["hash"])
        with _db() as conn:
            rd = conn.execute(
                "SELECT chapter, offset, percent FROM novel_read "
                "WHERE entry_id = ?", (entry["id"],)).fetchone()
        return _json(start_response, "200 OK", {
            "ok": True, "title": entry["title"],
            "encoding": meta.get("encoding") or "",
            "char_count": meta.get("char_count") or 0,
            "chapters": _novel_chapter_spans(meta),
            "ai_analyzing": analyzing,
            "read": ({"chapter": rd["chapter"], "offset": rd["offset"],
                      "percent": rd["percent"]} if rd else None)})

    m = re.fullmatch(r"/api/novel/(\d+)/chapter", path)
    if m and method == "GET":
        entry = get_entry(int(m.group(1)))
        if entry is None or entry["f_kind"] != "novel":
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "小说不存在。"})
        meta = _novel_meta(entry["hash"]) or {}
        chapters = _novel_chapter_spans(meta)
        try:
            idx = int(params.get("i") or "0")
        except Exception:
            idx = 0
        if not chapters or idx < 0 or idx >= len(chapters):
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "章节不存在。"})
        try:
            text = _novel_text(get_file(entry["hash"]))
        except Exception:
            return _json(start_response, "503 Service Unavailable",
                         {"ok": False,
                          "message": "正文暂不可用（归档拉取失败）。"})
        ch = chapters[idx]
        return _json(start_response, "200 OK", {
            "ok": True, "index": idx, "title": ch["t"],
            "text": text[ch["o"]:ch["e"]]})

    if path == "/api/novel/progress" and method == "POST":
        data = _read_json(environ)
        try:
            eid = int(data.get("entry_id"))
            nch = int(data.get("chapter") or 0)
            noff = int(data.get("offset") or 0)
            npct = float(data.get("percent") or 0)
        except Exception:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "参数无效。"})
        entry = get_entry(eid)
        if entry is None or entry["f_kind"] != "novel":
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "小说不存在。"})
        with _db() as conn:
            conn.execute(
                "INSERT INTO novel_read(entry_id, chapter, offset, "
                "percent, updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(entry_id) DO UPDATE SET "
                "chapter=excluded.chapter, offset=excluded.offset, "
                "percent=excluded.percent, "
                "updated_at=excluded.updated_at",
                (eid, nch, noff, max(0.0, min(100.0, npct)),
                 int(time.time())))
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/files/recategorize" and method == "POST":
        data = _read_json(environ)
        try:
            eid = int(data.get("id"))
        except Exception:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "参数无效。"})
        newcat = (data.get("category") or "").strip()
        catnames = {c["name"] for c in _file_categories()}
        entry = get_entry(eid)
        if entry is None or entry["f_kind"] != "file":
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "文件不存在。"})
        if newcat not in catnames:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "类别不存在。"})
        f = get_file(entry["hash"])
        oldcat = f["category"] or "其他"
        if newcat != oldcat:
            with _db() as conn:
                conn.execute(
                    "UPDATE files SET category = ?, updated_at = ? "
                    "WHERE hash = ?",
                    (newcat, int(time.time()), entry["hash"]))
            f2 = get_file(entry["hash"])
            old_remote = f["gpath"] or ""
            new_remote = _target_gpath(f2)
            if (f["status"] == "archived" and old_remote
                    and new_remote != old_remote):
                odir, _, oname = old_remote.rpartition("/")
                ndir = new_remote.rpartition("/")[0]
                moved = False
                try:
                    ALIST.fs_mkdir(ndir)
                    ALIST.fs_move(odir, ndir, [oname])
                    moved = _remote_size_drive(new_remote) is not None
                except Exception:
                    moved = False
                if moved:
                    with _db() as conn:
                        conn.execute(
                            "UPDATE files SET gpath = ? WHERE hash = ?",
                            (new_remote, entry["hash"]))
                else:
                    with _db() as conn:
                        conn.execute(
                            "UPDATE files SET category = ? WHERE hash = ?",
                            (oldcat, entry["hash"]))
                    return _json(start_response, "200 OK", {
                        "ok": False,
                        "message": "云端移动失败，类别未更改。"})
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/admin/libraries" and method == "POST":
        data = _read_json(environ)
        if data.get("add_name") is not None:
            name = (data.get("add_name") or "").strip()
            err = _validate_lib_name(name)
            if err:
                return _json(start_response, "400 Bad Request",
                             {"ok": False, "message": err})
            with _db() as conn:
                conn.execute(
                    "INSERT INTO libraries(name, kind, prefix, "
                    "is_default, created_at) VALUES(?, 'video', ?, 0, ?)",
                    (name, "视频/" + name, int(time.time())))
            return _json(start_response, "200 OK", {"ok": True})
        if data.get("delete_id") is not None:
            row = _library_by_id(_safe_lib(data.get("delete_id")))
            if (row is None or row["kind"] != "video"
                    or row["is_default"]):
                return _json(start_response, "400 Bad Request",
                             {"ok": False, "message": "不能删除该库。"})
            with _db() as conn:
                n = conn.execute(
                    "SELECT COUNT(*) FROM entries WHERE library_id = ?",
                    (row["id"],)).fetchone()[0]
                if n:
                    return _json(start_response, "400 Bad Request", {
                        "ok": False, "message": "库里还有条目，不能删除。"})
                conn.execute("DELETE FROM libraries WHERE id = ?",
                             (row["id"],))
            return _json(start_response, "200 OK", {"ok": True})
        renames = data.get("renames") or {}
        if isinstance(renames, dict):
            for k, v in renames.items():
                row = _library_by_id(k)
                if row is None or row["kind"] != "video":
                    continue
                name = (v or "").strip()
                if not name or name == row["name"]:
                    continue
                err = _validate_lib_name(name, exclude_id=row["id"])
                if err:
                    return _json(start_response, "400 Bad Request",
                                 {"ok": False, "message": err})
                with _db() as conn:
                    conn.execute(
                        "UPDATE libraries SET name = ? WHERE id = ?",
                        (name, row["id"]))
            return _json(start_response, "200 OK", {"ok": True})
        return _json(start_response, "400 Bad Request",
                     {"ok": False, "message": "无操作。"})

    if path == "/api/admin/filecats" and method == "POST":
        data = _read_json(environ)
        items = data.get("items") or []
        cleaned = []
        seen_names = set()
        empty_rows = 0
        for it in items:
            name = ((it or {}).get("name") or "").strip()
            exts = _norm_exts((it or {}).get("exts") or "")
            if not name:
                continue
            if "/" in name or "\\" in name or len(name) > 20:
                return _json(start_response, "400 Bad Request", {
                    "ok": False, "message": "类别名无效：" + name})
            if name in seen_names:
                return _json(start_response, "400 Bad Request", {
                    "ok": False, "message": "类别名重复：" + name})
            seen_names.add(name)
            if not exts:
                empty_rows += 1
            cleaned.append((name, exts))
        if not cleaned:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "至少保留一个类别。"})
        if empty_rows > 1:
            return _json(start_response, "400 Bad Request", {
                "ok": False,
                "message": "只能有一个兜底类别（扩展名留空）。"})
        if empty_rows == 0:
            cleaned.append(("其他", ""))
        with _db() as conn:
            conn.execute("DELETE FROM file_categories")
            for i, (name, exts) in enumerate(cleaned):
                conn.execute(
                    "INSERT INTO file_categories(name, exts, sort, "
                    "builtin) VALUES(?,?,?,?)",
                    (name, exts, i, 1 if not exts else 0))
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/cn-state" and method == "GET":
        return _json(start_response, "200 OK",
                     {"ok": True, "cn": _cn_domestic_state()})
    if path == "/api/feed" and method == "GET":
        mode = params.get("mode") or "random"
        seen_f = params.get("seen") or "unseen"
        mark_f = params.get("mark") or ""
        src_f = params.get("src") or "vpsod"
        channel = params.get("channel") or "guess_like"
        if channel not in ("guess_like", "guess_dislike", "liked", "orig"):
            channel = "orig"
        rec_sess = (params.get("sess") or "")[:64]
        if src_f not in ("drive", "playnow", "vpsod", "all", "fav"):
            src_f = "vpsod"
        q = (params.get("q") or "").strip()
        try:
            seed = int(params.get("seed") or 0)
        except Exception:
            seed = 0
        try:
            offset = max(0, int(params.get("offset") or 0))
        except Exception:
            offset = 0
        try:
            limit = min(20, max(1, int(params.get("limit") or 12)))
        except Exception:
            limit = 12
        drive_rows = []
        dk_by_id = {}
        seen_dks = set()
        disliked_dks = set()
        if src_f in ("drive", "all"):
            where, args = [], []
            if q:
                where.append(
                    "(e.title LIKE ? OR e.tags LIKE ? OR e.source LIKE ?)")
                like = "%" + q + "%"
                args += [like, like, like]
            # NOTE: seen/mark are NOT filtered in SQL. They change
            # while the user scrolls (auto-mark seen after 3 s), so
            # filtering here would reshuffle the list on every page
            # and re-emit items (duplicate slides). They are applied
            # in Python after the shuffle/order below.
            lib_row = _library_by_id(params.get("lib")) \
                if params.get("lib") else None
            if lib_row is None or lib_row["kind"] != "video":
                lib_row = _default_library("video")
            if lib_row is not None:
                where.append("e.library_id = ?")
                args.append(lib_row["id"])
            sql = _ENTRY_COLS
            if where:
                sql += "WHERE " + " AND ".join(where) + " "
            sql += "ORDER BY e.id ASC"
            with _db() as conn:
                rows = conn.execute(sql, args).fetchall()
            rows = [r for r in rows
                    if (r["kind"] or _kind(r["ext"])) == "video"]
            if mode == "random":
                pool = [r for r in rows if _cache_file(r)]
                random.Random(seed).shuffle(rows)
                if pool:
                    # Fake-random opener: the first slot is drawn from
                    # the server-cache pool (deterministic for a given
                    # seed, so pagination stays stable) and starts
                    # instantly; the genuinely shuffled rest buffers
                    # behind it.  A thin pool is topped up in the
                    # background with random archived shorts.
                    pick = pool[seed % len(pool)]
                    rows.remove(pick)
                    rows.insert(0, pick)
                    if offset == 0 and len(pool) < 3:
                        extra = [r for r in rows[1:]
                                 if r["status"] == "archived"
                                 and (r["size"] or 0) <= SHORT_MAX_BYTES
                                 and not _cache_file(r)]
                        random.Random(seed + 7).shuffle(extra)
                        for r in extra[:3 - len(pool)]:
                            _cache_warm(r)
            else:
                rows.sort(key=lambda r: (-(r["created_at"] or 0),
                                         -(r["id"] or 0)))
            for r in rows:
                dks = _drive_dks(r)
                dk_by_id[r["id"]] = dks
                if r["seen_at"]:
                    seen_dks.update(dks)
                if (r["mark"] or 0) == 2:
                    disliked_dks.update(dks)
            # Filter AFTER the shuffle/order (see NOTE above): the
            # relative order of surviving items is then stable, so
            # pagination never re-emits an item.
            if seen_f == "unseen":
                rows = [r for r in rows if not r["seen_at"]]
            elif seen_f == "seen":
                rows = [r for r in rows if r["seen_at"]]
            if mark_f == "liked":
                rows = [r for r in rows if (r["mark"] or 0) == 1]
            elif mark_f == "disliked":
                rows = [r for r in rows if (r["mark"] or 0) == 2]
            elif mark_f != "any":
                rows = [r for r in rows if (r["mark"] or 0) != 2]
            drive_rows = rows
        pn_items = []
        if src_f in ("playnow", "all"):
            state = _playnow_state_map()
            ql = q.lower()
            for it in _playnow_catalog():
                title = _pn_title(it)
                st = state.get(it["id"]) or {}
                pn_items.append({
                    "id": "pn:" + it["id"], "title": title, "tags": "",
                    "author": _parse_author(title), "likes": _parse_likes(title), "search_query": _search_query(title, _parse_author(title)),
                    "dks": [_dk_name(title, _parse_author(title))],
                    "source": "playnow", "duration": 0,
                    "size": it.get("size") or 0, "ext": "mp4",
                    "width": 0, "height": 0,
                    "seen": bool(st.get("seen_at")),
                    "pos": st.get("play_pos") or 0,
                    "mark": st.get("mark") or 0, "thumb": "",
                    "stream": "api/pnplay/" + it["id"],
                    "short": (it.get("size") or 0) <= SHORT_MAX_BYTES,
                    "cached": False,
                    "is_zip": it.get("src") == "zip",
                })
            # Stable input order first (catalog order is not
            # guaranteed), then shuffle, then filter: seen/mark
            # change while scrolling, so filtering before the
            # shuffle would reshuffle every page and re-emit
            # items (duplicate slides across pages).
            for x in pn_items:
                if x["seen"]:
                    seen_dks.update(x.get("dks") or [])
                if x["mark"] == 2:
                    disliked_dks.update(x.get("dks") or [])
            if mode == "random":
                pn_items.sort(key=lambda x: x["id"])
                random.Random(seed + 1009).shuffle(pn_items)
            if q:
                pn_items = [x for x in pn_items
                            if ql in x["title"].lower()]
            if seen_f == "unseen":
                pn_items = [x for x in pn_items if not x["seen"]]
            elif seen_f == "seen":
                pn_items = [x for x in pn_items if x["seen"]]
            if mark_f == "liked":
                pn_items = [x for x in pn_items if x["mark"] == 1]
            elif mark_f == "disliked":
                pn_items = [x for x in pn_items if x["mark"] == 2]
            elif mark_f != "any":
                pn_items = [x for x in pn_items if x["mark"] != 2]
        zv_items = []
        if src_f in ("vpsod", "all"):
            try:
                zv_items = _zip_items()
            except Exception:
                zv_items = []
            for x in zv_items:
                if x["seen"]:
                    seen_dks.update(x.get("dks") or [])
                if x["mark"] == 2:
                    disliked_dks.update(x.get("dks") or [])
            rec_chan = channel in ("guess_like", "guess_dislike", "liked") \
                and _rec is not None
            if mode == "random" and zv_items and not rec_chan:
                # True random order: stable input order first, then a
                # seeded shuffle (filtering happens after, so seen/mark
                # changes while scrolling cannot reshuffle pages).
                zv_items.sort(key=lambda x: x["id"])
                random.Random(seed + 2003).shuffle(zv_items)
            if q:
                ql = q.lower()
                zv_items = [x for x in zv_items if ql in x["title"].lower()]
            if rec_chan and channel == "liked":
                pass  # liked channel shows all liked, seen or not
            elif seen_f == "unseen":
                zv_items = [x for x in zv_items if not x["seen"]]
            elif seen_f == "seen":
                zv_items = [x for x in zv_items if x["seen"]]
            if rec_chan and channel == "liked":
                zv_items = [x for x in zv_items if x["mark"] == 1]
            elif rec_chan:
                # guess channels: unmarked only; liked lives in its
                # own channel, disliked never re-enters.
                zv_items = [x for x in zv_items if x["mark"] == 0]
            elif mark_f == "liked":
                zv_items = [x for x in zv_items if x["mark"] == 1]
            elif mark_f == "disliked":
                zv_items = [x for x in zv_items if x["mark"] == 2]
            elif mark_f != "any":
                zv_items = [x for x in zv_items if x["mark"] != 2]
            if rec_chan and zv_items:
                try:
                    zv_items = _rec.order(DATA_DIR, zv_items, channel,
                                          session=rec_sess, seed=seed)
                except Exception:
                    pass
        # Domestic cache partial: surface cached-pack items first so
        # playback actually hits tx while the big pack still syncs.
        # Stable sort keeps seeded shuffle within each group.
        try:
            _cnp = set(_cn_domestic_state().get("packs") or [])
        except Exception:
            _cnp = set()
        if _cnp and zv_items and channel == "orig":
            zv_items.sort(key=lambda x: 0 if x.get("cn_pack") in _cnp else 1)
        fav_items = []
        if src_f == "fav":
            try:
                fav_items = _fav_items()
            except Exception:
                fav_items = []
            if mode == "random" and fav_items:
                fav_items.sort(key=lambda x: x["id"])
                random.Random(seed + 3001).shuffle(fav_items)
            if q:
                ql = q.lower()
                fav_items = [x for x in fav_items if ql in x["title"].lower()]
            if mark_f == "liked":
                fav_items = [x for x in fav_items if x["mark"] == 1]
            elif mark_f == "disliked":
                fav_items = [x for x in fav_items if x["mark"] == 2]
            elif mark_f != "any":
                fav_items = [x for x in fav_items if x["mark"] != 2]
        opener = None
        drive_list = [{"row": r, "dks": dk_by_id.get(r["id"], [])} for r in drive_rows]
        pn_list = [{"pn": it, "dks": it.get("dks") or []} for it in pn_items]
        zv_list = [{"zv": it, "dks": it.get("dks") or []} for it in zv_items]
        fav_list = [{"zv": it, "dks": []} for it in fav_items]
        if src_f == "all" and mode == "random" and drive_list:
            # Keep the instant-start opener (a server-cached Drive
            # short) in the first slot even after interleaving.
            # Offset-independent so pagination stays stable.
            opener = drive_list.pop(0)
        if src_f == "drive":
            merged = drive_list
        elif src_f == "playnow":
            merged = pn_list
        elif src_f == "vpsod":
            merged = zv_list
        elif src_f == "fav":
            merged = fav_list
        else:
            merged = _merge_feed_lists(drive_list,
                                       _merge_feed_lists(pn_list, zv_list))
        if opener is not None:
            merged.insert(0, opener)
        kept = []
        kept_keys = set()
        for m in merged:
            dks = set(m.get("dks") or [])
            if seen_f == "unseen" and channel != "liked" and dks & seen_dks:
                continue
            if mark_f not in ("any", "disliked") and dks & disliked_dks:
                continue
            if dks & kept_keys:
                continue
            kept.append(m)
            kept_keys.update(dks)
        merged = kept
        total = len(merged)
        page = merged[offset:offset + limit]
        items = []
        page_rows = []
        for m in page:
            if "row" in m:
                r = m["row"]
                page_rows.append(r)
                items.append({
                    "id": r["id"], "title": r["title"],
                    "tags": r["tags"],
                    "author": (r["artist"] or _parse_author(r["title"])),
                    "likes": _parse_likes(r["title"]),
                    "search_query": _search_query(r["title"], r["artist"] or _parse_author(r["title"])),
                    "source": r["source"],
                    "duration": r["duration"] or 0,
                    "size": r["size"] or 0, "ext": r["ext"],
                    "width": r["width"] or 0,
                    "height": r["height"] or 0,
                    "seen": bool(r["seen_at"]),
                    "pos": r["play_pos"] or 0,
                    "mark": r["mark"] or 0,
                    "thumb": "thumb/" + r["hash"],
                    "stream": "file/" + r["hash"],
                    "short": (r["size"] or 0) <= SHORT_MAX_BYTES,
                    "cached": bool(_cache_file(r)), "local": bool(_cache_file(r)),
                })
            elif "zv" in m:
                it = m["zv"]
                items.append(it)
                _zip_ensure(it["id"][3:], it["title"])
            else:
                it = m["pn"]
                items.append(it)
                _playnow_ensure(it["id"][3:], it["title"])
        for r in page_rows[:4]:
            if r["status"] == "archived":
                _cache_warm(r)
        warm_zids = [it["id"][3:] for it in items
                     if it.get("source") in ("vpsod", "fav")
                     and str(it.get("id", "")).startswith("zv:")]
        if warm_zids:
            threading.Thread(target=_fs_warm, args=(warm_zids,),
                             daemon=True).start()
        return _json(start_response, "200 OK",
                     {"ok": True, "items": items, "total": total,
                      "cn": _cn_domestic_state(),
                      "done": offset + len(page) >= total})

    if path == "/api/seen" and method == "POST":
        data = _read_json(environ)
        rid = data.get("id")
        if _is_zv_id(rid):
            zid = rid[3:]
            _zip_ensure(zid, (data.get("title") or "")[:200])
            if _rec is not None and data.get("seen"):
                _rec.record_event(DATA_DIR, zid, "seen",
                                  (data.get("sess") or "")[:64])
            with _db() as conn:
                conn.execute(
                    "UPDATE zip_state SET seen_at = ? WHERE zid = ?",
                    (time.time() if data.get("seen") else 0, zid))
            return _json(start_response, "200 OK", {"ok": True})
        rid = data.get("id")
        if _is_pn_id(rid):
            bid = rid[3:]
            _playnow_ensure(bid, (data.get("title") or "")[:200])
            with _db() as conn:
                conn.execute(
                    "UPDATE playnow_state SET seen_at = ? WHERE bid = ?",
                    (time.time() if data.get("seen") else 0, bid))
            _sync_playnow_export()
            return _json(start_response, "200 OK", {"ok": True})
        entry = get_entry(rid)
        if entry is not None:
            with _db() as conn:
                conn.execute(
                    "UPDATE entries SET seen_at = ? WHERE id = ?",
                    (time.time() if data.get("seen") else 0,
                     entry["id"]))
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/mark" and method == "POST":
        data = _read_json(environ)
        rid = data.get("id")
        if _is_zv_id(rid):
            try:
                mark = int(data.get("mark"))
            except Exception:
                mark = -1
            if mark not in (0, 1, 2):
                return _json(start_response, "400 Bad Request",
                             {"ok": False, "message": "标记值无效。"})
            zid = rid[3:]
            _zip_ensure(zid, (data.get("title") or "")[:200])
            now = time.time()
            with _db() as conn:
                if mark == 2:
                    conn.execute(
                        "UPDATE zip_state SET mark = 2, mark_at = ?, "
                        "seen_at = CASE WHEN seen_at IS NULL OR "
                        "seen_at = 0 THEN ? ELSE seen_at END "
                        "WHERE zid = ?",
                        (now, now, zid))
                else:
                    conn.execute(
                        "UPDATE zip_state SET mark = ?, mark_at = ? "
                        "WHERE zid = ?",
                        (mark, now if mark else 0, zid))
            if _rec is not None:
                _rec.record_event(
                    DATA_DIR, zid,
                    {0: "unmark", 1: "like", 2: "dislike"}[mark],
                    (data.get("sess") or "")[:64])
            if mark == 1:
                threading.Thread(target=_fav_build, daemon=True).start()
            return _json(start_response, "200 OK",
                         {"ok": True, "mark": mark})
        if _is_pn_id(rid):
            try:
                mark = int(data.get("mark"))
            except Exception:
                mark = -1
            if mark not in (0, 1, 2):
                return _json(start_response, "400 Bad Request",
                             {"ok": False, "message": "标记值无效。"})
            bid = rid[3:]
            _playnow_ensure(bid, (data.get("title") or "")[:200])
            now = time.time()
            with _db() as conn:
                if mark == 2:
                    conn.execute(
                        "UPDATE playnow_state SET mark = 2, mark_at = ?, "
                        "seen_at = CASE WHEN seen_at IS NULL OR "
                        "seen_at = 0 THEN ? ELSE seen_at END "
                        "WHERE bid = ?",
                        (now, now, bid))
                else:
                    conn.execute(
                        "UPDATE playnow_state SET mark = ?, mark_at = ? "
                        "WHERE bid = ?",
                        (mark, now if mark else 0, bid))
            _sync_playnow_export()
            return _json(start_response, "200 OK",
                         {"ok": True, "mark": mark})
        entry = get_entry(rid)
        if entry is None:
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "视频不存在。"})
        try:
            mark = int(data.get("mark"))
        except Exception:
            mark = -1
        if mark not in (0, 1, 2):
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "标记值无效。"})
        now = time.time()
        with _db() as conn:
            if mark == 2:
                conn.execute(
                    "UPDATE entries SET mark = 2, mark_at = ?, "
                    "seen_at = CASE WHEN seen_at IS NULL OR "
                    "seen_at = 0 THEN ? ELSE seen_at END, "
                    "updated_at = ? WHERE id = ?",
                    (now, now, now, entry["id"]))
            else:
                conn.execute(
                    "UPDATE entries SET mark = ?, mark_at = ?, "
                    "updated_at = ? WHERE id = ?",
                    (mark, now if mark else 0, now, entry["id"]))
        _sync_mark_files()
        return _json(start_response, "200 OK",
                     {"ok": True, "mark": mark})

    if path == "/api/progress" and method == "POST":
        data = _read_json(environ)
        rid = data.get("id")
        if _is_zv_id(rid):
            zid = rid[3:]
            _zip_ensure(zid, (data.get("title") or "")[:200])
            with _db() as conn:
                conn.execute(
                    "UPDATE zip_state SET play_pos = ? WHERE zid = ?",
                    (float(data.get("pos") or 0), zid))
            return _json(start_response, "200 OK", {"ok": True})
        if _is_pn_id(rid):
            bid = rid[3:]
            _playnow_ensure(bid, (data.get("title") or "")[:200])
            with _db() as conn:
                conn.execute(
                    "UPDATE playnow_state SET play_pos = ? WHERE bid = ?",
                    (float(data.get("pos") or 0), bid))
            _sync_playnow_export()
            return _json(start_response, "200 OK", {"ok": True})
        entry = get_entry(rid)
        if entry is not None:
            with _db() as conn:
                conn.execute("UPDATE entries SET play_pos = ? WHERE id = ?",
                             (float(data.get("pos") or 0), entry["id"]))
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/meta" and method == "POST":
        data = _read_json(environ)
        entry = get_entry(data.get("id"))
        if entry is None:
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "视频不存在。"})
        with _db() as conn:
            title = (data.get("title") or entry["title"])[:200]
            title = _unique_title(conn, entry["folder"], title,
                                  exclude_id=entry["id"])
            conn.execute(
                "UPDATE entries SET title = ?, tags = ?, source = ?, "
                "updated_at = ? WHERE id = ?",
                (title, (data.get("tags") or "")[:200],
                 (data.get("source") or "")[:120],
                 time.time(), entry["id"]))
        if entry["f_kind"] == "music" and (
                "artist" in data or "album" in data):
            with _db() as conn:
                conn.execute(
                    "UPDATE files SET artist = ?, album = ?, "
                    "updated_at = ? WHERE hash = ?",
                    ((data.get("artist") or "")[:200],
                     (data.get("album") or "")[:200],
                     time.time(), entry["hash"]))
        _sync_mark_files()
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/entries/delete" and method == "POST":
        data = _read_json(environ)
        entry = get_entry(data.get("id"))
        if entry is None:
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "视频不存在。"})
        delete_entry(entry["id"])
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/notes" and method == "POST":
        data = _read_json(environ)
        f = _note_clean_fields(data)
        if not f["title"]:
            return _json(start_response, "400 Bad Request",
                         {"ok": False,
                          "message": "书名不能为空。"})
        now = time.time()
        with _db() as conn:
            cur = conn.execute(
                "INSERT INTO novel_notes(title, author, "
                "status, note, dislike_reason, like_tags, "
                "like_text, link, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (f["title"], f["author"], f["status"],
                 f["note"], f["dislike_reason"], f["like_tags"],
                 f["like_text"], f["link"], now, now))
            nid = cur.lastrowid
        return _json(start_response, "200 OK",
                     {"ok": True, "id": nid})

    if path == "/api/notes/get" and method == "GET":
        row = _note_get(params.get("id"))
        if row is None:
            return _json(start_response, "404 Not Found",
                         {"ok": False,
                          "message": "笔记不存在。"})
        return _json(start_response, "200 OK",
                     {"ok": True, "note": _note_public(row)})

    if path == "/api/notes/update" and method == "POST":
        data = _read_json(environ)
        row = _note_get(data.get("id"))
        if row is None:
            return _json(start_response, "404 Not Found",
                         {"ok": False,
                          "message": "笔记不存在。"})
        f = _note_clean_fields(data)
        if not f["title"]:
            return _json(start_response, "400 Bad Request",
                         {"ok": False,
                          "message": "书名不能为空。"})
        with _db() as conn:
            conn.execute(
                "UPDATE novel_notes SET title = ?, "
                "author = ?, status = ?, note = ?, "
                "dislike_reason = ?, like_tags = ?, "
                "like_text = ?, link = ?, updated_at = ? "
                "WHERE id = ?",
                (f["title"], f["author"], f["status"],
                 f["note"], f["dislike_reason"], f["like_tags"],
                 f["like_text"], f["link"], time.time(),
                 row["id"]))
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/notes/verdict" and method == "POST":
        data = _read_json(environ)
        row = _note_get(data.get("id"))
        if row is None:
            return _json(start_response, "404 Not Found",
                         {"ok": False,
                          "message": "笔记不存在。"})
        verdict = (data.get("verdict") or "").strip()
        if verdict not in ("reading", "candidate", "dropped"):
            return _json(start_response, "400 Bad Request",
                         {"ok": False,
                          "message": "裁决无效。"})
        with _db() as conn:
            conn.execute(
                "UPDATE novel_notes SET status = ?, "
                "updated_at = ? WHERE id = ?",
                (verdict, time.time(), row["id"]))
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/notes/delete" and method == "POST":
        data = _read_json(environ)
        row = _note_get(data.get("id"))
        if row is None:
            return _json(start_response, "404 Not Found",
                         {"ok": False,
                          "message": "笔记不存在。"})
        with _db() as conn:
            conn.execute(
                "DELETE FROM novel_notes WHERE id = ?",
                (row["id"],))
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/notes/random" and method == "GET":
        with _db() as conn:
            row = conn.execute(
                "SELECT * FROM novel_notes WHERE status IN "
                "('unrated', 'candidate') ORDER BY RANDOM() "
                "LIMIT 1").fetchone()
        return _json(start_response, "200 OK",
                     {"ok": True,
                      "note": (_note_public(row)
                               if row else None)})



    if path == "/api/notes/mark" and method == "POST":
        data = _read_json(environ)
        status = (data.get("status") or "").strip()
        title = (data.get("title") or "").strip()[:200]
        link = (data.get("link") or "").strip()[:1000]
        if status not in ("candidate", "dropped"):
            return _json(start_response, "400 Bad Request",
                         {"ok": False,
                          "message": "状态无效。"})
        if not title:
            return _json(start_response, "400 Bad Request",
                         {"ok": False,
                          "message": "书名不能为空。"})
        if not link:
            return _json(start_response, "400 Bad Request",
                         {"ok": False,
                          "message": "链接不能为空。"})
        now = time.time()
        row = _note_by_link(link)
        if row is not None:
            with _db() as conn:
                conn.execute(
                    "UPDATE novel_notes SET status = ?, "
                    "updated_at = ? WHERE id = ?",
                    (status, now, row["id"]))
            return _json(start_response, "200 OK",
                         {"ok": True, "id": row["id"],
                          "status": status,
                          "status_label":
                              _NOTE_STATUS_LABEL[status],
                          "existed": True})
        with _db() as conn:
            cur = conn.execute(
                "INSERT INTO novel_notes(title, author, "
                "status, note, dislike_reason, like_tags, "
                "like_text, link, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (title, "", status, "", "", "[]", "",
                 link, now, now))
            nid = cur.lastrowid
        return _json(start_response, "200 OK",
                     {"ok": True, "id": nid, "status": status,
                      "status_label": _NOTE_STATUS_LABEL[status],
                      "existed": False})

    if path == "/api/notes/markstate" and method == "GET":
        try:
            eid = int(params.get("entry_id") or 0)
        except Exception:
            eid = 0
        found = None
        if eid:
            with _db() as conn:
                for r in conn.execute(
                        "SELECT * FROM novel_notes "
                        "WHERE link != '' ORDER BY id").fetchall():
                    if _note_read_id(r["link"]) == eid:
                        found = r
                        break
        return _json(start_response, "200 OK",
                     {"ok": True,
                      "status": (found["status"]
                                 if found is not None else ""),
                      "id": (found["id"]
                             if found is not None else 0)})

    if path == "/api/notes/booksearch" and method == "GET":
        q = (params.get("q") or "").strip()
        books = []
        if q:
            like = "%" + q + "%"
            with _db() as conn:
                rows = conn.execute(
                    "SELECT e.id AS e_id, e.title AS e_title, "
                    "m.char_count AS chars, m.chapters AS chaps "
                    "FROM entries e "
                    "JOIN files f ON f.hash = e.hash "
                    "LEFT JOIN novel_meta m ON m.hash = e.hash "
                    "WHERE f.kind = 'novel' AND "
                    "(e.title LIKE ? OR e.tags LIKE ?) "
                    "ORDER BY e.id DESC LIMIT 20",
                    (like, like)).fetchall()
            bmarks = _note_mark_map([r["e_id"] for r in rows])
            for r in rows:
                try:
                    nch = len(json.loads(r["chaps"] or "[]"))
                except Exception:
                    nch = 0
                bst = bmarks.get(r["e_id"], "")
                books.append({
                    "entry_id": r["e_id"], "title": r["e_title"],
                    "chars": _fmt_wchars(r["chars"] or 0),
                    "chapters": nch, "status": bst,
                    "status_label":
                        _NOTE_STATUS_LABEL.get(bst, "")})
        return _json(start_response, "200 OK",
                     {"ok": True, "books": books})

    if path == "/api/notes/note" and method == "POST":
        data = _read_json(environ)
        row = _note_get(data.get("id"))
        if row is None:
            return _json(start_response, "404 Not Found",
                         {"ok": False,
                          "message": "笔记不存在。"})
        note = (data.get("note") or "").strip()[:4000]
        with _db() as conn:
            conn.execute(
                "UPDATE novel_notes SET note = ?, "
                "updated_at = ? WHERE id = ?",
                (note, time.time(), row["id"]))
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/upload-script" and method == "GET":
        try:
            with open(os.path.join(
                    os.path.dirname(os.path.abspath(__file__)),
                    "upload_script.py"), "rb") as fh:
                body = fh.read()
        except OSError:
            return _json(start_response, "404 Not Found", {"ok": False})
        start_response("200 OK", [
            ("Content-Type", "text/x-python; charset=utf-8"),
            ("Content-Disposition",
             'attachment; filename="vidlib_upload.py"'),
            ("Content-Length", str(len(body)))])
        return [body]

    if path == "/api/uploads/check" and method == "POST":
        data = _read_json(environ)
        if isinstance(data, dict) and isinstance(
                data.get("names"), list):
            return _json(start_response, "200 OK",
                         {"ok": True, "results": [
                             _upload_name_check_one(
                                 it, _safe_lib(
                                     data.get("library_id")))
                             for it in data["names"][:1000]]})
        if isinstance(data, dict) and isinstance(
                data.get("items"), list):
            return _json(start_response, "200 OK",
                         {"ok": True, "results": [
                             _upload_check_one(it)
                             for it in data["items"][:1000]]})
        digest = ""
        if isinstance(data, dict):
            digest = (data.get("digest") or "").strip().lower()
        one = _upload_check_one({"hash": digest})
        return _json(start_response, "200 OK",
                     {"ok": True, "exists": one["exists"]})

    if path == "/api/upload/check" and method == "POST":
        data = _read_json(environ)
        if isinstance(data, dict) and isinstance(
                data.get("names"), list):
            return _json(start_response, "200 OK",
                         {"ok": True, "results": [
                             _upload_name_check_one(
                                 it, _safe_lib(
                                     data.get("library_id")))
                             for it in data["names"][:1000]]})
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = (data.get("items") or data.get("digests")
                     or [])
        else:
            items = []
        if not isinstance(items, list):
            items = []
        return _json(start_response, "200 OK",
                     {"ok": True, "results": [
                         _upload_check_one(it)
                         for it in items[:1000]]})

    if path == "/api/uploads/register" and method == "POST":
        data = _read_json(environ)
        digest = (data.get("digest") or "").strip().lower()
        if re.fullmatch(r"[a-f0-9]{64}", digest) is None:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "digest 无效。"})
        tags = _merge_chute(data.get("tags") or "",
                            data.get("relpath") or "")
        entry_id = register_dup(digest, data.get("name") or "",
                                tags, data.get("source") or "",
                                _safe_lib(data.get("library_id")))
        if entry_id is None:
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "文件不存在。"})
        return _json(start_response, "200 OK",
                     {"ok": True, "entry_id": entry_id,
                      "duplicate": True})

    if path == "/api/uploads/init" and method == "POST":
        data = _read_json(environ)
        try:
            uid = upload_init(data.get("name") or "", data.get("size") or 0,
                              data.get("title") or "", data.get("tags") or "",
                              data.get("source") or "",
                              data.get("relpath") or "",
                              _safe_lib(data.get("library_id")))
        except ValueError as exc:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": str(exc)})
        return _json(start_response, "200 OK", {"ok": True, "uid": uid})

    m = re.fullmatch(r"/api/uploads/([a-f0-9]{20})/chunk", path)
    if m and method == "PUT":
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except Exception:
            length = 0
        data = environ["wsgi.input"].read(length) if length > 0 else b""
        try:
            upload_chunk(m.group(1), int(params.get("offset") or 0), data)
        except ValueError as exc:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": str(exc)})
        return _json(start_response, "200 OK", {"ok": True})

    m = re.fullmatch(r"/api/uploads/([a-f0-9]{20})/complete", path)
    if m and method == "POST":
        try:
            result = upload_complete(m.group(1))
        except ValueError as exc:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": str(exc)})
        return _json(start_response, "200 OK", {"ok": True, **result})

    if path == "/api/batch-export" and method == "POST":
        data = _read_json(environ)
        ids = data.get("ids") or []
        lines = ["# 资源库批量下载列表（aria2 -i 使用；链接为限时签名链接，过期请重新导出）"]
        for eid in ids[:100]:
            entry = get_entry(eid)
            if entry is None:
                continue
            safe = re.sub(r'[\\/:*?"<>|\r\n]+', "_",
                          entry["title"] or entry["hash"])
            if entry["f_status"] != "archived":
                lines.append("# 跳过（未归档）：%s" % entry["title"])
                continue
            try:
                url = resolve_play_url(get_file(entry["hash"]))
            except Exception as exc:
                lines.append("# 取链接失败：%s（%s）"
                             % (entry["title"], str(exc)[:80]))
                continue
            lines.append(url)
            lines.append("  out=%s.%s" % (safe, entry["f_ext"] or "mp4"))
        body = ("\n".join(lines) + "\n").encode("utf-8")
        start_response("200 OK", [
            ("Content-Type", "text/plain; charset=utf-8"),
            ("Content-Disposition", 'attachment; filename="download-list.txt"'),
            ("Content-Length", str(len(body)))])
        return [body]

    if path == "/api/admin/connect" and method == "POST":
        data = _read_json(environ)
        creds = _load_creds()
        token = (data.get("refresh_token") or "").strip()
        if token:
            creds["google_refresh_token"] = token
        client_id = (data.get("client_id") or "").strip()
        if client_id:
            creds["google_client_id"] = client_id
        client_secret = (data.get("client_secret") or "").strip()
        if client_secret:
            creds["google_client_secret"] = client_secret
        creds["google_root_folder_id"] = (
            data.get("root_folder_id") or "").strip()
        _save_creds(creds)
        token = creds.get("google_refresh_token") or ""
        if not token:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "还没有导入 refresh token。"})
        try:
            action = ALIST.ensure_drive_storage(
                token, creds.get("google_root_folder_id") or "",
                creds.get("google_client_id") or "",
                creds.get("google_client_secret") or "")
            st = None
            for _ in range(6):
                st = ALIST.drive_storage()
                if st and st.get("status") == "work":
                    break
                time.sleep(1.5)
            status = (st or {}).get("status") or "unknown"
            return _json(start_response, "200 OK",
                         {"ok": status == "work",
                          "message": "存储%s，状态：%s" % (action, status)})
        except Exception as exc:
            return _json(start_response, "502 Bad Gateway",
                         {"ok": False, "message": str(exc)[:300]})

    if path == "/api/admin/dav-password" and method == "POST":
        data = _read_json(environ)
        password = data.get("password") or ""
        if len(password) < 8:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "密码至少 8 位。"})
        dav_password_set(password)
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/admin/subsonic" and method == "POST":
        data = _read_json(environ)
        ss_user = (data.get("user") or "").strip()
        ss_pass = data.get("password") or ""
        if ss_pass and len(ss_pass) < 8:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message": "密码至少 8 位。"})
        creds = _load_creds()
        if ss_user:
            creds["subsonic_user"] = ss_user[:64]
        if ss_pass:
            creds["subsonic_pass"] = ss_pass
        _save_creds(creds)
        return _json(start_response, "200 OK",
                     {"ok": True,
                      "configured": bool(creds.get("subsonic_user")
                                         and creds.get("subsonic_pass"))})

    if path == "/api/admin/ext-token" and method == "POST":
        creds = _load_creds()
        creds["ext_token"] = secrets.token_urlsafe(24)
        _save_creds(creds)
        return _json(start_response, "200 OK",
                     {"ok": True, "url": _ext_import_url()})

    if path == "/api/admin/upload-token" and method == "POST":
        creds = _load_creds()
        creds["upload_token"] = secrets.token_urlsafe(24)
        _save_creds(creds)
        return _json(start_response, "200 OK",
                     {"ok": True, "token": _upload_token()})

    if path == "/api/admin/novel/title-len" and method == "POST":
        data = _read_json(environ)
        try:
            entry = get_entry(int(data.get("entry_id") or 0))
        except Exception:
            entry = None
        if entry is None or entry["f_kind"] != "novel":
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "小说不存在。"})
        try:
            n = int(data.get("title_len") or 0)
        except Exception:
            n = 0
        n = max(0, min(30, n))
        with _db() as conn:
            conn.execute(
                "UPDATE novel_meta SET title_len = ? WHERE hash = ?",
                (n, entry["hash"]))
        old = _novel_meta(entry["hash"]) or {}
        try:
            text = _novel_text(get_file(entry["hash"]))
        except Exception:
            return _json(start_response, "503 Service Unavailable",
                         {"ok": False,
                          "message": "正文暂不可用（归档拉取失败）。"})
        meta = _store_novel_meta(entry["hash"], text,
                                 old.get("encoding") or "")
        return _json(start_response, "200 OK",
                     {"ok": True, "chapters": len(meta["chapters"]),
                      "title_len": n})

    if path == "/api/admin/novel/ai-config" and method == "POST":
        data = _read_json(environ)
        key_in = (data.get("openrouter_key") or "").strip()
        if key_in:
            creds = _load_creds()
            creds["openrouter_key"] = key_in
            _save_creds(creds)
        kv_set("ai_title_model",
               (data.get("model") or "").strip()
               or _AI_DEFAULT_MODEL)
        kv_set("ai_title_enabled",
               "1" if data.get("enabled") else "0")
        if data.get("batch") is not None:
            try:
                bv = int(data.get("batch"))
            except Exception:
                bv = 0
            kv_set("ai_title_batch",
                   str(min(50, bv)) if bv > 0 else "")
        key, model, enabled = _ai_title_config()
        return _json(start_response, "200 OK",
                     {"ok": True, "configured": bool(key),
                      "model": model, "enabled": enabled,
                      "batch": _ai_batch_size()})

    if path == "/api/admin/novel/ai-test" and method == "POST":
        data = _read_json(environ)
        try:
            entry = get_entry(int(data.get("entry_id") or 0))
        except Exception:
            entry = None
        if entry is None or entry["f_kind"] != "novel":
            return _json(start_response, "404 Not Found",
                         {"ok": False, "message": "小说不存在。"})
        key, model, _enabled = _ai_title_config()
        if not key:
            return _json(start_response, "400 Bad Request",
                         {"ok": False, "message":
                          "OpenRouter API key 未配置：请先在管理页"
                          "「小说切分」面板填入 key 再试跑。"})
        meta = _novel_meta(entry["hash"]) or {}
        try:
            text = _novel_text(get_file(entry["hash"]))
        except Exception:
            return _json(start_response, "503 Service Unavailable",
                         {"ok": False,
                          "message": "正文暂不可用（归档拉取失败）。"})
        _chs, stats, debug = _split_chapters_full(
            text, meta.get("title_len") or 0,
            ai_cfg={"key": key, "model": model,
                    "batch": _ai_batch_size()},
            ai_all_glued=True)
        cur = {}
        for c in meta.get("chapters") or []:
            cur[c.get("o")] = c.get("t")
        items = [{"num": d["num"], "offset": d["o"],
                  "window": d["window"], "ai_len": d["ai_len"],
                  "ai_raw": d["ai_raw"], "ai_title": d["ai_title"],
                  "current_title": cur.get(d["o"])} for d in debug]
        return _json(start_response, "200 OK",
                     {"ok": True, "model": model,
                      "candidates": len(items), "items": items,
                      "fallback": stats.get("fallback")})

    if path == "/api/admin/backup" and method == "POST":
        kv_set("last_backup_at", "0")
        _maybe_backup_db()
        if kv_get("last_backup_error"):
            err = kv_get("last_backup_error")
            kv_set("last_backup_error", "")
            return _json(start_response, "502 Bad Gateway",
                         {"ok": False, "message": err})
        return _json(start_response, "200 OK", {"ok": True})

    if path == "/api/admin/retry" and method == "POST":
        data = _read_json(environ)
        file_row = get_file(data.get("hash") or "")
        if file_row is not None:
            with _db() as conn:
                conn.execute(
                    "UPDATE files SET status = 'local', retries = 0, "
                    "error = '' WHERE hash = ?", (file_row["hash"],))
            _ensure_worker()
        return _json(start_response, "200 OK", {"ok": True})

    start_response("404 Not Found", [("Content-Type", "text/plain")])
    return [b"not found"]


app = application
