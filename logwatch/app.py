
import hashlib, ipaddress, json, os, re, sqlite3, time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get('DATA_DIR') or os.path.join(BASE, 'data')
os.makedirs(DATA, exist_ok=True)
ARCHIVES = os.path.join(DATA, 'archives')
os.makedirs(ARCHIVES, exist_ok=True)
DB = os.path.join(DATA, 'logwatch.db')
TOKEN_FILE = os.path.join(DATA, 'ingest_token')

def db():
    c = sqlite3.connect(DB)
    c.execute('CREATE TABLE IF NOT EXISTS snapshots(host TEXT PRIMARY KEY, ts INTEGER, payload TEXT)')
    c.execute('CREATE TABLE IF NOT EXISTS hourly(host TEXT, hour TEXT, failed INTEGER, PRIMARY KEY(host,hour))')
    c.execute('CREATE TABLE IF NOT EXISTS web_hourly(host TEXT, hour TEXT, suspects INTEGER, PRIMARY KEY(host,hour))')
    c.execute('CREATE TABLE IF NOT EXISTS blocklist(ip TEXT PRIMARY KEY, first_seen INTEGER, last_seen INTEGER, total_count INTEGER, hosts TEXT, expires_at INTEGER)')
    return c

def token_ok(req_token):
    try:
        return req_token and req_token.strip() == open(TOKEN_FILE).read().strip()
    except Exception:
        return False

PAGE = """<!doctype html><html lang=zh-CN><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>日志总览</title>
<style>
:root{color-scheme:light dark;--bd:#8885;--ac:#3b82f6;--ok:#22c55e;--warn:#eab308;--bad:#ef4444}
*{box-sizing:border-box}body{font-family:system-ui,sans-serif;margin:0;padding:14px;max-width:1280px;margin:auto}
h1{font-size:19px;margin:0 0 4px}h2{font-size:16px;margin:0 0 6px}h3{font-size:13px;margin:12px 0 4px;opacity:.85}
.small{font-size:12px;opacity:.75}.mono{font-family:ui-monospace,monospace;font-variant-numeric:tabular-nums}
.layout{display:grid;grid-template-columns:300px 1fr;gap:12px}@media(max-width:820px){.layout{grid-template-columns:1fr}}
.node{border:1px solid var(--bd);border-radius:10px;padding:10px;margin-bottom:10px;cursor:pointer}
.node.sel{border-color:var(--ac);box-shadow:0 0 0 1px var(--ac)}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px}
.kpi{display:flex;gap:14px;flex-wrap:wrap}.kpi b{font-size:18px}
.badge{font-size:11px;border-radius:6px;padding:1px 6px;border:1px solid var(--bd)}
.up{color:var(--bad)}.down{color:var(--ok)}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0}.tab{border:1px solid var(--bd);border-radius:8px;padding:4px 10px;cursor:pointer;background:none;color:inherit}
.tab.sel{background:var(--ac);color:#fff;border-color:var(--ac)}
.card{border:1px solid var(--bd);border-radius:10px;padding:12px}
table{width:100%;border-collapse:collapse;font-size:13px}td,th{padding:3px 6px;text-align:left;border-bottom:1px solid #8883}
td.path{max-width:420px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.spark{display:flex;align-items:flex-end;gap:1px;height:26px;margin-top:6px}.spark i{flex:1;background:var(--ac);min-height:2px;border-radius:1px}
input[type=search]{padding:6px 10px;border:1px solid var(--bd);border-radius:8px;background:none;color:inherit;min-width:200px}
svg text{font-size:9px;fill:currentColor;opacity:.7}
</style></head><body>
<h1>三台主机日志总览</h1><p class=small><a href="proxy">代理流量审计 →</a></p><p class=small id=meta>加载中…</p>
<div class=tabs id=views></div>
<div style="margin:6px 0"><input type=search id=q placeholder="搜索 IP / 用户名 / 路径"></div>
<div class=layout><div id=nodes></div><div class=card id=work></div></div>
<script>
let D=null,sel=null,view='trend',win='24h',uni=false;
const fmt=n=>(n??0).toLocaleString('zh-CN');
function esc(s){return String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function spark(h){const m=Math.max(...h,1);return '<div class=spark>'+h.map(v=>'<i style="height:'+Math.max(8,v/m*100)+'%"></i>').join('')+'</div>'}
function buckets(h,key){
 const ser={};(h[key||'series']||[]).forEach(([k,v])=>ser[k]=v);
 const nowCst=new Date((D.now+8*3600)*1000);
 if(win==='7d'||win==='30d'){
  const n=win==='7d'?7:30,out=[];
  for(let i=n-1;i>=0;i--){const dk=new Date(nowCst-i*864e5).toISOString().slice(0,10);let sum=0,present=0;
   for(let hh=0;hh<24;hh++){const k=dk+'T'+String(hh).padStart(2,'0');if(k in ser){present++;sum+=ser[k]}}
   out.push([dk.slice(5),sum,-1,present])}
  return out;
 }
 const nh=win==='1h'?6:24,out=[];const base=new Date(nowCst);base.setUTCMinutes(0,0,0);
 for(let i=nh-1;i>=0;i--){const d=new Date(base-i*36e5);const k=d.toISOString().slice(0,13);
  out.push([d.getUTCHours()+'时',ser[k]||0,d.getUTCHours(),(k in ser)?1:0])}
 return out;
}
function hbars(rows,color){
 if(!rows||!rows.length)return '<p class=small>暂无数据</p>';
 const m=Math.max(...rows.map(r=>r[1]),1);
 return rows.map(r=>'<div style="display:flex;align-items:center;gap:8px;margin:3px 0"><span class="mono" style="flex:0 0 44%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="'+esc(r[0])+'">'+esc(r[0])+'</span><span style="flex:1;background:#8883;border-radius:3px;height:14px"><span style="display:block;height:14px;border-radius:3px;background:'+(color||'#3b82f6')+';width:'+Math.max(1,r[1]/m*100)+'%"></span></span><b class=mono>'+fmt(r[1])+'</b></div>').join('')
  +'<div class=small>横轴独立刻度，峰值 '+fmt(m)+'</div>';
}
function auditBars(h){
 const nowCst=new Date((D.now+8*3600)*1000);
 const nd=win==='7d'?7:win==='30d'?30:2;
 const days={};for(let i=nd-1;i>=0;i--){days[new Date(nowCst-i*864e5).toISOString().slice(5,10)]=0}
 ((h.ssh||{}).accepted||[]).forEach(a=>{
  const md=String(a.time||'').slice(0,5);if(md in days)days[md]++});
 return hbars(Object.entries(days),'#22c55e')
  +'<div class=small>样本为 collect 保留的最近成功登录（非全量），按日计数，窗口外不计</div>';
}
function chart(h,web){
 const bk=buckets(h,web?'web_series':undefined), cur=bk.map(b=>b[1]);
 const daily=(win==='7d'||win==='30d');
 let m=Math.max(...cur,1);
 if(win==='24h'){const base=h.baseline24||[];bk.forEach(b=>{m=Math.max(m,base[b[2]]||0)})}
 if(uni&&!web){m=Math.max(...D.hosts.flatMap(x=>buckets(x).map(b=>b[1])),1)}
 const W=720,H=190,B=22,L=46,bw=(W-L)/bk.length;
 let bars='',line='',grid='';
 [0,0.5,1].forEach(f=>{const y=H-B-f*(H-B-8);
  grid+='<line x1="'+L+'" y1="'+y+'" x2="'+W+'" y2="'+y+'" stroke="#888" stroke-opacity=".25"/>'
   +'<text x="'+(L-4)+'" y="'+(y+3)+'" text-anchor="end">'+fmt(Math.round(m*f))+'</text>'});
 cur.forEach((v,i)=>{const bh=v/m*(H-B-8);const hl=(win==='1h'&&i===bk.length-1);
  const gap=daily?(bk[i][3]<12&&i<bk.length-1):bk[i][3]===0;
  bars+='<rect x="'+(L+i*bw+2)+'" y="'+(H-B-bh)+'" width="'+Math.max(bw-4,1)+'" height="'+Math.max(bh,gap?3:0)+'" fill="'+(gap?'#888':hl?'#ef4444':web?'#f97316':'#3b82f6')+'" opacity="'+(gap?.35:.75)+'"><title>'+bk[i][0]+(gap?' 数据缺口（未采集）':' '+v)+'</title></rect>'});
 if(win==='24h'){const base=h.baseline24||Array(24).fill(0);
  bk.forEach((b,i)=>{line+=(i?'L':'M')+(L+i*bw+bw/2)+' '+(H-B-(base[b[2]]||0)/m*(H-B-8))+' '})}
 let labels='';const step=Math.max(1,Math.ceil(bk.length/8));
 for(let i=0;i<bk.length;i+=step){labels+='<text x="'+(L+i*bw+2)+'" y="'+(H-6)+'">'+bk[i][0]+'</text>'}
 const WINS=web?(h.web_windows||{}):h.windows;
 const cap=(win==='1h'?'柱：近6小时 · 红柱为当前小时（'+fmt(WINS['1h'])+' 次）'
  :win==='24h'?'柱：近24h（按时钟小时） · 黄虚线：近30日同时段均值'
  :'柱：近'+(win==='7d'?'7天':'30天')+'按日汇总，灰柱为采集缺口')
  +' · 纵轴峰值 '+fmt(m)+(daily?'/日':'/时')
  +' · '+(uni?'全局刻度（三台同尺）':'独立刻度（本机本周期）')
  +(web?' · Web 扫描可疑路径计数，序列起始 '+(h.web_series_start||'—')+'（原始日志回填）':(win==='30d'?' · 12-01 前为密码失败口径、后为扩展信号，跨期不可直接比':''));
 return '<svg viewBox="0 0 '+W+' '+H+'" style="width:100%">'+grid+bars+(line?'<path d="'+line+'" fill="none" stroke="#eab308" stroke-width="2" stroke-dasharray="5 3"/>':'')+labels+'</svg><div class=small>'+cap+'</div>';
}
function tbl(rows,pathCol){return '<table>'+rows.map(r=>'<tr>'+r.map((c,i)=>'<td class="mono'+(i===pathCol?' path':'')+'" title="'+esc(c)+'">'+esc(c)+'</td>').join('')+'</tr>').join('')+'</table>'}
function cluster(paths){
 const m={};(paths||[]).forEach(([p,c])=>{const k='/'+String(p).split('/').filter(Boolean).slice(0,2).join('/');m[k]=(m[k]||0)+c});
 return Object.entries(m).sort((a,b)=>b[1]-a[1]).map(([k,c])=>[k,c]);
}
function matchQ(rows){const q=document.getElementById('q').value.trim().toLowerCase();if(!q)return rows;return rows.filter(r=>r.join(' ').toLowerCase().includes(q))}

const KB=[
['攻击全貌（2026-12-01 实测）','三台累计 SSH 失败尝试：shoc 254,939 次（1,228 个来源 IP）、debi 159,754 次、hwd 16,241 次（571 个 IP）。三台并集 2,135 个攻击 IP，其中 142 个同时打三台，shoc 与 debi 重合 319 个——美国两台面对同一批常驻扫描者，hwd 面对国内时段的游击爆发。扫描从开机后约 1 分钟就开始，频率是稳定基线加偶发 surge。'],
['典型攻击者','土耳其 AS154383 的一对 IP 以约 3.3 秒间隔同时打 shoc 与 debi 三周以上；日本 Zenlayer 的单个 IP 在 2026-11-21 至 25 日以每分钟约 13 次打 shoc 共 87,745 次；hwd 的攻击多为 1–2 小时短促爆发后消失，时段集中在国内工作时间。被试用户名除 root/admin 外还有 zin、zin7、shoc、debi4、su7、colocrossing——字典按域名和主机商定制过。'],
['投诉记录（2026-12-01 已发送）','三封举报均由 abuse@zin7.de 发出并被队列接受：Zenlayer（98.98.102.130，87,745 次，2026-11-20 至 25 日，队列号 07e2febd7ac4）；DigitalOcean（159.65.155.146，17,029 次，2026-11-02 至 06 日，队列号 7f97b03cf6a9）；Linode（85.90.247.86 与 139.162.160.104 共 2,142 次打 hwd，队列号 08f70ce27bbc）。厂商处置是梯度的（先警告机主、给整改期），短期内不要指望对方 IP 立刻消失；后续举报改用 X-ARF 格式、脱敏主机名、同一 IP 14 天冷却。'],
['为什么看不到尝试的密码','SSH 密码在加密通道内传输，sshd 只在内存里校验、从不写日志，所以真实 sshd 永远记录不到尝试密码。要记录只能用蜜罐：本机 Cowrie 在 2222 端口明文记录用户名/密码对与登录后命令，日志 0600 存放且不进 OneDrive 归档。'],
['云厂商为何治不住','主动风控线基本指望不上：低频扫描在网流层面与正常探测不可区分。投诉线是唯一真实通道，但攻击者用盗刷卡、被盗账号批量开机器，IP 成本几美元一个，举报只能抬高其运营成本、清掉被攻陷的机器，清不掉扫描本身。本地清静靠密钥登录、封禁同步与端口收敛。'],
['当前防御状态','三台 SSH 已改仅密钥登录（密码登录关闭，root 仅密钥）；fail2ban 本机封禁（sshd 与蜜罐双 jail）；恶意 IP 经本站跨机同步统一封禁（7 天过期）；Cowrie 蜜罐三台运行（出站封禁）；原始日志全量保留（logrotate 52 周）并每周归档到 OneDrive「日志归档」。shoc/debi 的 SSH 双监听 22+2466 双栈（端口保持不变），看门狗每分钟检查两端口、缺失自动恢复；2222 为蜜罐入口。'],
['hwd 11-25 登录事件','2026-11-25 有 19 次 root 密码成功登录（17 个阿里云段 IP、首次尝试即成功、会话 1–30 秒无终端），归属未定——可能是自有另一台 agent，未发现留后门；密码登录已关闭，此路径已封死。'],
];
function render(){
 document.getElementById('meta').textContent='更新于 '+new Date(D.now*1000).toLocaleString('zh-CN')+' · 统一封禁名单 '+D.blocklist.length+' 个 IP';
 const views=[['trend','趋势变化'],['ssh','SSH 暴破'],['web','Web 扫描'],['audit','登录审计'],['kb','知识库']];
 document.getElementById('views').innerHTML=views.map(([k,n])=>'<button class="tab'+(view===k?' sel':'')+'" data-view="'+k+'">'+n+'</button>').join('')
  +['1h','24h','7d','30d'].map(w=>'<button class="tab'+(win===w?' sel':'')+'" data-win="'+w+'">'+w.toUpperCase()+'</button>').join('')
  +'<button class="tab'+(uni?' sel':'')+'" data-uni="1">'+(uni?'刻度：全局':'刻度：独立')+'</button>';
 document.querySelectorAll('[data-view]').forEach(b=>b.onclick=()=>{view=b.dataset.view;render()});
 document.querySelectorAll('[data-win]').forEach(b=>b.onclick=()=>{win=b.dataset.win;render()});
 document.querySelectorAll('[data-uni]').forEach(b=>b.onclick=()=>{uni=!uni;render()});
 document.getElementById('nodes').innerHTML=D.hosts.map(h=>{
  const fresh=h.age_sec<1200?'var(--ok)':(h.age_sec<3600?'var(--warn)':'var(--bad)');
  const d=(h.deltas||{})[win];const badge=(d===null||d===undefined)?'<span class="badge" title="上周期数据不足（采集缺口），无对比">无对比</span>':(d>0?'<span class="badge up" title="较上个'+win.toUpperCase()+'周期">▲'+d+'% 上周期</span>':'<span class="badge down" title="较上个'+win.toUpperCase()+'周期">▼'+Math.abs(d)+'% 上周期</span>');
  return '<div class="node'+(sel===h.host?' sel':'')+'" data-host="'+esc(h.host)+'"><h2><span class=dot style="background:'+fresh+'"></span>'+esc(h.host)+' '+badge+'</h2>'
  +'<div class=kpi><span>'+win.toUpperCase()+'窗口尝试<br><b>'+fmt(h.windows[win])+'</b></span><span>近24h尝试<br><b>'+fmt((h.ssh.recent&&h.ssh.recent['24h'].attempts)??h.windows['24h'])+'</b></span><span>近7天<br><b>'+fmt((h.ssh.recent&&h.ssh.recent['7d'].attempts)??h.windows['7d'])+'</b></span><span>累计（历史）<br><b>'+fmt(h.ssh.failed_total)+'</b></span></div><div class=small>来源IP 近24h '+fmt(h.ssh.recent?h.ssh.recent['24h'].uniq_ip:0)+' · 累计 '+fmt(h.ssh.uniq_ip)+'</div>'
  +spark(buckets(h).map(b=>b[1]))+'<div class=small>'+Math.round(h.age_sec/60)+' 分钟前更新</div></div>'}).join('');
 document.querySelectorAll('[data-host]').forEach(n=>n.onclick=()=>{sel=n.dataset.host;render()});
 const h=D.hosts.find(x=>x.host===sel)||D.hosts[0];if(!h){document.getElementById('work').innerHTML='暂无数据';return}
 sel=h.host;const s=h.ssh||{},w=h.web||{};let body='';
 if(view==='trend'){body=chart(h)+'<h3>窗口汇总（环比为较上个等长周期）</h3><div class=kpi>'+['1h','24h','7d','30d'].map(w=>{const dd=(h.deltas||{})[w];return '<span'+(w===win?' style="color:var(--ac)"':'')+'>'+w.toUpperCase()+'<br><b>'+fmt(h.windows[w])+'</b><br><span class=small>'+((dd===null||dd===undefined)?'无对比数据':(dd>0?'▲'+dd+'%':'▼'+Math.abs(dd)+'%'))+'</span></span>'}).join('')+'</div>'}
 if(view==='ssh'){const r=s.recent||{};const wt=win==='24h'?['近24h攻击来源 Top',(r['24h']||{}).top_ips]:win==='7d'?['近7天攻击来源 Top',(r['7d']||{}).top_ips]:['攻击来源 Top（'+win.toUpperCase()+' 无窗口明细，显示历史累计）',s.top_ips];body=chart(h)+'<h3>'+wt[0]+'</h3>'+tbl(matchQ((wt[1]||[]).slice(0,10)))+'<h3>近7天攻击来源 Top</h3>'+tbl(matchQ(((r['7d']||{}).top_ips||[]).slice(0,10)))+'<h3>历史累计攻击来源 Top</h3>'+tbl(matchQ((s.top_ips||[]).slice(0,10)))+'<h3>被试用户名（历史累计）</h3>'+tbl(matchQ((s.top_users||[]).slice(0,10)));
  const hp=h.honeypot;if(hp){body+='<h3>蜜罐捕获</h3><div class=kpi><span>登录尝试<br><b>'+fmt(hp.attempts)+'</b></span><span>来源IP<br><b>'+fmt(hp.uniq_ip)+'</b></span></div><h3>Top 密码</h3>'+tbl(matchQ((hp.top_passwords||[]).slice(0,8)))+'<h3>Top 命令</h3>'+tbl(matchQ((hp.top_commands||[]).slice(0,8)))}}
 if(view==='web'){const ww=h.web_windows||{},wd=h.web_deltas||{};
  body=chart(h,true)
  +'<div class=kpi>'+['1h','24h','7d','30d'].map(x=>{const dd=wd[x];return '<span'+(x===win?' style="color:var(--ac)"':'')+'>'+x.toUpperCase()+'可疑<br><b>'+fmt(ww[x])+'</b><br><span class=small>'+((dd===null||dd===undefined)?'无对比数据':(dd>0?'▲'+dd+'%':'▼'+Math.abs(dd)+'%'))+'</span></span>'}).join('')+'</div>'
  +'<p class=small>Web 小时序列起始 '+(h.web_series_start||'—')+'（CST，原始访问日志回填，灰柱为无日志覆盖）；累计总请求 '+fmt(w.total)+'，路径/状态为保留日志累计快照。</p>'
  +'<h3>扫描路径 Top（前缀聚类）</h3>'+hbars(cluster(w.top_paths).slice(0,10),'#f97316')
  +'<h3>响应状态分布</h3>'+hbars((w.status||[]).slice(0,8),'#a855f7')
  +'<h3>扫描路径（前缀聚类）</h3>'+tbl(matchQ(cluster(w.top_paths).slice(0,12)),0)+'<h3>原始路径 Top</h3>'+tbl(matchQ((w.top_paths||[]).slice(0,10)),0)}
 if(view==='audit'){body='<h3>成功登录按日（'+win.toUpperCase()+' 窗口）</h3>'+auditBars(h)+'<h3>最近成功登录</h3>'+tbl(matchQ((s.accepted||[]).slice(0,10).map(a=>[a.time,a.method,a.user,a.ip])))}
 if(view==='kb'){body='<h3>三台 '+win.toUpperCase()+' 窗口 SSH 尝试速览</h3>'+hbars(D.hosts.map(x=>[x.host,x.windows[win]]))
  +'<p class=small>知识库为静态文本，无时间序列；上图为当前周期三台窗口量，随周期切换。</p>'
  +KB.map(([t,c])=>'<h3>'+esc(t)+'</h3><p style="line-height:1.7">'+esc(c)+'</p>').join('')}
 const coord=D.coord||[];
 if(coord.length){body+='<h3>协同攻击 IP（同时打多台）</h3>'+tbl(matchQ(coord.map(c=>[c.ip,c.hosts.join('+')])))+'<h3>封禁命令</h3><pre class=mono style="white-space:pre-wrap">'+esc(coord.map(c=>'nft add element inet filter blocklist { '+c.ip+' }').join(String.fromCharCode(10)))+'</pre>'}
 document.getElementById('work').innerHTML='<h2>'+esc(h.host)+'</h2><p class=small>数据时间 '+esc(h.generated_at||'—')+'</p>'+body;
}
fetch('api/summary').then(r=>r.json()).then(d=>{D=d;sel=d.hosts[0]&&d.hosts[0].host;render()}).catch(e=>{document.getElementById('meta').textContent='加载失败 '+e});
document.getElementById('q').addEventListener('input',render);
</script></body></html>"""

