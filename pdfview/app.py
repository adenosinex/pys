# -*- coding: utf-8 -*-
"""pdfview - PDF 在线浏览：上传 PDF、在线看（Mozilla PDF.js 开源界面）、文件管理。
Flask + 独立 SQLite（项目数据目录 pdfview.db）+ PDF.js 前端。结构对标 transfer/subs。
无项目内验证（面板 /web 门鉴权）；loopback 直连受信。

Routes:
  GET  /                    主页（文件列表 + 上传 + 阅读器）
  GET  /api/session         {authenticated: true}
  GET  /api/files           {files: [{id, filename, size, upload_time}]}
  POST /api/upload          multipart PDF（字段 file），存 files/<uuid>.pdf，记 SQLite
  POST /api/delete          {id}
  POST /api/rename          {id, name}
  GET  /api/file/<id>       以 Range 支持提供 PDF（供 PDF.js 取）
  GET  /pdfjs/<path>        PDF.js 静态资源；viewer.html / viewer.mjs 带 token 改写
"""
import gzip
import html as _html
import io
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime

from flask import Flask, Response, abort, jsonify, request, send_file
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)
# 面板 /web/ 代理发 X-Forwarded-Prefix: /web/<slug>，认它以便 url_for 正确
app.wsgi_app = ProxyFix(app.wsgi_app, x_prefix=1)
# 不用 Flask 会话（无登录态需求），避免与面板 session cookie 冲突
app.config["SESSION_COOKIE_NAME"] = "pdfview_session"
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024

BASE = os.path.dirname(os.path.abspath(__file__))


def _data_dir():
    env = os.environ.get("DATA_DIR")
    if env:
        return env
    link = os.path.join(BASE, "data")
    if os.path.isdir(link):
        return link
    return os.path.join(BASE, ".runtime")


DATA_DIR = _data_dir()
FILES_DIR = os.environ.get("PDF_FILES_DIR", "/srv/apphub/data/projects/vidlib/pdf/files")
DB_PATH = os.path.join(DATA_DIR, "pdfview.db")
PDFJS_DIR = os.path.join(BASE, "static", "pdfjs")
INDEX_PATH = os.path.join(BASE, "templates", "index.html")
os.makedirs(FILES_DIR, exist_ok=True)

_db_lock = threading.Lock()


def _db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    return conn


def _init_db():
    with _db_lock:
        conn = _db()
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS pdfs ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "filename TEXT NOT NULL,"
                "stored_name TEXT NOT NULL UNIQUE,"
                "size INTEGER NOT NULL DEFAULT 0,"
                "upload_time TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_pdfs_filename ON pdfs(filename)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS reading_progress ("
                "pdf_id INTEGER PRIMARY KEY,"
                "page INTEGER NOT NULL DEFAULT 1,"
                "total_pages INTEGER NOT NULL DEFAULT 0,"
                "updated_at TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS annotations ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "pdf_id INTEGER NOT NULL,"
                "page INTEGER NOT NULL,"
                "text TEXT NOT NULL DEFAULT '',"
                "rects TEXT NOT NULL DEFAULT '[]',"
                "color TEXT NOT NULL DEFAULT 'yellow',"
                "note TEXT NOT NULL DEFAULT '',"
                "created_at TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ann_pdf ON annotations(pdf_id)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS pdf_toc ("
                "pdf_id INTEGER PRIMARY KEY,"
                "toc_json TEXT NOT NULL DEFAULT '[]',"
                "updated_at TEXT NOT NULL)"
            )
            cols=[r[1] for r in conn.execute("PRAGMA table_info(pdfs)")]
            if "category" not in cols:
                conn.execute("ALTER TABLE pdfs ADD COLUMN category TEXT NOT NULL DEFAULT ''")
            if "word_count" not in cols:
                conn.execute("ALTER TABLE pdfs ADD COLUMN word_count INTEGER NOT NULL DEFAULT 0")
            if "lang" not in cols:
                conn.execute("ALTER TABLE pdfs ADD COLUMN lang TEXT NOT NULL DEFAULT ''")
            if "pages" not in cols:
                conn.execute("ALTER TABLE pdfs ADD COLUMN pages INTEGER NOT NULL DEFAULT 0")
            conn.commit()
        finally:
            conn.close()


_init_db()


