"""Likes ZIP control page for vidlib feed.

Collects zip_state mark=1 video likes, resolves each member from
the current local batch, local favorites packs, cached zipmeta
(local zipcache or OneDrive range reads), and packs them into a
stored (uncompressed) ZIP in a single background thread.
"""
import html
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import zipfile

_job = {"busy": False, "done": 0, "total": 0, "bytes": 0,
        "total_bytes": 0, "file": "", "error": "", "range": "",
        "started": 0, "finished": 0, "missing": []}
_lock = threading.Lock()


def _out_dir(ctx):
    d = os.path.join(ctx["DATA_DIR"], "likeszip")
    os.makedirs(d, exist_ok=True)
    return d


def _likes(ctx):
    db = os.path.join(ctx["DATA_DIR"], "vidlib.db")
    conn = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT zid, mark_at, title FROM zip_state WHERE mark=1 "
        "ORDER BY mark_at").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _resolve(ctx, likes):
    """Attach a byte source to each like. Returns (items, missing)."""
    exts = ctx["ZIP_VIDEO_EXTS"]
    batch = ctx["_zip_batch"]() or {}
    cur = {}
    try:
        for m in ctx["_fav_batch_members"](batch):
            cur[m["zid"]] = m
    except Exception:
        pass
    fav = {}
    try:
        man = ctx["_fav_manifest"]()
        for p in man.get("packs") or []:
            if not p.get("local"):
                continue
            pack_path = os.path.join(ctx["_fav_dir"](), p["name"])
            if not os.path.isfile(pack_path):
                continue
            for it in p.get("items") or []:
                fav.setdefault(it["zid"], (pack_path, it))
    except Exception:
        pass
    items, missing = [], []
    for like in likes:
        zid, title = like["zid"], like.get("title") or ""
        ext = title.rsplit(".", 1)[-1].lower() if "." in title else ""
        item = {"zid": zid, "mark_at": like.get("mark_at") or 0,
                "title": title, "ext": ext, "size": 0, "src": None}
        m = cur.get(zid)
        if m:
            item.update(title=title or m["title"], ext=m["ext"],
                        size=m["size"],
                        src=("local", m["local"], m["member"]))
        elif zid in fav:
            pack_path, it = fav[zid]
            arc = zid.replace(":", "_") + "." + (it.get("ext") or "mp4")
            item.update(title=title or it.get("title") or arc,
                        ext=it.get("ext") or ext,
                        size=it.get("size") or 0,
                        src=("local", pack_path, arc))
        else:
            key, _, idx = zid.partition(":")
            meta = None
            cache = os.path.join(ctx["DATA_DIR"], "zipmeta",
                                 key + ".json")
            try:
                with open(cache, encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                meta = None
            member = None
            if meta:
                try:
                    member = meta["members"][int(idx)]
                except Exception:
                    member = None
            if member is not None:
                mext = (member["name"].rsplit(".", 1)[-1].lower()
                        if "." in member["name"] else "")
                local = os.path.join(ctx["_zip_cache_dir"](),
                                     key + ".zip")
                item.update(
                    title=title or member["name"].rsplit("/", 1)[-1],
                    ext=mext, size=member.get("size") or 0,
                    src=("local", local, member["name"])
                    if os.path.isfile(local)
                    else ("remote", meta["path"], member))
        if item["ext"] and item["ext"] not in exts:
            continue  # liked non-video (e.g. mp3), not this page
        if item["src"] is None:
            missing.append(item)
        else:
            items.append(item)
    return items, missing


def _stats(ctx):
    likes = _likes(ctx)
    items, missing = _resolve(ctx, likes)
    now = time.time()
    out = {"total_likes": len(likes), "resolvable": len(items),
           "missing": len(missing),
           "missing_zids": [m["zid"] for m in missing],
           "latest": max([i["mark_at"] for i in items] or [0]),
           "ranges": {}}
    for name, days in (("all", 0), ("7d", 7), ("30d", 30)):
        sel = [i for i in items
               if not days or i["mark_at"] >= now - days * 86400]
        out["ranges"][name] = {
            "count": len(sel),
            "bytes": sum(i["size"] for i in sel)}
    return out, items, missing


def _arc_name(item, used):
    base = os.path.basename(item["title"] or item["zid"])
    base = re.sub(r'[\\/:*?"<>|]', "_", base).strip() or item["zid"]
    if "." not in base:
        base += "." + (item["ext"] or "mp4")
    name, n = base, 2
    while name in used:
        stem, _, ext = base.rpartition(".")
        name = "%s (%d).%s" % (stem, n, ext)
        n += 1
    used.add(name)
    return name


def _copy_member(ctx, item, fout):
    kind, where, member = item["src"]
    if kind == "local":
        with zipfile.ZipFile(where) as zin:
            with zin.open(member) as fin:
                shutil.copyfileobj(fin, fout, 262144)
        return
    # remote OneDrive zip: stored members map ranges directly,
    # deflated members inflate sequentially (existing helpers)
    if (member.get("method") or 0) == 0:
        doff = ctx["_zip_data_offset"](where, member)
        resp = ctx["_od_fetch"](
            where, "bytes=%d-%d" % (doff, doff + member["size"] - 1),
            timeout=600)
        try:
            shutil.copyfileobj(resp, fout, 262144)
        finally:
            resp.close()
    else:
        for chunk in ctx["_zip_inflate_stream"](where, member, 0, None):
            fout.write(chunk)


def _build(ctx, rng):
    try:
        _stats_out, items, missing = _stats(ctx)
        now = time.time()
        days = {"7d": 7, "30d": 30}.get(rng, 0)
        if days:
            items = [i for i in items
                     if i["mark_at"] >= now - days * 86400]
        items.sort(key=lambda i: i["mark_at"])
        date = time.strftime("%Y%m%d")
        name = "vidlib-likes-%s-%s.zip" % (date, rng)
        out_dir = _out_dir(ctx)
        tmp = os.path.join(out_dir, name + ".tmp")
        with _lock:
            _job.update(done=0, total=len(items), bytes=0,
                        total_bytes=sum(i["size"] for i in items),
                        file="", error="", range=rng,
                        missing=[m["zid"] for m in missing])
        used = set()
        lines = ["vidlib likes pack %s range=%s items=%d" %
                 (date, rng, len(items))]
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED,
                             allowZip64=True) as out:
            for item in items:
                arc = _arc_name(item, used)
                # Stage each member first so a failed source
                # (e.g. remote archive unreachable) skips one
                # item instead of corrupting the whole pack.
                stage = tmp + ".member"
                try:
                    with open(stage, "wb") as sf:
                        _copy_member(ctx, item, sf)
                except Exception as exc:
                    missing.append(item)
                    lines.append("FAILED\t%s\t%s" %
                                 (item["zid"], str(exc)[:120]))
                    with _lock:
                        _job["missing"] = [m["zid"] for m in missing]
                    continue
                info = zipfile.ZipInfo(arc)
                info.compress_type = zipfile.ZIP_STORED
                if item["mark_at"]:
                    info.date_time = time.localtime(
                        item["mark_at"])[:6]
                with open(stage, "rb") as sf:
                    with out.open(info, "w", force_zip64=True) as fout:
                        shutil.copyfileobj(sf, fout, 262144)
                os.remove(stage)
                lines.append("%s\t%s\t%s" % (
                    item["zid"],
                    time.strftime("%Y-%m-%d %H:%M",
                                  time.localtime(item["mark_at"]))
                    if item["mark_at"] else "-",
                    arc))
                with _lock:
                    _job["done"] += 1
                    _job["bytes"] += item["size"]
            for m in missing:
                lines.append("MISSING\t%s\t%s" %
                             (m["zid"], m["title"]))
            out.writestr("likes-manifest.txt",
                         "\n".join(lines) + "\n")
        os.replace(tmp, os.path.join(out_dir, name))
        packs = sorted(
            (f for f in os.listdir(out_dir) if f.endswith(".zip")),
            key=lambda f: os.path.getmtime(os.path.join(out_dir, f)))
        for old in packs[:-3]:
            try:
                os.remove(os.path.join(out_dir, old))
            except OSError:
                pass
        with _lock:
            _job.update(file=name, finished=time.time())
    except Exception as exc:
        with _lock:
            _job.update(error=str(exc)[:300], finished=time.time())
    finally:
        with _lock:
            _job["busy"] = False


