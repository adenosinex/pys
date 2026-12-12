import os
import sqlite3
import statistics
from datetime import date, timedelta

from flask import Flask, jsonify, request

from catalog import CATALOG, TIERS

DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data")
DB = os.path.join(DATA_DIR, "vpswatch.db")
app = Flask(__name__)
CF_PREFIXES = ("2606:4700", "172.66.", "172.67.", "104.16.", "104.17.",
               "104.18.", "104.19.", "104.20.", "104.21.", "188.114.")


def state_of(last):
    if not last or not last.get("ok"):
        return "bad"
    if last.get("http_status") in (403, 429):
        return "waf"
    if last.get("http_status") in (404, 410):
        return "warn"
    return "ok"


RANGE_PRESETS = {"24h": 1, "7d": 7, "30d": 30, "90d": 90, "365d": 365}
DEFAULT_RANGE = "30d"


def parse_range(args, min_day, max_day):
    """解析时间段参数，返回 (from_iso, to_iso, key, label)。"""
    today = date.today()
    end = min(max_day, today.isoformat()) if max_day else today.isoformat()
    key = (args.get("range") or DEFAULT_RANGE).strip()
    if key == "custom":
        try:
            fd, td = date.fromisoformat(args.get("from") or ""), date.fromisoformat(args.get("to") or "")
        except ValueError:
            key = DEFAULT_RANGE
        else:
            if fd > td:
                fd, td = td, fd
            if min_day:
                fd = max(fd, date.fromisoformat(min_day))
            td = min(td, date.fromisoformat(end))
            return fd.isoformat(), td.isoformat(), "custom", "%s ~ %s" % (fd.isoformat(), td.isoformat())
    if key == "all":
        return (min_day or end), end, "all", "全部数据"
    days = RANGE_PRESETS.get(key)
    if not days:
        key, days = DEFAULT_RANGE, RANGE_PRESETS[DEFAULT_RANGE]
    start = date.fromisoformat(end) - timedelta(days=days - 1)
    if min_day:
        start = max(start, date.fromisoformat(min_day))
    label = {"24h": "最近 24 小时", "7d": "最近 7 天", "30d": "最近 30 天",
             "90d": "最近 90 天", "365d": "最近 365 天"}.get(key, key)
    return start.isoformat(), end, key, label


def clean_ms(v):
    """延迟 <10ms 的探测异常值视为缺失（本地回环/缓存命中）。"""
    return v if (v is not None and v >= 10) else None


def range_stats(rows):
    """区间统计：以测试 IP 为准。在线率 = loss<100 的天数占比（无 loss 时用 gp_loss 兜底）。"""
    tcp = [v for v in (clean_ms(h["tcp_ms"]) for h in rows) if v is not None]
    eve = [v for v in (clean_ms(h["evening_ms"]) for h in rows) if v is not None]
    online = counted = loss_n = 0
    loss_sum = 0.0
    for h in rows:
        l = h.get("loss")
        if l is None:
            l = h.get("gp_loss")
        if l is None:
            continue
        counted += 1
        loss_sum += l
        loss_n += 1
        if l < 100:
            online += 1
    return {
        "days": len(rows),
        "online_rate": round(100 * online / counted, 1) if counted else None,
        "tcp_med": round(statistics.median(tcp)) if tcp else None,
        "evening_med": round(statistics.median(eve)) if eve else None,
        "loss_avg": round(loss_sum / loss_n, 1) if loss_n else None,
        "buy_bad_days": sum(1 for h in rows if not h.get("ok")),
    }


