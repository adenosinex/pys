import base64, gzip, json, os, re, subprocess, threading, time, urllib.request, urllib.error, zlib
from html.parser import HTMLParser
from flask import Flask, request, jsonify, Response

app = Flask(__name__)
OBSCURA = "/usr/local/bin/obscura"
SEM = threading.Semaphore(2)
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

class MD(HTMLParser):
    SKIP = {"script","style","noscript","svg","nav","footer","header","form","button","iframe"}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out=[]; self.skip=0; self.href=None; self.list_stack=[]; self.in_pre=False; self.title=""; self.in_title=False
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag in self.SKIP: self.skip+=1; return
        if self.skip: return
        if tag=="title": self.in_title=True
        elif tag in ("h1","h2","h3","h4","h5","h6"): self.out.append("\n\n"+"#"*int(tag[1])+" ")
        elif tag=="p": self.out.append("\n\n")
        elif tag=="br": self.out.append("\n")
        elif tag=="a": self.href=a.get("href",""); self.out.append("[")
        elif tag=="img":
            alt=a.get("alt",""); src=a.get("src","")
            if src: self.out.append(f"![{alt}]({src})")
        elif tag in ("ul","ol"): self.list_stack.append(tag); self.out.append("\n")
        elif tag=="li": self.out.append("\n- " if (self.list_stack and self.list_stack[-1]=="ul") else "\n1. ")
        elif tag=="blockquote": self.out.append("\n\n> ")
        elif tag=="pre": self.in_pre=True; self.out.append("\n\n```\n")
        elif tag=="code" and not self.in_pre: self.out.append("`")
        elif tag in ("strong","b"): self.out.append("**")
        elif tag in ("em","i"): self.out.append("*")
        elif tag=="tr": self.out.append("\n")
        elif tag in ("td","th"): self.out.append(" | ")
    def handle_endtag(self,tag):
        if tag in self.SKIP:
            if self.skip: self.skip-=1
            return
        if self.skip: return
        if tag=="title": self.in_title=False
        elif tag=="a":
            self.out.append(f"]({self.href})" if self.href else "]"); self.href=None
        elif tag in ("ul","ol"):
            if self.list_stack: self.list_stack.pop()
            self.out.append("\n")
        elif tag=="pre": self.in_pre=False; self.out.append("\n```\n")
        elif tag=="code" and not self.in_pre: self.out.append("`")
        elif tag in ("strong","b"): self.out.append("**")
        elif tag in ("em","i"): self.out.append("*")
    def handle_data(self,data):
        if self.in_title: self.title+=data; return
        if self.skip: return
        self.out.append(data if self.in_pre else re.sub(r"\s+"," ",data))
    def md(self):
        s="".join(self.out)
        s=re.sub(r"\n{3,}","\n\n",s)
        s=re.sub(r"[ \t]+\n","\n",s)
        return s.strip()

def to_md(html):
    html=re.sub(r"<(script|style|noscript|template)[^>]*>.*?</\1>","",html,flags=re.S|re.I)
    p=MD(); p.feed(html); md=p.md()
    md=re.sub(r"<style[^>]*>.*?</style>","",md,flags=re.S|re.I)
    md=re.sub(r"<style[^>]*>[^\n]*","",md,flags=re.I)
    md=re.sub(r"\n{3,}","\n\n",md)
    return p.title.strip(), md.strip()

def decode_html(raw, header_charset=None):
    cands=[]
    m=re.search(rb'charset=["\']?([\w-]+)', raw[:4096], re.I)
    if m: cands.append(m.group(1).decode("ascii","ignore"))
    if header_charset: cands.append(header_charset)
    cands += ["utf-8","gb18030"]
    seen=set()
    for enc in cands:
        enc=enc.lower().strip()
        if not enc or enc in seen: continue
        seen.add(enc)
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8",errors="replace")

def decompress(raw, enc):
    enc=(enc or "").lower()
    try:
        if "gzip" in enc: return gzip.decompress(raw)
        if "deflate" in enc: return zlib.decompress(raw)
        if "br" in enc:
            import brotli; return brotli.decompress(raw)
    except Exception:
        pass
    if raw[:2]==b"\x1f\x8b":
        try: return gzip.decompress(raw)
        except Exception: pass
    return raw


