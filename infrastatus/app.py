# -*- coding: utf-8 -*-
"""基础设施监测 — navigation hub over every monitoring surface zin runs.

Reference shape: cfsm (status.zin7.de) is the server-resource monitor;
this project is the layer above it: one navigation page, monitoring
grouped by type (servers / service reachability / nodes & proxy /
sync & backup / security logs / timers / certs & DNS / external
watchers), each card carrying a live probe result measured from shoc
plus a link into the detailed page that owns that type.

The app carries no authentication of its own; the platform gate
(panel /web proxy, access level low by default) decides who may open
it.  Probes are bounded: 3s timeouts, a small thread pool, and a 30s
result cache so page refreshes never fan out into a probe storm on a
weak box.  Reachability probes accept gate responses (302/401/404
from the panel gate) as "reachable" and say so; they never claim a
gated page is healthy, only that the path answers.
"""
import glob
import json
import os
import socket
import ssl
import subprocess
import threading
import time
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, jsonify

app = Flask(__name__)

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
CACHE_TTL = 30
_cache = {"at": 0.0, "data": None}
_cache_lock = threading.Lock()

CATEGORIES = [
    ("servers", "服务器"),
    ("services", "服务可用性"),
    ("nodes", "节点与代理"),
    ("sync", "同步与备份"),
    ("security", "安全与日志"),
    ("timers", "定时任务"),
    ("certs", "证书与域名"),
    ("external", "外部监测"),
]