def _fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % n
        n = n / 1024.0


def page_html(ctx, base_href):
    stats, _items, _missing = _stats(ctx)
    latest = (time.strftime("%Y-%m-%d %H:%M",
                            time.localtime(stats["latest"]))
              if stats["latest"] else "-")
    rows = ""
    for name, label in (("all", "全部喜欢"), ("7d", "近 7 天"),
                        ("30d", "近 30 天")):
        r = stats["ranges"][name]
        rows += ("<tr><td>%s</td><td>%d</td><td>%s</td></tr>"
                 % (label, r["count"], _fmt_bytes(r["bytes"])))
    return """<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<base href="%s"><title>喜欢视频打包</title>
<style>body{margin:0;font-family:-apple-system,"PingFang SC",sans-serif;
background:#101319;color:#e8ebf1}.wrap{max-width:640px;margin:0 auto;
padding:18px 14px}h1{font-size:19px}a{color:#8ab4ff}
table{width:100%%;border-collapse:collapse;margin:12px 0}
td,th{padding:8px;border-bottom:1px solid #2a2e38;text-align:left}
select,button{font-size:15px;padding:9px 14px;border-radius:8px}
button{background:#fe2c55;color:#fff;border:0;cursor:pointer}
button:disabled{opacity:.5}.muted{color:#9aa3b2;font-size:13px}
#bar{height:8px;background:#23262f;border-radius:4px;overflow:hidden;
display:none;margin:12px 0}#fill{height:100%%;width:0;background:#fe2c55}
</style></head><body><div class="wrap">
<p><a href="feed">‹ 返回 feed</a> · <a href="dedupe">批次去重</a></p><h1>❤ 喜欢视频打包下载</h1>
<p class="muted">喜欢标记 %d 条，可打包 %d 条，未能定位 %d 条；
最近标记 %s。打包为无压缩 zip，服务端单任务流式生成。</p>
<table><tr><th>范围</th><th>条数</th><th>总大小</th></tr>%s</table>
<select id="rng"><option value="all">全部喜欢</option>
<option value="7d">近 7 天</option><option value="30d">近 30 天</option>
</select> <button id="go">一键打包</button>
<div id="bar"><div id="fill"></div></div><p id="st" class="muted"></p>
<p id="dl"></p>
<script>
const $=id=>document.getElementById(id);
async function poll(){
  const j=await (await fetch("api/likes-zip/status")).json();
  if(j.busy){$("go").disabled=true;$("bar").style.display="block";
    const p=j.total?Math.round(j.done*100/j.total):0;
    $("fill").style.width=p+"%%";
    $("st").textContent="打包中 "+j.done+"/"+j.total+"（"+p+"%%）";
    setTimeout(poll,1000);return;}
  $("go").disabled=false;
  if(j.error)$("st").textContent="失败："+j.error;
  else if(j.file){$("bar").style.display="block";
    $("fill").style.width="100%%";
    $("st").textContent="完成 "+j.done+"/"+j.total+" 条";
    $("dl").innerHTML='<a href="api/likes-zip/download/'+
      encodeURIComponent(j.file)+'">⬇ 下载 '+j.file+'</a>';}
}
$("go").onclick=async()=>{
  $("dl").innerHTML="";$("st").textContent="启动中…";
  const r=await fetch("api/likes-zip/start",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({range:$("rng").value})});
  if(!r.ok){$("st").textContent="启动失败 "+r.status;return;}
  poll();};
poll();
</script></div></body></html>""" % (
        html.escape(base_href, quote=True), stats["total_likes"],
        stats["resolvable"], stats["missing"], latest, rows)


