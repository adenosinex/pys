# feed client monitor: collects real playback/download measurements
# from the feed page, stores them as daily jsonl under
# DATA_DIR/feed-monitor/, and renders a per-source summary.
# Added 2026-12-12. No unrelated privacy data: no titles, no full
# UA string (coarse device class only), no IP stored.
import html
import json
import os
import re
import threading
import time

_LOCK = threading.Lock()
_KEEP_DAYS = 30
_SRC_RE = re.compile(r"^[a-z0-9][a-z0-9:._-]{0,40}$")
# candidate sources always listed, zero-sample placeholder included
KNOWN_SOURCES = ("cn-cache", "shoc-zip", "debi", "blob-cache")
KNOWN_DECISIONS = ("cn", "shoc", "debi")
_NUM_FIELDS = (
    "ts", "first_frame_ms", "wait_count", "wait_ms", "play_ms",
    "width", "height", "duration_s", "bytes", "dur_ms", "mbps",
    "net_down", "net_rtt", "buf_ratio", "score_cn", "score_shoc",
    "score_debi", "cooldown_sec",
)
_STR_FIELDS = ("type", "source", "item", "quality", "net_eff", "error",
               "chosen", "reason", "from", "to", "origin_src")


def _dir(data_dir):
    d = os.path.join(data_dir, "feed-monitor")
    os.makedirs(d, exist_ok=True)
    return d


def _clean(ev):
    if not isinstance(ev, dict):
        return None
    out = {}
    for k in _STR_FIELDS:
        v = ev.get(k)
        if isinstance(v, str) and v:
            out[k] = v[:120] if k == "reason" else v[:60]
    if out.get("type") not in ("play", "resource", "decision", "switch", "probe"):
        return None
    if not _SRC_RE.match(out.get("source") or ""):
        out["source"] = "other"
    for k in ("from", "to", "chosen", "origin_src"):
        if k in out and not _SRC_RE.match(out[k]):
            del out[k]
    cand = ev.get("candidates")
    if isinstance(cand, dict):
        clean_cand = {}
        for k, v in list(cand.items())[:6]:
            if isinstance(k, str) and _SRC_RE.match(k) and \
                    isinstance(v, (str, int, float)):
                clean_cand[k] = str(v)[:40]
        if clean_cand:
            out["candidates"] = clean_cand
    for k in _NUM_FIELDS:
        v = ev.get(k)
        if isinstance(v, (int, float)) and v == v and abs(v) < 1e12:
            out[k] = round(float(v), 3)
    return out