# probe kinds: http / tcp / special:<name> / none (link only, unknown)
ITEMS = [
    # 服务器
    dict(id="cfsm", cat="servers", name="CF 监控（cfsm）", type="探针上报",
         url="https://status.zin7.de/", probe=("http", "https://status.zin7.de/"),
         note="各盒 cf-probe 上报：CPU/内存/磁盘/流量，登录后看明细"),
    dict(id="diskwatch", cat="servers", name="磁盘监测（diskwatch）", type="探针上报",
         url="https://disk.zin7.de/", probe=("http", "https://disk.zin7.de/api/health"),
         note="CF Worker+D1：shoc/debi/hwd 磁盘归因/增量/幽灵空间，6 小时上报"),
    dict(id="netguard", cat="servers", name="流量监测（netguard）", type="探针上报",
         url="https://net.zin7.de/", probe=("http", "https://net.zin7.de/api/health"),
         note="CF Worker+D1：shoc/debi/hwd 流量/封禁/geo 策略，Agent 30 秒心跳"),
    dict(id="shoc", cat="servers", name="shoc 本机", type="本机指标",
         url="https://panel.shoc.zin7.de/", probe=("special", "shoc"),
         note="权威生产机：负载/可用内存/磁盘/CPU 探针"),
    dict(id="debi", cat="servers", name="debi 热备", type="TCP 探活",
         url="https://panel.debi.zin7.de/", probe=("tcp", "100.127.54.83", 22),
         note="热备机 SSH 端口（tailnet 探活）"),
    dict(id="hwd", cat="servers", name="hwd 国内执行层", type="TCP 探活",
         url="", probe=("special", "hwd"),
         note="广州临时层：ntfy/邮件/zhihu 后端，IP 直连"),
    dict(id="tx", cat="servers", name="tx 国内边缘", type="HTTP 探活",
         url="https://txs6.zin7.de/vidlib/health",
         probe=("http", "https://txs6.zin7.de/vidlib/health"),
         note="国内缓存/主写边缘，IPv6 健康端点"),
    # 服务可用性
    dict(id="panel", cat="services", name="面板", type="回环探活",
         url="https://panel.shoc.zin7.de/", probe=("http", "http://127.0.0.1:17800/"),
         note="App Hub 面板 17800"),
    dict(id="pys", cat="services", name="pys 视图", type="HTTP 可达",
         url="https://pys.shoc.zin7.de/", probe=("http", "https://pys.shoc4.zin7.de/"),
         note="Python 项目入口（v4 名探活）"),
    dict(id="appview", cat="services", name="app 轻应用", type="HTTP 可达",
         url="https://app.shoc.zin7.de/", probe=("http", "https://app.shoc4.zin7.de/"),
         note="轻应用入口"),
    dict(id="htmlview", cat="services", name="html 静态", type="HTTP 可达",
         url="https://html.shoc.zin7.de/", probe=("http", "https://html.shoc4.zin7.de/"),
         note="静态项目入口"),
    dict(id="gitea", cat="services", name="Gitea", type="健康端点",
         url="https://git.shoc.zin7.de/", probe=("http", "http://127.0.0.1:13000/api/healthz"),
         note="代码仓，Litestream 持续复制"),
    dict(id="syncthing", cat="services", name="Syncthing", type="回环探活",
         url="https://sync.shoc.zin7.de/", probe=("tcp", "127.0.0.1", 8384),
         note="文件同步 GUI/同步端口 22000"),
    dict(id="gtask", cat="services", name="gtask 进度", type="HTTP 可达",
         url="https://shoc4.zin7.de/gtask/progress",
         probe=("http", "http://127.0.0.1:18972/progress"),
         note="m1/m2/m3/hyd 队列进度"),
    dict(id="docs", cat="services", name="docs 文档", type="HTTP 可达",
         url="https://pys.shoc.zin7.de/web/docsnew/",
         probe=("http", "https://pys.shoc4.zin7.de/web/docsnew/"),
         note="语料权威在 shoc，tx 加速"),
    # 节点与代理
    dict(id="nodestab", cat="nodes", name="节点稳定性", type="Mac 实测",
         url="https://app.shoc.zin7.de/site/node-stability/",
         probe=("http", "https://app.shoc4.zin7.de/site/node-stability/"),
         note="各节点在线率/延迟/掉线历史"),
    dict(id="proxyaudit", cat="nodes", name="代理流量审计", type="日志聚合",
         url="https://pys.shoc.zin7.de/web/logwatch/proxy",
         probe=("http", "https://pys.shoc4.zin7.de/web/logwatch/proxy"),
         note="代理流量去向按客户端/域名归因"),
    dict(id="feedmon", cat="nodes", name="feed 实测监测", type="客户端上报",
         url="https://shoc4.zin7.de/web/vidlib/feed-monitor",
         probe=("http", "https://shoc4.zin7.de/web/vidlib/feed-monitor"),
         note="视频源切源决策与分源效能"),
    dict(id="speedtest", cat="nodes", name="测速", type="主动测量",
         url="https://pys.shoc.zin7.de/web/speedtest/",
         probe=("http", "https://pys.shoc4.zin7.de/web/speedtest/"),
         note="浏览器到服务器双向测速与自测趋势"),
    # 同步与备份
    dict(id="syncmon", cat="sync", name="同步监控", type="面板页",
         url="https://panel.shoc.zin7.de/sync-monitor",
         probe=("http", "http://127.0.0.1:17800/sync-monitor"),
         note="Gitea/Litestream/Syncthing 状态与调用方式"),
    dict(id="txhot", cat="sync", name="tx 增量同步", type="状态文件",
         url="", probe=("special", "txhot"),
         note="tx 主写、shoc 每分钟拉取合并 docs/health"),
    dict(id="revsync", cat="sync", name="shoc 到 debi 镜像", type="发件箱",
         url="", probe=("special", "revsync"),
         note="实时同步 outbox 与删除隔离"),
    dict(id="backup", cat="sync", name="异地冷备", type="产物时效",
         url="", probe=("special", "backup"),
         note="面板每日备份与 Gitea dump 新鲜度"),
    # 安全与日志
    dict(id="logwatch", cat="security", name="日志总览", type="日志聚合",
         url="https://pys.shoc.zin7.de/web/logwatch/",
         probe=("http", "https://pys.shoc4.zin7.de/web/logwatch/"),
         note="三台 SSH 爆破/Web 扫描/封禁名单"),
    dict(id="oom", cat="security", name="OOM 与内存压力", type="探针状态",
         url="", probe=("special", "oom"),
         note="OOM 击杀即告警，PSI 分级"),
    dict(id="failed", cat="security", name="失败服务单元", type="systemd",
         url="", probe=("special", "failed"),
         note="shoc systemctl failed 计数"),
    # 定时任务
    dict(id="timers", cat="timers", name="定时注册表", type="注册表",
         url="https://panel.shoc.zin7.de/", probe=("special", "timers"),
         note="两盒定时任务登记与启用数"),
    # 证书与域名
    dict(id="certs", cat="certs", name="TLS 证书", type="到期扫描",
         url="", probe=("special", "certs"),
         note="letsencrypt 全部证书最短剩余天数"),
    dict(id="dnsmap", cat="certs", name="域名指向", type="DNS 账本",
         url="https://app.shoc.zin7.de/web/dnsmap/",
         probe=("http", "https://app.shoc4.zin7.de/web/dnsmap/"),
         note="zin7.de 记录账本与公网指向核对"),
    # 外部监测
    dict(id="vpswatch", cat="external", name="VPS 稳定性监测", type="定时探测",
         url="https://pys.shoc.zin7.de/web/vpswatch/",
         probe=("http", "https://pys.shoc4.zin7.de/web/vpswatch/"),
         note="平台稳定性/延迟/套餐价"),
    dict(id="airportwatch", cat="external", name="机场稳定性监测", type="定时探测",
         url="https://pys.shoc.zin7.de/web/airportwatch/",
         probe=("http", "https://pys.shoc4.zin7.de/web/airportwatch/"),
         note="机场官网可达性与套餐价量"),
    dict(id="esp", cat="external", name="家庭温光监测", type="传感器",
         url="https://pys.shoc.zin7.de/web/esp-home/",
         probe=("http", "https://pys.shoc4.zin7.de/web/esp-home/"),
         note="ESP 家庭温度与光照"),
]