def _egress_cfg():
    try: return json.load(open(os.path.join(DATA_DIR,"egress.json")))
    except Exception: return {}

def fetch_via_relay(url, headers, egress):
    cfg=_egress_cfg().get(egress)
    if not cfg: raise RuntimeError("egress not configured: "+egress)
    h={"User-Agent":UA}; 
    if headers: h.update(headers)
    payload=json.dumps({"url":url,"headers":h}).encode()
    req=urllib.request.Request(cfg["url"].rstrip("/")+"/fetch",data=payload,
        headers={"Content-Type":"application/json","Authorization":"Bearer "+cfg["token"]})
    with urllib.request.urlopen(req,timeout=40) as r:
        d=json.loads(r.read().decode("utf-8"))
    if not d.get("ok"): raise RuntimeError("relay failed: "+str(d.get("error",""))[:120])
    raw=base64.b64decode(d["body_b64"])
    ct=None
    m=re.search(r"charset=([\w-]+)", d.get("content_type",""))
    if m: ct=m.group(1)
    return decode_html(decompress(raw, d.get("content_encoding","")), ct), d.get("set_cookie") or [], d.get("final_url") or url, d.get("status") or 200

def fetch_http(url, headers=None):
    h={"User-Agent":UA,"Accept":"text/html,application/xhtml+xml","Accept-Encoding":"gzip, deflate"}
    if headers: h.update(headers)
    req=urllib.request.Request(url,headers=h)
    with urllib.request.urlopen(req,timeout=20) as r:
        raw=r.read(4_000_000)
        ct=r.headers.get_content_charset()
        enc=r.headers.get("Content-Encoding","")
        set_cookie=r.headers.get_all("Set-Cookie") or []
    return decode_html(decompress(raw, enc), ct), set_cookie, r.geturl(), r.status

def fetch_render(url):
    r=subprocess.run([OBSCURA,"fetch",url,"--eval","document.documentElement.outerHTML"],
                     capture_output=True,text=True,timeout=45)
    out=r.stdout
    i=out.find("<")
    if i<0: raise RuntimeError("render empty: "+(r.stderr or out)[:200])
    return out[i:]

def do_fetch(url,mode,headers=None,egress="shoc"):
    t0=time.time(); used="http"; html=""; set_cookie=[]; final_url=url; status=200
    if mode=="render":
        html=fetch_render(url); used="render"
    else:
        if egress in ("debi","hwd"):
            html,set_cookie,final_url,status=fetch_via_relay(url,headers,egress)
        else:
            html,set_cookie,final_url,status=fetch_http(url,headers)
        title,md=to_md(html)
        if mode=="auto" and len(md)<300:
            try:
                html2=fetch_render(url); t2,md2=to_md(html2)
                if len(md2)>len(md): html,used=html2,"render"
            except Exception:
                pass
    title,md=to_md(html)
    return {"ok":True,"url":url,"final_url":final_url,"status":status,"title":title,"markdown":md,"html":html,"mode_used":used,"set_cookie":set_cookie,"egress_used":egress,
            "ms":int((time.time()-t0)*1000),"chars":len(md)}

@app.route("/api/session")
def session(): return jsonify(authenticated=True)

@app.route("/api/fetch",methods=["GET","POST"])
def api_fetch():
    if request.method=="POST":
        d=request.get_json(silent=True) or {}
        url=(d.get("url") or "").strip(); mode=d.get("mode") or "auto"; fmt=d.get("format") or "json"
        headers=d.get("headers") if isinstance(d.get("headers"),dict) else None
        egress=d.get("egress") or "shoc"
    else:
        url=(request.args.get("url") or "").strip(); mode=request.args.get("mode") or "auto"; fmt=request.args.get("format") or "json"; headers=None; egress=request.args.get("egress") or "shoc"; egress=request.args.get("egress") or "shoc"
    if not re.match(r"^https?://",url): return jsonify(ok=False,error="url must start with http:// or https://"),400
    if mode not in ("auto","http","render"): mode="auto"
    if not SEM.acquire(timeout=30): return jsonify(ok=False,error="busy, retry later"),429
    try:
        r=do_fetch(url,mode,headers,egress)
    except Exception as e:
        return jsonify(ok=False,error=str(e)[:300]),502
    finally:
        SEM.release()
    if fmt=="md": return Response(r["markdown"],mimetype="text/markdown; charset=utf-8")
    if fmt!="html": r.pop("html",None)
    return jsonify(r)

