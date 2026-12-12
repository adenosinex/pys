# -*- coding: utf-8 -*-
"""本地反重力桥: task queue between Muse (server side) and the user's
local Antigravity harness. The local bridge script polls for tasks,
runs the original `agy -p` locally, and posts results back.
No tokens of Google are handled here; the queue only carries prompts
and text results. Bridge API calls require a shared bridge token
(header X-Bridge-Token); the config download rides the panel gate.

Routes:
  GET  /                status page
  GET  /api/session     {authenticated: true}
  GET  /api/config      local bridge config JSON (attachment)
  POST /api/tasks       {prompt, timeout_s} -> {id}          (token)
  GET  /api/next        claim oldest pending task            (token)
  POST /api/result      {id, status, output, error, elapsed_s} (token)
  GET  /api/task/<id>   one task                             (token)
  GET  /api/tasks       recent tasks                         (token)
"""
import json
import os
import secrets
import threading
import time
import urllib.parse
import uuid
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _data_dir():
    env = os.environ.get("DATA_DIR")
    if env:
        return env
    link = os.path.join(BASE_DIR, "data")
    if os.path.isdir(link):
        return link
    return os.path.join(BASE_DIR, ".runtime")


DATA_DIR = _data_dir()
os.makedirs(DATA_DIR, exist_ok=True)
TASKS_FILE = os.path.join(DATA_DIR, "tasks.json")
TOKEN_FILE = os.path.join(DATA_DIR, "token.txt")
LOCK = threading.Lock()
PUBLIC_URL = "https://pys.shoc4.zin7.de/web/agybridge"


