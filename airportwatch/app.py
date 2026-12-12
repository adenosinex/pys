import os
import sqlite3
import statistics
from datetime import date, timedelta

from flask import Flask, jsonify

from catalog import CATALOG, TIERS

DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data")
DB = os.path.join(DATA_DIR, "airportwatch.db")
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


def load():
    rows = {}
    if os.path.exists(DB):
        conn = sqlite3.connect(DB)
        conn.row_factory = sqlite3.Row
        try:
            for r in conn.execute("SELECT * FROM probes ORDER BY day"):
                rows.setdefault(r["pid"], []).append(dict(r))
        except sqlite3.Error:
            pass
        conn.close()
    out = []
    today = date.today()
    for p in CATALOG:
        hist = rows.get(p["id"], [])
        last = hist[-1] if hist else None
        recent365 = [h for h in hist
                     if h["day"] >= (today - timedelta(days=364)).isoformat()]
        # 稳定性只按每日探测行计算：机场没有公开 status 页可抓历史事件。
        # ok=1 的天数占比；无样本则为 None。
        if recent365:
            stab = round(100 * sum(h["ok"] for h in recent365) / len(recent365))
        else:
            stab = None
        if not p.get("host"):
            stab = None
        meds = [h["tcp_ms"] for h in hist[:-1][-7:] if h["tcp_ms"]]
        gap = bool(last and last["tcp_ms"] and meds
                   and last["tcp_ms"] > statistics.median(meds) * 1.5)
        ip = (last or {}).get("ip") or ""
        out.append({**p, "last": last, "stability": stab,
                    "samples": len(recent365),
                    "record_start": recent365[0]["day"] if recent365 else None,
                    "record_end": recent365[-1]["day"] if recent365 else None,
                    "stability_source": ("未配置域名，未监测" if not p.get("host")
                                         else ("官网探测" if recent365 else "暂无样本")),
                    "gp_samples": len([h for h in recent365 if h.get("gp_ms") is not None]),
                    "gp_record_start": next((h["day"] for h in recent365 if h.get("gp_ms") is not None), None),
                    "gp_record_end": next((h["day"] for h in reversed(recent365) if h.get("gp_ms") is not None), None),
                    "window_days": 365, "gap": gap,
                    # 无 host → 未监测；有 host 但从未探测过 → 未知（不要误报为“异常”）。
                    "state": ("unknown" if not p.get("host")
                              else (state_of(last) if last else "unknown")),
                    "cdn": ip.startswith(CF_PREFIXES),
                    "history": hist[-14:],
                    "stale": not last or last["day"] != today.isoformat()})
    return out