PAGE="""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>网页转MD</title>
<style>:root{--bg:#f7f5f0;--card:#fff;--tx:#1d2129;--mut:#5c6470;--line:#e3ded2;--acc:#b45309}
@media (prefers-color-scheme:dark){:root{--bg:#14161a;--card:#1e2126;--tx:#e8ebf1;--mut:#9aa3af;--line:#33383f;--acc:#f59e0b}}
body{margin:0;background:var(--bg);color:var(--tx);font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
main{max-width:860px;margin:0 auto;padding:24px 16px 60px}h1{font-size:24px}
.row{display:flex;gap:8px;flex-wrap:wrap}input{flex:1;min-width:240px;padding:12px;border:1px solid var(--line);border-radius:10px;background:var(--card);color:var(--tx);font-size:15px}
select,button{padding:12px 16px;border:1px solid var(--line);border-radius:10px;background:var(--card);color:var(--tx);font-size:15px;min-height:44px}
button.go{background:var(--acc);color:#fff;border:none;font-weight:700}
#meta{color:var(--mut);margin:12px 0;font-size:14px}
pre{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;white-space:pre-wrap;word-break:break-word;min-height:200px}
small{color:var(--mut)}</style></head><body><main>
<h1>网页转 MD</h1>
<div class="row"><input id="u" placeholder="https://…" inputmode="url">
<select id="m"><option value="auto">自动</option><option value="http">直取</option><option value="render">浏览器渲染</option></select>
<button id="paste">粘贴网址</button><button class="go" id="go">抓取</button><button id="cp">复制输出</button></div>
<div id="meta">提交网址，返回 Markdown。直取优先，内容过少时自动用无头浏览器渲染。</div>
<pre id="out"></pre>
<small>接口：POST /api/fetch {"url":"…","mode":"auto|http|render"}；GET /api/fetch?url=…&format=md 直接返回 Markdown 文本。</small>
<script>
const B=location.pathname.replace(/\\/$/,'');
async function run(){const u=document.getElementById('u').value.trim();if(!u)return;
document.getElementById('meta').textContent='抓取中…';
try{const r=await fetch(B+'/api/fetch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url:u,mode:document.getElementById('m').value})});
const d=await r.json();
if(!d.ok){document.getElementById('meta').textContent='失败：'+d.error;return;}
document.getElementById('meta').textContent=(d.title||'')+' · 模式 '+d.mode_used+' · '+d.ms+'ms · '+d.chars+' 字';
document.getElementById('out').textContent=d.markdown;}catch(e){document.getElementById('meta').textContent='失败：'+e;}}
document.getElementById('go').onclick=run;
document.getElementById('u').addEventListener('keydown',e=>{if(e.key==='Enter')run();});
document.getElementById('cp').onclick=async()=>{await navigator.clipboard.writeText(document.getElementById('out').textContent);const b=document.getElementById('cp');b.textContent='已复制';setTimeout(()=>b.textContent='复制输出',1500);};
document.getElementById('paste').onclick=async()=>{try{const t=await navigator.clipboard.readText();if(t){document.getElementById('u').value=t.trim();run();}}catch(e){document.getElementById('meta').textContent='粘贴被浏览器拒绝，请长按输入框手动粘贴';}};
</script></main></body></html>"""

@app.route("/")
def index(): return Response(PAGE,mimetype="text/html; charset=utf-8")

if __name__=="__main__":
    app.run(host="127.0.0.1",port=int(os.environ.get("PORT","19877")))