def load(rng_args=None):
    rows = {}
    if os.path.exists(DB):
        conn = sqlite3.connect(DB)
        conn.row_factory = sqlite3.Row
        try:
            for r in conn.execute("SELECT * FROM probes ORDER BY day"):
                rows.setdefault(r["pid"], []).append(dict(r))
            hist_bad = {}
            try:
                for r in conn.execute("SELECT pid, day, weight FROM hist_days"):
                    hist_bad.setdefault(r["pid"], {})[r["day"]] = r["weight"] if r["weight"] is not None else 1
                hist_meta = {r["pid"]: dict(r) for r in conn.execute("SELECT * FROM hist_meta")}
                hist_events = {}
                for r in conn.execute("SELECT * FROM hist_events ORDER BY day DESC"):
                    hist_events.setdefault(r["pid"], []).append(dict(r))
            except sqlite3.Error:
                hist_meta = {}
                hist_events = {}
        except sqlite3.Error:
            pass
        conn.close()
    out = []
    today = date.today()
    all_days = [h["day"] for v in rows.values() for h in v]
    rfrom, rto, rkey, rlabel = parse_range(
        rng_args or {}, min(all_days) if all_days else None,
        max(all_days) if all_days else None)
    range_info = {"key": rkey, "from": rfrom, "to": rto, "label": rlabel}
    for p in CATALOG:
        hist = rows.get(p["id"], [])
        last = hist[-1] if hist else None
        rrows = [h for h in hist if rfrom <= h["day"] <= rto]
        rstats = range_stats(rrows)
        recent365 = [h for h in hist
                   if h["day"] >= (today - timedelta(days=364)).isoformat()]
        self_days = [h for h in recent365 if h.get("loss") is not None]
        gp_days = [h for h in recent365 if h.get("gp_loss") is not None]
        win_start = (today - timedelta(days=364)).isoformat()
        meta = hist_meta.get(p["id"]) if 'hist_meta' in locals() else None
        hbad = {d: w for d, w in hist_bad.get(p["id"], {}).items() if d >= win_start} if 'hist_bad' in locals() else {}
        cov_days = 0
        if meta and meta.get("covered_from"):
            try:
                cov_days = min(365, (today - date.fromisoformat(meta["covered_from"])).days + 1)
            except ValueError:
                cov_days = 0
        transitional = cov_days >= 90
        if transitional:
            self_bad = {h["day"] for h in self_days if h["loss"] >= 100}
            unstable = sum(max(hbad.get(d, 0), 1 if d in self_bad else 0)
                           for d in set(hbad) | self_bad)
            stab = round(100 * (cov_days - unstable) / cov_days)
        elif self_days:
            stab = round(100 * sum(1 for h in self_days if h["loss"] < 100) / len(self_days))
        elif gp_days:
            stab = round(100 * sum(1 for h in gp_days if h["gp_loss"] < 100) / len(gp_days))
        else:
            stab = (round(100 * sum(h["ok"] for h in recent365) / len(recent365))
                    if recent365 else None)
        if not p.get("test"):
            stab = None
        meds = [h["tcp_ms"] for h in hist[:-1][-7:] if h["tcp_ms"]]
        gap = bool(last and last["tcp_ms"] and meds
                   and last["tcp_ms"] > statistics.median(meds) * 1.5)
        ip = (last or {}).get("ip") or ""
        sample_rows = self_days if self_days else (gp_days if gp_days else recent365)
        out.append({**p, "last": last, "stability": stab,
                    "samples": cov_days if transitional else len(sample_rows),
                    "record_start": meta["covered_from"] if transitional else (sample_rows[0]["day"] if sample_rows else None),
                    "record_end": today.isoformat() if transitional else (sample_rows[-1]["day"] if sample_rows else None),
                    "stability_source": "样本不足（无测试目标）" if not p.get("test") else ("过渡期：自测+历史事件" if transitional else ("自测（华为云）" if self_days else ("Globalping" if gp_days else "自测"))),
                    "hist_bad": round(sum(hbad.values()), 1),
                    "hist_events": hist_events.get(p["id"], []) if 'hist_events' in locals() else [],
                    "gp_samples": len(gp_days),
                    "gp_record_start": gp_days[0]["day"] if gp_days else None,
                    "gp_record_end": gp_days[-1]["day"] if gp_days else None,
                    "window_days": 365, "gap": gap,
                    "state": state_of(last),
                    "cdn": ip.startswith(CF_PREFIXES),
                    "history": rrows, "range_stats": rstats,
                    "stale": not last or last["day"] != today.isoformat()})
    return out, range_info


