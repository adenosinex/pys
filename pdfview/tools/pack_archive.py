# PDF resource-library archive: pack unarchived PDFs into an immutable zip,
# upload to OneDrive PDF书架/zips/ via drive-relay, update manifest.
# Meta mode (every run): snapshot pdfview.db + manifest -> meta/pdfview-meta.zip (overwrite).
import hashlib, http.client, io, json, os, sqlite3, sys, time, urllib.parse, zipfile

PDF_DATA = "/srv/apphub/data/projects/pdfview"
RES_DIR = "/srv/apphub/data/projects/vidlib/pdf"
FILES_DIR = os.path.join(RES_DIR, "files")
MANIFEST = os.path.join(RES_DIR, "manifest.json")
DB_PATH = os.path.join(PDF_DATA, "pdfview.db")

def creds():
    c = json.load(open(os.path.join(PDF_DATA, "credentials.json")))
    return c["drive_relay_url"], c["drive_relay_token"]

_SESSION = {}
def relay_session():
    if _SESSION.get("tok"):
        return _SESSION["tok"]
    import urllib.request
    url, tok = creds()
    req = urllib.request.Request(url + "/api/auth/login",
        data=json.dumps({"username": "pdfview", "password": tok}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        out = json.loads(r.read().decode())
    _SESSION["tok"] = out["data"]["token"]
    return _SESSION["tok"]

def relay_put(name, data_bytes):
    url, tok = creds()
    u = urllib.parse.urlparse(url)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=600)
    conn.putrequest("PUT", "/api/onedrive/put")
    conn.putheader("Authorization", relay_session())
    conn.putheader("File-Path", urllib.parse.quote(name))
    conn.putheader("Content-Type", "application/octet-stream")
    conn.putheader("Content-Length", str(len(data_bytes)))
    conn.endheaders()
    conn.send(data_bytes)
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", "replace")
    if resp.status != 200:
        raise RuntimeError(f"put {name} -> {resp.status} {body[:200]}")
    return body

def sha256(b):
    return hashlib.sha256(b).hexdigest()

def main():
    os.makedirs(FILES_DIR, exist_ok=True)
    man = {"packs": [], "files": {}}
    if os.path.exists(MANIFEST):
        man = json.load(open(MANIFEST))
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("SELECT id, filename, stored_name, size FROM pdfs ORDER BY id").fetchall()
    pending = []
    for pid, filename, stored, size in rows:
        path = os.path.join(FILES_DIR, stored)
        if not os.path.exists(path):
            print(f"missing local file id={pid} {stored}")
            continue
        data = open(path, "rb").read()
        h = sha256(data)
        rec = man["files"].get(str(pid))
        if rec and rec.get("sha256") == h and rec.get("pack"):
            continue
        pending.append((pid, filename, stored, data, h))
    if pending:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        pack_name = f"pdf-{stamp}.zip"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
            for pid, filename, stored, data, h in pending:
                z.writestr(stored, data)
        blob = buf.getvalue()
        relay_put(f"zips/{pack_name}", blob)
        man["packs"].append({"name": pack_name, "created_at": stamp, "size": len(blob), "sha256": sha256(blob),
                             "entries": [p[2] for p in pending]})
        for pid, filename, stored, data, h in pending:
            man["files"][str(pid)] = {"filename": filename, "stored_name": stored, "size": len(data),
                                      "sha256": h, "pack": pack_name, "entry": stored}
        print(f"packed {len(pending)} pdfs -> zips/{pack_name} ({len(blob)} bytes)")
    else:
        print("no unarchived pdfs")
    tmp = MANIFEST + ".tmp"
    json.dump(man, open(tmp, "w"), ensure_ascii=False, indent=1)
    os.replace(tmp, MANIFEST)
    # metadata snapshot (overwrite, low frequency via timer)
    snap = io.BytesIO()
    with zipfile.ZipFile(snap, "w", zipfile.ZIP_DEFLATED) as z:
        db_buf = io.BytesIO()
        src = sqlite3.connect(DB_PATH)
        dst = sqlite3.connect(":memory:")
        src.backup(dst)
        db_bytes = dst.serialize() if hasattr(dst, "serialize") else None
        if db_bytes is None:
            tmpdb = "/tmp/pdfview-snap.db"
            d2 = sqlite3.connect(tmpdb)
            src.backup(d2); d2.close()
            db_bytes = open(tmpdb, "rb").read()
        z.writestr("pdfview.db", db_bytes)
        z.writestr("manifest.json", json.dumps(man, ensure_ascii=False, indent=1))
    relay_put("meta/pdfview-meta.zip", snap.getvalue())
    print(f"meta snapshot uploaded ({len(snap.getvalue())} bytes)")

if __name__ == "__main__":
    main()