PROXY_PAGE = '<!doctype html><html lang=zh-CN><head><meta charset=utf-8>\n<meta name=viewport content="width=device-width,initial-scale=1"><title>代理流量流向 · shoc</title>\n<style>\n:root{color-scheme:light dark;--bd:#8885;--ac:#3b82f6;--mut:#888}\n*{box-sizing:border-box}body{font-family:system-ui,sans-serif;margin:0 auto;padding:14px;max-width:1180px}\nh1{font-size:19px;margin:0}h2{font-size:15px;margin:16px 0 6px}.small{font-size:12px;opacity:.78;line-height:1.6}\n.mono{font-family:ui-monospace,monospace;font-variant-numeric:tabular-nums}\nbutton{border:1px solid var(--bd);border-radius:8px;padding:5px 12px;background:none;color:inherit;cursor:pointer;min-height:36px}\nbutton.sel{background:var(--ac);color:#fff;border-color:var(--ac)}\n.head{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;align-items:center}\n.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:12px 0}\n@media(max-width:700px){.kpis{grid-template-columns:repeat(2,1fr)}}\n.kpi{border:1px solid var(--bd);border-radius:10px;padding:10px}.kpi b{font-size:20px;display:block}\n.card{border:1px solid var(--bd);border-radius:10px;padding:12px;margin:10px 0;overflow-x:auto}\n.tag{display:inline-block;font-size:11px;border:1px solid var(--bd);border-radius:6px;padding:1px 6px;margin:2px 4px 2px 0}\ntable{width:100%;border-collapse:collapse;font-size:13px}td,th{padding:4px 6px;text-align:left;border-bottom:1px solid #8883;white-space:nowrap}\ninput[type=search]{padding:7px 10px;border:1px solid var(--bd);border-radius:8px;background:none;color:inherit;min-width:min(320px,90vw)}\ndialog{max-width:min(560px,92vw);border:1px solid var(--bd);border-radius:12px;background:Canvas;color:CanvasText}\n.node{cursor:pointer}.node:hover{opacity:.85}.link{cursor:pointer}.dim{opacity:.12}\n.tabs{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0}\n.bar{height:6px;background:#8883;border-radius:3px;overflow:hidden}.fill{height:100%;background:var(--ac)}\n.row{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap}\n</style></head><body>\n<div class=head><div><h1>代理流量流向（shoc）</h1><p class=small id=meta>加载中…</p></div>\n<div><button id=b24 class=sel>24 小时</button> <button id=b7>7 天</button> <button id=about>口径说明</button></div></div>\n<dialog id=dlg><h2>统计口径</h2><p class=small>客户端流量为入站连接精确统计，仅纳入实际代理监听端口；单连接小于 10 KB 标记为 scanner/noise 并默认折叠。去向归因按出站连接与客户端活跃时段对应，多客户端同时活跃时按流量占比分摊，为估算。域名 SNI 嗅探实测优先（保留14天），无 SNI 时 PTR 反查，PTR 为空时按 Org/ASN 归并到基础设施分组；无 SNI 的 CDN/云厂商只到基础设施层；带「映射推断」的分组（如 Fastly 末位 .158=X视频、.159=X图片）按已知 Anycast 特征段配置推断，非 SNI 实测。地理/运营商为 IP 库查询并缓存。每分钟采样，UDP 无字节计数，短连接可能漏采。地理科普：GeoIP 城市仅供参考，运营商段归属优先于 GeoIP 城市；蜂窝 NAT 出口定位到的是核心网机房（如长生桥镇），不是实际位置；已知误标段已按运营商段修正并在客户端卡注明。测速/保活客户端（多端口、极小流量、短连接）默认折叠，不计入真实使用。shoc/debi 两盒数据合并显示，卡片标注来源盒。网关视图：域名级归因以 SNI 连接观测为准，前台/后台/API 三类与域名分类（domain_categories.json 可维护）为规则推断；DNS 只存小时聚合不存原始明细，应答 IP 保留7天作 ECH 兜底；告警（非常驻 ASN、凌晨高并发大流量）幂等邮件发送；去广告拦截仅开关预留、默认不开。</p><button onclick="dlg.close()">关闭</button></dialog>\n<div class=kpis id=kpis></div>\n<div class=card><b>分析结论</b><ul id=concl style="margin:6px 0;padding-left:18px"></ul><p class=small id=cover></p></div>\n<h2>全流量网关 · 域名归因与三类拆分</h2><div class=card id=gateway>加载中…</div>\n<h2>行为审计 · 真实活跃时段</h2><div class=card id=activity></div>\n<h2>API 监控 · 高频域名</h2><div class=card id=apimon></div>\n<h2>安全告警与静默时段后台域名</h2><div class=card id=security></div>\n<h2>链路质量与 DNS</h2><div class=card id=quality></div>\n<div class=row><h2>客户端 → 去向流向</h2><div><button id=bal class=sel>均衡视图</button> <button id=real>真实比例</button> <button id=clear>清除筛选</button></div></div>\n<p class=small id=selfilter>点击任意客户端或去向节点联动筛选下方节律与明细；再次点击清除。</p>\n<div class=card id=sankey>加载中…</div>\n<h2>24h 活跃节律</h2><div class=card id=rhythm></div>\n<h2>客户端</h2><div id=clients></div>\n<details id=noisebox><summary class=small>扫描 / 噪声客户端（默认折叠）</summary><div id=noise></div></details>\n<h2>去向聚合</h2><div id=sites></div>\n<h2>原始明细</h2>\n<div class=tabs><button data-tab=top class=sel>去向 Top</button><button data-tab=recent>最近出站</button><button data-tab=inbound>入站网段</button></div>\n<input type=search id=q placeholder="搜索 IP / 域名 / 组织 / 位置">\n<div class=card id=detail></div>\n<script>\nlet D=null,win=\'24h\',mode=\'bal\',sel=null,tab=\'top\';\nconst $=id=>document.getElementById(id);\nconst esc=s=>String(s??\'\').replace(/[&<>"]/g,c=>({\'&\':\'&amp;\',\'<\':\'&lt;\',\'>\':\'&gt;\',\'"\':\'&quot;\'}[c]));\nconst fmtB=n=>{n=n||0;const u=[\'B\',\'KB\',\'MB\',\'GB\',\'TB\'];let i=0;while(n>=1024&&i<4){n/=1024;i++}return n.toFixed(i?1:0)+\' \'+u[i]};\nconst fmtT=t=>t?new Date(t*1000).toLocaleString(\'zh-CN\',{hour12:false}):\'—\';\nconst COLORS=[\'#3b82f6\',\'#22c55e\',\'#eab308\',\'#ef4444\',\'#a855f7\',\'#06b6d4\',\'#f97316\',\'#84cc16\',\'#ec4899\',\'#64748b\'];\nfunction tbl(head,rows){return \'<table><tr>\'+head.map(h=>\'<th>\'+h+\'</th>\').join(\'\')+\'</tr>\'+rows.map(r=>\'<tr>\'+r.map(c=>\'<td class=mono>\'+esc(c)+\'</td>\').join(\'\')+\'</tr>\').join(\'\')+\'</table>\'}\nfunction matchSel(kind,name){return !sel||(sel.kind===kind&&sel.name===name)}\nfunction sankey(w){\n const links=(w.links||[]).filter(l=>l.bytes>0).slice(0,40);\n if(!links.length)return \'<p class=small>暂无归因流向</p>\';\n const cs=[...new Set(links.map(l=>l.client))], ss=[...new Set(links.map(l=>l.site))].slice(0,14);\n const L=links.filter(l=>ss.includes(l.site));\n const ctot={},stot={};L.forEach(l=>{ctot[l.client]=(ctot[l.client]||0)+l.bytes;stot[l.site]=(stot[l.site]||0)+l.bytes});\n const W=1060,H=Math.max(320,Math.max(cs.length,ss.length)*44+40),x1=250,x2=760;\n const scale=v=>mode===\'real\'?v:Math.sqrt(v);\n const cmax=Math.max(...Object.values(ctot).map(scale)),smax=Math.max(...Object.values(stot).map(scale));\n const cy={},sy={};cs.forEach((c,i)=>cy[c]=30+i*(H-60)/Math.max(cs.length,1));ss.forEach((s,i)=>sy[s]=30+i*(H-60)/Math.max(ss.length,1));\n let g=\'\';\n L.forEach(l=>{const wd=Math.max(1,scale(l.bytes)/Math.max(cmax,smax)*26);\n  const dim=sel&&!((sel.kind===\'client\'&&sel.name===l.client)||(sel.kind===\'site\'&&sel.name===l.site));\n  g+=\'<path class="link\'+(dim?\' dim\':\'\')+\'" data-kind=site data-name="\'+esc(l.site)+\'" d="M\'+x1+\' \'+cy[l.client]+\' C \'+(x1+160)+\' \'+cy[l.client]+\', \'+(x2-160)+\' \'+sy[l.site]+\', \'+x2+\' \'+sy[l.site]+\'" fill=none stroke="\'+COLORS[cs.indexOf(l.client)%10]+\'" stroke-width="\'+wd+\'" stroke-opacity=".45"><title>\'+esc(l.client)+\' → \'+esc(l.site)+\' \'+fmtB(l.bytes)+\'</title></path>\'});\n cs.forEach((c,i)=>{const cl=(w.clients||[]).find(x=>x.id===c);const label=cl?cl.label:c;\n  g+=\'<g class="node\'+(sel&&!matchSel(\'client\',c)?\' dim\':\'\')+\'" data-kind=client data-name="\'+esc(c)+\'"><rect x=\'+(x1-12)+\' y=\'+(cy[c]-14)+\' width=12 height=28 rx=3 fill="\'+COLORS[i%10]+\'"/><text x=\'+(x1-18)+\' y=\'+(cy[c]-2)+\' text-anchor=end font-size=12 fill=currentColor>\'+esc(label)+\'</text><text x=\'+(x1-18)+\' y=\'+(cy[c]+12)+\' text-anchor=end font-size=11 opacity=.7 fill=currentColor>\'+fmtB(ctot[c])+\'</text><title>\'+esc(c)+\'</title></g>\'});\n ss.forEach(s=>{g+=\'<g class="node\'+(sel&&!matchSel(\'site\',s)?\' dim\':\'\')+\'" data-kind=site data-name="\'+esc(s)+\'"><rect x=\'+x2+\' y=\'+(sy[s]-14)+\' width=12 height=28 rx=3 fill="#64748b"/><text x=\'+(x2+18)+\' y=\'+(sy[s]-2)+\' font-size=12 fill=currentColor>\'+esc(s.length>26?s.slice(0,25)+\'…\':s)+\'</text><text x=\'+(x2+18)+\' y=\'+(sy[s]+12)+\' font-size=11 opacity=.7 fill=currentColor>\'+fmtB(stot[s])+\'</text><title>\'+esc(s)+\' \'+fmtB(stot[s])+\'</title></g>\'});\n return \'<svg viewBox="0 0 \'+W+\' \'+H+\'" style="width:100%;min-width:680px">\'+g+\'</svg>\';\n}\nfunction rhythm(w){\n let h=w.hourly||Array(24).fill(0),label=\'全部出站新连接\';\n if(sel&&sel.kind===\'client\'){const c=(w.clients||[]).find(x=>x.id===sel.name);if(c){h=c.hourly;label=\'客户端 \'+c.label}}\n if(sel&&sel.kind===\'site\'){const s=(w.sites||[]).find(x=>x.name===sel.name);if(s){h=s.hourly;label=\'去向 \'+s.name}}\n const W=1060,H=190,B=26,mx=Math.max(...h,1),bw=W/24;let g=\'\';\n const nowH=new Date(D.now*1000).getHours();\n h.forEach((v,i)=>{const bh=v/mx*(H-B-10);const hour=(nowH-23+i+24)%24;\n  g+=\'<rect x=\'+(i*bw+3)+\' y=\'+(H-B-bh)+\' width=\'+(bw-6)+\' height=\'+bh+\' rx=2 fill=#3b82f6 opacity=.8><title>\'+hour+\':00 新连接 \'+v+\'</title></rect>\';\n  if(i%3===0||i===23)g+=\'<text x=\'+(i*bw+3)+\' y=\'+(H-8)+\' font-size=11 fill=currentColor opacity=.7>\'+hour+\'时</text>\'});\n return \'<p class=small>\'+esc(label)+\' · 峰值 \'+mx+\' 连接/小时（悬停看数值）</p><svg viewBox="0 0 \'+W+\' \'+H+\'" style="width:100%;min-width:560px">\'+g+\'</svg>\';\n}\nfunction clientCard(cl){\n const tops=cl.top_sites.length?cl.top_sites.map(s=>esc(s[0])+\' \'+fmtB(s[1])+\'（\'+s[2]+\'%）\').join(\'、\'):\'无归因去向\';\n return \'<div class=card><div class=row><b>\'+esc(cl.label)+\'</b><span class=mono><b>\'+fmtB(cl.total)+\'</b> · \'+cl.share+\'%</span></div>\'\n +\'<div class=bar><div class=fill style="width:\'+Math.min(100,cl.share)+\'%"></div></div>\'\n +\'<div>\'+cl.tags.map(t=>\'<span class=tag>\'+esc(t)+\'</span>\').join(\'\')+\'</div>\'\n +\'<p class=small>\'+esc(cl.ip)+(cl.members>1?\' · \'+cl.members+\' 个地址合并\':\'\')+\' · \'+esc([cl.loc,cl.isp,cl.asn].filter(Boolean).join(\' · \')||\'位置未知\')+((cl.hosts&&cl.hosts.length)?\' · 来源 \'+esc(cl.hosts.map(h=>h[0]).join(\'/\')):\'\')+\'</p>\'\n +(cl.geo_note?\'<p class=small>\'+esc(cl.geo_note)+\'</p>\':\'\')\n +\'<p class=small>下载 \'+fmtB(cl.down)+\' · 上传 \'+fmtB(cl.up)+\'（上行占比 \'+(cl.up_share_pct??\'—\')+\'%） · \'+cl.flows+\' 连接 · 均时长 \'+(cl.avg_dur_min??\'—\')+\' 分钟 · 入站端口 \'+esc(cl.ports.map(p=>p[0]+\'×\'+p[1]).join(\'、\'))+\' · 最近活跃 \'+fmtT(cl.last)+\'</p>\'\n +\'<p class=small>主要去向（归因估算）：\'+tops+\'</p></div>\';\n}\nfunction siteCard(s){\n return \'<div class=card><div class=row><b>\'+esc(s.name)+\'</b><span class=mono><b>\'+fmtB(s.total)+\'</b> · \'+s.share+\'%</span></div>\'\n +\'<div class=bar><div class=fill style="width:\'+Math.min(100,s.share)+\'%"></div></div>\'\n +\'<div>\'+s.tags.map(t=>\'<span class=tag>\'+esc(t)+\'</span>\').join(\'\')+\'</div>\'\n +((s.hosts&&s.hosts.length>1)?\'<p class=small>来源盒：\'+esc(s.hosts.map(h=>h[0]+\' \'+fmtB(h[1])).join(\' · \'))+\'</p>\':\'\')\n +\'<p class=small>下行 \'+fmtB(s.recv)+\' · 上行 \'+fmtB(s.sent)+\'（上行占比 \'+(s.up_share_pct??\'—\')+\'%，下/上 \'+(s.down_up_ratio??\'—\')+\':1） · \'+s.flows+\' 连接 / \'+s.ips+\' IP · 均时长 \'+s.avg_dur_min+\' 分钟（P90 \'+(s.dur_p90_min??\'—\')+\'） · 最近活跃 \'+fmtT(s.last)+\' · 近6h新连接 \'+s.started_6h+\'</p>\'\n +((s.behavior&&s.behavior.length)?\'<p class=small>形态（规则推断）：\'+s.behavior.map(b=>esc(b.label)+\'（\'+esc(b.rule)+\'）\').join(\'；\')+\'</p>\':\'\')\n +\'<details><summary class=small>下钻</summary><p class=small>端口 \'+esc(s.ports.map(p=>p[0]+\'×\'+p[1]).join(\'、\'))+\' · 协议 \'+esc(s.protos.map(p=>p[0]+\'×\'+p[1]).join(\'、\'))+\'</p>\'\n +(s.ptrs.length?\'<p class=small>PTR：\'+esc(s.ptrs.join(\'、\'))+\'</p>\':\'\')\n +\'<p class=small>主要IP：\'+esc(s.top_ips.map(x=>x[0]+\' \'+fmtB(x[1])+(x[2]?\' \'+x[2]:\'\')+(x[3]?\' \'+x[3]:\'\')).join(\'、\'))+\'</p></details></div>\';\n}\nfunction renderGateway(w){\n const g=D.gateway||{};\n if(g.error){$(\'gateway\').innerHTML=\'<p class=small>网关分析暂不可用：\'+esc(g.error)+\'</p>\';return}\n const cls=(g.classes&&g.classes[win])||[];\n const doms=(g.domains&&g.domains[win])||[];\n let h=\'<div class=kpis>\'+cls.map(a=>\'<div class=kpi><span class=small>\'+esc(a.class)+\'（\'+a.domains+\' 域名 / \'+a.conns+\' 连接）</span><b>\'+fmtB(a.total)+\'</b><span class=small>\'+a.share+\'%</span></div>\').join(\'\')+\'</div>\';\n h+=\'<p class=small>\'+esc(g.classes_note||\'\')+\'</p>\';\n h+=doms.length?tbl([\'域名\',\'分类\',\'归类\',\'连接\',\'下行\',\'上行\',\'上行占比\',\'最近\'],doms.slice(0,15).map(e=>[e.domain,e.category,e.class,e.conns,fmtB(e.down),fmtB(e.up),e.up_share_pct+\'%\',fmtT(e.last)])):\'<p class=small>暂无 SNI 连接观测（新连接起积累）</p>\';\n $(\'gateway\').innerHTML=h;\n const act=g.activity||[];\n let ah=act.length?tbl([\'日期\',\'首次有效交互\',\'末次有效交互\',\'有效连接\',\'流量\'],act.map(d=>[d.day,fmtT(d.first),fmtT(d.last),d.flows,fmtB(d.bytes)])):\'<p class=small>暂无数据</p>\';\n const cd=g.category_dist||[];\n if(cd.length)ah+=\'<h3>近7天域名流量分布（SNI观测）</h3>\'+cd.map(a=>\'<span class=tag>\'+esc(a.category)+\' \'+fmtB(a.total)+\' · \'+a.share+\'%</span>\').join(\'\');\n ah+=\'<p class=small>\'+esc(g.activity_note||\'\')+\'</p>\';\n $(\'activity\').innerHTML=ah;\n const api=g.api_monitor||[];\n $(\'apimon\').innerHTML=api.length?tbl([\'域名\',\'归类\',\'7天连接\',\'近1h新连接\',\'流量\',\'标记\'],api.map(e=>[e.domain,e.class,e.conns,e.starts_1h,fmtB(e.total),e.burst?\'⚠ 异常高频（死循环嫌疑）\':\'\'])):\'<p class=small>暂无高频域名数据</p>\';\n const al=g.alerts||[],sil=g.silent_domains||[];\n let sh=al.length?tbl([\'时间\',\'类型\',\'详情\',\'已发送\'],al.map(a=>[fmtT(a.ts),a.kind,a.detail,a.sent?\'是\':\'否\'])):\'<p class=small>暂无告警（非常驻 ASN 客户端 / 凌晨高并发大流量触发，邮件幂等发送）</p>\';\n sh+=\'<h3>静默时段后台域名</h3>\'+(sil.length?tbl([\'域名\',\'分类\',\'凌晨连接\',\'流量\'],sil.map(e=>[e.domain,e.category,e.conns,fmtB(e.total)])):\'<p class=small>暂无（SNI 观测积累中）</p>\');\n sh+=\'<p class=small>\'+esc(g.silent_note||\'\')+\'</p>\';\n $(\'security\').innerHTML=sh;\n const q=g.quality||{},dns=g.dns||{},ad=g.adblock||{};\n let qh=\'<div class=kpis>\'\n  +\'<div class=kpi><span class=small>出站 TCP RTT 均值(24h)</span><b>\'+(q.rtt_avg_ms??\'—\')+\' ms</b><span class=small>峰值 \'+(q.rtt_max_ms??\'—\')+\' ms · 采样 \'+(q.samples||0)+\' 分钟</span></div>\'\n  +\'<div class=kpi><span class=small>重传(24h)</span><b>\'+(q.retrans||0)+\' 段</b><span class=small>\'+fmtB(q.bytes_retrans||0)+\'</span></div>\'\n  +\'<div class=kpi><span class=small>DNS 查询(24h)</span><b>\'+(dns.queries_24h||0)+\'</b><span class=small>缓存命中 \'+(dns.cached_pct??\'—\')+\'% · 均耗时 \'+(dns.elapsed_avg_ms??\'—\')+\' ms</span></div>\'\n  +\'<div class=kpi><span class=small>DNS 应答兜底映射</span><b>\'+(dns.answers||0)+\' IP</b><span class=small>ECH/SNI缺失时域名兜底</span></div></div>\';\n qh+=\'<p class=small>\'+esc(q.failure_note||\'\')+\'</p><p class=small>\'+esc(dns.note||\'\')+\'</p>\';\n if(dns.top&&dns.top.length)qh+=\'<h3>DNS 查询 Top（7天）</h3>\'+tbl([\'域名\',\'分类\',\'查询\'],dns.top.slice(0,10).map(e=>[e.qname,e.category,e.queries]));\n qh+=\'<h3>网关去广告拦截</h3><p class=small>状态：\'+(ad.enabled?\'已开启\':\'未开启（开关预留）\')+\'。\'+esc(ad.note||\'\')+\'</p>\';\n $(\'quality\').innerHTML=qh;\n}\nfunction render(){\n const w=D.windows[win];\n $(\'meta\').textContent=\'数据自 \'+fmtT(D.data_since)+\' · 更新 \'+fmtT(D.now);\n const cv=w.coverage||{};\n $(\'kpis\').innerHTML=[[\'有效客户端\',(w.client_count||0)+\' 个\'],[\'出站流量\',fmtB(w.sent+w.recv)],[\'去向归属可读\',(cv.readable_pct||0)+\'%\'],[\'目标 IP\',(w.dests||0)+\' 个\']]\n  .map(x=>\'<div class=kpi><span class=small>\'+x[0]+\'</span><b>\'+x[1]+\'</b></div>\').join(\'\');\n $(\'concl\').innerHTML=(w.conclusions||[]).map(x=>\'<li>\'+esc(x)+\'</li>\').join(\'\')||\'<li>暂无数据</li>\';\n $(\'cover\').textContent=\'覆盖：客户端位置 \'+(cv.client_geo||0)+\'/\'+(cv.clients||0)+\' · 目标IP位置 \'+(cv.dest_geo||0)+\'/\'+(cv.dests||0)+\'（\'+(cv.dest_geo_pct||0)+\'%）· PTR \'+(cv.ptr_pct||0)+\'% · Org已知 \'+(cv.org_pct||0)+\'% · 归因单一客户端时段 \'+(cv.attr_single_pct||0)+\'% · 噪声客户端 \'+(cv.noise_clients||0)+\' 个已折叠\';\n $(\'selfilter\').textContent=sel?(\'当前筛选：\'+(sel.kind===\'client\'?\'客户端 \':\'去向 \')+sel.name+\'（再次点击节点或清除筛选恢复）\'):\'点击任意客户端或去向节点联动筛选下方节律与明细；再次点击清除。\';\n renderGateway(w);\n $(\'sankey\').innerHTML=sankey(w);\n document.querySelectorAll(\'.node,.link\').forEach(n=>n.onclick=()=>{const k=n.dataset.kind,nm=n.dataset.name;\n  sel=(sel&&sel.kind===k&&sel.name===nm)?null:{kind:k,name:nm};render()});\n $(\'rhythm\').innerHTML=rhythm(w);\n const cls=(w.clients||[]).filter(c=>!c.noise&&(!sel||sel.kind!==\'client\'||sel.name===c.id));\n $(\'clients\').innerHTML=cls.length?cls.map(clientCard).join(\'\'):\'<p class=small>暂无有效客户端</p>\';\n const noise=(w.clients||[]).filter(c=>c.noise);\n $(\'noise\').innerHTML=noise.length?noise.map(clientCard).join(\'\'):\'<p class=small>无</p>\';\n const sites=(w.sites||[]).filter(s=>!sel||sel.kind!==\'site\'||sel.name===s.name);\n $(\'sites\').innerHTML=sites.length?sites.slice(0,20).map(siteCard).join(\'\'):\'<p class=small>暂无数据</p>\';\n renderDetail(w);\n}\nfunction renderDetail(w){\n const q=$(\'q\').value.trim().toLowerCase();\n const filt=rows=>q?rows.filter(r=>r.join(\' \').toLowerCase().includes(q)):rows;\n if(tab===\'top\')$(\'detail\').innerHTML=tbl([\'目标\',\'位置\',\'运营商/组织\',\'域名(PTR)\',\'端口\',\'协议\',\'连接\',\'上行\',\'下行\',\'最近\'],\n  filt(w.top.map(r=>[r.ip,r.loc||\'—\',r.org||\'—\',r.ptr||\'—\',r.port,r.proto,r.flows,fmtB(r.sent),fmtB(r.recv),fmtT(r.last)])));\n if(tab===\'recent\')$(\'detail\').innerHTML=tbl([\'时间\',\'进程\',\'目标\',\'位置\',\'运营商/组织\',\'域名(PTR)\',\'端口\',\'协议\',\'上行\',\'下行\'],\n  filt(D.recent.map(r=>[fmtT(r.last),r.proc,r.ip,r.loc||\'—\',r.org||\'—\',r.ptr||\'—\',r.port,r.proto,fmtB(r.sent),fmtB(r.recv)])));\n if(tab===\'inbound\')$(\'detail\').innerHTML=tbl([\'客户端网段\',\'连接\',\'上行\',\'下行\',\'最近\'],\n  filt(w.inbound.map(r=>[r.net,r.flows,fmtB(r.sent),fmtB(r.recv),fmtT(r.last)])));\n}\nfetch(\'api/proxy-audit\').then(r=>r.json()).then(d=>{D=d;render()}).catch(e=>{$(\'sankey\').textContent=\'加载失败 \'+e});\n$(\'b24\').onclick=()=>{win=\'24h\';b24.classList.add(\'sel\');b7.classList.remove(\'sel\');sel=null;render()};\n$(\'b7\').onclick=()=>{win=\'7d\';b7.classList.add(\'sel\');b24.classList.remove(\'sel\');sel=null;render()};\n$(\'bal\').onclick=()=>{mode=\'bal\';bal.classList.add(\'sel\');real.classList.remove(\'sel\');render()};\n$(\'real\').onclick=()=>{mode=\'real\';real.classList.add(\'sel\');bal.classList.remove(\'sel\');render()};\n$(\'clear\').onclick=()=>{sel=null;render()};\n$(\'about\').onclick=()=>dlg.showModal();\ndocument.querySelectorAll(\'[data-tab]\').forEach(b=>b.onclick=()=>{tab=b.dataset.tab;\n document.querySelectorAll(\'[data-tab]\').forEach(x=>x.classList.toggle(\'sel\',x===b));renderDetail(D.windows[win])});\n$(\'q\').addEventListener(\'input\',()=>renderDetail(D.windows[win]));\n</script></body></html>\n'