def _token():
    return (request.args.get("token") or "").strip()


def _token_qs():
    tok = _token()
    if not tok:
        return ""
    import urllib.parse
    return "?token=" + urllib.parse.quote(tok, safe="")


def _unique_filename(name):
    """同名文件自动加 (1)(2)... 后缀，绝不覆盖。"""
    if not _name_taken(name):
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    else:
        ext = "." + ext
    n = 1
    while True:
        cand = "%s (%d)%s" % (stem, n, ext)
        if not _name_taken(cand):
            return cand
        n += 1


def _name_taken(name):
    conn = _db()
    try:
        row = conn.execute(
            "SELECT 1 FROM pdfs WHERE filename = ? LIMIT 1", (name,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def _is_pdf(stream):
    """只认 PDF：前 5 字节是 %PDF-。"""
    head = stream.read(5)
    try:
        stream.seek(0)
    except Exception:
        pass
    return head == b"%PDF-"

# ---------------------------------------------------------------- metadata (pre-extracted, never on read)
COVERS_DIR = os.path.join(DATA_DIR, "covers")
_TRAD = set("國這裡們為與時後來個說對開關門問間頭實當還進過遠運邊達選連還麼點開關書長門問間題體國裡麼這們來時後說對開關")
_CLASSICAL = set("之乎者也矣焉哉曰夫蓋故乃則其於而以")
_MODERN = set("的了是我在有和人這中大為上個國我以要他時來用們生到作地於出就分對成會可主發年動同工也能下過子說產種面而方後多定行學法所民得經十三之進著等部度家電力裡如水化高自二理起小物現實加量都兩體制機當使點從業本去把性好應開它合還因由其些然前外天政四日那社義事平形相全表間樣與關各重新線內數正心反你明看原又麼利比或但質氣第向道命此變條只沒結解問意建月公無系軍很情者最立代想已通並提直題黨程展五果料象員革位入常文總次品式活設及管特件長求老基資邊流路級少圖山統接知較長將組見計別她手角期根論運農指幾九區強放決西被幹做必戰先回則任取據處隊南給色光門即保治北造百規熱領七海口東導器壓志世金增爭濟階油思術極交受聯什認六共權收證改清己美再採轉更單風切打白教速花帶安場身車例真務具萬每目至達走積示議聲報鬥完類八離華名確才科張信馬節話米整空元況今集溫傳土許步群廣石記需段研界拉林律叫且究觀越織裝影算低持音眾書布復容兒須際商非驗連斷深難近礦千周委素技備半辦青省列習響約支般史感勞便團往酸歷市克何除消構府稱太准精值號率族維劃選標寫存候毛親快效斯院查江型眼王按格養易置派層片始卻專狀育廠京識適屬圓包火住調滿縣局照參紅細引聽該鐵價嚴")
def _detect_lang(text, filename):
    if "英文" in filename: return "英文"
    if "繁体" in filename or "繁體" in filename: return "繁体"
    if "古文" in filename or "读通鉴论" in filename or "讀通鑒論" in filename: return "古文"
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z]+", text))
    if latin > 100 and latin > cjk:
        return "英文"
    if cjk:
        trad = sum(1 for ch in text if ch in _TRAD)
        classical = sum(1 for ch in text if ch in _CLASSICAL)
        modern = sum(1 for ch in text if ch in "的了是我在有和人這中大為上個")
        if classical / cjk > 0.045 and modern / cjk < 0.03:
            return "古文"
        if trad / cjk > 0.02:
            return "繁体"
    return "中文"

def _flatten_outline(reader, items, depth=0, out=None):
    if out is None: out = []
    for it in items or []:
        if isinstance(it, list):
            _flatten_outline(reader, it, depth + 1, out)
        else:
            try:
                title = str(getattr(it, "title", "") or "").strip()
                page = reader.get_destination_page_number(it) + 1
                if title and page >= 1:
                    out.append({"title": title[:120], "page": page, "depth": 1 if depth else 0})
            except Exception:
                pass
        if len(out) >= 300: break
    return out

def _make_cover(fid, filename, lang, pages):
    try:
        os.makedirs(COVERS_DIR, exist_ok=True)
        title = re.sub(r"\.pdf$", "", filename, flags=re.I)
        lines = [title[i:i+9] for i in range(0, min(len(title), 36), 9)]
        tspans = "".join('<tspan x="24" dy="%s">%s</tspan>' % (0 if i == 0 else 34, _html.escape(t)) for i, t in enumerate(lines))
        svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="240" height="336">'
               '<rect width="240" height="336" fill="#f3efe4"/><rect x="10" y="10" width="220" height="316" fill="none" stroke="#0f766e" stroke-width="2"/>'
               '<text x="24" y="64" font-size="25" font-weight="700" fill="#26221c" font-family="system-ui,sans-serif">' + tspans + '</text>'
               '<text x="24" y="292" font-size="15" fill="#0f766e" font-family="system-ui,sans-serif">' + _html.escape(lang or "") + '</text>'
               '<text x="24" y="314" font-size="13" fill="#8a7f68" font-family="system-ui,sans-serif">' + (str(pages) + " 页" if pages else "") + '</text></svg>')
        with open(os.path.join(COVERS_DIR, "%d.svg" % fid), "w", encoding="utf-8") as f:
            f.write(svg)
    except Exception:
        pass