def _panel_token():
    try:
        with open(os.path.join(DATA_DIR, "panel_token.txt"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _token():
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            t = f.read().strip()
        if t:
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(32)
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        f.write(t)
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass
    return t


def _load():
    try:
        with open(TASKS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def _save(tasks):
    tmp = TASKS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(tasks, f, ensure_ascii=False)
    os.replace(tmp, TASKS_FILE)


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _json(start_response, obj, status="200 OK", extra=None):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    headers = [("Content-Type", "application/json; charset=utf-8"),
               ("Content-Length", str(len(body)))]
    if extra:
        headers += extra
    start_response(status, headers)
    return [body]


def _read_json(environ):
    try:
        n = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        n = 0
    raw = environ["wsgi.input"].read(n) if n > 0 else b""
    try:
        return json.loads(raw.decode("utf-8") or "{}")
    except ValueError:
        return {}


def _authorized(environ):
    given = environ.get("HTTP_X_BRIDGE_TOKEN", "")
    return bool(given) and secrets.compare_digest(given, _token())


PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>本地反重力桥</title>
<style>
body{font-family:system-ui,sans-serif;margin:24px;line-height:1.6}
.card{border:1px solid #8884;border-radius:12px;padding:16px;margin:12px 0}
button{padding:10px 18px;border-radius:8px;border:1px solid #8886;background:transparent;font-size:15px}
code{background:#8882;padding:1px 6px;border-radius:4px}
</style></head><body>
<h2>本地反重力桥</h2>
<div class="card">
<p>队列状态：<span id="counts">加载中</span></p>
<p>在电脑上下载这一个脚本（配置已嵌入），运行后它会主动连接本队列：</p>
<button onclick="location.href='api/bridge.py'">下载 agy_bridge.py</button>
<p>运行：<code>python agy_bridge.py</code></p>
</div>
<div class="card"><h3>最近任务</h3><div id="recent">加载中</div></div>
<script>
fetch('api/status').then(r=>r.json()).then(d=>{
  document.getElementById('counts').textContent =
    '待执行 '+d.pending+' · 执行中 '+d.running+' · 已完成 '+d.done+' · 失败 '+d.failed;
  document.getElementById('recent').innerHTML = d.recent.map(t=>
    '<p>'+t.created+' · '+t.status+' · '+t.prompt_head+'</p>').join('') || '暂无';
}).catch(()=>{document.getElementById('counts').textContent='读取失败';});
</script>
</body></html>"""


def app(environ, start_response):
    path = environ.get("PATH_INFO", "/") or "/"
    method = environ.get("REQUEST_METHOD", "GET")

    if path in ("", "/"):
        body = PAGE.encode("utf-8")
        start_response("200 OK", [("Content-Type", "text/html; charset=utf-8"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/api/session":
        return _json(start_response, {"authenticated": True})

    if path == "/api/status":
        with LOCK:
            tasks = _load()
        counts = {"pending": 0, "running": 0, "done": 0, "failed": 0}
        for t in tasks:
            counts[t["status"]] = counts.get(t["status"], 0) + 1
        recent = [{"created": t["created"], "status": t["status"],
                   "prompt_head": (t["prompt"][:40]).replace("<", "")}
                  for t in tasks[-8:]][::-1]
        counts["recent"] = recent
        return _json(start_response, counts)

    if path == "/api/bridge.py":
        tpl_path = os.path.join(BASE_DIR, "bridge_client.py")
        try:
            with open(tpl_path, encoding="utf-8") as f:
                tpl = f.read()
        except OSError:
            return _json(start_response, {"error": "bridge script missing"}, "500 Internal Server Error")
        cfg = {"server_url": PUBLIC_URL, "token": _token(),
               "poll_interval_s": 5, "agy_cmd": "agy", "workdir": "", "panel_token": _panel_token()}
        body = tpl.replace("CONFIG = None", "CONFIG = " + repr(cfg), 1).encode("utf-8")
        start_response("200 OK", [("Content-Type", "text/x-python; charset=utf-8"),
                                  ("Content-Disposition", "attachment; filename=agy_bridge.py"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/api/wb-bridge.py":
        tpl_path = os.path.join(BASE_DIR, "wb_bridge_client.py")
        try:
            with open(tpl_path, encoding="utf-8") as f:
                tpl = f.read()
        except OSError:
            return _json(start_response, {"error": "wb bridge script missing"}, "500 Internal Server Error")
        cfg = {"server_url": PUBLIC_URL, "token": _token(),
               "poll_interval_s": 20, "panel_token": _panel_token()}
        body = tpl.replace("CONFIG = None", "CONFIG = " + repr(cfg), 1).encode("utf-8")
        start_response("200 OK", [("Content-Type", "text/x-python; charset=utf-8"),
                                  ("Content-Disposition", "attachment; filename=wb_bridge.py"),
                                  ("Content-Length", str(len(body)))])
        return [body]


    if path == "/api/zc-bridge.py":
        tpl_path = os.path.join(BASE_DIR, "zc_bridge_client.py")
        try:
            with open(tpl_path, encoding="utf-8") as f:
                tpl = f.read()
        except OSError:
            return _json(start_response, {"error": "zc bridge script missing"}, "500 Internal Server Error")
        cfg = {"server_url": PUBLIC_URL, "token": _token(),
               "poll_interval_s": 20, "panel_token": _panel_token()}
        body = tpl.replace("CONFIG = None", "CONFIG = " + repr(cfg), 1).encode("utf-8")
        start_response("200 OK", [("Content-Type", "text/x-python; charset=utf-8"),
                                  ("Content-Disposition", "attachment; filename=zc_bridge.py"),
                                  ("Content-Length", str(len(body)))])
        return [body]

    if path == "/api/config":
        cfg = {"server_url": PUBLIC_URL, "token": _token(),
               "poll_interval_s": 5, "agy_cmd": "agy", "workdir": "", "panel_token": _panel_token()}
        return _json(start_response, cfg, extra=[
            ("Content-Disposition", "attachment; filename=agy_bridge_config.json")])

    if not _authorized(environ):
        return _json(start_response, {"error": "bad bridge token"}, "401 Unauthorized")

    if path == "/api/tasks" and method == "POST":
        data = _read_json(environ)
        prompt = str(data.get("prompt", "")).strip()
        if not prompt:
            return _json(start_response, {"error": "empty prompt"}, "400 Bad Request")
        try:
            timeout_s = max(30, min(1800, int(data.get("timeout_s", 600))))
        except (TypeError, ValueError):
            timeout_s = 600
        kind = str(data.get("kind", "agy")).strip() or "agy"
        task = {"id": uuid.uuid4().hex[:16], "status": "pending", "kind": kind,
                "prompt": prompt, "timeout_s": timeout_s,
                "created": _now(), "started": "", "finished": "",
                "output": "", "error": "", "elapsed_s": 0}
        with LOCK:
            tasks = _load()
            tasks.append(task)
            _save(tasks[-200:])
        return _json(start_response, {"id": task["id"]})

    if path in ("/api/next", "/api/wb-next", "/api/zc-next"):
        want = "wb" if path == "/api/wb-next" else ("zc" if path == "/api/zc-next" else "agy")
        with LOCK:
            tasks = _load()
            for t in tasks:
                if t["status"] == "pending" and t.get("kind", "agy") == want:
                    t["status"] = "running"
                    t["started"] = _now()
                    _save(tasks)
                    return _json(start_response, {"task": {
                        "id": t["id"], "prompt": t["prompt"],
                        "timeout_s": t["timeout_s"]}})
        return _json(start_response, {"task": None})

    if path == "/api/result" and method == "POST":
        data = _read_json(environ)
        tid = str(data.get("id", ""))
        with LOCK:
            tasks = _load()
            for t in tasks:
                if t["id"] == tid:
                    t["status"] = "done" if data.get("status") == "done" else "failed"
                    t["output"] = str(data.get("output", ""))[:200000]
                    t["error"] = str(data.get("error", ""))[:4000]
                    try:
                        t["elapsed_s"] = float(data.get("elapsed_s", 0))
                    except (TypeError, ValueError):
                        t["elapsed_s"] = 0
                    t["finished"] = _now()
                    _save(tasks)
                    return _json(start_response, {"ok": True})
        return _json(start_response, {"error": "task not found"}, "404 Not Found")

    if path.startswith("/api/task/"):
        tid = urllib.parse.unquote(path[len("/api/task/"):])
        with LOCK:
            tasks = _load()
        for t in tasks:
            if t["id"] == tid:
                return _json(start_response, t)
        return _json(start_response, {"error": "task not found"}, "404 Not Found")

    if path == "/api/tasks":
        with LOCK:
            tasks = _load()
        return _json(start_response, {"tasks": tasks[-50:]})

    return _json(start_response, {"error": "not found"}, "404 Not Found")
