"""Batch dedupe for vidlib local ZIP videos.

Scans the current batch's local ZIP packs, groups video members by
size, full-SHA256-verifies same-size candidates, and marks every
duplicate beyond the keeper as deleted in DATA_DIR/zip-duplic.txt
(same "zid  title" two-space format as zip-likes.txt). Original ZIP
members are never touched; _zip_items() skips marked zids so feed
never queues a duplicate again.

Keeper rule: liked first, then seen, then unmarked, then disliked;
ties broken by batch order (pack order, then member index).
"""
import hashlib
import html
import json
import os
import threading
import time

_lock = threading.Lock()
_cache = {"mtime": -1, "zids": set()}

DUP_FILE = "zip-duplic.txt"


def _dup_path(data_dir):
    return os.path.join(data_dir, DUP_FILE)


def marked_zids(data_dir):
    """Set of zids marked duplicate-deleted, mtime-cached."""
    path = _dup_path(data_dir)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return set()
    if _cache["mtime"] != mtime:
        zids = set()
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    zid = line.split("  ", 1)[0].strip()
                    if zid:
                        zids.add(zid)
        except OSError:
            pass
        _cache["mtime"] = mtime
        _cache["zids"] = zids
    return _cache["zids"]


def _keeper_rank(m):
    if m["mark"] == 1:
        return 0
    if m["seen"] and m["mark"] != 2:
        return 1
    if m["mark"] == 0:
        return 2
    return 3


def _scan(ctx):
    """Return preview dict for the current batch (no writes)."""
    batch = ctx["_zip_batch"]() or {}
    local_map = batch.get("local") or {}
    state = ctx["_zip_state_map"]()
    marked = marked_zids(ctx["DATA_DIR"])
    members = []
    unscanned = []
    order = 0
    for path in batch.get("zips") or []:
        local = local_map.get(path)
        if not local or not os.path.isfile(local):
            unscanned.append(path)
            continue
        try:
            meta = ctx["_zip_meta"](path)
        except Exception:
            unscanned.append(path)
            continue
        key = ctx["_zip_key"](path)
        for i, m in enumerate(meta["members"]):
            ext = (m["name"].rsplit(".", 1)[-1].lower()
                   if "." in m["name"] else "")
            if ext not in ctx["ZIP_VIDEO_EXTS"]:
                continue
            zid = "%s:%d" % (key, i)
            st = state.get(zid) or {}
            members.append({
                "zid": zid, "pack": path, "local": local, "member": m,
                "title": m["name"].rsplit("/", 1)[-1],
                "size": m["size"], "order": order,
                "mark": st.get("mark") or 0,
                "seen": bool(st.get("seen_at")),
                "marked": zid in marked,
            })
            order += 1
    by_size = {}
    for m in members:
        by_size.setdefault(m["size"], []).append(m)
    groups = []
    hashed = 0
    for size, cand in sorted(by_size.items()):
        if len(cand) < 2:
            continue
        by_hash = {}
        for m in cand:
            h = hashlib.sha256()
            for chunk in ctx["_zip_stream_local"](
                    m["local"], m["member"], 0, m["size"] - 1):
                h.update(chunk)
            hashed += 1
            by_hash.setdefault(h.hexdigest(), []).append(m)
        for digest, dup in by_hash.items():
            if len(dup) < 2:
                continue
            dup.sort(key=lambda m: (_keeper_rank(m), m["order"]))
            keeper, extras = dup[0], dup[1:]
            groups.append({
                "sha256": digest, "size": size,
                "keeper": _pub(keeper),
                "extras": [_pub(m) for m in extras],
                "extra_bytes": size * len(extras),
                "unresolved": sum(1 for m in extras if not m["marked"]),
            })
    groups.sort(key=lambda g: -g["extra_bytes"])
    return {
        "ok": True, "batch_id": batch.get("batch_id"),
        "packs": batch.get("zips") or [], "unscanned": unscanned,
        "members": len(members),
        "member_bytes": sum(m["size"] for m in members),
        "hashed_candidates": hashed,
        "groups": groups,
        "group_count": len(groups),
        "extra_count": sum(len(g["extras"]) for g in groups),
        "extra_bytes": sum(g["extra_bytes"] for g in groups),
        "unresolved_count": sum(g["unresolved"] for g in groups),
        "marked_total": len(marked),
        "dup_file": DUP_FILE,
    }


def _pub(m):
    return {"zid": m["zid"], "title": m["title"], "size": m["size"],
            "pack": m["pack"], "mark": m["mark"], "seen": m["seen"],
            "marked": m["marked"]}


def _apply(ctx, want_zids):
    """Mark current unresolved extras (server-recomputed guard)."""
    with _lock:
        preview = _scan(ctx)
        extras = {}
        for g in preview["groups"]:
            for e in g["extras"]:
                if not e["marked"]:
                    extras[e["zid"]] = e
        if want_zids is not None:
            extras = {z: e for z, e in extras.items()
                      if z in set(want_zids)}
        if not extras:
            return {"ok": True, "marked_now": 0,
                    "marked_total": preview["marked_total"],
                    "unresolved_count": preview["unresolved_count"],
                    "uploaded": False}
        path = _dup_path(ctx["DATA_DIR"])
        lines = []
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                lines = [ln.rstrip("\n") for ln in f if ln.strip()]
        have = {ln.split("  ", 1)[0].strip() for ln in lines}
        added = 0
        for zid in sorted(extras):
            if zid in have:
                continue
            lines.append("%s  %s" % (zid, extras[zid]["title"]))
            added += 1
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + ("\n" if lines else ""))
        os.replace(tmp, path)
        _cache["mtime"] = -1
        uploaded = False
        try:
            ctx["ALIST"].upload_file(
                path, ctx["ZIP_ARCHIVE_DIR"] + "/" + DUP_FILE)
            uploaded = True
        except Exception:
            uploaded = False
        after = _scan(ctx)
        return {"ok": True, "marked_now": added,
                "marked_total": after["marked_total"],
                "unresolved_count": after["unresolved_count"],
                "group_count": after["group_count"],
                "uploaded": uploaded}