def handle(ctx, environ, start_response, path, method, params,
           base_href):
    """Return WSGI body list, or None if not a likes-zip route."""
    json_resp = ctx["_json"]
    if path in ("/likes-zip", "/likes-zip/", "/control",
                "/control/") and method == "GET":
        body = page_html(ctx, base_href).encode("utf-8")
        start_response("200 OK", [
            ("Content-Type", "text/html; charset=utf-8"),
            ("Cache-Control", "no-cache"),
            ("Content-Length", str(len(body)))])
        return [body]
    if path == "/api/likes-zip/stats" and method == "GET":
        stats, _i, _m = _stats(ctx)
        return json_resp(start_response, "200 OK",
                         dict(stats, ok=True))
    if path == "/api/likes-zip/start" and method == "POST":
        data = ctx["_read_json"](environ)
        rng = data.get("range") or params.get("range") or "all"
        if rng not in ("all", "7d", "30d"):
            rng = "all"
        with _lock:
            if _job["busy"]:
                return json_resp(start_response, "409 Conflict",
                                 {"ok": False, "error": "busy"})
            _job.update(busy=True, started=time.time(), file="",
                        error="", done=0, total=0)
        threading.Thread(target=_build, args=(ctx, rng),
                         daemon=True).start()
        return json_resp(start_response, "200 OK",
                         {"ok": True, "range": rng})
    if path == "/api/likes-zip/status" and method == "GET":
        with _lock:
            return json_resp(start_response, "200 OK",
                             dict(_job, ok=True))
    if path.startswith("/api/likes-zip/download/") and \
            method in ("GET", "HEAD"):
        name = os.path.basename(path.rsplit("/", 1)[-1])
        fpath = os.path.join(_out_dir(ctx), name)
        if not name.endswith(".zip") or not os.path.isfile(fpath):
            return json_resp(start_response, "404 Not Found",
                             {"ok": False})
        return ctx["_serve_file_range"](environ, start_response,
                                        fpath, "application/zip")
    return None