SITE_RULES = [
    (('facebook.com', 'fbcdn.net', 'instagram.com', 'whatsapp.net'), 'Meta（Facebook/Instagram系）', 'site'),
    (('1e100.net', 'googleusercontent.com', 'google.com', 'dns.google', 'gstatic.com', 'youtube.com', 'ytimg.com', 'googlevideo.com'), 'Google系', 'site'),
    (('github.com', 'githubusercontent.com'), 'GitHub', 'site'),
    (('akamaitechnologies.com', 'akamai.net', 'akamaiedge.net', 'akamaized.net'), 'Akamai CDN（站点未知）', 'cdn'),
    (('cloudfront.net',), 'CloudFront CDN（站点未知）', 'cdn'),
    (('amazonaws.com', 'awsglobalaccelerator.com'), 'AWS（站点未知）', 'cloud'),
    (('hwclouds-dns.com', 'myhuaweicloud.com'), '华为云（站点未知）', 'cloud'),
    (('cdn77.com',), 'CDN77（站点未知）', 'cdn'),
    (('adobedc.net', 'adobe.com'), 'Adobe', 'site'),
    (('tailscale.com',), 'Tailscale', 'site'),
    (('stripe.com',), 'Stripe', 'site'),
    (('microsoft.com', 'windows.net', 'bing.com', 'bingforbusiness.com', 'azureedge.net'), 'Microsoft系', 'site'),
    (('cloudflare.com', 'one.one'), 'Cloudflare', 'cdn'),
    (('alidns.com', 'alicdn.com'), '阿里系', 'cdn'),
    (('apple.com', 'icloud.com', 'mzstatic.com'), 'Apple系', 'site'),
    (('telegram.org', 't.me'), 'Telegram', 'site'),
    (('openai.com', 'chatgpt.com'), 'OpenAI', 'site'),
    (('anthropic.com', 'claude.ai'), 'Anthropic', 'site'),
    (('video.twimg.com',), 'X 视频（video.twimg.com）', 'site'),
    (('twimg.com',), 'X 图片/静态（twimg）', 'site'),
    (('x.com', 'twitter.com', 't.co'), 'X 主站/短链', 'site'),
]
SECOND_LEVEL = {'co.uk', 'org.uk', 'com.cn', 'net.cn', 'org.cn', 'com.tw', 'com.hk', 'co.jp', 'com.au', 'com.br'}