def _http_probe(url):
    t0 = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": "infrastatus/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            code = resp.status
            resp.read(256)
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception as e:
        return "down", "不可达：%s" % type(e).__name__
    ms = int((time.monotonic() - t0) * 1000)
    if code in (200, 204, 301, 302, 307, 308):
        return "ok", "HTTP %d · %dms" % (code, ms)
    if code in (401, 403, 404):
        return "ok", "可达（门禁 %d）· %dms" % (code, ms)
    return "warn", "HTTP %d · %dms" % (code, ms)


def _tcp_probe(host, port):
    t0 = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=3):
            pass
    except Exception as e:
        return "down", "TCP 不通：%s" % type(e).__name__
    return "ok", "TCP 通 · %dms" % int((time.monotonic() - t0) * 1000)


def _age_text(ts):
    sec = max(0, int(time.time() - ts))
    if sec < 90:
        return "%d 秒前" % sec
    if sec < 5400:
        return "%d 分钟前" % (sec // 60)
    if sec < 172800:
        return "%.1f 小时前" % (sec / 3600)
    return "%.1f 天前" % (sec / 86400)


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _special(name):
    if name == "shoc":
        load1 = os.getloadavg()[0]
        mem_avail = None
        try:
            for line in open("/proc/meminfo"):
                if line.startswith("MemAvailable:"):
                    mem_avail = int(line.split()[1]) // 1024
        except Exception:
            pass
        st = os.statvfs("/")
        free_g = st.f_bavail * st.f_frsize / 1e9
        cpu = _read_json("/srv/apphub/data/probe/cpu_state.json") or {}
        busy = cpu.get("busy_pct")
        level = "ok"
        if free_g < 2 or (mem_avail is not None and mem_avail < 200):
            level = "down"
        elif cpu.get("alert") or free_g < 5 or (busy is not None and busy > 80):
            level = "warn"
        return level, "load %.2f · 可用内存 %sMB · 磁盘可用 %.1fG · CPU %s%%" % (
            load1, mem_avail if mem_avail is not None else "?",
            free_g, busy if busy is not None else "?")
    if name == "txhot":
        p = "/srv/tx-hotbackup/state.json"
        try:
            age = time.time() - os.path.getmtime(p)
        except Exception:
            return "unknown", "状态文件缺失"
        level = "ok" if age < 300 else ("warn" if age < 3600 else "down")
        return level, "状态更新 %s" % _age_text(time.time() - age)
    if name == "revsync":
        guard = glob.glob("/srv/apphub/**/DELETE_GUARD_ALERT*", recursive=True)
        if guard:
            return "down", "删除隔离超限告警待处理"
        try:
            out = subprocess.run(
                ["systemctl", "show", "reverse-sync.service",
                 "-p", "ActiveEnterTimestamp", "-p", "ExecMainStatus",
                 "-p", "Result"],
                capture_output=True, text=True, timeout=5).stdout
            kv = dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)
        except Exception:
            return "unknown", "systemctl 不可用"
        result = kv.get("Result", "")
        when = kv.get("ActiveEnterTimestamp", "")
        level = "ok" if result in ("success", "") else "warn"
        return level, "上轮 %s · 结果 %s" % (when[5:16] or "?", result or "?")
    if name == "hwd":
        return "unknown", "shoc 直连路径不通，不作宕机判断；以 cfsm 心跳为准"
    if name == "backup":
        dumps = sorted(glob.glob("/srv/apphub/data/projects/gitea/backups/*.zip"))
        if not dumps:
            return "warn", "无 Gitea dump"
        age = time.time() - os.path.getmtime(dumps[-1])
        level = "ok" if age < 36 * 3600 else "warn"
        return level, "Gitea dump %s · 面板备份每日 11:30" % _age_text(time.time() - age)
    if name == "oom":
        d = _read_json("/srv/apphub/data/probe/oom_state.json") or {}
        if not d:
            return "unknown", "探针状态缺失"
        lvl = str(d.get("level") or "")
        level = "ok" if lvl in ("ok", "normal", "green", "") else "warn"
        if d.get("active_alert_level"):
            level = "down"
        return level, "可用内存 %sMB · Swap %s%% · PSI %s" % (
            d.get("mem_available_mb", "?"), d.get("swap_used_pct", "?"),
            d.get("psi_some_avg10", "?"))
    if name == "failed":
        try:
            out = subprocess.run(
                ["systemctl", "--failed", "--no-legend", "--plain"],
                capture_output=True, text=True, timeout=5).stdout.strip()
            units = [ln.split()[0] for ln in out.splitlines() if ln.strip()]
        except Exception:
            return "unknown", "systemctl 不可用"
        if not units:
            return "ok", "无失败单元"
        return "warn", "%d 个失败：%s" % (len(units), "、".join(units[:4]))
    if name == "timers":
        d = _read_json("/srv/apphub/data/timers/jobs.json") or {}
        jobs = d.get("jobs") or []
        if isinstance(jobs, dict):
            jobs = list(jobs.values())
        enabled = sum(1 for j in jobs
                      if isinstance(j, dict) and j.get("enabled", True))
        return "ok", "登记 %d 个 · 启用 %d 个" % (len(jobs), enabled)
    if name == "certs":
        hosts = ["pys.shoc.zin7.de", "panel.shoc.zin7.de", "app.shoc.zin7.de",
                 "html.shoc.zin7.de", "git.shoc.zin7.de", "sync.shoc.zin7.de",
                 "shoc4.zin7.de", "site.shoc.zin7.de"]
        ctx = ssl.create_default_context()
        worst = None
        ok_count = 0
        for host in hosts:
            try:
                with socket.create_connection(("127.0.0.1", 443), timeout=3) as sock:
                    with ctx.wrap_socket(sock, server_hostname=host) as tls:
                        info = tls.getpeercert()
                exp = ssl.cert_time_to_seconds(info["notAfter"])
            except Exception:
                continue
            ok_count += 1
            days = (exp - time.time()) / 86400
            if worst is None or days < worst[0]:
                worst = (days, host)
        if worst is None:
            return "unknown", "本地 TLS 探活失败"
        level = "ok" if worst[0] > 21 else ("warn" if worst[0] > 7 else "down")
        return level, "抽查 %d 个域名 · 最短 %s 剩 %.0f 天" % (ok_count, worst[1], worst[0])
    return "unknown", ""


