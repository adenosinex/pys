# -*- coding: utf-8 -*-
"""巫山客流预测：hwd 侧 12306 查询 HTTPS API（供 debi/shoc 采集器调用）。

架构（用户定）：服务器之间不直接 SSH，改为网络接口 + HTTPS。
debi/shoc 采集器经 hwd nginx 443（已有 IP 证书）调用本接口，
本接口在 hwd 本机直接查 12306（国内出口稳定），返回余票结果。

部署：
  代码 /opt/wushan-12306/（api.py + core.py，core.py 与 debi/shoc 同源）
  数据 /opt/wushan-12306/data/（token 文件，0600；无 proxy_url，直连）
  systemd 服务 wushan-12306-api，监听 127.0.0.1:18791
  nginx /wushan-12306/ -> 127.0.0.1:18791/（443，沿用 ha-ip 证书）

接口：
  GET  /health            -> {"ok": true}
  POST /query             -> {"from_station","to_station","date"}，返回
                             {"ok": true, "result": [...]} 或
                             {"ok": false, "error": "..."}
  鉴权：Authorization: Bearer <token>，token 见 data/api_token（0600）。
"""
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
os.environ.setdefault("DATA_DIR", os.path.join(BASE, "data"))

from core import Ticket12306  # noqa: E402

DATA_DIR = os.environ["DATA_DIR"]
TOKEN_FILE = os.path.join(DATA_DIR, "api_token")
BIND = ("127.0.0.1", 18791)


def _load_token():
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _send_json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth_ok(self):
        want = _load_token()
        if not want:
            return False
        got = self.headers.get("Authorization", "")
        return got == "Bearer " + want

    def do_GET(self):
        if self.path == "/health":
            self._send_json(200, {"ok": True})
        else:
            self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        if self.path != "/query":
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        if not self._auth_ok():
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self._send_json(400, {"ok": False, "error": "bad json"})
            return
        frm = str(payload.get("from_station") or "").strip()
        to = str(payload.get("to_station") or "").strip()
        date_s = str(payload.get("date") or "").strip()
        if not (frm and to and date_s):
            self._send_json(400, {"ok": False, "error": "missing fields"})
            return
        try:
            rows = Ticket12306().query(frm, to, date_s)
        except Exception as exc:  # noqa: BLE001 - 透传 12306 失败
            self._send_json(502, {"ok": False, "error": str(exc)[:300]})
            return
        self._send_json(200, {"ok": True, "result": rows})


if __name__ == "__main__":
    os.makedirs(DATA_DIR, exist_ok=True)
    srv = ThreadingHTTPServer(BIND, Handler)
    print("wushan-12306-api listening on %s:%d" % BIND, flush=True)
    srv.serve_forever()