PROXY_PORTS = {48443, 53649, 2096, 50211}  # 2026-12-11 slimming: VMess/SS/Trojan/AnyTLS/TUIC ports removed
ORG_RULES = [
    (('fastly',), 'Fastly CDN（站点未知）', 'cdn'),
    (('google',), 'Google系', 'site'),
    (('cloudflare',), 'Cloudflare', 'cdn'),
    (('facebook', 'meta platforms'), 'Meta（Facebook/Instagram系）', 'site'),
    (('aws global accelerator', 'amazon', 'aws '), 'AWS（站点未知）', 'cloud'),
    (('akamai',), 'Akamai CDN（站点未知）', 'cdn'),
    (('huawei',), '华为云（站点未知）', 'cloud'),
    (('microsoft',), 'Microsoft系', 'site'),
    (('github',), 'GitHub', 'site'),
    (('zenlayer',), 'Zenlayer（站点未知）', 'cloud'),
    (('alibaba', 'aliyun', 'aliyun'), '阿里云（站点未知）', 'cloud'),
    (('tencent',), '腾讯云（站点未知）', 'cloud'),
    (('apple',), 'Apple系', 'site'),
    (('cloudfront',), 'CloudFront CDN（站点未知）', 'cdn'),
]
def clean_ip(ip):
    ip = (ip or '').strip()
    if ip.lower().startswith('::ffff:'):
        rest = ip[7:]
        try:
            if ipaddress.ip_address(rest).version == 4:
                return rest
        except Exception:
            pass
    return ip
def client_key(ip):
    ip = clean_ip(ip)
    try:
        a = ipaddress.ip_address(ip)
        if a.version == 6:
            return str(ipaddress.ip_network(ip + '/64', strict=False))
    except Exception:
        pass
    return ip

KNOWN_MAPPINGS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'known_mappings.json')
_km_cache = {'mtime': None, 'rules': []}
def known_mapping(ip, org=''):
    """已知特征段映射（推断，非SNI）：配置 known_mappings.json，mtime 热加载。"""
    try:
        mt = os.path.getmtime(KNOWN_MAPPINGS_PATH)
        if mt != _km_cache['mtime']:
            with open(KNOWN_MAPPINGS_PATH, encoding='utf-8') as f:
                _km_cache['rules'] = json.load(f).get('rules', [])
            _km_cache['mtime'] = mt
    except Exception:
        return None
    o = (org or '').strip().lower()
    try:
        a = ipaddress.ip_address(ip)
    except Exception:
        a = None
    for r in _km_cache['rules']:
        if ip in (r.get('exact_ips') or []):
            return ('map:' + r['name'], r['name'], r.get('kind', 'site'))
        oc = (r.get('org_contains') or '').lower()
        if oc and oc not in o:
            continue
        if a is not None and a.version == 4 and r.get('ipv4_last_octet') is not None:
            if int(ip.rsplit('.', 1)[-1]) == int(r['ipv4_last_octet']):
                return ('map:' + r['name'], r['name'], r.get('kind', 'site'))
        if a is not None and a.version == 6 and r.get('ipv6_last_hextet'):
            if format(a.packed[-2] * 256 + a.packed[-1], 'x') == str(r['ipv6_last_hextet']).lower().lstrip('0') or ip.rsplit(':', 1)[-1].lstrip('0') == str(r['ipv6_last_hextet']).lstrip('0'):
                return ('map:' + r['name'], r['name'], r.get('kind', 'site'))
    return None

def site_of(ip, ptr, org='', sni='', dns=''):
    ip = clean_ip(ip)
    sn = (sni or '').strip().rstrip('.').lower()
    if sn and sn != ip:
        parts = sn.split('.')
        if len(parts) >= 3 and '.'.join(parts[-2:]) in SECOND_LEVEL:
            dom = '.'.join(parts[-3:])
        elif len(parts) >= 2:
            dom = '.'.join(parts[-2:])
        else:
            dom = sn
        return ('sni:' + dom, dom + '（SNI实测）', 'site')
    dn = (dns or '').strip().rstrip('.').lower()
    if dn and dn != ip and '.' in dn:
        parts = dn.split('.')
        if len(parts) >= 3 and '.'.join(parts[-2:]) in SECOND_LEVEL:
            dom = '.'.join(parts[-3:])
        elif len(parts) >= 2:
            dom = '.'.join(parts[-2:])
        else:
            dom = dn
        return ('dns:' + dom, dom + '（DNS兜底）', 'site')
    p = (ptr or '').strip().rstrip('.').lower()
    if not p or 'fastly' in p or 'twimg' in p:
        m = known_mapping(ip, org)
        if m:
            return m
    if not p:
        o = (org or '').strip().lower()
        for keys, name, kind in ORG_RULES:
            if any(k in o for k in keys):
                return ('rule:' + name, name, kind)
        if o:
            return ('org:' + org.strip(), org.strip() + '（站点未知）', 'cloud')
        return ('ip:' + ip, 'IP直连 ' + ip, 'ip')
    for suffixes, name, kind in SITE_RULES:
        for suf in suffixes:
            if p == suf or p.endswith('.' + suf):
                return ('rule:' + name, name, kind)
    parts = p.split('.')
    if len(parts) >= 3 and '.'.join(parts[-2:]) in SECOND_LEVEL:
        dom = '.'.join(parts[-3:])
    elif len(parts) >= 2:
        dom = '.'.join(parts[-2:])
    else:
        dom = p
    return ('dom:' + dom, dom, 'site')