def _fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % n
        n = n / 1024.0


def page_html(ctx, base_href):
    p = _scan(ctx)
    rows = ""
    for g in p["groups"]:
        k = g["keeper"]
        rows += ("<tr><td>保留</td><td>%s</td><td>%s</td>"
                 "<td>%s</td></tr>" % (
                     html.escape(k["zid"]), html.escape(k["title"]),
                     _fmt_bytes(g["size"])))
        for e in g["extras"]:
            tag = "已标记" if e["marked"] else "待标记删除"
            rows += ("<tr><td>%s</td><td>%s</td><td>%s</td>"
                     "<td>%s</td></tr>" % (
                         tag, html.escape(e["zid"]),
                         html.escape(e["title"]),
                         _fmt_bytes(g["size"])))
    if not rows:
        rows = "<tr><td colspan=\"4\">当前批次无重复组</td></tr>"
    unscanned = ""
    if p["unscanned"]:
        unscanned = ("<p class=\"muted\">未扫描（非本地包）：%s</p>"
                     % html.escape("、".join(p["unscanned"])))
    return """<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<base href="%s"><title>批次去重</title>
<style>body{margin:0;font-family:-apple-system,"PingFang SC",sans-serif;
background:#101319;color:#e8ebf1}.wrap{max-width:860px;margin:0 auto;
padding:18px 14px}h1{font-size:19px}a{color:#8ab4ff}
table{width:100%%;border-collapse:collapse;margin:12px 0}
td,th{padding:8px;border-bottom:1px solid #2a2e38;text-align:left;
font-size:13px;word-break:break-all}
button{font-size:15px;padding:9px 14px;border-radius:8px;
background:#fe2c55;color:#fff;border:0;cursor:pointer}
button:disabled{opacity:.5}.muted{color:#9aa3b2;font-size:13px}
#confirm{display:none;background:#b7791f}
</style></head><body><div class="wrap">
<p><a href="feed">‹ 返回 feed</a> · <a href="likes-zip">喜欢视频打包</a></p>
<h1>批次去重</h1>
<p class="muted">当前批次 %d 个视频成员（%s），同大小候选全量
SHA-256 校验 %d 条。重复组 %d 组，重复条 %d 条共 %s，
其中待标记 %d 条；已标记删除累计 %d 条（%s）。
保留规则：已喜欢 &gt; 已看 &gt; 未标记 &gt; 不喜欢，同级取包内首个。
标记只写 duplic 文件，不删原 zip 成员，feed 不再出队。</p>
%s
<table><tr><th>处置</th><th>zid</th><th>标题</th><th>大小</th></tr>%s</table>
<button id="go"%s>标记删除重复条</button>
<button id="confirm">确认标记 %d 条</button>
<p id="st" class="muted"></p>
<script>
const $=id=>document.getElementById(id);
$("go").onclick=()=>{$("go").style.display="none";
  $("confirm").style.display="inline-block";
  $("st").textContent="请再次确认：只写标记文件，不删原 zip。";};
$("confirm").onclick=async()=>{
  $("confirm").disabled=true;$("st").textContent="执行中…";
  const r=await fetch("api/dedupe/apply",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({confirm:true})});
  const j=await r.json().catch(()=>({}));
  if(!r.ok||!j.ok){$("st").textContent="失败 "+r.status;
    $("confirm").disabled=false;return;}
  $("st").textContent="已标记 "+j.marked_now+" 条，累计 "+
    j.marked_total+" 条，剩余待标记 "+j.unresolved_count+" 条。刷新中…";
  setTimeout(()=>location.reload(),800);};
</script></div></body></html>""" % (
        html.escape(base_href, quote=True), p["members"],
        _fmt_bytes(p["member_bytes"]), p["hashed_candidates"],
        p["group_count"], p["extra_count"],
        _fmt_bytes(p["extra_bytes"]), p["unresolved_count"],
        p["marked_total"], DUP_FILE, unscanned, rows,
        " disabled" if not p["unresolved_count"] else "",
        p["unresolved_count"])


def handle(ctx, environ, start_response, path, method, params,
           base_href):
    """Return WSGI body list, or None if not a dedupe route."""
    json_resp = ctx["_json"]
    if path in ("/dedupe", "/dedupe/") and method == "GET":
        body = page_html(ctx, base_href).encode("utf-8")
        start_response("200 OK", [
            ("Content-Type", "text/html; charset=utf-8"),
            ("Cache-Control", "no-cache"),
            ("Content-Length", str(len(body)))])
        return [body]
    if path == "/api/dedupe/preview" and method == "GET":
        return json_resp(start_response, "200 OK", _scan(ctx))
    if path == "/api/dedupe/apply" and method == "POST":
        data = ctx["_read_json"](environ)
        if not data.get("confirm"):
            return json_resp(start_response, "400 Bad Request",
                             {"ok": False,
                              "error": "confirm required"})
        return json_resp(start_response, "200 OK",
                         _apply(ctx, data.get("zids")))
    return None