def ingest(data_dir, payload, ua=""):
    events = payload.get("events") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        return 0
    now = time.time()
    device = "mobile" if re.search(r"Android|iPhone|iPad", ua or "") \
        else "desktop"
    rows = []
    for ev in events[:100]:
        row = _clean(ev)
        if row is None:
            continue
        row["recv_ts"] = round(now, 3)
        row["device"] = device
        rows.append(row)
    if not rows:
        return 0
    d = _dir(data_dir)
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    path = os.path.join(d, day + ".jsonl")
    with _LOCK:
        with open(path, "a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        _prune(d, now)
    return len(rows)


def _prune(d, now):
    cutoff = now - _KEEP_DAYS * 86400
    try:
        for name in os.listdir(d):
            if name.endswith(".jsonl"):
                p = os.path.join(d, name)
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
    except OSError:
        pass


def _pct(vals, q):
    if not vals:
        return None
    vals = sorted(vals)
    idx = min(len(vals) - 1, max(0, int(round(q * (len(vals) - 1)))))
    return round(vals[idx], 2)


_ORIGIN_ALIAS = {"cn": "cn-cache", "direct": "cn-cache",
                 "cn-cache": "cn-cache", "shoc": "shoc-zip",
                 "fallback": "shoc-zip", "shoc-zip": "shoc-zip",
                 "debi": "debi"}


def _norm_origin(v):
    return _ORIGIN_ALIAS.get(v or "", v if v and _SRC_RE.match(v)
                             else "unknown")


def _decision_origins(d):
    """item -> [(ts, origin)] from successful fetch decisions.

    A blob-cache hit is not fetched from nowhere: the blob was
    downloaded earlier via cn/shoc/debi, and that fetch reported a
    decision event for the same item. Historical blob plays (no
    origin_src field) are backtraced through these.
    """
    out = {}
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for name in names:
        if not name.endswith(".jsonl"):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as fh:
                lines = fh.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") != "decision" or not ev.get("item"):
                continue
            if ev.get("error") or str(ev.get("reason") or "") \
                    .endswith("-failed"):
                continue
            origin = _norm_origin(ev.get("chosen") or ev.get("source"))
            if origin == "unknown":
                continue
            ts = ev.get("ts") or ev.get("recv_ts") or 0
            out.setdefault(str(ev["item"]), []).append((ts, origin))
    for v in out.values():
        v.sort()
    return out


def _resolve_origin(ev, origins):
    """(origin, how): explicit field, else decision backtrace."""
    if ev.get("origin_src"):
        return _norm_origin(ev["origin_src"]), "explicit"
    cand = origins.get(str(ev.get("item") or "")) or []
    if not cand:
        return "unknown", "unknown"
    ts = ev.get("ts") or ev.get("recv_ts") or 0
    # decision flush can lag the fetch by seconds; allow slack
    before = [c for c in cand if c[0] <= ts + 180]
    return (before[-1][1] if before else cand[0][1]), "backtraced"


def summary(data_dir, days=7):
    days = max(1, min(30, int(days or 7)))
    d = _dir(data_dir)
    cutoff = time.time() - days * 86400
    by_src = {src: {"source": src, "plays": 0, "ff": [], "wait_plays": 0,
                     "wait_ms": 0.0, "play_ms": 0.0, "res": 0,
                     "mbps": [], "bytes": 0.0, "tao_missing": 0,
                     "errors": 0, "probes": 0} for src in KNOWN_SOURCES}
    decisions = {k: 0 for k in KNOWN_DECISIONS}
    origins = _decision_origins(d)
    blob_hits = []
    by_hour = {}
    recent = []
    total = 0
    for name in sorted(os.listdir(d)):
        if not name.endswith(".jsonl"):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as fh:
                lines = fh.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            ts = ev.get("recv_ts") or ev.get("ts") or 0
            if ts < cutoff:
                continue
            total += 1
            if ev.get("type") in ("decision", "switch"):
                k = ev.get("chosen") or ev.get("to") or \
                    ev.get("source") or "other"
                decisions[k] = decisions.get(k, 0) + 1
                recent.append(ev)
                continue
            src = ev.get("source") or "other"
            s = by_src.setdefault(src, {
                "source": src, "plays": 0, "ff": [], "wait_plays": 0,
                "wait_ms": 0.0, "play_ms": 0.0, "res": 0,
                "mbps": [], "bytes": 0.0, "tao_missing": 0,
                "errors": 0, "probes": 0})
            hour = time.strftime("%H", time.localtime(ts))
            h = by_hour.setdefault(hour, {"hour": hour, "plays": 0,
                                          "mbps": []})
            if ev.get("type") == "play":
                if src == "blob-cache":
                    blob_hits.append(ev)
                s["plays"] += 1
                h["plays"] += 1
                if ev.get("first_frame_ms") is not None:
                    s["ff"].append(ev["first_frame_ms"])
                if (ev.get("wait_count") or 0) > 0:
                    s["wait_plays"] += 1
                s["wait_ms"] += ev.get("wait_ms") or 0
                s["play_ms"] += ev.get("play_ms") or 0
                if ev.get("error"):
                    s["errors"] += 1
            elif ev.get("type") == "probe":
                s["probes"] = s.get("probes", 0) + 1
                s["bytes"] += ev.get("bytes") or 0
                if ev.get("mbps"):
                    s["mbps"].append(ev["mbps"])
                    h["mbps"].append(ev["mbps"])
                if ev.get("error"):
                    s["errors"] += 1
            elif ev.get("type") == "resource":
                s["res"] += 1
                s["bytes"] += ev.get("bytes") or 0
                if ev.get("mbps"):
                    s["mbps"].append(ev["mbps"])
                    h["mbps"].append(ev["mbps"])
                elif not ev.get("bytes"):
                    s["tao_missing"] += 1
            recent.append(ev)
    sources = []
    for s in by_src.values():
        play_min = s["play_ms"] / 60000.0
        sources.append({
            "source": s["source"], "plays": s["plays"],
            "ff_median_ms": _pct(s["ff"], 0.5),
            "ff_p75_ms": _pct(s["ff"], 0.75),
            "wait_rate": round(s["wait_plays"] / s["plays"], 3)
            if s["plays"] else None,
            "stall_s_per_min": round(s["wait_ms"] / 1000.0 / play_min, 2)
            if play_min > 0 else None,
            "res": s["res"], "mbps_median": _pct(s["mbps"], 0.5),
            "mbps_p25": _pct(s["mbps"], 0.25),
            "mbps_p75": _pct(s["mbps"], 0.75),
            "mb_total": round(s["bytes"] / 1048576.0, 1),
            "tao_missing": s["tao_missing"], "errors": s["errors"],
            "probes": s.get("probes", 0)})
    sources.sort(key=lambda x: -(x["plays"] + x["res"]))
    blob_origin = {"total": len(blob_hits), "by_origin": {},
                   "explicit": 0, "backtraced": 0, "unknown": 0}
    for ev in blob_hits:
        origin, how = _resolve_origin(ev, origins)
        blob_origin["by_origin"][origin] = \
            blob_origin["by_origin"].get(origin, 0) + 1
        blob_origin[how] += 1
    for entry in sources:
        if entry["source"] == "blob-cache":
            entry["origin_breakdown"] = blob_origin["by_origin"]
    hours = [{"hour": h["hour"], "plays": h["plays"],
              "mbps_median": _pct(h["mbps"], 0.5),
              "res": len(h["mbps"])}
             for h in (by_hour[k] for k in sorted(by_hour))]
    return {"ok": True, "days": days, "total": total,
            "sources": sources, "decisions": decisions, "hours": hours,
            "blob_origin": blob_origin,
            "recent": recent[-20:][::-1]}


_SRC_LABEL = {
    "cn-cache": "国内缓存", "shoc-zip": "shoc 本地ZIP",
    "playnow-vps": "playnow VPS转发", "playnow-direct": "playnow 直连",
    "blob-cache": "客户端缓存", "shoc-other": "shoc 其他",
    "other": "其他",
}


def _fmt(v, suffix=""):
    return "-" if v is None else "%s%s" % (v, suffix)


def events(data_dir, days=7, limit=200):
    """Recent raw events, newest first, for the monitor page log
    stream. Read-only; bounded days/limit."""
    try:
        days = max(1, min(30, int(days or 7)))
    except (TypeError, ValueError):
        days = 7
    try:
        limit = max(1, min(500, int(limit or 200)))
    except (TypeError, ValueError):
        limit = 200
    d = _dir(data_dir)
    cutoff = time.time() - days * 86400
    origins = _decision_origins(d)
    out = []
    for name in sorted(os.listdir(d), reverse=True):
        if not name.endswith(".jsonl"):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as fh:
                lines = fh.readlines()
        except OSError:
            continue
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            ts = ev.get("recv_ts") or ev.get("ts") or 0
            if ts < cutoff:
                continue
            if ev.get("type") == "play" and \
                    ev.get("source") == "blob-cache" and \
                    not ev.get("origin_src"):
                origin, how = _resolve_origin(ev, origins)
                ev["origin_src"] = origin
                ev["origin_how"] = how
            out.append(ev)
            if len(out) >= limit:
                return {"ok": True, "days": days, "events": out}
    return {"ok": True, "days": days, "events": out}


def page_html(data_dir, days=7):
    return PAGE_HTML.encode("utf-8")


PAGE_HTML = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>feed-monitor · 切源决策与实测监控</title>
<style>
:root{--bg:#f4f6f9;--panel:#ffffff;--panel2:#eef1f6;--border:#d5dce6;--soft:#e3e9f1;--text:#17202c;--muted:#637083;--accent:#1463c3;--ok:#177245;--warn:#9a6a00;--bad:#c62f3b;--sw:#7a3fd1;--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
@media (prefers-color-scheme:dark){:root{--bg:#0c1017;--panel:#131923;--panel2:#10151e;--border:#232c3b;--soft:#1b2230;--text:#e2e8f0;--muted:#8492a6;--accent:#58a6ff;--ok:#3fb950;--warn:#d29922;--bad:#f85149;--sw:#bc8cff}}
*{box-sizing:border-box}
body{margin:0;padding:14px 16px 32px;background:var(--bg);color:var(--text);font:13px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
.mono{font-family:var(--mono);font-variant-numeric:tabular-nums}
.c-ok{color:var(--ok)}.c-warn{color:var(--warn)}.c-bad{color:var(--bad)}.c-sw{color:var(--sw)}.c-muted{color:var(--muted)}
.topbar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px}
.top-left{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
h1{margin:0;font-size:15px;font-weight:600}
.pills{display:inline-flex;gap:4px}
.pill{padding:3px 9px;border:1px solid var(--border);border-radius:4px;background:var(--panel);color:var(--muted);font-size:12px;cursor:pointer;line-height:1.3}
.pill.active{background:var(--panel2);border-color:var(--accent);color:var(--text)}
.kpi-bar{display:flex;flex-wrap:wrap;gap:16px;align-items:center;padding:8px 12px;margin-bottom:12px;background:var(--panel);border:1px solid var(--border);border-radius:6px;font:12px var(--mono)}
.kpi{display:inline-flex;gap:6px;align-items:baseline}
.kpi-k{color:var(--muted)}
.kpi-v{font-weight:600;font-size:13px}
.card{background:var(--panel);border:1px solid var(--border);border-radius:6px;overflow:hidden;margin-bottom:12px}
.card-hd{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;padding:7px 12px;background:var(--panel2);border-bottom:1px solid var(--border);font-size:12px;color:var(--muted)}
.card-hd b{color:var(--text);font-weight:600}
.decision-grid{display:grid;grid-template-columns:minmax(280px,1.15fr) minmax(300px,1.35fr)}
@media (max-width:900px){.decision-grid{grid-template-columns:1fr}}
.dec-main{padding:12px 14px;border-right:1px solid var(--border);display:flex;flex-direction:column;gap:8px}
@media (max-width:900px){.dec-main{border-right:none;border-bottom:1px solid var(--border)}}
.dec-active-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.status-dot{width:8px;height:8px;border-radius:50%;background:var(--ok)}
.status-dot.warn{background:var(--warn)}
.active-name{font-size:16px;font-weight:700}
.badge{padding:1px 6px;border-radius:3px;font:11px var(--mono);border:1px solid var(--border);background:var(--panel2);color:var(--muted);white-space:nowrap}
.badge.ok{color:var(--ok)}.badge.sw{color:var(--sw)}.badge.bad{color:var(--bad)}
.why-box{padding:8px 10px;border-radius:4px;background:var(--panel2);border-left:3px solid var(--accent);font-size:12px;line-height:1.55}
.why-box.sw-border{border-left-color:var(--sw)}
.why-sub{margin-top:4px;color:var(--muted);font:11px var(--mono)}
.dec-candidates{padding:10px 12px;display:flex;flex-direction:column;gap:7px}
.cand-row{display:grid;grid-template-columns:118px 72px minmax(110px,1fr) auto;gap:8px;align-items:center;padding:6px 8px;background:var(--panel2);border:1px solid var(--soft);border-radius:4px;cursor:pointer;font-size:12px}
.cand-row.is-active{border-color:var(--accent)}
.cand-bar-bg{height:6px;background:var(--soft);border-radius:3px;overflow:hidden}
.cand-bar-fill{height:100%;border-radius:3px}
@media (max-width:600px){.cand-row{grid-template-columns:1fr auto}.cand-bar-bg{display:none}}
.stats-grid{display:grid;grid-template-columns:minmax(0,1.48fr) minmax(0,1fr);gap:12px}
@media (max-width:960px){.stats-grid{grid-template-columns:1fr}}
.wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{padding:7px 9px;text-align:right;border-bottom:1px solid var(--soft);white-space:nowrap;font-size:12px}
th{font-size:11px;font-weight:500;color:var(--muted);background:var(--panel2)}
th:first-child,td:first-child{text-align:left}
tbody tr{cursor:pointer}
tbody tr.selected{background:var(--panel2)}
.micro-bar{display:inline-block;width:42px;height:5px;margin-left:6px;background:var(--soft);border-radius:2px;vertical-align:middle;overflow:hidden}
.micro-fill{display:block;height:100%;background:var(--accent)}
.hour-tags{display:flex;flex-wrap:wrap;gap:5px;justify-content:flex-end;font:11px var(--mono)}
.h-tag{padding:1px 6px;border-radius:3px;background:var(--panel2);border:1px solid var(--border)}
.ribbon-wrap{padding:8px 12px;background:var(--panel2);border-bottom:1px solid var(--border)}
.ribbon{display:flex;height:12px;gap:1px;border:1px solid var(--border);border-radius:3px;overflow:hidden}
.r-cell{flex:1 1 2px;min-width:2px;opacity:.88}
.r-ok{background:var(--ok)}.r-warn{background:var(--warn)}.r-bad{background:var(--bad)}.r-sw{background:var(--sw)}
.ribbon-meta{display:flex;justify-content:space-between;gap:8px;margin-top:4px;font:11px var(--mono);color:var(--muted);flex-wrap:wrap}
.log-toolbar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;padding:7px 12px;background:var(--panel2);border-bottom:1px solid var(--border)}
.log-controls{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
.log-toolbar input{background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:4px;padding:3px 8px;font:12px var(--mono);width:170px}
.log-head,.log-row{display:grid;grid-template-columns:116px 72px 136px minmax(170px,1fr) minmax(190px,1.15fr);gap:8px;align-items:baseline;padding:5px 12px;font:12px/1.45 var(--mono)}
.log-head{background:var(--panel2);color:var(--muted);font-size:11px;border-bottom:1px solid var(--border)}
.log-list{max-height:520px;overflow-y:auto}
.log-row{border-bottom:1px solid var(--soft);border-left:3px solid transparent;cursor:pointer}
.lv-warn{border-left-color:var(--warn)}
.lv-bad{border-left-color:var(--bad)}
.lv-sw{border-left-color:var(--sw)}
.col-why{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
.log-raw{display:none;margin:0;padding:9px 14px;background:var(--panel2);border-bottom:1px solid var(--border);font:11px/1.45 var(--mono);white-space:pre-wrap;word-break:break-all}
.log-empty{padding:14px 12px;text-align:center;color:var(--muted);font-size:12px}
.note{margin:8px 0 0;font-size:11px;color:var(--muted);line-height:1.6}
@media (max-width:860px){.log-head{display:none}.log-row{grid-template-columns:98px 64px 1fr}.col-metrics,.col-why{grid-column:1/-1}}
</style>
</head>
<body>
<div class="topbar">
  <div class="top-left">
    <h1 id="page-title">feed 切源与实测监控</h1>
    <div class="pills" id="days-pills">
      <a class="pill" data-days="1" href="feed-monitor?days=1">1天</a>
      <a class="pill" data-days="7" href="feed-monitor?days=7">7天</a>
      <a class="pill" data-days="30" href="feed-monitor?days=30">30天</a>
    </div>
    <button class="pill" id="speed-btn" type="button" title="并发测 shoc / debi / 国内源首字节与吞吐">⚡ 手动测速</button>
  </div>
  <div style="display:flex;gap:12px;font-size:12px">
    <a href="feed">回 feed</a>
    <a id="summary-link" href="api/feed-monitor/summary?days=7">Summary JSON</a>
    <a id="events-link" href="api/feed-monitor/events?days=7&amp;limit=200">Events JSON</a>
  </div>
</div>
<div class="kpi-bar" id="kpi-bar">加载统计数据...</div>
<div class="card" id="speed-card" style="display:none">
  <div class="card-hd"><b>手动测速（并发三源，各读 512KB）</b><span id="speed-meta" class="mono">-</span></div>
  <div id="speed-rows" style="padding:8px 12px;display:flex;flex-direction:column;gap:6px"></div>
</div>
<div class="card">
  <div class="card-hd"><b>选源决策与路由说明（为何选择当前源）</b><span id="dec-mode-tag" class="mono">-</span></div>
  <div class="decision-grid">
    <div class="dec-main" id="dec-main">加载中...</div>
    <div class="dec-candidates" id="dec-candidates"></div>
  </div>
</div>
<div class="stats-grid">
  <div class="card">
    <div class="card-hd"><b>视频源整体效能对比</b><span id="src-hint">点击源行联动过滤下方日志</span></div>
    <div class="wrap"><table>
      <thead><tr><th>视频源</th><th>播放 / 占比</th><th>首帧 P50 / P75</th><th>缓冲率 / 卡顿</th><th>速度 Mbps (P25–P75)</th><th>下载 / 流量</th><th>错误</th></tr></thead>
      <tbody id="src-tbody"></tbody>
    </table></div>
  </div>
  <div class="card">
    <div class="card-hd"><b id="hour-title">时段分布（按源拆分）</b><span id="hour-hint">点击小时联动过滤日志</span></div>
    <div class="wrap"><table>
      <thead><tr><th>时段</th><th>播放</th><th>分源速度与样本</th></tr></thead>
      <tbody id="hour-tbody"></tbody>
    </table></div>
  </div>
</div>
<div class="card">
  <div class="card-hd"><b>最近具体日志（实测明细与选源依据）</b><span id="log-meta" class="mono">-</span></div>
  <div class="ribbon-wrap" id="ribbon-wrap" style="display:none">
    <div class="ribbon" id="ribbon"></div>
    <div class="ribbon-meta"><span id="ribbon-from">-</span><span>旧到新：绿正常 · 黄高首帧/缓冲 · 红报错/卡顿/慢速 · 紫切源</span><span id="ribbon-to">-</span></div>
  </div>
  <div class="log-toolbar">
    <div class="log-controls">
      <button class="pill active" data-mode="all">全部明细</button>
      <button class="pill" data-mode="switch">仅切源/选源</button>
      <button class="pill" data-mode="anomaly">仅异常</button>
      <input id="q-input" type="search" placeholder="搜索条目 / 源 / 原因...">
      <button class="pill" id="reset-filter" style="display:none">清除联动筛选</button>
    </div>
    <div class="log-controls">
      <span class="c-muted" style="font-size:11px">展示条数：</span>
      <button class="pill active" data-limit="12">最近 12 条</button>
      <button class="pill" data-limit="50">50 条</button>
      <button class="pill" data-limit="200">全部</button>
    </div>
  </div>
  <div class="log-head"><span>时间</span><span>类型</span><span>视频源 / 流向</span><span>核心实测指标</span><span>选择依据 / 判定结果</span></div>
  <div class="log-list" id="log-list"><div class="log-empty">正在拉取最近日志...</div></div>
</div>
<p class="note">测速口径：浏览器 Resource Timing 实际下载字节/耗时，客户端缓存命中不计速度；国内缓存跨域需响应头 Timing-Allow-Origin 才能测速。判定阈值：首帧超过 3s、卡顿大于 0、速度低于 1.5 Mbps、缓冲率超过 10% 标告警。点击日志行展开原始 JSON。原始日志服务端按日 jsonl 保留 30 天。</p>
<script>
"use strict";
var CFG={slowFfMs:3000,lowMbps:1.5,highBufPct:10};
var LABEL={"cn-cache":"国内缓存","shoc-zip":"shoc 本地ZIP","playnow-vps":"playnow VPS转发","playnow-direct":"playnow 直连","blob-cache":"客户端缓存","shoc-other":"shoc 其他","cn":"国内直连","shoc":"shoc","debi":"debi","other":"其他","unknown":"未知来源"};
var REASON={"foreign-fast-enough":"国外源够快，优先国外省国内流量","cn-anti-stall-fallback":"国外预测卡顿，国内直连兜底防卡","foreign-only":"无国内缓存包，只能走国外","cache_hit":"客户端缓存命中，跳过网络选源","cn_direct":"国内直连承接","fallback_from_cn":"国内不可用，回退 shoc","primary_ok":"主源正常，未触发切源"};
function label(n){return LABEL[n]||n||"unknown";}
function reasonText(r){return REASON[r]||r||"";}
function num(v){if(v===null||v===undefined||v===""||isNaN(Number(v)))return null;return Number(v);}
function esc(s){return String(s==null?"":s).replace(/[&<>"']/g,function(c){return{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c];});}
function isCache(n){return n==="blob-cache";}
function fmtMs(ms){if(ms===null)return "-";return ms>=1000?(ms/1000).toFixed(1)+"s":Math.round(ms)+"ms";}
function fmtTime(d){function p(n){return String(n).padStart(2,"0");}return p(d.getMonth()+1)+"-"+p(d.getDate())+" "+p(d.getHours())+":"+p(d.getMinutes())+":"+p(d.getSeconds());}
function median(a){if(!a.length)return null;var b=a.slice().sort(function(x,y){return x-y;});var m=Math.floor(b.length/2);return b.length%2?b[m]:(b[m-1]+b[m])/2;}
var DAYS=Number(new URLSearchParams(location.search).get("days")||7);
function $(id){return document.getElementById(id);}
var state={summary:null,events:[],hasEvents:false,mode:"all",limit:12,filterSource:null,filterHour:null,query:""};
function normalizeEvent(raw){
  var ts=num(raw.ts)||num(raw.recv_ts);
  var dt=ts?new Date(ts*1000):null;
  var type=String(raw.type||"play");
  var source=String(raw.source||"other");
  var to=raw.to||raw.chosen||null;
  var ff=num(raw.first_frame_ms);
  var waitMs=num(raw.wait_ms)||0;
  var waitCount=num(raw.wait_count)||0;
  var mbps=num(raw.mbps);
  var err=raw.error||"";
  var isSwitch=(type==="switch"||type==="decision");
  var level="ok",flags=[];
  if(type==="switch"){level="sw";flags.push("切源");}
  if(err){level="bad";flags.push("错误");}
  if(waitMs>0){level="bad";flags.push("卡顿");}
  if(mbps!==null&&mbps>0&&mbps<CFG.lowMbps&&type==="resource"){level="bad";flags.push("低速");}
  if(ff!==null&&ff>CFG.slowFfMs&&type==="play"){if(level==="ok")level="warn";flags.push("高首帧");}
  if(waitCount>0){if(level==="ok")level="warn";flags.push("缓冲");}
  var why=reasonText(raw.reason||"");
  if(type==="switch")why=(why||"切换路由")+"："+label(raw.from||source)+" → "+label(to||source)+(raw.cooldown_sec?"，冷却 "+raw.cooldown_sec+"s":"");
  else if(type==="decision")why=(why||"选源")+"，选 "+label(to||source);
  else if(type==="probe")why=(err?"主动探测失败："+err:"主动探测首字节 "+fmtMs(ff)+(mbps?"，速度 "+mbps.toFixed(2)+" Mbps":""));
  else if(!why){
    if(err)why="播放报错："+err;
    else if(waitMs>0)why="该源卡顿 "+(waitMs/1000).toFixed(1)+"s，降级候选";
    else if(ff!==null&&ff>CFG.slowFfMs)why="首帧偏高 "+fmtMs(ff)+"（含预加载等待口径）";
    else why=mbps!==null&&mbps>0?"链路稳定 "+mbps.toFixed(2)+" Mbps，维持当前源":"正常播放，未触发切源";
  }
  return{raw:raw,dt:dt,tsText:dt?fmtTime(dt):"-",hour:dt?String(dt.getHours()).padStart(2,"0")+":00":null,
    type:type,source:source,to:to,ff:ff,waitMs:waitMs,waitCount:waitCount,mbps:mbps,err:err,
    item:raw.item||"",quality:raw.quality||"",bytes:num(raw.bytes),isSwitch:isSwitch,level:level,flags:flags,why:why,
    blob:JSON.stringify(raw).toLowerCase()};
}
function renderKPI(){
  var s=state.summary;
  var plays=0,dl=0,mb=0,cache=0;
  s.sources.forEach(function(x){plays+=x.plays;dl+=x.res;mb+=x.mb_total||0;if(isCache(x.source))cache+=x.plays;});
  var sw=state.events.filter(function(e){return e.type==="switch";}).length;
  var dec=state.events.filter(function(e){return e.type==="decision";}).length;
  var bad=state.events.filter(function(e){return e.level==="bad"||e.level==="warn";}).length;
  $("page-title").textContent="feed 切源与实测监控（近 "+DAYS+" 天）";
  $("kpi-bar").innerHTML=
    kpi("总样本",s.total)+kpi("播放",plays,"本地缓存命中 "+(plays?Math.round(cache/plays*1000)/10+"%":"-"))+
    kpi("网络下载",dl,mb.toFixed(1)+" MB")+
    (state.hasEvents?kpi("切源事件",sw)+kpi("选源决策",dec)+kpi("异常记录",bad):"");
}
function kpi(k,v,sub){return '<div class="kpi"><span class="kpi-k">'+esc(k)+'</span><span class="kpi-v">'+esc(v)+'</span>'+(sub?'<span class="c-muted">('+esc(sub)+")</span>":"")+"</div>";}
function renderDecision(){
  var s=state.summary;
  var net=s.sources.filter(function(x){return !isCache(x.source);});
  var latestSwitch=null,latestDec=null,latestNet=null;
  state.events.forEach(function(e){
    if(!latestSwitch&&e.type==="switch")latestSwitch=e;
    if(!latestDec&&e.type==="decision")latestDec=e;
    if(!latestNet&&e.type!=="decision"&&e.type!=="switch"&&!isCache(e.source))latestNet=e;
  });
  var active="-",why="",detail="",badge="",dot="";
  if(latestSwitch){
    active=latestSwitch.to||latestSwitch.source;
    why=latestSwitch.why;
    detail="触发 "+latestSwitch.tsText+(latestSwitch.raw.candidates?" · 候选 "+JSON.stringify(latestSwitch.raw.candidates):"");
    badge='<span class="badge sw">切源日志</span>';
    $("dec-mode-tag").textContent="依据：最新 switch 事件";
  }else if(latestDec){
    active=latestDec.to||latestDec.source;
    why=latestDec.why;
    detail="最近决策 "+latestDec.tsText+" · 评分 ff cn="+(latestDec.raw.score_cn||"-")+"ms shoc="+(latestDec.raw.score_shoc||"-")+"ms · 窗口决策计数 "+JSON.stringify(s.decisions||{});
    badge='<span class="badge ok">决策日志</span>';
    $("dec-mode-tag").textContent="依据：最新 decision 事件";
  }else{
    var ranked=net.slice().sort(function(a,b){return b.plays-a.plays;});
    var primary=ranked[0];
    active=latestNet?latestNet.source:(primary?primary.source:"-");
    var st=null;net.forEach(function(x){if(x.source===active)st=x;});
    if(st){
      var rs=[];
      if(st.mbps_median!==null)rs.push("测速中位 "+st.mbps_median.toFixed(2)+" Mbps"+(st.mbps_median>=CFG.lowMbps?"（达标）":"（偏低）"));
      if(!st.errors&&!st.stall_s_per_min)rs.push("0 报错 / 0 卡顿");
      if(st.ff_median_ms!==null&&st.ff_median_ms>CFG.slowFfMs){rs.push("首帧中位偏高 "+fmtMs(st.ff_median_ms));dot="warn";}
      why="当前主要由「"+label(active)+"」承接："+rs.join("；")+"。";
      detail="窗口内无显式切源/决策事件，按实测推断";
    }
    badge='<span class="badge ok">实测推断</span>';
    $("dec-mode-tag").textContent="依据：聚合统计推断";
  }
  $("dec-main").innerHTML='<div class="dec-active-row"><span class="status-dot '+dot+'"></span><span class="active-name">'+esc(label(active))+"</span>"+badge+"</div>"+
    '<div class="why-box'+(latestSwitch?" sw-border":"")+'"><div>'+esc(why||"暂无足够样本")+'</div><div class="why-sub">'+esc(detail)+"</div></div>";
  var maxMbps=5;s.sources.forEach(function(x){if(x.mbps_median&&x.mbps_median>maxMbps)maxMbps=x.mbps_median;});
  $("dec-candidates").innerHTML=s.sources.map(function(src){
    var local=isCache(src.source);
    var act=src.source===active||label(src.source)===label(active);
    var bad=!local&&((src.mbps_median!==null&&src.mbps_median<CFG.lowMbps)||(src.stall_s_per_min||0)>0||src.errors>0);
    var zero=(src.plays+src.res)===0;var role=zero?'<span class="badge">暂无样本</span>':local?'<span class="badge">本地优先</span>':act?'<span class="badge ok">当前主用</span>':bad?'<span class="badge bad">低速/易卡</span>':'<span class="badge">备用</span>';
    var pct=local?100:(src.mbps_median?Math.min(100,Math.round(src.mbps_median/maxMbps*100)):0);
    var color=local?"var(--accent)":bad?"var(--bad)":"var(--ok)";
    var bo=(s.blob_origin&&s.blob_origin.by_origin)||src.origin_breakdown||{};
    var boText=local&&src.plays?(" · 来源 "+Object.keys(bo).sort(function(a,b){return bo[b]-bo[a];}).map(function(k){return label(k)+" "+bo[k];}).join("/")):"";
    var metric=zero?"0 样本 · 待实测":local?("命中 "+src.plays+" 次 · 首帧 "+fmtMs(src.ff_median_ms)+boText):
      ((src.mbps_median!==null?src.mbps_median.toFixed(2)+"M":"-")+" · 首帧 "+fmtMs(src.ff_median_ms)+" · 卡顿 "+(src.stall_s_per_min||0)+"s");
    return '<div class="cand-row'+(act?" is-active":"")+'" data-src="'+esc(src.source)+'"><b>'+esc(label(src.source))+"</b><div>"+role+'</div><div class="cand-bar-bg"><div class="cand-bar-fill" style="width:'+pct+"%;background:"+color+'"></div></div><div class="mono c-muted" style="font-size:11px;text-align:right">'+esc(metric)+"</div></div>";
  }).join("");
  bindCand();
}
function bindCand(){
  document.querySelectorAll(".cand-row").forEach(function(el){
    el.onclick=function(){var n=el.dataset.src;state.filterSource=state.filterSource===n?null:n;syncAll();};
  });
}
function renderSources(){
  var sources=state.summary.sources;
  var total=Math.max(1,sources.reduce(function(a,b){return a+b.plays;},0));
  $("src-tbody").innerHTML=sources.length?sources.map(function(s){
    var share=Math.round(s.plays/total*100);
    var buf=s.wait_rate===null?null:Math.round(s.wait_rate*100);
    return '<tr class="'+(state.filterSource===s.source?"selected":"")+'" data-src="'+esc(s.source)+'"><td><b>'+esc(label(s.source))+"</b></td>"+
      '<td class="mono">'+s.plays+' <span class="c-muted">('+share+'%)</span><span class="micro-bar"><span class="micro-fill" style="width:'+share+'%"></span></span></td>'+
      '<td class="mono"><span class="'+(s.ff_median_ms>CFG.slowFfMs?"c-bad":"")+'">'+fmtMs(s.ff_median_ms)+'</span> / <span class="c-muted">'+fmtMs(s.ff_p75_ms)+"</span></td>"+
      '<td class="mono"><span class="'+(buf>CFG.highBufPct?"c-bad":"")+'">'+(buf===null?"-":buf+"%")+'</span> / <span class="'+(s.stall_s_per_min>0?"c-bad":"c-muted")+'">'+(s.stall_s_per_min===null?"-":s.stall_s_per_min+"s")+"</span></td>"+
      '<td class="mono"><span class="'+(s.mbps_median===null?"c-muted":s.mbps_median<CFG.lowMbps?"c-bad":"c-ok")+'">'+(s.mbps_median===null?"-":s.mbps_median.toFixed(2))+"</span>"+(s.mbps_p25!==null?' <span class="c-muted">('+s.mbps_p25.toFixed(2)+"–"+s.mbps_p75.toFixed(2)+")</span>":"")+"</td>"+
      '<td class="mono">'+s.res+' <span class="c-muted">/ '+(s.mb_total||0)+"M</span></td>"+
      '<td class="mono '+(s.errors?"c-bad":"c-muted")+'">'+s.errors+"</td></tr>";
  }).join(""):'<tr><td colspan="7">暂无样本，打开 feed 刷几条后回来。</td></tr>';
  document.querySelectorAll("#src-tbody tr").forEach(function(tr){
    tr.onclick=function(){var n=tr.dataset.src;if(!n)return;state.filterSource=state.filterSource===n?null:n;syncAll();};
  });
}
function renderHours(){
  if(state.hasEvents&&state.events.length){
    var buckets={};
    state.events.forEach(function(e){
      if(!e.hour)return;
      var b=buckets[e.hour]||(buckets[e.hour]={plays:0,bySrc:{},sw:0});
      if(e.type==="switch")b.sw++;
      if(e.type==="play")b.plays++;
      if(e.type==="resource"&&e.mbps>0){(b.bySrc[e.source]=b.bySrc[e.source]||[]).push(e.mbps);}
    });
    var hours=Object.keys(buckets).sort();
    $("hour-tbody").innerHTML=hours.map(function(h){
      var info=buckets[h],tags=[];
      Object.keys(info.bySrc).forEach(function(src){
        var m=median(info.bySrc[src]);
        tags.push('<span class="h-tag">'+esc(label(src))+' <b class="'+(m<CFG.lowMbps?"c-bad":"c-ok")+'">'+m.toFixed(2)+"M</b>("+info.bySrc[src].length+")</span>");
      });
      if(info.sw)tags.push('<span class="h-tag c-sw">切源×'+info.sw+"</span>");
      return '<tr class="'+(state.filterHour===h?"selected":"")+'" data-hour="'+esc(h)+'"><td class="mono"><b>'+esc(h)+'</b></td><td class="mono">'+info.plays+'</td><td><div class="hour-tags">'+(tags.join("")||'<span class="c-muted">仅缓存/无测速</span>')+"</div></td></tr>";
    }).join("");
  }else{
    $("hour-tbody").innerHTML=state.summary.hours.map(function(h){
      return '<tr data-hour="'+esc(h.hour)+':00"><td class="mono"><b>'+esc(h.hour)+':00</b></td><td class="mono">'+h.plays+'</td><td class="mono">'+(h.mbps_median===null?"-":h.mbps_median.toFixed(2)+" Mbps")+' <span class="c-muted">('+h.res+" 样本)</span></td></tr>";
    }).join("");
  }
  document.querySelectorAll("#hour-tbody tr").forEach(function(tr){
    tr.onclick=function(){var h=tr.dataset.hour;state.filterHour=state.filterHour===h?null:h;syncAll();};
  });
}
function filtered(){
  var q=state.query.trim().toLowerCase();
  return state.events.filter(function(e){
    if(state.filterSource&&e.source!==state.filterSource&&e.to!==state.filterSource)return false;
    if(state.filterHour&&e.hour!==state.filterHour)return false;
    if(state.mode==="switch"&&!e.isSwitch)return false;
    if(state.mode==="anomaly"&&e.level==="ok")return false;
    if(q&&e.blob.indexOf(q)<0&&e.why.toLowerCase().indexOf(q)<0)return false;
    return true;
  });
}
function renderLogs(){
  if(!state.hasEvents){
    $("log-meta").textContent="events 接口未接入";
    $("log-list").innerHTML='<div class="log-empty">events 接口加载失败，统计区仍可用。</div>';
    return;
  }
  var matched=filtered(),shown=matched.slice(0,state.limit);
  if(matched.length){
    $("ribbon-wrap").style.display="block";
    var chrono=matched.slice().reverse().slice(-150);
    $("ribbon").innerHTML=chrono.map(function(e){
      return '<div class="r-cell r-'+e.level+'" title="'+esc(e.tsText+" | "+label(e.source)+" | "+e.why)+'"></div>';
    }).join("");
    $("ribbon-from").textContent=chrono[0].tsText;
    $("ribbon-to").textContent=chrono[chrono.length-1].tsText;
  }else $("ribbon-wrap").style.display="none";
  $("log-meta").textContent="显示 "+shown.length+" 条 · 匹配 "+matched.length+" / 已加载 "+state.events.length;
  if(!shown.length){$("log-list").innerHTML='<div class="log-empty">当前筛选无匹配日志</div>';return;}
  $("log-list").innerHTML=shown.map(function(e){
    var route=e.type==="switch"?label(e.raw.from||e.source)+" → "+label(e.to||e.source):(e.source==="blob-cache"&&e.raw.origin_src?label(e.source)+" ← "+label(e.raw.origin_src):label(e.source));
    var m=[];
    if(e.ff!==null)m.push("首帧="+fmtMs(e.ff));
    if(e.mbps!==null&&e.mbps>0)m.push("速度="+e.mbps.toFixed(2)+"M");
    if(e.waitMs>0)m.push("卡顿="+(e.waitMs/1000).toFixed(1)+"s");
    if(e.waitCount>0)m.push("缓冲="+e.waitCount);
    if(e.bytes)m.push((e.bytes/1048576).toFixed(1)+"MB");
    if(e.quality)m.push(e.quality);
    if(e.item)m.push(e.item);
    var tc=e.type==="switch"?"c-sw":e.level==="bad"?"c-bad":e.level==="warn"?"c-warn":"c-muted";
    return '<div class="log-row lv-'+e.level+'" data-toggle="1"><span class="c-muted">'+esc(e.tsText)+'</span><span class="'+tc+'">'+esc(e.type.toUpperCase())+"</span><span>"+esc(route)+'</span><span class="col-metrics">'+esc(m.join(" · ")||"-")+'</span><span class="col-why">'+esc(e.why)+"</span></div>"+
      '<pre class="log-raw">'+esc(JSON.stringify(e.raw,null,2))+"</pre>";
  }).join("");
  document.querySelectorAll("[data-toggle]").forEach(function(row){
    row.onclick=function(){var pre=row.nextElementSibling;pre.style.display=pre.style.display==="block"?"none":"block";};
  });
}
function syncAll(){
  var has=Boolean(state.filterSource||state.filterHour||state.query);
  $("reset-filter").style.display=has?"inline-block":"none";
  $("src-hint").textContent=state.filterSource?"已锁定源："+label(state.filterSource):"点击源行联动过滤下方日志";
  $("hour-hint").textContent=state.filterHour?"已锁定小时："+state.filterHour:"点击小时联动过滤日志";
  renderSources();renderHours();renderLogs();
}
document.querySelectorAll("[data-mode]").forEach(function(btn){
  btn.onclick=function(){
    document.querySelectorAll("[data-mode]").forEach(function(b){b.classList.remove("active");});
    btn.classList.add("active");state.mode=btn.dataset.mode;renderLogs();
  };
});
document.querySelectorAll("[data-limit]").forEach(function(btn){
  btn.onclick=function(){
    document.querySelectorAll("[data-limit]").forEach(function(b){b.classList.remove("active");});
    btn.classList.add("active");state.limit=Number(btn.dataset.limit);renderLogs();
  };
});
$("q-input").oninput=function(e){state.query=e.target.value;syncAll();};
$("reset-filter").onclick=function(){state.filterSource=null;state.filterHour=null;state.query="";$("q-input").value="";syncAll();};
function boot(){
  $("summary-link").href="api/feed-monitor/summary?days="+DAYS;
  $("events-link").href="api/feed-monitor/events?days="+DAYS+"&limit=200";
  document.querySelectorAll("#days-pills .pill").forEach(function(el){
    if(Number(el.dataset.days)===DAYS)el.classList.add("active");
  });
  Promise.allSettled([
    fetch("api/feed-monitor/summary?days="+DAYS).then(function(r){if(!r.ok)throw r.status;return r.json();}),
    fetch("api/feed-monitor/events?days="+DAYS+"&limit=200").then(function(r){if(!r.ok)throw r.status;return r.json();})
  ]).then(function(res){
    if(res[0].status!=="fulfilled"){$("kpi-bar").textContent="Summary 接口加载失败";return;}
    state.summary=res[0].value;
    if(res[1].status==="fulfilled"){
      state.events=(res[1].value.events||[]).map(normalizeEvent);
      state.hasEvents=true;
    }
    renderKPI();renderDecision();syncAll();
  });
}

/* manual speed test (user ruling 2026-12-13): button on this page
   concurrently probes shoc / debi / cn with a 512KB capped read of
   a real stream item, shows first-byte + throughput immediately,
   reports probe events into monitor stats and updates the feed
   EWMA scores in localStorage (same origin) so selection uses it. */
var speedBusy=false;
function speedRender(rows){
  var best=null;
  rows.forEach(function(r){if(r.ok&&(!best||r.mbps>best.mbps))best=r;});
  $("speed-rows").innerHTML=rows.map(function(r){
    var st=r.done?(r.ok?'<span class="c-ok">完成</span>'+(best===r?' <span class="badge ok">最快</span>':'')
      :'<span class="c-bad">失败 '+esc(r.err||"")+'</span>')
      :'<span class="c-muted">测速中…</span>';
    return '<div class="cand-row" style="cursor:default">'
      +'<b>'+esc(r.label)+'</b><div>'+st+'</div>'
      +'<div class="cand-bar-bg"><div class="cand-bar-fill" style="width:'
      +(r.ok?Math.min(100,Math.round(r.mbps/6*100)):0)+'%;background:'
      +(r.ok?"var(--ok)":"var(--bad)")+'"></div></div>'
      +'<div class="mono c-muted" style="font-size:11px;text-align:right">'
      +(r.done&&r.ok?("首字节 "+fmtMs(r.ff)+" · "+r.mbps.toFixed(2)+" Mbps · "
        +Math.round(r.bytes/1024)+"KB"):"-")+'</div></div>';
  }).join("");
}
async function speedRead(makeReq){
  var ctl=new AbortController();
  var killer=setTimeout(function(){ctl.abort();},12000);
  var t0=performance.now(),ff=0,got=0;
  try{
    var r=await makeReq(ctl.signal);
    ff=performance.now()-t0;
    if(!r.ok)throw new Error("HTTP "+r.status);
    var ct=r.headers.get("Content-Type")||"";
    if(ct.indexOf("text/html")>=0)throw new Error("登录页");
    var reader=r.body&&r.body.getReader?r.body.getReader():null;
    if(reader){
      while(got<524288){
        var step=await reader.read();
        if(step.done)break;
        got+=step.value.length;}
      try{reader.cancel();}catch(e){}
    }else{got=(await r.blob()).size;}
    if(got<16384)throw new Error("short "+got);
    var secs=Math.max(0.05,(performance.now()-t0)/1000);
    return {ok:true,ff:ff,mbps:got*8/secs/1e6,bytes:got};
  }catch(e){
    return {ok:false,ff:ff,mbps:0,bytes:got,
      err:String(e&&e.message||e).slice(0,40)};
  }finally{clearTimeout(killer);}
}
function speedScore(key,res){
  try{
    var sc=JSON.parse(localStorage.getItem("vidlibSrcScore")||"null");
    if(!sc||!sc[key])return;
    var s=sc[key];
    if(res.ok){s.ok=(s.ok||0)+1;
      if(res.ff>0)s.ff=s.ff*0.65+res.ff*0.35;
      if(res.mbps>0)s.mbps=s.mbps*0.65+res.mbps*0.35;
      s.fail=Math.max(0,(s.fail||0)-0.5);}
    else{s.fail=(s.fail||0)+1;s.ff=s.ff*0.7+9000*0.3;}
    s.at=Date.now();
    localStorage.setItem("vidlibSrcScore",JSON.stringify(sc));
  }catch(e){}
}
async function manualSpeed(){
  if(speedBusy)return;
  speedBusy=true;
  var btn=$("speed-btn");btn.disabled=true;btn.textContent="⚡ 测速中…";
  $("speed-card").style.display="block";
  var rows=[{key:"shoc",label:"shoc 本地ZIP",src:"shoc-zip",done:false},
            {key:"debi",label:"debi",src:"debi",done:false},
            {key:"cn",label:"国内缓存",src:"cn-cache",done:false}];
  speedRender(rows);
  try{
    var d=await (await fetch("api/feed?mode=random&seen=all&src=vpsod"
      +"&channel=orig&limit=12&seed="+Math.floor(Math.random()*1e9))).json();
    var cn=d.cn||null,items=d.items||[];
    var it=items.find(function(x){return x.stream
        &&x.stream.indexOf("api/")===0&&x.cn_pack
        &&cn&&(cn.packs||[]).indexOf(x.cn_pack)>=0;})
      ||items.find(function(x){return x.stream
        &&x.stream.indexOf("api/")===0;});
    if(!it)throw new Error("无可用条目");
    $("speed-meta").textContent="条目 "+String(it.id||"")+" · "
      +new Date().toLocaleTimeString();
    var debiBase=(cn&&cn.debi_base)||"https://debi.zin7.de/web/vidlib/";
    var jobs={
      shoc:function(sig){return fetch(it.stream,
        {headers:{Range:"bytes=0-524287"},cache:"no-store",signal:sig});},
      debi:function(sig){return fetch(debiBase+it.stream,
        {credentials:"include",cache:"no-store",signal:sig});},
      cn:function(sig){
        if(!cn||!cn.ok||!it.cn_pack)
          return Promise.reject(new Error("无国内缓存"));
        return fetch(cn.base+"/play",{method:"POST",signal:sig,
          headers:{"Content-Type":"application/json"},
          body:JSON.stringify({token:cn.token,pack_key:it.cn_pack,
            member:it.cn_member})});}
    };
    await Promise.all(rows.map(async function(r){
      var res=await speedRead(jobs[r.key]);
      Object.assign(r,res);r.done=true;
      speedRender(rows);speedScore(r.key,res);
    }));
    var events=rows.map(function(r){return {type:"probe",source:r.src,
      reason:r.ok?"manual_probe_ok":"manual_probe_fail",
      first_frame_ms:Math.round(r.ff||0),
      mbps:Math.round((r.mbps||0)*1000)/1000,bytes:r.bytes||0,
      error:r.err||"",ts:Date.now()/1000};});
    await fetch("api/feed-monitor",{method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({events:events})}).catch(function(){});
    boot();
  }catch(e){
    $("speed-meta").textContent="测速失败："+String(e&&e.message||e);
  }finally{
    speedBusy=false;btn.disabled=false;btn.textContent="⚡ 手动测速";
  }
}
$("speed-btn").onclick=manualSpeed;
boot();
</script>
</body>
</html>
'''


CLIENT_JS = r"""
<script>
(function(){
"use strict";
var QKEY="vidlibFeedMonQ",queue=[];
try{queue=JSON.parse(localStorage.getItem(QKEY)||"[]");}catch(e){queue=[];}
function saveQ(){try{localStorage.setItem(QKEY,JSON.stringify(queue.slice(-200)));}catch(e){}}
function netInfo(){
  var c=navigator.connection||{};
  return {net_eff:c.effectiveType||"",net_down:c.downlink||0,net_rtt:c.rtt||0};}
function classify(u){
  if(!u)return "other";
  if(u.indexOf("blob:")===0)return "blob-cache";
  if(u.indexOf("101.43.84.79")>=0||u.indexOf("txs6.zin7.de")>=0||u.indexOf("/vidlib/play")>=0)return "cn-cache";
  if(u.indexOf("debi4.zin7.de")>=0||u.indexOf("debi.zin7.de")>=0)return "debi";
  if(u.indexOf("zipplay")>=0)return "shoc-zip";
  if(u.indexOf("pndirect")>=0)return "playnow-direct";
  if(u.indexOf("pnplay")>=0)return "playnow-vps";
  try{var h=new URL(u,location.href).host;
    if(h===location.host)return "shoc-other";
    return "other:"+h;}catch(e){return "other";}}
function push(ev){
  ev.ts=Date.now()/1000;
  var n=netInfo();for(var k in n)ev[k]=n[k];
  queue.push(ev);if(queue.length>200)queue=queue.slice(-200);
  saveQ();if(queue.length>=20)flush(false);}
var flushing=false;
function flush(beacon){
  if(!queue.length||flushing)return;
  var batch=queue.slice(0,100);
  var body=JSON.stringify({events:batch});
  if(beacon&&navigator.sendBeacon){
    if(navigator.sendBeacon("api/feed-monitor",
        new Blob([body],{type:"application/json"}))){
      queue=queue.slice(batch.length);saveQ();}
    return;}
  flushing=true;
  fetch("api/feed-monitor",{method:"POST",keepalive:true,
    headers:{"Content-Type":"application/json"},body:body})
    .then(function(r){if(r.ok){queue=queue.slice(batch.length);saveQ();}})
    .catch(function(){})
    .finally(function(){flushing=false;});}
setInterval(function(){flush(false);},15000);
document.addEventListener("visibilitychange",function(){
  if(document.hidden){finalizeAll();flush(true);}});
window.addEventListener("pagehide",function(){finalizeAll();flush(true);});
/* download speed from Resource Timing */
try{
  var po=new PerformanceObserver(function(list){
    list.getEntries().forEach(function(en){
      var u=en.name||"";
      if(!/zipplay|pnplay|pndirect|101\.43\.84\.79|txs6\.zin7\.de|\/vidlib\/play|odplay/.test(u))return;
      var bytes=en.transferSize||0,dur=en.duration||0;
      if(bytes>0&&bytes<65536)return;
      var rsrc=classify(u);
      push({type:"resource",source:rsrc,bytes:bytes,
        reason:rsrc==="cn-cache"?"cn_direct":"primary_ok",
        dur_ms:Math.round(dur),
        mbps:(bytes>0&&dur>50)?Math.round(bytes*8/dur)/1000:0});
    });});
  po.observe({type:"resource",buffered:true});
}catch(e){}
/* per-video playback session */
var sessions=new WeakMap(),live=new Set();
function quality(h){
  if(h>=2160)return "4K";if(h>=1080)return "1080p";
  if(h>=720)return "720p";if(h>=480)return "480p";return "SD";}
function startSession(v){
  var sec=v.closest?v.closest(".slide"):null;
  var it=sec&&sec._item?sec._item:{};
  var s={t0:performance.now(),src:v.currentSrc||v.src||"",it:it,
    source:classify(v.currentSrc||v.src||""),item:String(it.id||""),
    ff:null,playAt:0,waitCount:0,waitMs:0,waitSince:0,playMs:0,playSince:0,
    played:false,error:"",timer:0};
  sessions.set(v,s);live.add(v);
  s.timer=setTimeout(function(){finalize(v);},45000);
  return s;}
function finalize(v){
  var s=sessions.get(v);if(!s)return;
  sessions.delete(v);live.delete(v);clearTimeout(s.timer);
  var now=performance.now();
  if(s.playSince)s.playMs+=now-s.playSince;
  if(s.waitSince)s.waitMs+=now-s.waitSince;
  if(!s.played&&!s.error)return;
  /* A blob hit was fetched earlier via cn/shoc/debi; feed marks
     the fetch channel in it._cn (persisted in the cache manifest
     across sessions). Attribute the hit to that origin instead of
     presenting client cache as a fourth fetch channel. */
  var curSrc=v.currentSrc||v.src||s.src||"";
  var isBlob=curSrc.indexOf("blob:")===0||s.source==="blob-cache";
  var originMap={"direct":"cn-cache","fallback":"shoc-zip",
    "shoc":"shoc-zip","debi":"debi"};
  var origin=(s.it&&originMap[s.it._cn])||"unknown";
  if(isBlob)s.source="blob-cache";
  else if(s.it&&s.it._cn==="direct")s.source="cn-cache";
  else if(s.it&&s.it._cn==="fallback")s.source="shoc-zip";
  if(!isBlob)origin=s.source;
  var buf=0;
  try{if(v.buffered.length&&v.duration>0)
    buf=Math.round(v.buffered.end(v.buffered.length-1)/v.duration*1000)/1000;
  }catch(e){}
  var rsn=s.source==="blob-cache"?"cache_hit":
    s.source==="cn-cache"?"cn_direct":
    (s.it&&s.it._cn==="fallback")?"fallback_from_cn":"primary_ok";
  push({type:"play",source:s.source,origin_src:origin,item:s.item,reason:rsn,
    first_frame_ms:(s.ff===null?null:Math.round(s.ff)),
    wait_count:s.waitCount,wait_ms:Math.round(s.waitMs),
    play_ms:Math.round(s.playMs),
    width:v.videoWidth||0,height:v.videoHeight||0,
    quality:quality(v.videoHeight||0),
    duration_s:Math.round((v.duration||0)*10)/10,
    buf_ratio:buf,error:s.error});}
function finalizeAll(){Array.from(live).forEach(finalize);}
["loadstart","play","playing","waiting","pause","ended","emptied","error"]
.forEach(function(type){
  document.addEventListener(type,function(e){
    var v=e.target;
    if(!v||v.tagName!=="VIDEO"||!v.classList.contains("fgvideo"))return;
    var s=sessions.get(v);
    if(type==="loadstart"){
      if(s&&s.src!==(v.currentSrc||v.src||""))finalize(v);
      if(!sessions.get(v))startSession(v);
      return;}
    if(!s)s=startSession(v);
    var now=performance.now();
    if(type==="play"){
      /* ff caliber: user-perceived wait starts at play intent
         (activate), not at prefetch loadstart which may sit in
         the ahead queue for seconds before the user arrives */
      if(s.ff===null&&!s.playAt)s.playAt=now;
    }else if(type==="playing"){
      if(s.ff===null)s.ff=now-Math.max(s.t0,s.playAt||0);
      if(s.waitSince){s.waitMs+=now-s.waitSince;s.waitSince=0;}
      if(!s.playSince)s.playSince=now;
      s.played=true;
      s.source=classify(v.currentSrc||v.src||s.src);
    }else if(type==="waiting"){
      if(s.played&&!s.waitSince){s.waitCount++;s.waitSince=now;}
    }else if(type==="pause"){
      if(s.playSince){s.playMs+=now-s.playSince;s.playSince=0;}
    }else if(type==="ended"||type==="emptied"){
      finalize(v);
    }else if(type==="error"){
      s.error="media_error";finalize(v);}
  },true);});
/* entry link in topbar */
try{
  var bar=document.getElementById("topbar");
  if(bar){var a=document.createElement("a");
    a.href="feed-monitor";a.target="_blank";a.rel="noopener";
    a.textContent="📊";a.title="feed 实测监测（新页面）";
    a.style.cssText="pointer-events:auto;width:42px;text-align:center;"+
      "font-size:19px;line-height:42px;text-shadow:0 1px 4px rgba(0,0,0,.7)";
    bar.appendChild(a);}
}catch(e){}
flush(false);
})();
</script>
"""


def inject(body):
    if isinstance(body, str):
        body = body.encode("utf-8")
    marker = b"</body>"
    if marker in body and b"vidlibFeedMonQ" not in body:
        body = body.replace(marker, CLIENT_JS.encode("utf-8") + marker, 1)
    return body