PAGE = r"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>机场稳定性监测</title><style>
:root{--bg:#f4f6f8;--card:#fff;--text:#111827;--muted:#64748b;--line:#e2e8f0;
--ok:#059669;--warn:#d97706;--bad:#dc2626;--accent:#2563eb}
@media(prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#1a1d24;--text:#e5e7eb;
--muted:#94a3b8;--line:#2a2e38;--accent:#60a5fa}}
*{box-sizing:border-box}body{font-family:system-ui,sans-serif;margin:0;background:var(--bg);color:var(--text)}
.wrap{max-width:1180px;margin:0 auto;padding:16px}
h1{font-size:20px;margin:4px 0 12px}
.notice{background:#fffbeb;border:1px solid #fcd34d;border-radius:12px;padding:12px 14px;
font-size:13px;line-height:1.7;margin-bottom:12px;color:#78350f}
@media(prefers-color-scheme:dark){.notice{background:#292524;border-color:#57534e;color:#fde68a}}
.notice b{color:#b45309}
@media(prefers-color-scheme:dark){.notice b{color:#fbbf24}}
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
.card.unknown{border-left:3px solid var(--line)}
.head{display:flex;justify-content:space-between;align-items:center;gap:8px}
.name{font-weight:700;font-size:16px;color:inherit;text-decoration:none;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
a.name:hover{text-decoration:underline}
.card{min-width:0}
.pkg{word-break:break-word;min-height:3.4em}
.ops{margin-top:auto}
.kpi b{word-break:break-word}
.badge{font-size:12px;padding:2px 8px;border-radius:99px;color:#fff;white-space:nowrap}
.badge.ok{background:var(--ok)}.badge.waf{background:var(--warn)}.badge.bad{background:var(--bad)}
.badge.unknown{background:var(--muted)}
.tags{color:var(--muted);font-size:12px;margin:4px 0 8px}
.metrics{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;text-align:center}
.metric{background:var(--bg);border-radius:8px;padding:6px 2px}
.metric b{font-size:16px;font-variant-numeric:tabular-nums;display:block}
.metric span{font-size:11px;color:var(--muted)}
.g{color:var(--ok)}.a{color:var(--warn)}.r{color:var(--bad)}
.bars{display:flex;gap:3px;margin:10px 0 4px}
.bars i{flex:1;height:16px;border-radius:3px;background:var(--line)}
.bars i.ok{background:var(--ok)}.bars i.waf{background:var(--warn)}.bars i.bad{background:var(--bad)}
.pkg{background:var(--bg);border-radius:8px;padding:6px 8px;font-size:13px;margin:8px 0}.price{font-weight:800;font-size:18px;font-variant-numeric:tabular-nums;white-space:nowrap}.price small{font-size:11px;color:var(--muted);font-weight:400}.planline{font-size:12px;color:var(--muted);margin:2px 0 6px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.specgrid{display:grid;grid-template-columns:1fr 1fr;gap:6px;margin:6px 0}.spec{background:var(--bg);border-radius:8px;padding:5px 2px;text-align:center}.spec b{display:block;font-size:15px;font-variant-numeric:tabular-nums;white-space:nowrap}.spec span{font-size:10px;color:var(--muted)}
.specband{background:var(--bg);border-radius:8px;padding:5px 8px;font-size:12.5px;text-align:center;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.dot{width:7px;height:7px;border-radius:50%;display:inline-block;flex:none}.dot.ok{background:var(--ok)}.dot.waf,.dot.warn{background:var(--warn)}.dot.bad{background:var(--bad)}.dot.unknown{background:var(--muted)}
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
.drawer.open{display:block}.drawer button{float:right}.dsec{border-top:1px solid var(--line);padding-top:8px;margin-top:10px}.dsec h3{font-size:13px;color:var(--muted);margin:0 0 6px}.drawer .tags{margin:6px 0}.drawer .metrics{margin:8px 0}
</style></head><body><div class="wrap">
<h1>机场稳定性监测</h1>
<details class="notice"><summary><b>购买前提示</b>（点开看）</summary>
1. 不要年付，也不要押一家。只用月付或按量，金额控制在跑路也无所谓；至少两个来源，一个挂了还有备用。<br>
2. 热度不等于还能用。X 上点赞最高的几条是同一份带邀请链接的名单在互相转发，不要按赞数买；本页不放任何邀请/返佣链接。<br>
3. 便宜机场和干净 IP 是两件事。刷信息用共享节点；账号、支付、AI 不要走万人骑的出口。要固定、干净的地址，更多是转到自己的 VPS。<br>
4. 免费节点、来路不明的客户端不要碰。大陆使用未经批准的跨境信道有合规风险，共享节点也会看到你的流量。<br>
5. 本页只监测各家官网是否可达（TCP + 首页 + 境内 ping），<b>不测节点速度、不测是否能翻墙</b>。官网能打开 ≠ 节点能用；域名经常换，“在售”状态本身也可能是假的。</details>
<div class="kpis" id="kpis"></div>
<div class="bar" id="bar"></div>
<div id="main"></div>
</div>
<div class="drawer" id="drawer"></div>
<script>
let DATA=[],tier='all',onlyBad=false,sort='stab',view='card';
const TIERS=[['hot','高赞名单'],['impression','个人印象'],['commercial','商业 VPN']];
const stName={ok:'正常',waf:'触发防护',bad:'异常',warn:'链接失效',unknown:'未监测'};
const egName={direct:'直连',hwd:'华为云广州',render:'渲染出口'};
function dPrice(p){return p.price_text||(p.monthly_cny==null?'未核实':'¥'+p.monthly_cny)}
const loginName={public:'官网公开价',login:'需登录看价',partial:'明细需登录',nodomain:'无可靠域名'};
function latCls(v){return v==null?'':(v<120?'g':(v<=220?'a':'r'))}
function fmt(v,u){return v==null?'—':v+' '+u}
function stateOf(h){if(!h||!h.ok)return'bad';if(h.http_status==403||h.http_status==429)return'waf';if(h.http_status==404||h.http_status==410)return'warn';return'ok'}
function kpis(){
 const mon=DATA.filter(p=>p.host);
 const ok=mon.filter(p=>p.state==='ok'||p.state==='waf').length, bad=mon.filter(p=>p.state!=='ok'), un=DATA.filter(p=>!p.host);
 const tcps=DATA.map(p=>p.last&&p.last.tcp_ms).filter(v=>v!=null);
 const https=DATA.map(p=>p.last&&p.last.http_ms).filter(v=>v!=null);
 const avg=a=>a.length?Math.round(a.reduce((x,y)=>x+y,0)/a.length):'—';
 const day=DATA.map(p=>p.last&&p.last.day).filter(Boolean).sort().pop()||'暂无';
 document.getElementById('kpis').innerHTML=
  `<div class="kpi"><span>官网可达（已配置域名）</span><b>${ok} / ${mon.length}</b></div>
   <div class="kpi"><span>未配置域名</span><b>${un.length?un.map(p=>p.name).join('、'):'无'}</b></div>
   <div class="kpi"><span>异常或受限</span><b>${bad.length?bad.map(p=>p.name).join('、'):'无'}</b></div>
   <div class="kpi"><span>平均官网延迟</span><b>${avg(tcps)} ms</b></div>
   <div class="kpi"><span>最近更新</span><b>${day}</b></div>`;
}
function toolbar(){
 const b=document.getElementById('bar');
 b.innerHTML=[['all','全部'],...TIERS].map(([v,l])=>
  `<button class="${tier===v?'on':''}" onclick="tier='${v}';render()">${l}</button>`).join('')
  +`<button class="${onlyBad?'on':''}" onclick="onlyBad=!onlyBad;render()">仅看异常</button>
   <select onchange="sort=this.value;render()">
    <option value="stab" ${sort==='stab'?'selected':''}>按稳定性</option>
    <option value="price" ${sort==='price'?'selected':''}>按月付价格</option>
    <option value="tcp" ${sort==='tcp'?'selected':''}>按官网延迟</option>
    <option value="http" ${sort==='http'?'selected':''}>按网站耗时</option></select>
   <button class="${view==='card'?'on':''}" onclick="view='card';render()">卡片</button>
   <button class="${view==='table'?'on':''}" onclick="view='table';render()">表格</button>`;
}
function sorted(list){
 const k={price:p=>p.monthly_cny??1e9,tcp:p=>(p.last&&p.last.tcp_ms)??1e9,http:p=>(p.last&&p.last.http_ms)??1e9,
  stab:p=>-(p.stability??-1)}[sort];
 return [...list].sort((a,b)=>k(a)-k(b));
}
function card(p){
 const l=p.last||{};
 const bars=p.history.map(h=>`<i class="${stateOf(h)}" title="${h.day} TCP ${h.tcp_ms??'—'}ms 状态码 ${h.http_status??'—'}"></i>`).join('');
 const nameHtml=p.buy?`<a class="name" href="${p.buy}" target="_blank" rel="noopener" onclick="event.stopPropagation()">${p.name}</a>`:`<span class="name">${p.name}</span>`;
 return `<div class="card ${p.state}" onclick="detail('${p.id}')">
  <div class="head">${nameHtml}
  <span class="price">${dPrice(p)}${p.price_text||p.monthly_cny==null?'':'<small>/月</small>'}</span>
  </div>
  <div class="planline">${p.plan}${p.cdn?' · CDN 边缘':''}</div>
  <div class="specgrid"><div class="spec"><b>${dPrice(p)}${p.price_text||p.monthly_cny==null?'':'/月'}</b><span>价格（人民币）</span></div><div class="spec"><b>${p.traffic||'未公开'}</b><span>流量</span></div></div>
  <div class="metrics">
   <div class="metric"><b class="${latCls(l.tcp_ms??l.gp_ms)}">${fmt(l.tcp_ms??l.gp_ms,'ms')}</b><span>官网延迟</span></div>
   <div class="metric"><b>${p.stability==null?(p.host?'暂无':'未监测'):p.stability+'%'}</b><span>年稳定性</span></div>
  </div>
  <div class="bars">${bars}</div>
  ${p.gap?'<div class="warn">延迟明显高于近 7 天中位</div>':''}${p.stale&&p.host?'<div class="warn">数据已过期</div>':''}
  ${!p.host?'<div class="warn">未配置域名，未监测</div>':''}
  <div class="tags">${p.tags}${p.login&&p.login!=='public'?' · '+loginName[p.login]:''}${p.state==='bad'?' · 官网异常':''}${p.state==='warn'?' · 链接失效':''}</div>
  <div class="ops">
  ${p.host?`<a href="https://www.itdog.cn/ping/${p.host}" target="_blank" rel="noopener" onclick="event.stopPropagation()">各地可达性</a>`:''}${p.buy?`<a href="${p.buy}" target="_blank" rel="noopener" onclick="event.stopPropagation()">官网 ↗</a>`:''}</div></div>`;
}
function render(){
 toolbar();
 let list=DATA.filter(p=>(tier==='all'||p.tier===tier)&&(!onlyBad||p.state!=='ok'));
 const m=document.getElementById('main');
 if(view==='table'){
  m.innerHTML='<table><tr><th>商家</th><th>价格（人民币）</th><th>流量</th><th>套餐</th><th>官网延迟</th><th>年稳定性</th><th>状态</th></tr>'
   +sorted(list).map(p=>{const l=p.last||{};return `<tr onclick="detail('${p.id}')"><td>${p.name}</td>
   <td><b>${dPrice(p)}</b></td><td>${p.traffic||'未公开'}</td><td>${p.plan}</td>
   <td class="${latCls(l.tcp_ms??l.gp_ms)}">${fmt(l.tcp_ms??l.gp_ms,'ms')}</td>
   <td>${p.stability==null?'暂无':p.stability+'%'}</td><td>${stName[p.state]}</td></tr>`}).join('')+'</table>';
  return;
 }
 m.innerHTML=TIERS.filter(([t])=>tier==='all'||tier===t).map(([t,label])=>{
  const g=sorted(list.filter(p=>p.tier===t));
  if(!g.length)return'';
  const bad=g.filter(p=>p.state!=='ok'&&p.host).length;
  return `<h2>${label} · ${g.length} 家 · ${bad?bad+' 家异常或受限':'全部正常'}</h2>
   <div class="grid">${g.map(card).join('')}</div>`}).join('');
}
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
  <div class="head"><span class="dot ${p.state}"></span><h2 style="margin:0">${p.name}</h2><span class="price">${dPrice(p)}${p.price_text||p.monthly_cny==null?'':'<small>/月</small>'}</span></div>
  <div class="planline">${p.plan}${p.cdn?' · CDN 边缘':''}</div>
  <div class="tags">${(p.tags||'').split(/[,，]/).map(t=>t.trim()).filter(Boolean).map(t=>`<span>${t}</span>`).join('')}${p.state==='warn'?'<span class="t-red">链接失效</span>':''}</div>
  <div class="metrics">
   <div class="metric"><b><span class="mdot" style="background:${(l.tcp_ms??l.gp_ms)==null?'var(--line)':((l.tcp_ms??l.gp_ms)<=220?'var(--ok)':((l.tcp_ms??l.gp_ms)<=250?'var(--warn)':'var(--bad)'))}"></span>${fmt(l.tcp_ms??l.gp_ms,'ms')}</b><span>官网延迟</span></div>
   <div class="metric"><b>${p.stability==null?'暂无':p.stability+'%'}</b><span>年稳定性</span></div>
  </div>
  <div class="bars">${'<i class="empty"></i>'.repeat(Math.max(0,14-p.history.length))}${p.history.map(h=>`<i class="${stateOf(h)}" title="${h.day} TCP ${h.tcp_ms??'—'}ms 状态码 ${h.http_status??'—'}"></i>`).join('')}<span class="bars-lab">14天</span></div>
  <div class="dsec"><h3>监测</h3>
  <p>状态 ${stName[p.state]} · 状态码 ${l.http_status??'—'} · 购买页 ${p.state==='bad'?'异常':(p.state==='warn'?'链接失效':'可达')}</p>
  <p>测试目标 ${p.host||'无（未配置域名，未监测）'} · 解析 IP ${l.ip||'—'} · 地理位置 ${l.geo||'—'}${p.cdn?' · CDN 边缘':''}</p>
  <p>机房网络：${l.asn?`<a href="https://bgp.tools/as/${String(l.asn).replace('AS','')}" target="_blank" rel="noopener">${l.asn}</a> ${l.org||''}`:'—'}${l.ip?` · <a href="https://scamalytics.com/ip/${l.ip}" target="_blank" rel="noopener">IP 风险查询</a>`:''}</p>
  <p>线路：闲时延迟 ${l.tcp_ms==null?'—':Math.round(l.tcp_ms)+'ms'} · 晚高峰延迟 ${l.evening_ms==null?'待积累':Math.round(l.evening_ms)+'ms'} · 第三方 Globalping ${l.gp_ms==null?'不可达':l.gp_ms+'ms'}</p>
  <p>家庭宽带：闲时 ${l.home_ms==null?'待积累':Math.round(l.home_ms)+'ms'} · 晚高峰 ${l.home_evening_ms==null?'待积累':Math.round(l.home_evening_ms)+'ms'}${l.home_loss!=null?' · 丢包 '+l.home_loss+'%':''}</p></div>
  <div class="dsec"><h3>稳定性</h3>
  <p>年稳定性：样本 ${p.samples} 天 · 记录 ${p.record_start?p.record_start+' ~ '+p.record_end:'无'} · 来源 ${p.stability_source} · 第三方样本 ${p.gp_samples} 天 · 记录 ${p.gp_record_start?p.gp_record_start+' ~ '+p.gp_record_end:'无'}</p>
  <p>注意：只统计官网可达天数。官网能打开不等于节点能用，节点质量、IP 干净程度不在本页监测范围内。</p></div>
  <div class="dsec"><h3>购买与风险</h3>
  <p>套餐：${p.plan} · 价格 ${dPrice(p)} · 流量 ${p.traffic||'未公开'} · ${loginName[p.login]||''}</p>
  <p>国内购买难度 ${p.risk||'—'}${p.note?' · '+p.note:''}</p>
  <p>通用提醒：不要年付，只用月付或按量；至少两个来源；便宜机场和干净 IP 是两件事，账号、支付、AI 不要走共享出口；大陆使用未经批准的跨境信道有合规风险。</p>
  ${p.buy?`<p>官网：<a href="${p.buy}" target="_blank" rel="noopener">${p.buy} ↗</a>（无邀请参数）</p>`:''}</div>
  <div class="dsec"><h3>延迟趋势</h3>
  <svg width="100%" height="70"><polyline points="${line}" fill="none" stroke="#2563eb" stroke-width="2"/></svg>
  <p>${p.history.map(h=>`${h.day}：${stateOf(h)} TCP ${h.tcp_ms??'—'}ms 码 ${h.http_status??'—'}`).join('<br>')}</p></div>
  <div class="ops">${p.buy?`<a href="${p.buy}" target="_blank" rel="noopener">官网 ↗</a>`:''}${p.host?`<a href="https://www.itdog.cn/ping/${p.host}" target="_blank" rel="noopener">ITDog ↗</a><a href="https://ping.pe/${encodeURIComponent(p.host)}" target="_blank" rel="noopener">Ping.pe ↗</a><a href="https://check-host.net/check-ping?host=${encodeURIComponent(p.host)}" target="_blank" rel="noopener">Check-Host ↗</a>`:''}</div>`;
 d.classList.add('open');
}
fetch('api/data').then(r=>r.json()).then(d=>{DATA=d;kpis();render()});
</script></body></html>"""


@app.get("/")
def index():
    return PAGE


@app.get("/api/data")
def api_data():
    return jsonify(load())


if __name__ == "__main__":
    # 直接 python app.py 即可起面板；生产请用 gunicorn / systemd。
    app.run(host="127.0.0.1", port=5000)