def loc_of(info):
    if not info:
        return ''
    parts = []
    for k in ('country', 'region', 'city'):
        v = (info.get(k) or '').strip()
        if v and v not in parts:
            parts.append(v)
    return '·'.join(parts)

def org_of(info):
    if not info:
        return ''
    return (info.get('org') or info.get('isp') or '').strip()


# 运营商段归属优先于 GeoIP 城市（用户核实）：NAT 出口定位=机房，非实际位置
GEO_OVERRIDES = [
    ('2409:8a60:', {'country': '中国', 'region': '重庆', 'city': '重庆',
                    'isp': '重庆移动', 'org': '重庆移动',
                    'geo_note': '2409:8a60:: 为重庆移动 IPv6 段，GeoIP 误标广州，已按运营商段修正'}),
    ('39.144.', {'country': '中国', 'region': '重庆', 'city': '重庆（移动蜂窝NAT出口）',
                 'geo_note': '中国移动蜂窝 NAT 出口段，GeoIP 定位到核心网机房（长生桥镇），非实际位置'}),
]

def geo_override(ip, info):
    info = dict(info or {})
    for prefix, ov in GEO_OVERRIDES:
        if ip.startswith(prefix):
            info.update(ov)
            break
    return info

def _pctile(vals, q):
    if not vals:
        return 0
    v = sorted(vals)
    return v[min(len(v) - 1, int(q * len(v)))]

def behavior_of(tot, sent, recv, flows, ips, avg_dur_s, dur_p90_s, short_flows):
    """行为形态分类（规则透明，推断非实测）：返回 [{label, rule}]。"""
    out = []
    up_share = sent / tot if tot else 0
    if tot >= 10 * 1024 * 1024 and recv >= 20 * max(sent, 1):
        out.append({'label': '视频/下载型', 'rule': '总量>=10MB且下行>=20x上行'})
    elif tot >= 10 * 1024 * 1024 and recv >= 4 * max(sent, 1):
        out.append({'label': '下载型', 'rule': '总量>=10MB且下行>=4x上行'})
    if (tot >= 5 * 1024 * 1024 and flows >= 20 and sent >= 512 * 1024
            and 0.02 <= up_share <= 0.40 and avg_dur_s >= 60):
        out.append({'label': 'API交互型',
                    'rule': '总量>=5MB,连接>=20,上行占比2%-40%,均时长>=60s'})
    if tot >= 1024 * 1024 and sent >= 4 * max(recv, 1):
        out.append({'label': '上传型', 'rule': '总量>=1MB且上行>=4x下行'})
    if flows >= 5 and dur_p90_s >= 1800:
        out.append({'label': '长连接型', 'rule': '连接>=5且时长P90>=30分钟'})
    if flows >= 20 and short_flows >= 0.7 * flows:
        out.append({'label': '频繁短连接', 'rule': '连接>=20且<5分钟连接占>=70%'})
    return out