PAGE = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>VPS 稳定性监测</title><style>
:root{--bg:#f4f6f8;--card:#fff;--text:#111827;--muted:#64748b;--line:#e2e8f0;
--ok:#059669;--warn:#d97706;--bad:#dc2626;--accent:#2563eb}
@media(prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#1a1d24;--text:#e5e7eb;
--muted:#94a3b8;--line:#2a2e38;--accent:#60a5fa}}
*{box-sizing:border-box}body{font-family:system-ui,sans-serif;margin:0;background:var(--bg);color:var(--text)}
.wrap{max-width:1180px;margin:0 auto;padding:16px}
h1{font-size:20px;margin:4px 0 12px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px;margin-bottom:12px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px}
.kpi b{font-size:22px;font-variant-numeric:tabular-nums}
.kpi span{display:block;color:var(--muted);font-size:12px;margin-bottom:4px}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:10px 0}
.bar button,.bar select{padding:6px 10px;border:1px solid var(--line);border-radius:8px;
background:var(--card);color:var(--text);cursor:pointer}
.bar button.on{background:var(--accent);color:#fff;border-color:var(--accent)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px;display:flex;flex-direction:column;gap:8px;
cursor:pointer;transition:transform .12s,box-shadow .12s}
.card:hover{transform:translateY(-2px);box-shadow:0 6px 18px rgba(0,0,0,.08)}
.card.bad{border-left:3px solid var(--bad)}
.card.waf{border-left:3px solid var(--warn)}
.head{display:flex;justify-content:space-between;align-items:center;gap:8px}
.name{font-weight:700;font-size:16px;color:inherit;text-decoration:none;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
a.name:hover{text-decoration:underline}
.card{min-width:0}
.pkg{word-break:break-word;min-height:3.4em}
.ops{margin-top:auto}
.kpi b{word-break:break-word}
.badge{font-size:12px;padding:2px 8px;border-radius:99px;color:#fff;white-space:nowrap}
.badge.ok{background:var(--ok)}.badge.waf{background:var(--warn)}.badge.bad{background:var(--bad)}
.tags{color:var(--muted);font-size:12px;margin:4px 0 8px}
.metrics{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;text-align:center}
.metric{background:var(--bg);border-radius:8px;padding:6px 2px}
.metric b{font-size:16px;font-variant-numeric:tabular-nums;display:block}
.metric span{font-size:11px;color:var(--muted)}
.g{color:var(--ok)}.a{color:var(--warn)}.r{color:var(--bad)}
.bars{display:flex;gap:3px;margin:10px 0 4px}
.bars i{flex:1;height:16px;border-radius:3px;background:var(--line)}
.bars i.ok{background:var(--ok)}.bars i.waf{background:var(--warn)}.bars i.bad{background:var(--bad)}
.pkg{background:var(--bg);border-radius:8px;padding:6px 8px;font-size:13px;margin:8px 0}.price{font-weight:800;font-size:18px;font-variant-numeric:tabular-nums;white-space:nowrap}.price small{font-size:11px;color:var(--muted);font-weight:400}.planline{font-size:12px;color:var(--muted);margin:2px 0 6px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.specgrid{display:grid;grid-template-columns:3fr 1fr;gap:6px;margin:6px 0}.spec{background:var(--bg);border-radius:8px;padding:5px 2px;text-align:center}.spec b{display:block;font-size:13px;font-variant-numeric:tabular-nums;white-space:nowrap}.spec span{font-size:10px;color:var(--muted)}
.specband{background:var(--bg);border-radius:8px;padding:5px 8px;font-size:12.5px;text-align:center;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.dot{width:7px;height:7px;border-radius:50%;display:inline-block;flex:none}.dot.ok{background:var(--ok)}.dot.waf,.dot.warn{background:var(--warn)}.dot.bad{background:var(--bad)}
.promo{font-size:10px;background:#ffedd5;color:#c2410c;border-radius:4px;padding:1px 4px;font-weight:700;vertical-align:2px}
.price s{font-size:12px;color:var(--muted);font-weight:400}
.tags{display:flex;flex-wrap:wrap;gap:4px}.tags span{padding:2px 7px;border-radius:999px;font-size:11px;background:var(--bg);color:var(--muted)}
.tags span.t-red{background:#fee2e2;color:#b91c1c}.tags span.t-orange{background:#ffedd5;color:#c2410c}
.bars i.empty{background:var(--bg);opacity:.55}.bars i.warn{background:var(--warn)}.bars-lab{font-size:10px;color:var(--muted);align-self:center}
.metric .mdot{width:6px;height:6px;border-radius:50%;display:inline-block;margin-right:4px;vertical-align:2px}
.ops{display:flex;gap:8px;border-top:1px solid var(--line);padding-top:10px}.ops .more{margin-left:auto;color:var(--muted);font-size:12px;align-self:center}
.ops a{flex:1;text-align:center;padding:6px;border:1px solid var(--line);
border-radius:8px;color:var(--accent);text-decoration:none;font-size:13px}
.warn{color:var(--warn);font-size:12px}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line)}
th,td{padding:8px;border-bottom:1px solid var(--line);text-align:left;font-size:13px;
font-variant-numeric:tabular-nums}
.drawer{position:fixed;right:0;top:0;height:100%;width:min(420px,94vw);background:var(--card);
border-left:1px solid var(--line);padding:16px;overflow:auto;display:none;z-index:9}
.drawer.open{display:block}.drawer button{float:right}.dsec{border-top:1px solid var(--line);padding-top:8px;margin-top:10px}.dsec h3{font-size:13px;color:var(--muted);margin:0 0 6px}.drawer .tags{margin:6px 0}.drawer .metrics{margin:8px 0}.hist-events{border:1px solid var(--line);border-radius:8px;padding:8px;margin:8px 0}
.rangebar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:10px 0;padding:10px 12px;background:var(--card);border:1px solid var(--line);border-radius:12px}
.rangebar .rlabel{font-size:13px;color:var(--muted);display:inline-flex;align-items:center;gap:6px;margin-right:2px}
.rbtn{display:inline-flex;align-items:center;gap:6px;padding:6px 11px;border:1px solid var(--line);border-radius:99px;background:var(--card);color:var(--text);cursor:pointer;font-size:13px}
.rbtn svg{flex:none}
.rbtn.on{background:var(--accent);color:#fff;border-color:var(--accent)}
.rbtn.on svg{stroke:#fff}
.rangebar input[type=date]{padding:5px 8px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--text);font-size:13px}
.rsep{width:1px;height:22px;background:var(--line);margin:0 2px}
.trendcard{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;margin:12px 0}
.trendcard h2{font-size:15px;margin:0 0 4px;display:flex;align-items:center;gap:8px}
.trendcard .tsub{font-size:12px;color:var(--muted);margin-bottom:10px;line-height:1.6}
.mtabs{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0}
.mtab{display:inline-flex;align-items:center;gap:6px;padding:5px 11px;border:1px solid var(--line);border-radius:99px;background:var(--bg);color:var(--text);cursor:pointer;font-size:13px}
.mtab.on{background:var(--accent);color:#fff;border-color:var(--accent)}
.mtab.on svg{stroke:#fff}
.legend{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}
.lchip{display:inline-flex;align-items:center;gap:5px;padding:3px 9px;border:1px solid var(--line);border-radius:99px;font-size:12px;cursor:pointer;background:var(--card)}
.lchip.off{opacity:.45}
.lchip i{width:9px;height:9px;border-radius:50%;display:inline-block}
.chartwrap{position:relative}
.charttip{position:absolute;pointer-events:none;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px 10px;font-size:12px;box-shadow:0 4px 14px rgba(0,0,0,.12);display:none;z-index:5;max-width:260px;line-height:1.6}
.charttip b{font-size:13px}
.axis{font-size:10px;fill:var(--muted)}
</style></head><body><div class="wrap">
<h1>VPS 稳定性监测</h1>
<div class="kpis" id="kpis"></div>
<div class="bar" id="bar"></div>
<div class="rangebar" id="rangebar"></div>
<div id="trend"></div>
<div id="main"></div>
</div>
<div class="drawer" id="drawer"></div>
<script>
let DATA=[],RANGE={key:'30d',from:'',to:'',label:''},tier='all',onlyBad=false,sort='price',view='card';
let rangeKey='30d',customFrom='',customTo='',metric='lat',hiddenBrands=new Set();
const PALETTE=['#2563eb','#059669','#dc2626','#d97706','#7c3aed','#0891b2','#db2777','#65a30d','#ea580c','#4f46e5','#0d9488','#be123c','#9333ea','#ca8a04','#0369a1','#b91c1c','#15803d','#a16207'];
const IC={
 cal:'<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>',
 clock:'<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15.5 13.5"/></svg>',
 chart:'<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 17 9 11 13 15 21 7"/><polyline points="15 7 21 7 21 13"/></svg>',
 check:'<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>',
 gauge:'<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z"/><path d="M12 12l4.5-4.5"/><path d="M20.2 15a9 9 0 1 0-16.4 0"/></svg>',
 up:'<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 11.1V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14 9 11"/></svg>',
 loss:'<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg>'};
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
const TIERS=[['high','大厂标杆'],['mid','个人主力'],['low','超低价折腾']];
const stName={ok:'正常',waf:'触发防护',bad:'异常',warn:'链接失效'};
const egName={hwd:'华为云广州',render:'渲染出口',direct:'直连'};
function dPlan(p){return p.stock==='alt'?p.alt_plan:p.plan}
function dSpecs(p){return p.stock==='alt'?p.alt_specs:p.specs}
function dAnnual(p){return p.stock==='alt'?p.alt_annual:p.annual}
function dBuy(p){return p.stock==='alt'?p.alt_buy:p.buy}
function stockTag(p){return p.stock==='out'?' · 缺货':(p.stock==='alt'?' · 原套餐缺货':'')}
function promoTag(p){return p.promo_kind==='flash'?' · 抢购促销':(p.promo_kind==='regular'?' · 常规促销':'')}
function latCls(v){return v==null?'':(v<120?'g':(v<=220?'a':'r'))}
function fmt(v,u){return v==null?'—':v+' '+u}
function stateOf(h){if(!h||!h.ok)return'bad';if(h.http_status==403||h.http_status==429)return'waf';if(h.http_status==404||h.http_status==410)return'warn';return'ok'}
function kpis(){
 const ok=DATA.filter(p=>(p.state==='ok'||p.state==='waf')&&p.stock!=='out').length, bad=DATA.filter(p=>p.state!=='ok'), out=DATA.filter(p=>p.stock==='out');
 const tcps=DATA.map(p=>p.range_stats&&p.range_stats.tcp_med).filter(v=>v!=null);
 const https=DATA.map(p=>p.last&&p.last.http_ms).filter(v=>v!=null);
 const avg=a=>a.length?Math.round(a.reduce((x,y)=>x+y,0)/a.length):'—';
 const ups=DATA.map(p=>p.range_stats&&p.range_stats.online_rate).filter(v=>v!=null);
 const avgUp=ups.length?Math.round(ups.reduce((x,y)=>x+y,0)/ups.length):'—';
 const day=DATA.map(p=>p.last&&p.last.day).filter(Boolean).sort().pop()||'暂无';
 const eg=[...new Set(DATA.map(p=>p.last&&p.last.egress).filter(Boolean).map(e=>egName[e]||e))].join('/');
 document.getElementById('kpis').innerHTML=
  `<div class="kpi"><span>可购买</span><b>${ok} / ${DATA.length}</b></div>
   <div class="kpi"><span>缺货</span><b>${out.length?out.map(p=>p.name).join('、'):'无'}</b></div>
   <div class="kpi"><span>异常或受限</span><b>${bad.length?bad.map(p=>p.name).join('、'):'无'}</b></div>
   <div class="kpi"><span>区间平均延迟（测试 IP 中位）</span><b>${avg(tcps)} ms</b></div>
   <div class="kpi"><span>区间平均在线率（测试 IP）</span><b>${avgUp}%</b></div>
   <div class="kpi"><span>时间段 · 最近更新 · 出口</span><b>${RANGE.label||''}</b> ${day} ${eg}</div>`;
}
function toolbar(){
 const b=document.getElementById('bar');
 b.innerHTML=[['all','全部'],...TIERS].map(([v,l])=>
  `<button class="${tier===v?'on':''}" onclick="tier='${v}';render()">${l}</button>`).join('')
  +`<button class="${onlyBad?'on':''}" onclick="onlyBad=!onlyBad;render()">仅看异常</button>
   <select onchange="sort=this.value;render()">
    <option value="price" ${sort==='price'?'selected':''}>按年付价格</option>
    <option value="tcp" ${sort==='tcp'?'selected':''}>按机房延迟</option>
    <option value="http" ${sort==='http'?'selected':''}>按网站耗时</option>
    <option value="stab" ${sort==='stab'?'selected':''}>按稳定性</option></select>
   <button class="${view==='card'?'on':''}" onclick="view='card';render()">卡片</button>
   <button class="${view==='table'?'on':''}" onclick="view='table';render()">表格</button>`;
}
function sorted(list){
 const k={price:p=>dAnnual(p)??1e9,tcp:p=>(p.last&&p.last.tcp_ms)??1e9,http:p=>(p.last&&p.last.http_ms)??1e9,
  stab:p=>-(p.stability??-1)}[sort];
 return [...list].sort((a,b)=>k(a)-k(b));
}
function card(p){
 const l=p.last||{};
 const bars=p.history.map(h=>`<i class="${stateOf(h)}" title="${h.day} TCP ${h.tcp_ms??'—'}ms 状态码 ${h.http_status??'—'}"></i>`).join('');
 const sp=(dSpecs(p)||'').split(' / ');
 const specHtml=`<div class="spec"><b>${sp.slice(0,3).join(' · ')}</b><span>配置</span></div><div class="spec"><b>${sp[3]||'—'}</b><span>流量</span></div>`;
 return `<div class="card ${p.state}" onclick="detail('${p.id}')">
  <div class="head"><a class="name" href="${dBuy(p)}" target="_blank" rel="noopener" onclick="event.stopPropagation()">${p.name}</a>
  <span class="price">$${dAnnual(p)}<small>/年</small>${p.stock!=='alt'&&p.promo_annual&&p.promo_annual!==p.annual?`<small> 促销$${p.promo_annual}</small>`:''}</span>
  </div>
  <div class="planline">${dPlan(p)} · ${p.regions}${p.cdn?' · CDN 边缘':''}</div>
  <div class="specgrid">${specHtml}</div>
  <div class="metrics">
   <div class="metric"><b class="${latCls(p.range_stats&&p.range_stats.tcp_med!=null?p.range_stats.tcp_med:(l.tcp_ms??l.gp_ms))}">${fmt(p.range_stats&&p.range_stats.tcp_med!=null?p.range_stats.tcp_med:(l.tcp_ms??l.gp_ms),'ms')}</b><span>机房延迟（区间中位）</span></div>
   <div class="metric"><b>${p.range_stats&&p.range_stats.online_rate!=null?p.range_stats.online_rate+'%':(p.test?'暂无':'样本不足')}</b><span>区间在线率（测试 IP）</span></div>
  </div>
  <div class="bars">${bars}</div>
  ${p.gap?'<div class="warn">延迟明显高于近 7 天中位</div>':''}${p.stale?'<div class="warn">数据已过期</div>':''}
  <div class="tags">${p.tags}${stockTag(p)}${promoTag(p)}${p.state==='bad'?' · 站点异常':''}${p.state==='warn'?' · 链接失效':''}</div>
  <div class="ops">
  ${p.test?`<a href="https://www.itdog.cn/ping/${p.test}" target="_blank" rel="noopener" onclick="event.stopPropagation()">各地可达性</a>`:''}${p.status?`<a href="${p.status}" target="_blank" rel="noopener" onclick="event.stopPropagation()">官方状态页</a>`:''}</div></div>`;
}
function render(){
 toolbar();rangebar();trendChart();
 let list=DATA.filter(p=>(tier==='all'||p.tier===tier)&&(!onlyBad||p.state!=='ok'));
 const m=document.getElementById('main');
 if(view==='table'){
  m.innerHTML='<table><tr><th>商家</th><th>年付价</th><th>配置</th><th>流量</th><th>机房延迟</th><th>年稳定性</th><th>状态</th></tr>'
   +sorted(list).map(p=>{const l=p.last||{};const sp=(p.specs||'').split(' / ');return `<tr onclick="detail('${p.id}')"><td>${p.name}</td>
   <td><b>$${dAnnual(p)}</b>${stockTag(p)}</td><td>${sp.slice(0,3).join(' · ')}</td><td>${sp[3]||'—'}</td>
   <td class="${latCls(l.tcp_ms??l.gp_ms)}">${fmt(l.tcp_ms??l.gp_ms,'ms')}</td>
   <td>${p.stability==null?'暂无':p.stability+'%'}</td><td>${stName[p.state]}</td></tr>`}).join('')+'</table>';
  return;
 }
 m.innerHTML=TIERS.filter(([t])=>tier==='all'||tier===t).map(([t,label])=>{
  const g=sorted(list.filter(p=>p.tier===t));
  if(!g.length)return'';
  const bad=g.filter(p=>p.state!=='ok').length;
  return `<h2>${label} · ${g.length} 家 · ${bad?bad+' 家异常或受限':'全部正常'}</h2>
   <div class="grid">${g.map(card).join('')}</div>`}).join('');
}
function toggleHist(btn){const box=btn.closest('p').nextElementSibling;box.hidden=!box.hidden}
let currentDetail=null;
function detail(id){
 const d0=document.getElementById('drawer');
 if(currentDetail===id&&d0.classList.contains('open')){d0.classList.remove('open');currentDetail=null;return}
 currentDetail=id;
 const p=DATA.find(x=>x.id===id),l=p.last||{};
 const pts=p.history.filter(h=>h.tcp_ms!=null);
 const max=Math.max(...pts.map(h=>h.tcp_ms),1);
 const line=pts.map((h,i)=>`${i*26},${60-h.tcp_ms/max*55}`).join(' ');
 const d=document.getElementById('drawer');
 d.innerHTML=`<button onclick="this.parentNode.classList.remove('open');currentDetail=null">关闭</button>
  <div class="head"><span class="dot ${p.state}"></span><h2 style="margin:0">${p.name}</h2>${p.stock!=='alt'&&p.promo_annual&&p.promo_annual!==p.annual?`<span class="price">$${p.promo_annual}<small>/年</small> <s>$${p.annual}</s> <span class="promo">促</span></span>`:`<span class="price">$${dAnnual(p)}<small>/年</small></span>`}</div>
  <div class="planline">${dPlan(p)} · ${p.regions} · ${p.billing}${p.cdn?' · CDN 边缘':''}</div>
  <div class="specband">${(dSpecs(p)||'').split(' / ').join(' | ')}</div>
  <div class="tags">${(p.tags||'').split(/[,，]/).map(t=>t.trim()).filter(Boolean).map(t=>`<span class="${/无货|缺货/.test(t)?'t-red':(/促销/.test(t)?'t-orange':'')}">${t}</span>`).join('')}${p.state==='warn'?'<span class="t-red">链接失效</span>':''}</div>
  <div class="metrics">
   <div class="metric"><b><span class="mdot" style="background:${(l.tcp_ms??l.gp_ms)==null?'var(--line)':((l.tcp_ms??l.gp_ms)<=220?'var(--ok)':((l.tcp_ms??l.gp_ms)<=250?'var(--warn)':'var(--bad)'))}"></span>${fmt(l.tcp_ms??l.gp_ms,'ms')}</b><span>机房延迟</span></div>
   <div class="metric"><b>${p.stability==null?'暂无':p.stability+'%'}</b><span>年稳定性${String(p.stability_source||'').includes('过渡期')?'·预估':''}</span></div>
  </div>
  <div class="bars">${'<i class="empty"></i>'.repeat(Math.max(0,14-p.history.length))}${p.history.map(h=>`<i class="${stateOf(h)}" title="${h.day} TCP ${h.tcp_ms??'—'}ms 状态码 ${h.http_status??'—'}"></i>`).join('')}<span class="bars-lab">${RANGE.label||''}</span></div>
  <div class="dsec"><h3>监测</h3>
  <p>状态 ${stName[p.state]} · 状态码 ${l.http_status??'—'} · 出口 ${egName[l.egress]||l.egress||'—'} · 购买页 ${p.state==='bad'?'异常':(p.state==='warn'?'链接失效':'可达')}</p>
  <p>测试目标 ${p.test||'无公开测试目标（未测）'} · 解析 IP ${l.ip||'—'} · 地理位置 ${l.geo||'—'}${p.cdn?' · CDN 边缘':''}</p>
  <p>机房网络：${l.asn?`<a href="https://bgp.tools/as/${String(l.asn).replace('AS','')}" target="_blank" rel="noopener">${l.asn}</a> ${l.org||''}`:'—'}${l.ip?` · <a href="https://scamalytics.com/ip/${l.ip}" target="_blank" rel="noopener">IP 风险查询</a>`:''}</p>
  <p>线路：闲时延迟 ${l.tcp_ms==null?'—':Math.round(l.tcp_ms)+'ms'} · 晚高峰延迟 ${l.evening_ms==null?'待积累':Math.round(l.evening_ms)+'ms'} · 第三方 Globalping ${l.gp_ms==null?'不可达':l.gp_ms+'ms'}</p>
  <p>家庭宽带：闲时 ${l.home_ms==null?'待积累':Math.round(l.home_ms)+'ms'} · 晚高峰 ${l.home_evening_ms==null?'待积累':Math.round(l.home_evening_ms)+'ms'}${l.home_loss!=null?' · 丢包 '+l.home_loss+'%':''}</p></div>
  <div class="dsec"><h3>稳定性</h3>
  <p><button type="button" onclick="toggleHist(this)">年稳定性：样本 ${p.samples} 天 · 历史事件折算 ${p.hist_bad||0} 天（${(p.hist_events||[]).length?(p.hist_events||[]).length+' 个保留事件，点击展开/隐藏':'覆盖期内无停机事件'}）</button> · 记录 ${p.record_start?p.record_start+' ~ '+p.record_end:'无'} · 来源 ${p.stability_source} · 第三方样本 ${p.gp_samples} 天 · 记录 ${p.gp_record_start?p.gp_record_start+' ~ '+p.gp_record_end:'无'}</p><div class="hist-events" hidden>${(p.hist_events||[]).length?(p.hist_events||[]).map(e=>`<p>${e.day} · ${e.hours} 小时 · 折算 ${e.weight} 天 · ${e.title} · <a href="${e.url}" target="_blank" rel="noopener">来源</a></p>`).join(''):'<p>暂无保留事件</p>'}</div></div>
  <div class="dsec"><h3>购买</h3>
  <p>库存：${p.stock==='out'?'缺货（当前无法下单）':(p.stock==='alt'?'原套餐缺货，主显示为在售替代套餐':'在售')}${p.promo_kind?` · 促销类型 ${p.promo_kind==='flash'?'抢购促销（限时/补货式，需关注）':'常规促销'}`:''}${p.renewal?` · 续费 ${p.renewal}`:''}</p>
  ${p.stock==='alt'?`<p>原套餐（缺货对比）：${p.plan} · ${p.specs} · $${p.annual}/年 · <a href="${p.buy}" target="_blank" rel="noopener">原套餐链接 ↗</a>${p.alt_note?' · '+p.alt_note:''}</p>`:''}
  <p>国内购买：${p.pay||'—'} · 难度 ${p.risk||'—'}${p.note?' · '+p.note:''}</p>
  ${p.status?`<p>商家自报：<a href="${p.status}" target="_blank" rel="noopener">官方状态页</a>${p.hist?` · <a href="${p.hist}" target="_blank" rel="noopener">StatusGator 事件史</a>`:''}</p>`:''}</div>
  <div class="dsec"><h3>所选区间统计（${RANGE.label||''} · ${p.range_stats?p.range_stats.days:0} 天）</h3>
  <p>测试 IP 在线率 ${p.range_stats&&p.range_stats.online_rate!=null?p.range_stats.online_rate+'%':'—'} · 机房延迟中位 ${p.range_stats&&p.range_stats.tcp_med!=null?p.range_stats.tcp_med+' ms':'—'} · 晚高峰延迟中位 ${p.range_stats&&p.range_stats.evening_med!=null?p.range_stats.evening_med+' ms':'—'} · 平均丢包 ${p.range_stats&&p.range_stats.loss_avg!=null?p.range_stats.loss_avg+'%':'—'}</p>
  <p>购买页异常 ${p.range_stats?p.range_stats.buy_bad_days:0} 天（辅助指标，不计入在线率） · 年稳定性 ${p.stability==null?'暂无':p.stability+'%'}</p></div>
  <div class="dsec"><h3>延迟趋势（所选区间）</h3>
  <svg width="100%" height="70"><polyline points="${line}" fill="none" stroke="#2563eb" stroke-width="2"/></svg>
  <p>${p.history.map(h=>`${h.day}：${stateOf(h)} TCP ${h.tcp_ms??'—'}ms 码 ${h.http_status??'—'}`).join('<br>')}</p></div>
  <div class="ops"><a href="${dBuy(p)}" target="_blank" rel="noopener">官网购买 ↗</a>${p.test?`<a href="https://www.itdog.cn/ping/${p.test}" target="_blank" rel="noopener">ITDog ↗</a><a href="https://ping.pe/${encodeURIComponent(p.test)}" target="_blank" rel="noopener">Ping.pe ↗</a><a href="https://check-host.net/check-ping?host=${encodeURIComponent(p.test)}" target="_blank" rel="noopener">Check-Host ↗</a>`:''}</div>`;
 d.classList.add('open');
}
function rangeQuery(){
 if(rangeKey==='custom'&&customFrom&&customTo)return 'range=custom&from='+customFrom+'&to='+customTo;
 return 'range='+rangeKey;
}
function fetchData(){
 fetch('api/data?'+rangeQuery()).then(r=>r.json()).then(d=>{DATA=d.items||d;RANGE=d.range||RANGE;hiddenBrands=new Set();kpis();render();});
}
function rangebar(){
 const b=document.getElementById('rangebar');
 if(!b)return;
 const presets=[['24h','24小时','clock'],['7d','7天','cal'],['30d','30天','cal'],['90d','90天','cal'],['365d','365天','cal'],['all','全部','cal']];
 b.innerHTML='<span class="rlabel">'+IC.cal+'时间段</span>'
  +presets.map(([k,l,ic])=>'<button class="rbtn '+(rangeKey===k?'on':'')+'" onclick="setRange(\''+k+'\')">'+IC[ic]+l+'</button>').join('')
  +'<span class="rsep"></span><span class="rlabel">'+IC.clock+'自定义</span>'
  +'<input type="date" id="cf" value="'+(customFrom||RANGE.from||'')+'" min="2026-11-29">'
  +'<span style="color:var(--muted)">至</span>'
  +'<input type="date" id="ct" value="'+(customTo||RANGE.to||'')+'">'
  +'<button class="rbtn '+(rangeKey==='custom'?'on':'')+'" onclick="applyCustom()">'+IC.check+'应用</button>';
}
function setRange(k){rangeKey=k;fetchData();}
function applyCustom(){
 const f=document.getElementById('cf').value,t=document.getElementById('ct').value;
 if(!f||!t){alert('请先选起止日期');return;}
 if(f>t){alert('开始日期不能晚于结束日期');return;}
 customFrom=f;customTo=t;rangeKey='custom';fetchData();
}
function metricVal(h,m){
 if(m==='lat'){let v=(h.tcp_ms!=null&&h.tcp_ms>=10)?h.tcp_ms:null;if(v==null&&h.gp_ms!=null&&h.gp_ms>=10)v=h.gp_ms;return v;}
 if(m==='up'){let l=h.loss!=null?h.loss:h.gp_loss;return l==null?null:(l<100?100:0);}
 if(m==='loss'){return h.loss!=null?h.loss:h.gp_loss;}
 return null;
}
function toggleBrand(id){if(hiddenBrands.has(id))hiddenBrands.delete(id);else hiddenBrands.add(id);trendChart();}
function trendChart(){
 const box=document.getElementById('trend');
 if(!box)return;
 const days=[...new Set(DATA.flatMap(p=>(p.history||[]).map(h=>h.day)))].sort();
 const all=DATA.filter(p=>(tier==='all'||p.tier===tier)&&(!onlyBad||p.state!=='ok'));
 const list=all.filter(p=>!hiddenBrands.has(p.id));
 const mmax={lat:null,up:100,loss:100}[metric];
 let vals=[];
 list.forEach(p=>(p.history||[]).forEach(h=>{const v=metricVal(h,metric);if(v!=null)vals.push(v);}));
 const vmax=mmax||(vals.length?Math.max(...vals)*1.15:100);
 const W=1080,H=260,PL=44,PR=12,PT=14,PB=26;
 const X=i=>days.length<=1?PL+(W-PL-PR)/2:PL+i*(W-PL-PR)/(days.length-1);
 const Y=v=>PT+(1-v/vmax)*(H-PT-PB);
 let lines='',dots='';
 list.forEach(p=>{
  const col=PALETTE[DATA.indexOf(p)%PALETTE.length];
  const pts=(p.history||[]).map(h=>{const v=metricVal(h,metric);const i=days.indexOf(h.day);return v==null?null:[X(i),Y(v)];}).filter(Boolean);
  if(!pts.length)return;
  if(pts.length===1){dots+='<circle cx="'+pts[0][0]+'" cy="'+pts[0][1]+'" r="4" fill="'+col+'"/>';return;}
  lines+='<polyline points="'+pts.map(q=>q[0].toFixed(1)+','+q[1].toFixed(1)).join(' ')+'" fill="none" stroke="'+col+'" stroke-width="2"/>';
  dots+=pts.map(q=>'<circle cx="'+q[0]+'" cy="'+q[1]+'" r="3" fill="'+col+'"/>').join('');
 });
 const yTicks=[0,0.25,0.5,0.75,1].map(f=>{const v=Math.round(vmax*f);return '<line x1="'+PL+'" y1="'+Y(v)+'" x2="'+(W-PR)+'" y2="'+Y(v)+'" stroke="var(--line)"/><text class="axis" x="'+(PL-6)+'" y="'+(Y(v)+4)+'" text-anchor="end">'+v+'</text>';}).join('');
 const xStep=Math.max(1,Math.ceil(days.length/10));
 const xTicks=days.filter((d,i)=>i%xStep===0||i===days.length-1).map(d=>'<text class="axis" x="'+X(days.indexOf(d))+'" y="'+(H-8)+'" text-anchor="middle">'+d.slice(5)+'</text>').join('');
 box.innerHTML='<div class="trendcard"><h2>'+IC.chart+' 延迟 / 在线率 / 丢包随时间变化</h2>'
  +'<div class="tsub">时间段：'+esc(RANGE.label||'')+'（'+esc(RANGE.from||'')+' ~ '+esc(RANGE.to||'')+'）· 口径：以测试 IP 稳定性为准（延迟/在线率/丢包），购买页可达性只作辅助 · 延迟 &lt;10ms 的探测异常值已剔除 · 日粒度，一天一个点</div>'
  +'<div class="mtabs">'+[['lat','机房延迟','gauge'],['up','在线率','up'],['loss','丢包率','loss']].map(([k,l,ic])=>'<button class="mtab '+(metric===k?'on':'')+'" onclick="metric=\''+k+'\';trendChart()">'+IC[ic]+l+'</button>').join('')+'</div>'
  +'<div class="legend">'+all.map(p=>{const col=PALETTE[DATA.indexOf(p)%PALETTE.length];return '<span class="lchip '+(hiddenBrands.has(p.id)?'off':'')+'" onclick="toggleBrand(\''+p.id+'\')"><i style="background:'+col+'"></i>'+esc(p.name)+'</span>';}).join('')+'</div>'
  +'<div class="chartwrap"><svg id="trendSvg" viewBox="0 0 '+W+' '+H+'" width="100%" style="display:block">'+yTicks+xTicks+lines+dots+'<rect id="trendHit" x="'+PL+'" y="'+PT+'" width="'+(W-PL-PR)+'" height="'+(H-PT-PB)+'" fill="transparent"/></svg><div class="charttip" id="trendTip"></div></div>'
  +'<div class="tsub">点击图例可隐藏/显示对应品牌；鼠标移到折线上查看当日数值。切换上方时间段，折线范围与数值同步变化。</div></div>';
 const svg=document.getElementById('trendSvg'),tip=document.getElementById('trendTip'),hit=document.getElementById('trendHit');
 if(!svg||!hit)return;
 hit.addEventListener('mousemove',ev=>{
  const r=svg.getBoundingClientRect();
  const mx=(ev.clientX-r.left)/r.width*W;
  let bi=0,bd=1e9;
  days.forEach((d,i)=>{const dd=Math.abs(X(i)-mx);if(dd<bd){bd=dd;bi=i;}});
  const d=days[bi];
  let html='<b>'+d+'</b><br>';
  list.forEach(p=>{
   const h=(p.history||[]).find(x=>x.day===d);
   const v=h?metricVal(h,metric):null;
   const col=PALETTE[DATA.indexOf(p)%PALETTE.length];
   html+='<span style="color:'+col+'">●</span> '+esc(p.name)+'：'+(v==null?'—':(metric==='lat'?v+' ms':v+'%'))+'<br>';
  });
  tip.innerHTML=html;tip.style.display='block';
  tip.style.left=Math.min(ev.clientX-r.left+12,r.width-270)+'px';
  tip.style.top=Math.max(0,ev.clientY-r.top-10)+'px';
 });
 hit.addEventListener('mouseleave',()=>{tip.style.display='none';});
}
fetchData();
</script></body></html>"""


@app.get("/")
def index():
    return PAGE


@app.get("/api/data")
def api_data():
    items, rinfo = load(request.args)
    return jsonify({"range": rinfo, "items": items})