def _extract_meta(fid, filename, stored_name):
    """Extract pages/word_count/lang/toc/cover once; stored in DB."""
    path = os.path.join(FILES_DIR, stored_name)
    try:
        from pypdf import PdfReader
        reader = PdfReader(path)
        pages = len(reader.pages)
        texts = []
        for pg in reader.pages:
            try: texts.append(pg.extract_text() or "")
            except Exception: texts.append("")
        text = "\n".join(texts)
        lang = _detect_lang(text, filename)
        if lang == "英文":
            toks = re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?", text)
            wc = len(toks)
            if toks and sum(1 for t in toks if len(t) == 1) / len(toks) > 0.3:
                # broken text layer splits letters; estimate by letters/avg word length
                wc = round(sum(len(t) for t in toks) / 4.7)
        else:
            wc = len(re.findall(r"[\u4e00-\u9fff]", text))
        toc = _flatten_outline(reader, reader.outline)
    except Exception:
        return None
    with _db_lock:
        conn = _db()
        try:
            conn.execute("UPDATE pdfs SET word_count=?, lang=?, pages=? WHERE id=?", (wc, lang, pages, fid))
            if toc and not conn.execute("SELECT 1 FROM pdf_toc WHERE pdf_id=?", (fid,)).fetchone():
                conn.execute("INSERT INTO pdf_toc(pdf_id, toc_json, updated_at) VALUES(?,?,?)",
                             (fid, json.dumps(toc, ensure_ascii=False), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            conn.commit()
        finally:
            conn.close()
    _make_cover(fid, filename, lang, pages)
    _invalidate_files()
    return {"word_count": wc, "lang": lang, "pages": pages}

def _backfill_meta():
    try:
        conn = _db()
        try:
            rows = conn.execute("SELECT id, filename, stored_name, word_count, lang, pages FROM pdfs ORDER BY id").fetchall()
        finally:
            conn.close()
        for r in rows:
            if not r["word_count"] or not r["lang"] or not r["pages"] or (r["pages"] and r["word_count"] > r["pages"] * 1500):
                _extract_meta(r["id"], r["filename"], r["stored_name"])
            elif not os.path.isfile(os.path.join(COVERS_DIR, "%d.svg" % r["id"])):
                _make_cover(r["id"], r["filename"], r["lang"], r["pages"])
    except Exception:
        pass

_files_cache = None
def _invalidate_files():
    global _files_cache
    _files_cache = None

def _files_payload():
    global _files_cache
    if _files_cache is not None and time.time() - _files_cache[0] < 5:
        return _files_cache[1]
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT p.id, p.filename, p.size, p.upload_time, p.category, p.word_count, p.lang, "
            "CASE WHEN p.pages>0 THEN p.pages ELSE COALESCE(r.total_pages,0) END AS total_pages, "
            "COALESCE(r.page, 0) AS read_page, COALESCE(r.updated_at, '') AS last_read_at, "
            "(SELECT COUNT(*) FROM annotations a WHERE a.pdf_id = p.id) AS ann_count "
            "FROM pdfs p LEFT JOIN reading_progress r ON r.pdf_id = p.id "
            "ORDER BY upload_time DESC, id DESC").fetchall()
    finally:
        conn.close()
    files = []
    for r in rows:
        d = dict(r)
        d["cover_url"] = "/api/cover/%d" % d["id"] if os.path.isfile(os.path.join(COVERS_DIR, "%d.svg" % d["id"])) else ""
        files.append(d)
    _files_cache = (time.time(), files)
    return files

threading.Thread(target=_backfill_meta, daemon=True).start()


# ---------------------------------------------------------------- page
_index_cache = {"mtime": 0, "html": ""}
@app.route("/")
def index():
    try:
        mtime = os.path.getmtime(INDEX_PATH)
        if _index_cache["mtime"] != mtime:
            with open(INDEX_PATH, encoding="utf-8") as f:
                _index_cache["html"] = f.read()
            _index_cache["mtime"] = mtime
        html = _index_cache["html"]
    except OSError:
        abort(500, "主页模板缺失")
    tok = _token()
    html = html.replace("__TOKEN_QS__", _token_qs())
    html = html.replace("__TOKEN_JSON__", json.dumps(tok))
    html = html.replace("__BASE_JSON__", json.dumps(request.script_root or ""))
    html = html.replace("__FILES_JSON__", json.dumps(_files_payload(), ensure_ascii=False).replace("</", "<\\/"))
    resp = Response(html, content_type="text/html; charset=utf-8")
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@app.route("/api/session")
def api_session():
    return jsonify({"ok": True, "setup_required": False,
                    "authenticated": True, "via": "panel", "username": None})


# ---------------------------------------------------------------- files
@app.route("/api/files")
def api_files():
    resp = jsonify({"ok": True, "files": _files_payload()})
    resp.headers["Cache-Control"] = "private, max-age=5"
    return resp


@app.route("/api/cover/<int:fid>")
def api_cover(fid):
    path = os.path.join(COVERS_DIR, "%d.svg" % fid)
    if not os.path.isfile(path):
        abort(404)
    resp = send_file(path, mimetype="image/svg+xml", conditional=True)
    resp.headers["Cache-Control"] = "private, max-age=604800"
    return resp


@app.route("/api/upload", methods=["POST"])
def api_upload():
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "没有收到文件"}), 400
    f = request.files["file"]
    name = (f.filename or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "文件名为空"}), 400
    # 只收 PDF
    if not name.lower().endswith(".pdf"):
        return jsonify({"ok": False, "error": "只支持 PDF 文件"}), 400
    if not _is_pdf(f.stream):
        return jsonify({"ok": False, "error": "文件不是有效的 PDF"}), 400
    # 去掉路径，只留文件名
    name = os.path.basename(name)
    stored = uuid.uuid4().hex + ".pdf"
    dest = os.path.join(FILES_DIR, stored)
    try:
        f.save(dest)
    except Exception as e:
        return jsonify({"ok": False, "error": "保存失败：%s" % e}), 500
    size = os.path.getsize(dest)
    uptime = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_lock:
        final_name = _unique_filename(name)
        conn = _db()
        try:
            cur = conn.execute(
                "INSERT INTO pdfs (filename, stored_name, size, upload_time, category) "
                "VALUES (?, ?, ?, ?, ?)",
                (final_name, stored, size, uptime, (request.form.get("category") or "").strip()[:50]),
            )
            conn.commit()
            fid = cur.lastrowid
        except Exception as e:
            conn.rollback()
            try:
                os.remove(dest)
            except OSError:
                pass
            return jsonify({"ok": False, "error": "入库失败：%s" % e}), 500
        finally:
            conn.close()
    meta = _extract_meta(fid, final_name, stored) or {}
    _invalidate_files()
    return jsonify({"ok": True, "id": fid, "filename": final_name,
                    "size": size, "upload_time": uptime, **meta})