def proxy_audit_data():
    now = int(time.time())
    pdb = os.path.join(DATA, 'proxy_audit.db')
    out = {'now': now, 'windows': {}, 'recent': [], 'data_since': None}
    if not os.path.exists(pdb):
        for k in ('24h', '7d'):
            out['windows'][k] = {'flows': 0, 'dests': 0, 'sent': 0, 'recv': 0, 'top': [], 'inbound': [], 'sites': [], 'clients': [], 'client_count': 0, 'conclusions': [], 'coverage': {}}
        return out
    c = sqlite3.connect('file:%s?mode=ro' % pdb, uri=True)
    ptr = {}
    try:
        ptr = {clean_ip(r[0]): r[1] for r in c.execute('SELECT ip,ptr FROM proxy_ptr')}
    except Exception:
        pass
    sni = {}
    try:
        for r in c.execute('SELECT ip,host_name,last_seen FROM proxy_sni ORDER BY last_seen'):
            sni[clean_ip(r[0])] = r[1]
    except Exception:
        pass
    dns_ans = {}
    try:
        for r in c.execute('SELECT ip,domain FROM proxy_dns_answers ORDER BY last_seen'):
            dns_ans[clean_ip(r[0])] = r[1]
    except Exception:
        pass
    ipinfo = {}
    try:
        for r in c.execute('SELECT ip,country,region,city,isp,org,asn,status FROM proxy_ipinfo'):
            if r[7] == 'success':
                ipinfo[clean_ip(r[0])] = geo_override(clean_ip(r[0]),
                    {'country': r[1], 'region': r[2], 'city': r[3],
                     'isp': r[4], 'org': r[5], 'asn': r[6]})
    except Exception:
        pass
    inbound_tags = {}
    try:
        for wh, tag, direction, traffic, ihost in c.execute(
                "SELECT window_hours,tag,direction,traffic,"
                "COALESCE(host,'shoc') FROM proxy_inbound_stats"):
            k = '24h' if wh == 24 else '7d'
            e = next((x for x in inbound_tags.setdefault(k, []) if x['tag'] == tag and x['host'] == ihost), None)
            if e is None:
                e = {'tag': tag, 'host': ihost, 'down': 0, 'up': 0}
                inbound_tags[k].append(e)
            e['down' if direction == 0 else 'up'] += traffic or 0
        for k in inbound_tags:
            inbound_tags[k].sort(key=lambda x: -(x['down'] + x['up']))
    except Exception:
        inbound_tags = {}
    row = c.execute("SELECT MIN(first_seen) FROM proxy_flows WHERE dir='out'").fetchone()
    out['data_since'] = row[0] if row else None
    for key, span in (('24h', 86400), ('7d', 7 * 86400)):
        since = now - span
        try:
            rows = list(c.execute(
                "SELECT peer_addr,peer_port,proto,proc,first_seen,last_seen,bytes_sent,bytes_recv,samples,host "
                "FROM proxy_flows WHERE dir='out' AND last_seen>=?", (since,)))
        except Exception:
            rows = [r + ('shoc',) for r in c.execute(
                "SELECT peer_addr,peer_port,proto,proc,first_seen,last_seen,bytes_sent,bytes_recv,samples "
                "FROM proxy_flows WHERE dir='out' AND last_seen>=?", (since,))]
        total_sent = sum(r[6] or 0 for r in rows)
        total_recv = sum(r[7] or 0 for r in rows)
        grand = total_sent + total_recv
        sites = {}
        for ip, port, proto, proc, first, last, bs, br, samples, host in rows:
            bs = bs or 0; br = br or 0
            skey, name, kind = site_of(ip, ptr.get(clean_ip(ip), ''), org_of(ipinfo.get(clean_ip(ip))), sni.get(clean_ip(ip), ''), dns_ans.get(clean_ip(ip), ''))
            s = sites.get(skey)
            if s is None:
                s = sites[skey] = {'name': name, 'kind': kind, 'flows': 0, 'ips': set(), 'sent': 0, 'recv': 0,
                                   'first': first, 'last': last, 'ports': {}, 'protos': {}, 'ptrs': {},
                                   'ip_bytes': {}, 'long_flows': 0, 'short_flows': 0, 'night_flows': 0,
                                   'max_flow': 0, 'dur_sum': 0, 'durs': [], 'regions': {}, 'asns': {},
                                   'orgs': {}, 'procs': {}, 'hosts': {}, 'hourly': [0] * 24,
                                   'started_6h': 0, 'started_prev6h': 0}
            s['flows'] += 1; s['ips'].add(ip); s['sent'] += bs; s['recv'] += br
            s['first'] = min(s['first'], first); s['last'] = max(s['last'], last)
            s['ports'][str(port)] = s['ports'].get(str(port), 0) + 1
            s['protos'][proto] = s['protos'].get(proto, 0) + 1
            p = ptr.get(clean_ip(ip), '')
            if p:
                s['ptrs'][p] = s['ptrs'].get(p, 0) + (bs + br)
            s['ip_bytes'][ip] = s['ip_bytes'].get(ip, 0) + bs + br
            dur = max(0, last - first)
            s['dur_sum'] += dur
            s['durs'].append(dur)
            s['procs'][proc] = s['procs'].get(proc, 0) + bs + br
            s['hosts'][host or 'shoc'] = s['hosts'].get(host or 'shoc', 0) + bs + br
            _info = ipinfo.get(clean_ip(ip)) or {}
            for _k, _v in (('regions', loc_of(_info)), ('asns', _info.get('asn', '')),
                           ('orgs', org_of(_info))):
                if _v:
                    s[_k][_v] = s[_k].get(_v, 0) + bs + br
            if dur >= 3600:
                s['long_flows'] += 1
            if dur < 300:
                s['short_flows'] += 1
            mid_hour = ((first + last) // 2 + 8 * 3600) // 3600 % 24
            if mid_hour < 6:
                s['night_flows'] += 1
            s['max_flow'] = max(s['max_flow'], bs + br)
            age_h = (now - first) // 3600
            if 0 <= age_h < 24:
                s['hourly'][23 - int(age_h)] += 1
            if first >= now - 6 * 3600:
                s['started_6h'] += 1
            elif first >= now - 12 * 3600:
                s['started_prev6h'] += 1
        site_list = []
        for s in sites.values():
            tot = s['sent'] + s['recv']
            share = (tot / grand * 100) if grand else 0
            tags = []
            if share >= 20:
                tags.append('流量大头')
            elif share >= 5:
                tags.append('主要去向')
            if tot >= 10 * 1024 * 1024 and s['recv'] >= 4 * max(s['sent'], 1):
                tags.append('下载型')
            if tot >= 1024 * 1024 and s['sent'] >= 4 * max(s['recv'], 1):
                tags.append('上传型')
            if s['flows'] >= 20 and s['short_flows'] >= 0.7 * s['flows']:
                tags.append('频繁短连接')
            if s['long_flows'] >= 3:
                tags.append('长连接')
            if s['flows'] >= 10 and s['night_flows'] >= 0.4 * s['flows']:
                tags.append('夜间活跃')
            if tot and s['max_flow'] >= 0.5 * tot and s['flows'] >= 3:
                tags.append('单连接占大头')
            if s['kind'] in ('cdn', 'cloud', 'ip'):
                tags.append('站点不可识别')
            _avg_dur = s['dur_sum'] / max(s['flows'], 1)
            _p90 = _pctile(s['durs'], 0.9)
            _beh = behavior_of(tot, s['sent'], s['recv'], s['flows'], len(s['ips']),
                               _avg_dur, _p90, s['short_flows'])
            for _b in _beh:
                if _b['label'] not in tags:
                    tags.append(_b['label'])
            site_list.append({
                'name': s['name'], 'kind': s['kind'], 'flows': s['flows'], 'ips': len(s['ips']),
                'behavior': _beh,
                'up_share_pct': round(s['sent'] / tot * 100, 1) if tot else 0,
                'down_up_ratio': round(s['recv'] / max(s['sent'], 1), 1),
                'flows_per_ip': round(s['flows'] / max(len(s['ips']), 1), 1),
                'dur_p50_min': round(_pctile(s['durs'], 0.5) / 60, 1),
                'dur_p90_min': round(_p90 / 60, 1),
                'dur_max_min': round(max(s['durs'], default=0) / 60, 1),
                'regions': sorted(s['regions'].items(), key=lambda x: -x[1])[:3],
                'asns': sorted(s['asns'].items(), key=lambda x: -x[1])[:3],
                'orgs': sorted(s['orgs'].items(), key=lambda x: -x[1])[:3],
                'procs': sorted(s['procs'].items(), key=lambda x: -x[1]),
                'hosts': sorted(s['hosts'].items(), key=lambda x: -x[1]),
                'sent': s['sent'], 'recv': s['recv'], 'total': tot, 'share': round(share, 1),
                'first': s['first'], 'last': s['last'], 'tags': tags[:6],
                'ports': sorted(s['ports'].items(), key=lambda x: -x[1])[:4],
                'protos': sorted(s['protos'].items(), key=lambda x: -x[1]),
                'ptrs': [k for k, v in sorted(s['ptrs'].items(), key=lambda x: -x[1])[:5]],
                'top_ips': [[k, v, loc_of(ipinfo.get(clean_ip(k))), org_of(ipinfo.get(clean_ip(k)))] for k, v in sorted(s['ip_bytes'].items(), key=lambda x: -x[1])[:5]],
                'avg_dur_min': round(s['dur_sum'] / max(s['flows'], 1) / 60, 1),
                'hourly': s['hourly'], 'started_6h': s['started_6h'], 'started_prev6h': s['started_prev6h'],
            })
        site_list.sort(key=lambda x: -x['total'])
        # ---- clients (inbound exact) + outbound attribution estimate ----
        try:
            in_rows = list(c.execute(
                "SELECT peer_addr,local_port,proto,first_seen,last_seen,bytes_sent,bytes_recv,host "
                "FROM proxy_flows WHERE dir='in' AND last_seen>=?", (since,)))
        except Exception:
            in_rows = [r + ('shoc',) for r in c.execute(
                "SELECT peer_addr,local_port,proto,first_seen,last_seen,bytes_sent,bytes_recv "
                "FROM proxy_flows WHERE dir='in' AND last_seen>=?", (since,))]
        clients = {}
        noise_excluded = 0
        for ip, lport, proto, first, last, bs, br, host in in_rows:
            if lport not in PROXY_PORTS:
                noise_excluded += 1
                continue
            ip = clean_ip(ip)
            ckey = client_key(ip)
            cl = clients.get(ckey)
            if cl is None:
                cl = clients[ckey] = {'ip': ckey, 'members': set(), 'flows': 0, 'down': 0, 'up': 0,
                                    'first': first, 'last': last, 'ports': {},
                                    'intervals': [], 'hourly': [0] * 24, 'max_flow': 0, 'durs': [], 'protos': {},
                                    'night_flows': 0, 'dest_sites': {}, 'attr_total': 0.0, 'hosts': {}, 'flow_bytes': []}
            cl['members'].add(ip)
            cl['hosts'][host or 'shoc'] = cl['hosts'].get(host or 'shoc', 0) + (bs or 0) + (br or 0)
            if len(cl['flow_bytes']) < 2000:
                cl['flow_bytes'].append((bs or 0) + (br or 0))
            cl['max_flow'] = max(cl['max_flow'], (bs or 0) + (br or 0))
            cl['flows'] += 1
            cl['down'] += bs or 0   # server -> client
            cl['up'] += br or 0     # client -> server
            cl['first'] = min(cl['first'], first); cl['last'] = max(cl['last'], last)
            cl['ports'][str(lport)] = cl['ports'].get(str(lport), 0) + 1
            cl['durs'].append(max(0, last - first))
            cl['protos'][proto] = cl['protos'].get(proto, 0) + 1
            cl['intervals'].append((first, last))
            age_h = (now - first) // 3600
            if 0 <= age_h < 24:
                cl['hourly'][23 - int(age_h)] += 1
            mid_hour = ((first + last) // 2 + 8 * 3600) // 3600 % 24
            if mid_hour < 6:
                cl['night_flows'] += 1
        for cl in clients.values():
            cl['total'] = cl['down'] + cl['up']
            merged = []
            for a, b in sorted(cl['intervals']):
                if merged and a <= merged[-1][1] + 180:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], b))
                else:
                    merged.append((a, b))
            cl['merged'] = merged
        client_total_all = sum(cl['total'] for cl in clients.values())
        attr_single = 0; attr_multi = 0; attr_none = 0
        site_name = {}
        for ip, port, proto, proc, first, last, bs, br, samples, host in rows:
            tot = (bs or 0) + (br or 0)
            if not tot:
                continue
            skey, name, kind = site_of(ip, ptr.get(clean_ip(ip), ''), org_of(ipinfo.get(clean_ip(ip))), sni.get(clean_ip(ip), ''), dns_ans.get(clean_ip(ip), ''))
            site_name[skey] = name
            active = []
            for cl in clients.values():
                for a, b in cl['intervals']:
                    if a - 180 <= first <= b + 180:
                        active.append(cl)
                        break
            if not active:
                attr_none += tot
                continue
            if len(active) == 1:
                attr_single += tot
                weights = [(active[0], 1.0)]
            else:
                attr_multi += tot
                wsum = sum(cl['total'] for cl in active) or 1
                weights = [(cl, cl['total'] / wsum) for cl in active]
            for cl, w in weights:
                cl['dest_sites'][skey] = cl['dest_sites'].get(skey, 0.0) + tot * w
                cl['attr_total'] += tot * w
        client_list = []
        for cl in clients.values():
            info = geo_override(cl['ip'], ipinfo.get(cl['ip']) or next((ipinfo[m] for m in cl['members'] if m in ipinfo), None))
            _med = _pctile(cl['flow_bytes'], 0.5)
            _avg_dur = sum(cl['durs']) / max(len(cl['durs']), 1)
            cl['probe'] = (cl['flows'] >= 30
                           and _pctile(cl['flow_bytes'], 0.9) < 64 * 1024
                           and _med < 32 * 1024 and len(cl['ports']) >= 3
                           and cl['total'] < 20 * 1024 * 1024 and _avg_dur < 180)
            cl['noise'] = cl['max_flow'] < 10 * 1024 or cl['probe']
            share = (cl['total'] / client_total_all * 100) if client_total_all else 0
            tags = []
            if share >= 50:
                tags.append('主力客户端')
            elif share >= 5:
                tags.append('主要客户端')
            if cl['probe']:
                tags.append('测速/保活（推断）')
            elif cl['noise']:
                tags.append('scanner/noise')
            elif cl['total'] < 5 * 1024 * 1024:
                tags.append('小流量')
            if len(cl['ports']) >= 3:
                tags.append('多入站端口')
            if cl['flows'] >= 10 and cl['night_flows'] >= 0.4 * cl['flows']:
                tags.append('夜间活跃')
            top_sites = [[site_name.get(k, k), int(v),
                          round(v / cl['attr_total'] * 100, 1) if cl['attr_total'] else 0]
                         for k, v in sorted(cl['dest_sites'].items(), key=lambda x: -x[1])[:12]]
            loc = loc_of(info)
            label = (loc.split('·')[-1] + ' ' if loc else '') + cl['ip']
            client_list.append({
                'id': cl['ip'], 'label': label, 'members': len(cl['members']),
                'noise': cl['noise'], 'probe': cl['probe'],
                'hosts': sorted(cl['hosts'].items(), key=lambda x: -x[1]),
                'median_flow_bytes': _pctile(cl['flow_bytes'], 0.5),
                'ip': cl['ip'], 'loc': loc,
                'isp': (info or {}).get('isp', ''), 'org': (info or {}).get('org', ''),
                'geo_note': (info or {}).get('geo_note', ''),
                'asn': (info or {}).get('asn', ''),
                'flows': cl['flows'], 'down': cl['down'], 'up': cl['up'],
                'total': cl['total'], 'share': round(share, 1),
                'ports': sorted(cl['ports'].items(), key=lambda x: -x[1])[:6],
                'protos': sorted(cl['protos'].items(), key=lambda x: -x[1]),
                'up_share_pct': round(cl['up'] / cl['total'] * 100, 1) if cl['total'] else 0,
                'avg_dur_min': round(sum(cl['durs']) / max(len(cl['durs']), 1) / 60, 1),
                'dur_p90_min': round(_pctile(cl['durs'], 0.9) / 60, 1),
                'first': cl['first'], 'last': cl['last'], 'hourly': cl['hourly'],
                'tags': tags[:4], 'top_sites': top_sites,
            })
        client_list.sort(key=lambda x: -x['total'])
        unknown = sum(s['total'] for s in site_list if s['kind'] == 'ip')
        known_sites = [s for s in site_list if s['kind'] == 'site']
        top3 = sum(s['total'] for s in site_list[:3])
        conclusions = []
        if client_list and client_total_all:
            top_cl = client_list[0]
            conclusions.append('有效客户端 %d 个（另有 %d 个扫描/噪声已折叠），主力客户端（%s）占入站流量 %.0f%%'
                               % (sum(1 for cl in client_list if not cl['noise']), sum(1 for cl in client_list if cl['noise']), top_cl['loc'] or '位置未知', top_cl['share']))
        if grand:
            conclusions.append('去向归属可读占 %.0f%%（含 Org 归并的基础设施分组），裸 IP 直连占 %.0f%%（SNI实测优先，无SNI的CDN/云只到基础设施层）'
                               % ((grand - unknown) / grand * 100, unknown / grand * 100))
            if known_sites:
                k = known_sites[0]
                conclusions.append('可识别站点中流量最大：%s，占全部 %.1f%%，%d 条连接 / %d 个IP' % (k['name'], k['share'], k['flows'], k['ips']))
            conclusions.append('前三大去向合计占 %.0f%%；下行/上行比 %.1f:1' % (top3 / grand * 100, total_recv / max(total_sent, 1)))
            up = [s['name'] for s in site_list if '上传型' in s['tags']][:3]
            if up:
                conclusions.append('上传型去向：' + '、'.join(up))
            night = [s['name'] for s in site_list if '夜间活跃' in s['tags']][:3]
            if night:
                conclusions.append('夜间活跃去向：' + '、'.join(night))
            api_like = [s['name'] for s in site_list
                        if any(b['label'] == 'API交互型' for b in s['behavior'])][:3]
            if api_like:
                conclusions.append('API交互型去向（双向/多连接/中长时长，规则推断）：' + '、'.join(api_like))
            freq = [s['name'] for s in site_list if '频繁短连接' in s['tags']][:3]
            if freq:
                conclusions.append('频繁短连接：' + '、'.join(freq))
        dests = len({r[0] for r in rows})
        ptr_dests = len({r[0] for r in rows if ptr.get(r[0])})
        coverage = {'dests': dests, 'ptr_dests': ptr_dests,
                    'ptr_pct': round(ptr_dests / dests * 100) if dests else 0,
                    'unknown_share': round(unknown / grand * 100, 1) if grand else 0,
                    'clients': len(client_list),
                    'client_geo': sum(1 for cl in client_list if cl['loc']),
                    'dest_geo': len({r[0] for r in rows if clean_ip(r[0]) in ipinfo}),
                    'dest_geo_pct': round(len({r[0] for r in rows if clean_ip(r[0]) in ipinfo}) / dests * 100) if dests else 0,
                    'attr_single_pct': round(attr_single / grand * 100) if grand else 0,
                    'readable_pct': round((grand - unknown) / grand * 100, 1) if grand else 0,
                    'org_pct': round(sum((r[6] or 0) + (r[7] or 0) for r in rows if org_of(ipinfo.get(clean_ip(r[0])))) / grand * 100, 1) if grand else 0,
                    'noise_clients': sum(1 for cl in client_list if cl['noise']),
                    'probe_clients': sum(1 for cl in client_list if cl.get('probe')),
                    'hosts': sorted({h for cl in client_list for h, _ in cl['hosts']}),
                    'noise_excluded_flows': noise_excluded}
        links = []
        for cl in client_list:
            if cl['noise']:
                continue
            for name, b, _pct in cl['top_sites']:
                links.append({'client': cl['id'], 'site': name, 'bytes': b})
        links.sort(key=lambda x: -x['bytes'])
        hourly_all = [0] * 24
        for r in rows:
            age_h = (now - r[4]) // 3600
            if 0 <= age_h < 24:
                hourly_all[23 - int(age_h)] += 1
        _beh_summary = {}
        for s in site_list:
            for b in s['behavior']:
                e = _beh_summary.setdefault(b['label'], {'label': b['label'], 'rule': b['rule'],
                                                         'sites': 0, 'total': 0})
                e['sites'] += 1; e['total'] += s['total']
        _beh_summary = sorted(_beh_summary.values(), key=lambda x: -x['total'])
        top = [{'ip': clean_ip(r[0]), 'sni': sni.get(clean_ip(r[0]), ''), 'ptr': ptr.get(clean_ip(r[0]), ''), 'loc': loc_of(ipinfo.get(clean_ip(r[0]))),
                'org': org_of(ipinfo.get(clean_ip(r[0]))),
                'asn': (ipinfo.get(clean_ip(r[0])) or {}).get('asn', ''),
                'port': r[1], 'proto': r[2],
                'flows': r[3], 'sent': r[4] or 0, 'recv': r[5] or 0, 'last': r[6],
                'first': r[7], 'up_share_pct': round((r[4] or 0) / max((r[4] or 0) + (r[5] or 0), 1) * 100, 1)}
               for r in c.execute("SELECT peer_addr,peer_port,proto,COUNT(*),SUM(bytes_sent),SUM(bytes_recv),MAX(last_seen),MIN(first_seen) FROM proxy_flows WHERE dir='out' AND last_seen>=? GROUP BY peer_addr,peer_port,proto ORDER BY SUM(bytes_sent)+SUM(bytes_recv) DESC, MAX(last_seen) DESC LIMIT 50", (since,))]
        nets = {}
        for ip, bs, br, last in c.execute("SELECT peer_addr,bytes_sent,bytes_recv,last_seen FROM proxy_flows WHERE dir='in' AND last_seen>=?", (since,)):
            ip = clean_ip(ip)
            try:
                a = ipaddress.ip_address(ip)
                net = str(ipaddress.ip_network(ip + ('/24' if a.version == 4 else '/64'), strict=False))
            except Exception:
                net = 'other'
            n = nets.setdefault(net, {'net': net, 'flows': 0, 'sent': 0, 'recv': 0, 'last': 0})
            n['flows'] += 1; n['sent'] += bs or 0; n['recv'] += br or 0; n['last'] = max(n['last'], last)
        out['windows'][key] = {'flows': len(rows), 'dests': dests, 'sent': total_sent, 'recv': total_recv,
                               'sites': site_list[:40], 'site_count': len(site_list),
                               'clients': client_list[:30], 'client_count': sum(1 for cl in client_list if not cl['noise']),
                               'links': links[:60], 'hourly': hourly_all,
                               'conclusions': conclusions, 'coverage': coverage,
                               'top': top, 'inbound': sorted(nets.values(), key=lambda x: -(x['sent'] + x['recv']))[:30],
                               'inbound_tags': inbound_tags.get(key, []),
                               'behavior_summary': _beh_summary,
                               'domain_dimension': {'sni': True, 'dns_log_ingested': bool(dns_ans),
                                                    'note': 'SNI嗅探实测优先（保留14天），无SNI时DNS应答兜底（ECH场景，保留7天），再PTR反查+Org归并+特征段映射推断'}}
    try:
        out['gateway'] = gateway_data(c, now, sni, dns_ans, ptr, ipinfo)
    except Exception as _e:
        out['gateway'] = {'error': str(_e)[:200]}
    out['recent'] = [{'last': r[0], 'proc': r[1], 'ip': clean_ip(r[2]), 'sni': sni.get(clean_ip(r[2]), ''), 'ptr': ptr.get(clean_ip(r[2]), ''),
                      'loc': loc_of(ipinfo.get(clean_ip(r[2]))), 'org': org_of(ipinfo.get(clean_ip(r[2]))),
                      'asn': (ipinfo.get(clean_ip(r[2])) or {}).get('asn', ''), 'port': r[3],
                      'proto': r[4], 'sent': r[5] or 0, 'recv': r[6] or 0,
                      'first': r[7], 'dur_min': round(max(0, r[0] - r[7]) / 60, 1)}
                     for r in c.execute("SELECT last_seen,proc,peer_addr,peer_port,proto,bytes_sent,bytes_recv,first_seen FROM proxy_flows WHERE dir='out' ORDER BY last_seen DESC LIMIT 100")]
    c.close()
    return out


CAT_PATH = os.path.join(BASE, 'domain_categories.json')
_cat_cache = {'mtime': None, 'cfg': {}}
def domain_cfg():
    try:
        mt = os.path.getmtime(CAT_PATH)
        if mt != _cat_cache['mtime']:
            with open(CAT_PATH, encoding='utf-8') as f:
                _cat_cache['cfg'] = json.load(f)
            _cat_cache['mtime'] = mt
    except Exception:
        pass
    return _cat_cache['cfg']