def _probe(item):
    kind = item["probe"][0]
    try:
        if kind == "http":
            level, metric = _http_probe(item["probe"][1])
        elif kind == "tcp":
            level, metric = _tcp_probe(item["probe"][1], item["probe"][2])
        elif kind == "special":
            level, metric = _special(item["probe"][1])
        else:
            level, metric = "unknown", ""
    except Exception as e:
        level, metric = "unknown", "探针异常：%s" % type(e).__name__
    return dict(id=item["id"], cat=item["cat"], name=item["name"],
                type=item["type"], url=item["url"], note=item["note"],
                level=level, metric=metric)


def collect(force=False):
    now = time.time()
    with _cache_lock:
        if not force and _cache["data"] and now - _cache["at"] < CACHE_TTL:
            return _cache["data"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_probe, ITEMS))
    counts = {"ok": 0, "warn": 0, "down": 0, "unknown": 0}
    for r in results:
        counts[r["level"]] = counts.get(r["level"], 0) + 1
    data = {"generated_at": int(now), "counts": counts,
            "categories": [{"id": c, "name": n} for c, n in CATEGORIES],
            "items": results}
    with _cache_lock:
        _cache["at"] = now
        _cache["data"] = data
    return data


@app.route("/api/status")
def api_status():
    return jsonify(collect())


@app.route("/api/health")
def api_health():
    return jsonify({"ok": True, "service": "infrastatus"})


PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>基础设施监测</title>
<style>
:root{color-scheme:light dark}
body{margin:0;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:#f4f6f8;color:#17202a}
@media (prefers-color-scheme:dark){body{background:#12161c;color:#e6edf3}}
.wrap{max-width:1180px;margin:0 auto;padding:18px 16px 40px}
h1{font-size:22px;margin:4px 0 2px}
.sub{opacity:.65;font-size:13px;margin-bottom:14px}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:14px}
.pill{border:1px solid rgba(128,140,155,.4);border-radius:999px;padding:5px 12px;font-size:13px;background:transparent;color:inherit;cursor:pointer}
.pill.on{background:#2563eb;border-color:#2563eb;color:#fff}
.sum{margin-left:auto;font-size:13px;opacity:.8}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:12px}
.card{border:1px solid rgba(128,140,155,.35);border-radius:14px;padding:14px;background:rgba(255,255,255,.55);text-decoration:none;color:inherit;display:block}
@media (prefers-color-scheme:dark){.card{background:rgba(255,255,255,.04)}}
.top{display:flex;align-items:center;gap:8px}
.dot{width:10px;height:10px;border-radius:50%;flex:none}
.ok{background:#22c55e}.warn{background:#f59e0b}.down{background:#ef4444}.unknown{background:#9ca3af}
.name{font-weight:600;font-size:15px}
.badge{margin-left:auto;font-size:11px;opacity:.6;border:1px solid rgba(128,140,155,.4);border-radius:999px;padding:2px 8px;white-space:nowrap}
.metric{font-size:13px;margin:10px 0 4px;word-break:break-all}
.note{font-size:12px;opacity:.62;line-height:1.5}
.cat{font-size:12px;opacity:.5;margin-top:8px}
input{border:1px solid rgba(128,140,155,.4);border-radius:999px;padding:6px 12px;background:transparent;color:inherit;font-size:13px}
</style></head><body><div class="wrap">
<h1>基础设施监测</h1>
<div class="sub">导航总览：服务器资源看 cfsm（status.zin7.de），其余类型在此汇总探活并跳明细页。探活自 shoc 发出，门禁响应只证明可达。</div>
<div class="bar" id="nav"></div>
<div class="bar"><input id="q" type="search" placeholder="搜索监测项">
<button class="pill" id="refresh">刷新</button><span class="sum" id="sum">加载中…</span></div>
<div class="grid" id="grid"></div>
</div>
<script>
let DATA=null, CAT="all";
const grid=document.getElementById("grid"), nav=document.getElementById("nav"),
      sum=document.getElementById("sum"), q=document.getElementById("q");
function esc(s){return String(s||"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]))}
function renderNav(){
  const cats=[{id:"all",name:"总览"}].concat(DATA.categories);
  nav.innerHTML=cats.map(c=>'<button class="pill'+(CAT===c.id?" on":"")+'" data-cat="'+c.id+'">'+esc(c.name)+"</button>").join("");
  nav.querySelectorAll("button").forEach(b=>b.onclick=()=>{CAT=b.dataset.cat;renderNav();render()});
}
function render(){
  const kw=q.value.trim().toLowerCase();
  const catName={}; DATA.categories.forEach(c=>catName[c.id]=c.name);
  const items=DATA.items.filter(i=>(CAT==="all"||i.cat===CAT)&&
    (!kw||(i.name+i.type+i.note+i.metric).toLowerCase().includes(kw)));
  grid.innerHTML=items.map(i=>{
    const inner='<div class="top"><span class="dot '+i.level+'"></span><span class="name">'+esc(i.name)+
      '</span><span class="badge">'+esc(i.type)+'</span></div><div class="metric">'+esc(i.metric)+
      '</div><div class="note">'+esc(i.note)+'</div><div class="cat">'+esc(catName[i.cat]||i.cat)+"</div>";
    return i.url?'<a class="card" target="_blank" rel="noopener" href="'+esc(i.url)+'">'+inner+"</a>"
                :'<div class="card">'+inner+"</div>";
  }).join("")||'<div class="note">无匹配监测项</div>';
  const c=DATA.counts, t=new Date(DATA.generated_at*1000);
  sum.textContent="正常 "+c.ok+" · 警告 "+c.warn+" · 异常 "+c.down+" · 未知 "+c.unknown+
    " · "+t.toLocaleTimeString("zh-CN",{hour12:false});
}
async function load(){
  try{
    const r=await fetch("api/status",{cache:"no-store"});
    DATA=await r.json(); renderNav(); render();
  }catch(e){ sum.textContent="加载失败："+e; }
}
q.oninput=render;
document.getElementById("refresh").onclick=load;
load(); setInterval(load,60000);
</script></body></html>"""


@app.route("/")
def index():
    return PAGE, 200, {"Content-Type": "text/html; charset=utf-8",
                       "Cache-Control": "no-store"}


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "19480")))