@app.route("/api/delete", methods=["POST"])
def api_delete():
    data = request.get_json(silent=True) or {}
    try:
        fid = int(data.get("id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "id 无效"}), 400
    conn = _db()
    try:
        row = conn.execute(
            "SELECT stored_name FROM pdfs WHERE id = ?", (fid,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return jsonify({"ok": False, "error": "文件不存在"}), 404
    # 先删磁盘文件，再删记录
    try:
        os.remove(os.path.join(FILES_DIR, row["stored_name"]))
    except FileNotFoundError:
        pass
    except OSError as e:
        return jsonify({"ok": False, "error": "删除文件失败：%s" % e}), 500
    with _db_lock:
        conn = _db()
        try:
            conn.execute("DELETE FROM reading_progress WHERE pdf_id = ?", (fid,))
            conn.execute("DELETE FROM annotations WHERE pdf_id = ?", (fid,))
            conn.execute("DELETE FROM pdf_toc WHERE pdf_id = ?", (fid,))
            conn.execute("DELETE FROM pdfs WHERE id = ?", (fid,))
            conn.commit()
        finally:
            conn.close()
    try: os.remove(os.path.join(COVERS_DIR, "%d.svg" % fid))
    except OSError: pass
    _invalidate_files()
    return jsonify({"ok": True})


@app.route("/api/rename", methods=["POST"])
def api_rename():
    data = request.get_json(silent=True) or {}
    try:
        fid = int(data.get("id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "id 无效"}), 400
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "新文件名不能为空"}), 400
    if "/" in name or "\\" in name or name in (".", ".."):
        return jsonify({"ok": False, "error": "文件名不能含路径分隔符"}), 400
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    if _name_taken(name):
        return jsonify({"ok": False, "error": "已有同名文件"}), 400
    with _db_lock:
        conn = _db()
        try:
            cur = conn.execute(
                "UPDATE pdfs SET filename = ? WHERE id = ?", (name, fid)
            )
            conn.commit()
            if cur.rowcount == 0:
                return jsonify({"ok": False, "error": "文件不存在"}), 404
        finally:
            conn.close()
    _invalidate_files()
    return jsonify({"ok": True, "filename": name})


# ---------------------------------------------------------------- reader (WeRead-style)
@app.route("/reader/<int:fid>")
def reader_page(fid):
    conn = _db()
    try:
        row = conn.execute(
            "SELECT filename FROM pdfs WHERE id = ?", (fid,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        abort(404, "文件不存在")
    path = os.path.join(BASE, "templates", "reader.html")
    try:
        with open(path, encoding="utf-8") as f:
            html = f.read()
    except OSError:
        abort(500, "阅读器模板缺失")
    import json as _json
    html = html.replace("__TOKEN_QS__", _token_qs())
    html = html.replace("__TOKEN_JSON__", _json.dumps(_token()))
    html = html.replace("__BASE_JSON__", _json.dumps(request.script_root or ""))
    html = html.replace("__FILE_ID__", str(fid))
    html = html.replace("__FILE_NAME_JSON__", _json.dumps(row["filename"]))
    return Response(html, content_type="text/html; charset=utf-8")


@app.route("/api/progress", methods=["POST"])
def api_progress():
    data = request.get_json(silent=True) or {}
    try:
        fid = int(data.get("id"))
        page = int(data.get("page"))
        total = int(data.get("total_pages") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "参数无效"}), 400
    if page < 1:
        page = 1
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_lock:
        conn = _db()
        try:
            exists = conn.execute(
                "SELECT 1 FROM pdfs WHERE id = ?", (fid,)
            ).fetchone()
            if exists is None:
                return jsonify({"ok": False, "error": "文件不存在"}), 404
            conn.execute(
                "INSERT INTO reading_progress (pdf_id, page, total_pages, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(pdf_id) DO UPDATE SET page = excluded.page, "
                "total_pages = MAX(excluded.total_pages, reading_progress.total_pages), "
                "updated_at = excluded.updated_at",
                (fid, page, total, now),
            )
            conn.commit()
        finally:
            conn.close()
    _invalidate_files()
    return jsonify({"ok": True, "page": page, "total_pages": total})


@app.route("/api/progress/<int:fid>")
def api_progress_get(fid):
    conn = _db()
    try:
        row = conn.execute(
            "SELECT page, total_pages, updated_at FROM reading_progress "
            "WHERE pdf_id = ?", (fid,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return jsonify({"ok": True, "page": 1, "total_pages": 0, "updated_at": ""})
    return jsonify({"ok": True, "page": row["page"],
                    "total_pages": row["total_pages"],
                    "updated_at": row["updated_at"]})


@app.route("/api/annotations")
def api_annotations():
    try:
        fid = int(request.args.get("id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "id 无效"}), 400
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT id, pdf_id, page, text, rects, color, note, created_at "
            "FROM annotations WHERE pdf_id = ? ORDER BY page, id", (fid,)
        ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            import json as _json
            d["rects"] = _json.loads(d["rects"] or "[]")
        except Exception:
            d["rects"] = []
        out.append(d)
    return jsonify({"ok": True, "annotations": out})


@app.route("/api/annotations", methods=["POST"])
def api_annotations_add():
    data = request.get_json(silent=True) or {}
    try:
        fid = int(data.get("pdf_id"))
        page = int(data.get("page"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "参数无效"}), 400
    text = (data.get("text") or "")[:4000]
    rects = data.get("rects") or []
    if not isinstance(rects, list):
        return jsonify({"ok": False, "error": "rects 无效"}), 400
    color = (data.get("color") or "yellow")[:16]
    note = (data.get("note") or "")[:4000]
    import json as _json
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_lock:
        conn = _db()
        try:
            exists = conn.execute(
                "SELECT 1 FROM pdfs WHERE id = ?", (fid,)
            ).fetchone()
            if exists is None:
                return jsonify({"ok": False, "error": "文件不存在"}), 404
            cur = conn.execute(
                "INSERT INTO annotations (pdf_id, page, text, rects, color, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (fid, page, text, _json.dumps(rects), color, note, now),
            )
            conn.commit()
            aid = cur.lastrowid
        finally:
            conn.close()
    return jsonify({"ok": True, "id": aid})


@app.route("/api/annotations/update", methods=["POST"])
def api_annotations_update():
    data = request.get_json(silent=True) or {}
    try:
        aid = int(data.get("id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "id 无效"}), 400
    note = (data.get("note") or "")[:4000]
    color = (data.get("color") or "yellow")[:16]
    with _db_lock:
        conn = _db()
        try:
            cur = conn.execute(
                "UPDATE annotations SET note = ?, color = ? WHERE id = ?",
                (note, color, aid),
            )
            conn.commit()
            if cur.rowcount == 0:
                return jsonify({"ok": False, "error": "笔记不存在"}), 404
        finally:
            conn.close()
    return jsonify({"ok": True})


@app.route("/api/annotations/delete", methods=["POST"])
def api_annotations_delete():
    data = request.get_json(silent=True) or {}
    try:
        aid = int(data.get("id"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "id 无效"}), 400
    with _db_lock:
        conn = _db()
        try:
            conn.execute("DELETE FROM annotations WHERE id = ?", (aid,))
            conn.commit()
        finally:
            conn.close()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- serve PDF (Range)
@app.route("/api/file/<int:fid>")
def api_file(fid):
    conn = _db()
    try:
        row = conn.execute(
            "SELECT filename, stored_name FROM pdfs WHERE id = ?", (fid,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        abort(404, "文件不存在")
    path = os.path.join(FILES_DIR, row["stored_name"])
    if not os.path.isfile(path):
        abort(404, "文件不存在")
    # conditional=True：支持 Range（PDF.js 按需取页）与缓存校验
    resp = send_file(path, mimetype="application/pdf",
                     as_attachment=False, conditional=True,
                     download_name=row["filename"])
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Cache-Control"] = "private, max-age=2592000, immutable"
    return resp


@app.route("/api/toc", methods=["POST"])
def api_toc_save():
    data = request.get_json(silent=True) or {}
    fid = data.get("fid"); toc = data.get("toc")
    if not isinstance(fid, int) or not isinstance(toc, list):
        return jsonify({"ok": False, "error": "bad payload"}), 400
    clean = []
    for it in toc[:300]:
        if not isinstance(it, dict): continue
        title = str(it.get("title") or "").strip()[:120]
        page = it.get("page")
        if not title or not isinstance(page, int) or page < 1: continue
        clean.append({"title": title, "page": page, "depth": 1 if it.get("depth") else 0})
    conn = _db()
    try:
        conn.execute("INSERT INTO pdf_toc(pdf_id, toc_json, updated_at) VALUES(?,?,?) ON CONFLICT(pdf_id) DO UPDATE SET toc_json=excluded.toc_json, updated_at=excluded.updated_at",
                     (fid, json.dumps(clean, ensure_ascii=False), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "count": len(clean)})


@app.route("/api/download/<int:fid>")
def api_download(fid):
    conn = _db()
    try:
        row = conn.execute("SELECT filename, stored_name FROM pdfs WHERE id = ?", (fid,)).fetchone()
        toc_row = conn.execute("SELECT toc_json FROM pdf_toc WHERE pdf_id = ?", (fid,)).fetchone()
    finally:
        conn.close()
    if row is None:
        abort(404, "文件不存在")
    path = os.path.join(FILES_DIR, row["stored_name"])
    if not os.path.isfile(path):
        abort(404, "文件不存在")
    toc = []
    if toc_row:
        try: toc = json.loads(toc_row["toc_json"] or "[]")
        except Exception: toc = []
    if toc:
        try:
            from pypdf import PdfReader, PdfWriter
            reader = PdfReader(path)
            if not reader.outline:
                writer = PdfWriter()
                for pg in reader.pages: writer.add_page(pg)
                parents = {}
                for it in toc:
                    page_idx = min(max(int(it["page"]) - 1, 0), len(reader.pages) - 1)
                    depth = 1 if it.get("depth") else 0
                    parent = parents.get(depth - 1) if depth else None
                    ref = writer.add_outline_item(it["title"], page_idx, parent=parent)
                    parents[depth] = ref
                buf = io.BytesIO(); writer.write(buf); buf.seek(0)
                return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=row["filename"])
        except Exception:
            pass
    return send_file(path, mimetype="application/pdf", as_attachment=True, download_name=row["filename"])


# ---------------------------------------------------------------- PDF.js (vendored, token-aware)
_PDFJS_MIME = {
    # Flask send_file appends "; charset=utf-8" for text/* types itself,
    # so do NOT include it here (else the header gets it twice).
    ".html": "text/html",
    ".css": "text/css",
    ".mjs": "text/javascript",
    ".js": "text/javascript",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".bcmap": "application/octet-stream",
    ".pfb": "application/octet-stream",
    ".ftl": "text/plain",
}


@app.route("/pdfjs/<path:filename>")
def pdfjs_static(filename):
    # 只允许 pdfjs 目录内的相对路径，防目录穿越
    safe = os.path.normpath(filename)
    if safe.startswith("..") or os.path.isabs(safe):
        abort(404)
    full = os.path.join(PDFJS_DIR, safe)
    if not os.path.isfile(full):
        abort(404)
    ext = os.path.splitext(full)[1].lower()
    ctype = _PDFJS_MIME.get(ext, "application/octet-stream")
    tok = _token()
    # viewer.html / viewer.mjs：把资源地址改写成带 token 的，供未登录直连用户
    if tok and safe in ("web/viewer.html", "web/viewer.mjs"):
        import urllib.parse
        q = "?token=" + urllib.parse.quote(tok, safe="")
        with open(full, encoding="utf-8") as f:
            text = f.read()
        if safe == "web/viewer.html":
            text = text.replace('href="locale/locale.json"',
                                'href="locale/locale.json%s"' % q)
            text = text.replace('src="../build/pdf.mjs"',
                                'src="../build/pdf.mjs%s"' % q)
            text = text.replace('href="viewer.css"',
                                'href="viewer.css%s"' % q)
            text = text.replace('src="viewer.mjs"',
                                'src="viewer.mjs%s"' % q)
        else:  # viewer.mjs：worker 地址
            text = text.replace('value: "../build/pdf.worker.mjs"',
                                'value: "../build/pdf.worker.mjs%s"' % q)
        return Response(text, content_type=ctype)
    return send_file(full, mimetype=ctype, conditional=True)


@app.after_request
def _cache_and_gzip(resp):
    path = request.path
    if (path.startswith("/static/") or path.startswith("/pdfjs/")) and not path.endswith(("viewer.html", "viewer.mjs")):
        resp.headers["Cache-Control"] = "public, max-age=604800, immutable"
    if ("gzip" in (request.headers.get("Accept-Encoding") or "")
            and resp.status_code == 200 and not resp.headers.get("Content-Encoding")
            and not resp.headers.get("Content-Range")
            and (resp.content_type or "").split(";")[0] in ("text/html", "application/json", "text/javascript", "text/css", "image/svg+xml")):
        if resp.direct_passthrough:
            resp.direct_passthrough = False
        data = resp.get_data()
        if len(data) > 1024:
            resp.set_data(gzip.compress(data, 6))
            resp.headers["Content-Encoding"] = "gzip"
            resp.headers["Vary"] = "Accept-Encoding"
    return resp


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=18000)