CAT_LABEL = {'info': '信息消费', 'work': '工作开发', 'api': '自动化API',
             'background': '后台同步', 'telemetry': '遥测追踪', 'other': '其他'}
def registrable(host):
    h = (host or '').strip().rstrip('.').lower()
    parts = h.split('.')
    if len(parts) >= 3 and '.'.join(parts[-2:]) in SECOND_LEVEL:
        return '.'.join(parts[-3:])
    if len(parts) >= 2:
        return '.'.join(parts[-2:])
    return h

def category_of(host):
    h = (host or '').strip().rstrip('.').lower()
    cats = (domain_cfg().get('categories') or {})
    for cat in ('telemetry', 'api', 'background', 'info', 'work'):
        for suf in cats.get(cat) or []:
            if h == suf or h.endswith('.' + suf):
                return cat
    return 'other'

def gateway_data(c, now, sni, dns_ans, ptr, ipinfo):
    """Private full-traffic gateway observability: domain attribution,
    three-class split, behaviour audit, API monitor, security, quality,
    DNS. Rules are transparent inference, labelled as such."""
    out = {}
    # ---- domain-level destinations from conn obs (SNI measured) ----
    domains = {}
    for span_key, span in (('24h', 86400), ('7d', 7 * 86400)):
        d = {}
        try:
            for host, up, down, start, last in c.execute(
                    "SELECT host,upload,download,start_ts,last_seen "
                    "FROM proxy_conn_obs WHERE last_seen>=?", (now - span,)):
                dom = registrable(host)
                e = d.setdefault(dom, {'domain': dom, 'hosts': set(),
                                       'conns': 0, 'up': 0, 'down': 0,
                                       'first': start, 'last': last,
                                       'starts': []})
                e['hosts'].add(host); e['conns'] += 1
                e['up'] += up or 0; e['down'] += down or 0
                e['first'] = min(e['first'], start)
                e['last'] = max(e['last'], last)
                e['starts'].append(start)
        except Exception:
            d = {}
        lst = []
        for e in d.values():
            tot = e['up'] + e['down']
            cat = category_of(e['domain'])
            up_share = e['up'] / tot if tot else 0
            if cat == 'api' or (e['conns'] >= 20 and 0.02 <= up_share <= 0.40
                                and tot >= 1024 * 1024):
                cls, rule = '自动化API', '分类=api 或 连接>=20且上行占比2%-40%且总量>=1MB'
            elif cat in ('background', 'telemetry'):
                cls, rule = '后台同步', '域名分类=' + CAT_LABEL[cat]
            elif e['conns'] >= 30 and tot < 5 * 1024 * 1024:
                cls, rule = '后台同步', '连接>=30且总量<5MB（心跳/同步形态）'
            else:
                cls, rule = '前台交互', '其余（人在刷/交互形态推断）'
            starts_1h = sum(1 for t in e['starts'] if t >= now - 3600)
            avg_hourly = len(e['starts']) / max(span / 3600, 1)
            burst = starts_1h >= 300 or (starts_1h >= 100
                                         and starts_1h >= 10 * max(avg_hourly, 1))
            lst.append({'domain': e['domain'], 'hosts': sorted(e['hosts'])[:5],
                        'conns': e['conns'], 'up': e['up'], 'down': e['down'],
                        'total': tot, 'category': CAT_LABEL[cat],
                        'class': cls, 'class_rule': rule,
                        'up_share_pct': round(up_share * 100, 1),
                        'first': e['first'], 'last': e['last'],
                        'starts_1h': starts_1h, 'burst': burst})
        lst.sort(key=lambda x: -x['total'])
        domains[span_key] = lst
    out['domains'] = {k: v[:30] for k, v in domains.items()}
    # three-class split per window (conn-obs bytes; SNI-measured subset)
    out['classes'] = {}
    for span_key, lst in domains.items():
        agg = {}
        for e in lst:
            a = agg.setdefault(e['class'], {'class': e['class'], 'total': 0,
                                            'conns': 0, 'domains': 0})
            a['total'] += e['total']; a['conns'] += e['conns']
            a['domains'] += 1
        tot = sum(a['total'] for a in agg.values())
        for a in agg.values():
            a['share'] = round(a['total'] / tot * 100, 1) if tot else 0
        out['classes'][span_key] = sorted(agg.values(),
                                          key=lambda x: -x['total'])
    out['classes_note'] = ('三类拆分基于 SNI 连接观测（域名级实测子集，'
                           '无 SNI 流量不在内）；分类规则见各域名 class_rule，'
                           '为推断非实测')
    # ---- API monitor: high-frequency domains + burst marks ----
    api = [e for e in domains['7d']
           if e['class'] == '自动化API' or e['conns'] >= 50 or e['burst']]
    api.sort(key=lambda x: -x['conns'])
    out['api_monitor'] = api[:20]
    # ---- behaviour audit: real active span per CST day (7d) ----
    days = {}
    try:
        in_rows = list(c.execute(
            "SELECT peer_addr,local_port,first_seen,last_seen,bytes_sent,"
            "bytes_recv FROM proxy_flows WHERE dir='in' AND last_seen>=?",
            (now - 7 * 86400,)))
    except Exception:
        in_rows = []
    # probe/noise client classes (same rule family as client cards)
    by_client = {}
    for ip, lport, first, last, bs, br in in_rows:
        if lport not in PROXY_PORTS:
            continue
        by_client.setdefault(client_key(ip), []).append(
            (first, last, (bs or 0) + (br or 0), lport))
    probe_clients = set()
    for cc, fl in by_client.items():
        byt = sorted(x[2] for x in fl)
        med = byt[len(byt) // 2] if byt else 0
        ports = len({x[3] for x in fl})
        total = sum(byt)
        if (len(fl) >= 30 and med < 32 * 1024 and ports >= 3
                and total < 20 * 1024 * 1024):
            probe_clients.add(cc)
    for ip, lport, first, last, bs, br in in_rows:
        if lport not in PROXY_PORTS or client_key(ip) in probe_clients:
            continue
        tot = (bs or 0) + (br or 0)
        if tot < 50 * 1024 and last - first < 60:
            continue  # heartbeat / tiny
        day = time.strftime('%Y-%m-%d', time.gmtime(last + 8 * 3600))
        e = days.setdefault(day, {'day': day, 'first': first, 'last': last,
                                  'flows': 0, 'bytes': 0,
                                  'hours': [0] * 24})
        e['first'] = min(e['first'], first)
        e['last'] = max(e['last'], last)
        e['flows'] += 1; e['bytes'] += tot
        e['hours'][int(time.strftime('%H', time.gmtime(first + 8 * 3600)))] += 1
    out['activity'] = [days[k] for k in sorted(days)]
    out['activity_note'] = ('过滤测速/保活客户端与 <50KB 且 <60s 的心跳连接后，'
                            '入站有效交互的首末时间（CST）；连接采样口径，'
                            '非屏幕使用时间')
    # info vs work distribution (domain bytes by category, 7d conn obs)
    cat_agg = {}
    for e in domains['7d']:
        a = cat_agg.setdefault(e['category'], {'category': e['category'],
                                               'total': 0, 'conns': 0})
        a['total'] += e['total']; a['conns'] += e['conns']
    tot = sum(a['total'] for a in cat_agg.values())
    for a in cat_agg.values():
        a['share'] = round(a['total'] / tot * 100, 1) if tot else 0
    out['category_dist'] = sorted(cat_agg.values(), key=lambda x: -x['total'])
    # ---- security: alerts + silent-period background domains ----
    alerts = []
    try:
        for aid, kind, ts, detail, sent in c.execute(
                "SELECT id,kind,ts,detail,sent FROM proxy_alerts "
                "ORDER BY ts DESC LIMIT 20"):
            alerts.append({'kind': kind, 'ts': ts, 'detail': detail,
                           'sent': bool(sent)})
    except Exception:
        pass
    out['alerts'] = alerts
    silent = {}
    try:
        for host, up, down, start in c.execute(
                "SELECT host,upload,download,start_ts FROM proxy_conn_obs "
                "WHERE start_ts>=?", (now - 7 * 86400,)):
            hod = int(time.strftime('%H', time.gmtime(start + 8 * 3600)))
            if 1 <= hod < 5:
                dom = registrable(host)
                e = silent.setdefault(dom, {'domain': dom, 'conns': 0,
                                            'total': 0,
                                            'category': CAT_LABEL[category_of(dom)]})
                e['conns'] += 1; e['total'] += (up or 0) + (down or 0)
    except Exception:
        pass
    out['silent_domains'] = sorted(silent.values(),
                                   key=lambda x: -x['conns'])[:20]
    out['silent_note'] = '近7天凌晨01-05时(CST)发起连接的域名（SNI观测）；遥测/后台偷跑排查清单'
    # ---- quality: RTT/retrans (ss) + DNS elapsed ----
    q = {'rtt_avg_ms': None, 'rtt_max_ms': None, 'retrans': 0,
         'bytes_retrans': 0, 'samples': 0,
         'failure_note': '连接失败率在已建立连接采样与 clash_api 中不可得，未虚构；以重传与 RTT 代替观测'}
    try:
        r = c.execute(
            "SELECT SUM(rtt_n),SUM(rtt_sum_ms),MAX(rtt_max_ms),SUM(retrans),"
            "SUM(bytes_retrans),COUNT(*) FROM proxy_quality WHERE minute>=?",
            (now - 86400,)).fetchone()
        if r:
            q['samples'] = r[5] or 0
            q['retrans'] = r[3] or 0
            q['bytes_retrans'] = r[4] or 0
            if r[0]:
                q['rtt_avg_ms'] = round(r[1] / r[0], 1)
                q['rtt_max_ms'] = round(r[2] or 0, 1)
    except Exception:
        pass
    out['quality'] = q
    # ---- DNS aggregate ----
    dns = {'queries_24h': 0, 'queries_7d': 0, 'cached_pct': None,
           'elapsed_avg_ms': None, 'top': [], 'answers': len(dns_ans),
           'last_hour': None,
           'note': 'AdGuardHome querylog 小时聚合（不存原始明细）；应答IP保留7天作ECH/SNI缺失兜底'}
    try:
        for span, key in ((86400, 'queries_24h'), (7 * 86400, 'queries_7d')):
            r = c.execute(
                "SELECT SUM(queries),SUM(cached),SUM(elapsed_us_sum),MAX(hour) "
                "FROM proxy_dns_hourly WHERE hour>=?",
                (now - span,)).fetchone()
            if r and r[0]:
                dns[key] = r[0]
                if key == 'queries_24h':
                    dns['cached_pct'] = round((r[1] or 0) / r[0] * 100, 1)
                    dns['elapsed_avg_ms'] = round((r[2] or 0) / r[0] / 1000, 1)
                    dns['last_hour'] = r[3]
        dns['top'] = [{'domain': registrable(r[0]), 'qname': r[0],
                       'queries': r[1],
                       'category': CAT_LABEL[category_of(r[0])]}
                      for r in c.execute(
                          "SELECT qname,SUM(queries) q FROM proxy_dns_hourly "
                          "WHERE hour>=? GROUP BY qname ORDER BY q DESC LIMIT 15",
                          (now - 7 * 86400,))]
    except Exception:
        pass
    out['dns'] = dns
    cfg = domain_cfg()
    out['adblock'] = cfg.get('adblock') or {'enabled': False}
    return out


def ingest_proxy_flows(host, payload):
    """debi 采集器汇入：同 token 通道，行带来源盒标记。"""
    if host not in ('shoc', 'debi'):
        return {'ok': False, 'err': 'bad host'}
    pdb = os.path.join(DATA, 'proxy_audit.db')
    c = sqlite3.connect(pdb, timeout=10)
    cols = [r[1] for r in c.execute('PRAGMA table_info(proxy_flows)')]
    if 'host' not in cols:
        c.execute("ALTER TABLE proxy_flows ADD COLUMN host TEXT DEFAULT 'shoc'")
    n = 0
    for r in (payload.get('proxy_flows') or [])[:5000]:
        try:
            proto, proc, direction, la, lp, pa, pp, first, last, bs, br = r[:11]
            assert direction in ('in', 'out') and proto in ('tcp', 'udp')
            lp = int(lp); pp = int(pp); first = int(first); last = int(last)
            bs = int(bs or 0); br = int(br or 0)
        except Exception:
            continue
        cur = c.execute(
            "UPDATE proxy_flows SET last_seen=MAX(last_seen,?),"
            "bytes_sent=MAX(bytes_sent,?),bytes_recv=MAX(bytes_recv,?),samples=samples+1 "
            "WHERE host=? AND proto=? AND proc=? AND dir=? AND local_addr=? "
            "AND local_port=? AND peer_addr=? AND peer_port=?",
            (last, bs, br, host, proto, proc, direction, la, lp, pa, pp))
        if cur.rowcount == 0:
            c.execute('INSERT INTO proxy_flows VALUES(?,?,?,?,?,?,?,?,?,?,?,1,?)',
                      (proto, proc, direction, la, lp, pa, pp, first, last, bs, br, host))
        n += 1
    stats = payload.get('inbound_stats') or []
    if stats:
        c.execute("""CREATE TABLE IF NOT EXISTS proxy_inbound_stats(
            window_hours INTEGER, tag TEXT, direction INTEGER,
            traffic INTEGER, ts INTEGER, host TEXT DEFAULT 'shoc',
            PRIMARY KEY(window_hours, tag, direction, host))""")
        scols = [r[1] for r in c.execute('PRAGMA table_info(proxy_inbound_stats)')]
        if 'host' not in scols:
            c.execute("ALTER TABLE proxy_inbound_stats ADD COLUMN host TEXT DEFAULT 'shoc'")
        c.execute('DELETE FROM proxy_inbound_stats WHERE host=?', (host,))
        for wh, tag, direction, traffic in stats[:200]:
            c.execute('INSERT OR REPLACE INTO proxy_inbound_stats VALUES(?,?,?,?,?,?)',
                      (int(wh), str(tag)[:64], int(direction), int(traffic or 0),
                       int(time.time()), host))
    sni_rows = payload.get('sni') or []
    if sni_rows:
        c.execute("""CREATE TABLE IF NOT EXISTS proxy_sni(
            ip TEXT, host_name TEXT, box TEXT, first_seen INTEGER,
            last_seen INTEGER, hits INTEGER DEFAULT 1,
            PRIMARY KEY(ip,host_name,box))""")
        for r in sni_rows[:4000]:
            try:
                ip, hn, first, last, hits = r[:5]
                ip = clean_ip(str(ip)[:64]); hn = str(hn)[:253].lower()
                assert hn and '.' in hn
                cur = c.execute(
                    "UPDATE proxy_sni SET last_seen=MAX(last_seen,?),hits=MAX(hits,?) "
                    "WHERE ip=? AND host_name=? AND box=?",
                    (int(last), int(hits or 1), ip, hn, host))
                if cur.rowcount == 0:
                    c.execute('INSERT INTO proxy_sni VALUES(?,?,?,?,?,?)',
                              (ip, hn, host, int(first), int(last), int(hits or 1)))
            except Exception:
                continue
        c.execute('DELETE FROM proxy_sni WHERE last_seen<?',
                  (int(time.time()) - 14 * 86400,))
    conn_rows = payload.get('conn_obs') or []
    if conn_rows:
        c.execute("""CREATE TABLE IF NOT EXISTS proxy_conn_obs(
            conn_id TEXT, box TEXT, host TEXT, dest_ip TEXT, src_class TEXT,
            upload INTEGER, download INTEGER, start_ts INTEGER,
            last_seen INTEGER, PRIMARY KEY(conn_id,box))""")
        for r in conn_rows[:4000]:
            try:
                cid, hn, dip, src, up, down, start, last = r[:8]
                c.execute(
                    "INSERT INTO proxy_conn_obs VALUES(?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(conn_id,box) DO UPDATE SET "
                    "upload=MAX(upload,excluded.upload),"
                    "download=MAX(download,excluded.download),"
                    "last_seen=MAX(last_seen,excluded.last_seen)",
                    (str(cid)[:64], host, str(hn)[:253].lower(),
                     str(dip)[:64], str(src)[:80], int(up or 0),
                     int(down or 0), int(start), int(last)))
            except Exception:
                continue
        c.execute('DELETE FROM proxy_conn_obs WHERE last_seen<?',
                  (int(time.time()) - 7 * 86400,))
    quality_rows = payload.get('quality') or []
    if quality_rows:
        c.execute("""CREATE TABLE IF NOT EXISTS proxy_quality(
            minute INTEGER, box TEXT, tcp_conns INTEGER, rtt_n INTEGER,
            rtt_sum_ms REAL, rtt_max_ms REAL, retrans INTEGER,
            bytes_retrans INTEGER, PRIMARY KEY(minute,box))""")
        for r in quality_rows[:2000]:
            try:
                minute, tcp_n, rtt_n, rtt_sum, rtt_max, retrans, brx = r[:7]
                c.execute('INSERT OR REPLACE INTO proxy_quality '
                          'VALUES(?,?,?,?,?,?,?,?)',
                          (int(minute), host, int(tcp_n or 0), int(rtt_n or 0),
                           float(rtt_sum or 0), float(rtt_max or 0),
                           int(retrans or 0), int(brx or 0)))
            except Exception:
                continue
    c.commit(); c.close()
    return {'ok': True, 'host': host, 'flows': n}

def app(environ, start_response):
    path = environ.get('PATH_INFO','/')
    method = environ.get('REQUEST_METHOD','GET')
    def send(body, code='200 OK', ctype='application/json'):
        start_response(code, [('Content-Type', ctype)])
        return [body if isinstance(body, bytes) else body.encode()]
    if path.endswith('/api/archive') and method == 'POST':
        auth = environ.get('HTTP_AUTHORIZATION','')
        if not token_ok(auth.replace('Bearer ','',1)):
            return send(json.dumps({'ok':False,'err':'bad token'}), '401 Unauthorized')
        host = (environ.get('HTTP_X_HOST') or '').strip()
        filename = (environ.get('HTTP_X_FILENAME') or '').strip()
        if not re.fullmatch(r'[A-Za-z0-9._-]{1,64}', host):
            return send(json.dumps({'ok':False,'err':'bad host'}), '400 Bad Request')
        if not re.fullmatch(r'[A-Za-z0-9._-]{1,180}', filename) or not filename.endswith('.tar.gz') or '..' in filename:
            return send(json.dumps({'ok':False,'err':'bad filename'}), '400 Bad Request')
        try:
            n = int(environ.get('CONTENT_LENGTH') or 0)
        except Exception:
            n = 0
        if n <= 0 or n > 512 * 1024 * 1024:
            return send(json.dumps({'ok':False,'err':'bad length'}), '400 Bad Request')
        dest_dir = os.path.join(ARCHIVES, host)
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, filename)
        tmp = dest + '.part'
        h = hashlib.sha256(); remaining = n
        try:
            with open(tmp, 'wb') as fh:
                while remaining > 0:
                    block = environ['wsgi.input'].read(min(1024 * 1024, remaining))
                    if not block:
                        break
                    fh.write(block); h.update(block); remaining -= len(block)
            if remaining != 0:
                raise IOError('short body')
            os.replace(tmp, dest)
        except Exception as e:
            try: os.remove(tmp)
            except Exception: pass
            return send(json.dumps({'ok':False,'err':str(e)}), '500 Internal Server Error')
        return send(json.dumps({'ok':True,'host':host,'filename':filename,'size':n,'sha256':h.hexdigest()}))

    if path.endswith('/api/blocklist/report') and method == 'POST':
        auth = environ.get('HTTP_AUTHORIZATION','')
        if not token_ok(auth.replace('Bearer ','',1)):
            return send(json.dumps({'ok':False,'err':'bad token'}), '401 Unauthorized')
        try:
            n = int(environ.get('CONTENT_LENGTH') or 0)
            body = json.loads(environ['wsgi.input'].read(n))
            host = str(body.get('host',''))[:32]; assert host
            items = body.get('ips') or []
        except Exception as e:
            return send(json.dumps({'ok':False,'err':str(e)}), '400 Bad Request')
        own = {'208.123.119.252','192.227.187.220','139.9.100.221'}
        now = int(time.time()); exp = now + 7*86400; added = 0
        c = db()
        for it in items[:2000]:
            try:
                ip = str(it.get('ip','')).strip(); cnt = int(it.get('count') or 1)
                addr = ipaddress.ip_address(ip)
            except Exception:
                continue
            if ip in own or not addr.is_global:
                continue
            row = c.execute('SELECT hosts,total_count FROM blocklist WHERE ip=?', (ip,)).fetchone()
            if row:
                hosts = set(filter(None, (row[0] or '').split(','))); hosts.add(host)
                c.execute('UPDATE blocklist SET last_seen=?, total_count=?, hosts=?, expires_at=? WHERE ip=?', (now, row[1]+cnt, ','.join(sorted(hosts)), exp, ip))
            else:
                c.execute('INSERT INTO blocklist VALUES(?,?,?,?,?,?)', (ip, now, now, cnt, host, exp))
            added += 1
        c.commit(); c.close()
        return send(json.dumps({'ok':True,'added':added}))
    if path.endswith('/api/blocklist.txt'):
        auth = environ.get('HTTP_AUTHORIZATION','')
        if not token_ok(auth.replace('Bearer ','',1)):
            return send(json.dumps({'ok':False,'err':'bad token'}), '401 Unauthorized')
        now = int(time.time()); c = db()
        ips = [r[0] for r in c.execute('SELECT ip FROM blocklist WHERE expires_at>? ORDER BY ip', (now,))]
        c.close()
        return send('\n'.join(ips) + ('\n' if ips else ''), ctype='text/plain; charset=utf-8')
    if path.endswith('/api/ingest') and method == 'POST':
        auth = environ.get('HTTP_AUTHORIZATION','')
        if not token_ok(auth.replace('Bearer ','',1)):
            return send(json.dumps({'ok':False,'err':'bad token'}), '401 Unauthorized')
        try:
            n = int(environ.get('CONTENT_LENGTH') or 0)
            payload = json.loads(environ['wsgi.input'].read(n))
            host = str(payload.get('host',''))[:32]
            assert host
        except Exception as e:
            return send(json.dumps({'ok':False,'err':str(e)}), '400 Bad Request')
        if payload.get('proxy_flows') is not None:
            return send(json.dumps(ingest_proxy_flows(host, payload)))
        c = db()
        c.execute('INSERT OR REPLACE INTO snapshots VALUES(?,?,?)', (host, int(time.time()), json.dumps(payload, ensure_ascii=False)))
        for hour, cnt in (payload.get('ssh',{}).get('hourly_series') or {}).items():
            c.execute('INSERT OR REPLACE INTO hourly VALUES(?,?,?)', (host, str(hour)[:16], int(cnt)))
        for hour, cnt in (payload.get('web',{}).get('hourly_series') or {}).items():
            c.execute('INSERT OR REPLACE INTO web_hourly VALUES(?,?,?)', (host, str(hour)[:16], int(cnt)))
        c.commit(); c.close()
        return send(json.dumps({'ok':True}))
    if path.endswith('/api/summary'):
        c = db(); hosts = []; now = int(time.time())
        for host, ts, payload in c.execute('SELECT host,ts,payload FROM snapshots ORDER BY host'):
            try: h = json.loads(payload)
            except Exception: continue
            h['age_sec'] = now - ts
            rows = c.execute('SELECT hour,failed FROM hourly WHERE host=? ORDER BY hour', (host,)).fetchall()
            series = [(r[0], r[1]) for r in rows]
            h['series'] = series[-24*30:]
            # hour keys are CST; windows are time-based so a stalled host
            # decays to zero instead of freezing at its last report.
            now_cst = datetime.fromtimestamp(now, timezone(timedelta(hours=8)))
            def hkey(dt):
                return dt.strftime('%Y-%m-%dT%H')
            def wsum(hours):
                cut = hkey(now_cst - timedelta(hours=hours))
                return sum(cnt for hr, cnt in series if hr > cut)
            by_hod = {}
            base_cut = hkey(now_cst - timedelta(days=30))
            base_end = hkey(now_cst - timedelta(hours=24))
            for hr, cnt in series:
                if base_cut < hr <= base_end:
                    by_hod.setdefault(hr[11:13], []).append(cnt)
            h['baseline24'] = [round(sum(by_hod.get('%02d' % i, [0])) / max(len(by_hod.get('%02d' % i, [])), 1), 1) for i in range(24)]
            h['windows'] = {'1h': wsum(1), '24h': wsum(24), '7d': wsum(24*7), '30d': wsum(24*30)}
            recent = (h.get('ssh') or {}).get('recent') or {}
            if recent.get('24h'):
                h['windows']['24h'] = recent['24h'].get('attempts', h['windows']['24h'])
            if recent.get('7d'):
                h['windows']['7d'] = recent['7d'].get('attempts', h['windows']['7d'])
            def wrange(end_off, hours):
                hi = hkey(now_cst - timedelta(hours=end_off))
                lo = hkey(now_cst - timedelta(hours=end_off + hours))
                vals = [cnt for hr, cnt in series if lo < hr <= hi]
                return sum(vals), len(vals)
            # 环比按所选周期与上个等长周期比；任一侧小时覆盖 <85%
            # （如 12-02~04 采集缺口）则无对比，不拿缺口当零。
            h['deltas'] = {}
            for wname, wh in (('1h', 1), ('24h', 24), ('7d', 168), ('30d', 720)):
                cur, cur_n = wrange(0, wh)
                prev, prev_n = wrange(wh, wh)
                if prev > 0 and prev_n >= wh * 0.85 and cur_n >= wh * 0.85:
                    h['deltas'][wname] = round((cur - prev) / prev * 100)
                else:
                    h['deltas'][wname] = None
            h['delta24'] = h['deltas']['24h']
            wrows = c.execute('SELECT hour,suspects FROM web_hourly WHERE host=? ORDER BY hour', (host,)).fetchall()
            wseries = [(r[0], r[1]) for r in wrows]
            h['web_series'] = wseries[-24*30:]
            h['web_series_start'] = wseries[0][0] if wseries else None
            def wwsum(hours):
                cut = hkey(now_cst - timedelta(hours=hours))
                return sum(cnt for hr, cnt in wseries if hr > cut)
            h['web_windows'] = {'1h': wwsum(1), '24h': wwsum(24), '7d': wwsum(168), '30d': wwsum(720)}
            def wwrange(end_off, hours):
                hi = hkey(now_cst - timedelta(hours=end_off))
                lo = hkey(now_cst - timedelta(hours=end_off + hours))
                vals = [cnt for hr, cnt in wseries if lo < hr <= hi]
                return sum(vals), len(vals)
            h['web_deltas'] = {}
            for wname, wh in (('1h', 1), ('24h', 24), ('7d', 168), ('30d', 720)):
                cur, cur_n = wwrange(0, wh)
                prev, prev_n = wwrange(wh, wh)
                if prev > 0 and prev_n >= wh * 0.85 and cur_n >= wh * 0.85:
                    h['web_deltas'][wname] = round((cur - prev) / prev * 100)
                else:
                    h['web_deltas'][wname] = None
            hosts.append(h)
        ip_hosts = {}
        for h in hosts:
            for ip, cnt in (h.get('ssh', {}).get('top_ips') or []):
                ip_hosts.setdefault(ip, []).append(h['host'])
        coord = [{'ip': ip, 'hosts': hs} for ip, hs in ip_hosts.items() if len(hs) >= 2]
        bl = [r[0] for r in c.execute('SELECT ip FROM blocklist WHERE expires_at>? ORDER BY ip', (now,))]
        c.close()
        return send(json.dumps({'now': now, 'hosts': hosts, 'coord': coord, 'blocklist': bl}, ensure_ascii=False))
    if path.endswith('/api/proxy-audit'):
        return send(json.dumps(proxy_audit_data(), ensure_ascii=False))
    if path.endswith('/proxy'):
        return send(PROXY_PAGE, ctype='text/html; charset=utf-8')
    if path.endswith('/api/session'):
        return send(json.dumps({'authenticated': True}))
    return send(PAGE, ctype='text/html; charset=utf-8')

application = app
