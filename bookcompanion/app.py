import json, os, re, sys, hashlib, gzip, fcntl, shutil, threading
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import parse_qs, unquote, quote

BASE=Path(__file__).resolve().parent
if str(BASE) not in sys.path: sys.path.insert(0,str(BASE))
from tools.export_html import build_export
try:
    from tools.dehydrate_check import check_text as _dehydrate_check
except Exception:
    _dehydrate_check=None

def data_dir():
    env=os.environ.get('DATA_DIR')
    if env: return Path(env)
    d=BASE/'data'
    if d.exists(): return d
    return BASE/'.runtime'

def books_root():
    return data_dir()/'books'


# --- batch2 (2026-12-10): atomic writes, file locks, overwrite archive ---
def _now_cst():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds')

def _fsync_dir(d):
    try:
        fd=os.open(str(d), os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)
    except Exception:
        pass

def _atomic_write(path, text):
    """Same-dir tmp -> fsync -> os.replace -> fsync dir."""
    path=Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    tmp=path.parent/('.tmp-%s-%d-%d' % (path.name, os.getpid(), threading.get_ident()))
    with open(tmp,'w',encoding='utf-8') as f:
        f.write(text); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path); _fsync_dir(path.parent)

class _file_lock:
    """Cross-process flock on a lock file (skeleton/import serialization)."""
    def __init__(self, path):
        self.path=Path(path); self.fd=None
    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fd=os.open(str(self.path), os.O_CREAT|os.O_RDWR, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self
    def __exit__(self, *exc):
        try: fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally: os.close(self.fd)
        return False

def _append_jsonl(path, obj):
    path=Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    with _file_lock(str(path)+'.lock'):
        with open(path,'a',encoding='utf-8') as f:
            f.write(json.dumps(obj,ensure_ascii=False)+'\n'); f.flush(); os.fsync(f.fileno())

def _archive_module(vd, m, manifest_path):
    """Archive a done module file + manifest snapshot before overwrite.
    Returns archive dir (relative to vd) or None."""
    f=m.get('file','')
    src=vd/f
    if m.get('status')!='done' or not src.exists(): return None
    ts=datetime.now(timezone(timedelta(hours=8))).strftime('%Y%m%d-%H%M%S')
    adir=vd/'.archive'/str(m.get('id') or 'module')/(ts+'-'+str(os.getpid()))
    adir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, adir/f)
    if Path(manifest_path).exists():
        shutil.copy2(manifest_path, adir/'manifest.json')
    _fsync_dir(adir)
    return str(adir.relative_to(vd))

def _consumed_entries():
    out=[]
    cp=data_dir()/'review-consumed.jsonl'
    if cp.exists():
        for ln in cp.read_text(encoding='utf-8').splitlines():
            try: out.append(json.loads(ln))
            except Exception: pass
    return out

def safe_id(s):
    return bool(re.fullmatch(r'[a-z0-9][a-z0-9-]*', s or ''))

def send(start_response, body, ctype='text/html; charset=utf-8', status='200 OK', extra=None, cache='no-store', etag=None, environ=None):
    if isinstance(body,str): body=body.encode('utf-8')
    headers=[('Content-Type',ctype),('Cache-Control',cache)]
    if etag: headers.append(('ETag',etag))
    if environ is not None and len(body)>1024 and status=='200 OK' and 'gzip' in environ.get('HTTP_ACCEPT_ENCODING','') and any(t in ctype for t in ('text/','json','javascript')):
        body=gzip.compress(body,6); headers.append(('Content-Encoding','gzip')); headers.append(('Vary','Accept-Encoding'))
    headers.append(('Content-Length',str(len(body))))
    if extra: headers+=extra
    start_response(status,headers)
    return [body]

def send_cached(environ,start_response,body,ctype='text/html; charset=utf-8',cache='private, no-cache'):
    raw=body.encode('utf-8') if isinstance(body,str) else body
    etag='"'+hashlib.sha1(raw).hexdigest()[:20]+'"'
    if environ.get('HTTP_IF_NONE_MATCH')==etag:
        start_response('304 Not Modified',[('ETag',etag),('Cache-Control',cache),('Content-Length','0')])
        return [b'']
    return send(start_response,raw,ctype,cache=cache,etag=etag,environ=environ)

def not_found(start_response):
    return send(start_response,'not found','text/plain; charset=utf-8','404 Not Found')


BOOK_CATEGORIES={
 'qianmu-zhengzhi-deshi':'政治与治理','zhou-xueguang-zhidu-luoji':'政治与治理','xianxiang-zhongguo':'政治与治理','zhishen-shinei':'政治与治理',
 'xiangtu-zhongguo':'社会与组织','zuzhi-shehuixue-shijiang':'社会与组织','zeng-guofan-jiashu':'修身与家书','who-moved-my-cheese':'管理寓言',
 'lunyu':'先秦诸子','mengzi':'先秦诸子','xunzi':'先秦诸子','mozi':'先秦诸子','hanfeizi':'先秦诸子','shangjunshu':'先秦诸子','guanzi':'先秦诸子','lvshi-chunqiu':'先秦诸子','zhanguoce':'先秦诸子',
 'sunzi-bingfa':'兵家与军政','wuzi':'兵家与军政','weiliaozi':'兵家与军政','jixiao-xinshu':'兵家与军政',
 'shitong':'史学与政论','wenshitongyi':'史学与政论','huozhi-pingzhun':'史学与政论','chenguangyue':'史学与政论','zhenguan-zhengyao':'史学与政论','yantie-lun':'史学与政论',
 'chuanxilu':'思想与修身','lunheng':'思想与修身','mingyi-daifanglu':'思想与修身','rizhilu':'思想与修身','shenyinyu':'思想与修身','yanshi-jiaxun':'思想与修身',
 'wenxin-diaolong':'文论',
}
def book_category(b, fallback_id):
    return b.get('category') or BOOK_CATEGORIES.get(b.get('id', fallback_id), '未分类')

# --- book classification + dehydrate kind (2026-12-10) ---
CLASS_LABELS={'dehydrate':'脱水','distill':'精简','companion':'伴读','pdf_only':'仅PDF'}
DEHYDRATE_BOOKS={'arch-from-zero','large-website-arch','system-design-interview'}
CHAPTER_TYPES=('selection','concept','process','evolution','mixed')
_class_cache={'sig':None,'data':None}
def load_classification():
    p=data_dir()/'classification.json'
    try:
        st=p.stat(); sig=(st.st_mtime_ns,st.st_size)
    except Exception:
        return {}
    if _class_cache['sig']==sig and _class_cache['data'] is not None: return _class_cache['data']
    try: data=json.loads(p.read_text(encoding='utf-8'))
    except Exception: data={}
    _class_cache.update(sig=sig,data=data); return data
def book_class(book_id, versions=None):
    """Primary class for a book: classification.json wins, else derive.
    Returns {class,label,basis,also_kinds,kinds}."""
    kinds=[]
    for v in versions or []:
        k=v.get('kind') or 'companion'
        if k not in kinds: kinds.append(k)
    ent=(load_classification().get('books') or {}).get(book_id)
    if ent and ent.get('class') in CLASS_LABELS:
        cls=ent['class']
        return {'class':cls,'label':CLASS_LABELS[cls],'basis':ent.get('basis',''),
                'also_kinds':ent.get('also_kinds') or [k for k in kinds if k!=cls],'kinds':kinds}
    if book_id in DEHYDRATE_BOOKS: cls='dehydrate'
    elif not kinds: cls='pdf_only'
    elif kinds==['companion']: cls='companion'
    else: cls='distill'
    return {'class':cls,'label':CLASS_LABELS[cls],'basis':'','also_kinds':[k for k in kinds if k!=cls],'kinds':kinds}


_index_cache={'sig':None,'data':None}
def _index_sig():
    root=books_root(); parts=[]
    _cf=data_dir()/'classification.json'
    if _cf.exists():
        _st=_cf.stat(); parts.append((str(_cf),_st.st_mtime_ns,_st.st_size))
    try:
        for d in sorted(root.iterdir()):
            if not d.is_dir(): continue
            for f in [d/'manifest.json',d/'versions.json',d/'intro.json']:
                if f.exists(): st=f.stat(); parts.append((str(f),st.st_mtime_ns,st.st_size))
            vd=d/'versions'
            if vd.exists():
                for v in sorted(vd.iterdir()):
                    f=v/'manifest.json'
                    if f.exists(): st=f.stat(); parts.append((str(f),st.st_mtime_ns,st.st_size))
    except Exception: pass
    return tuple(parts)
def index_json():
    sig=_index_sig()
    if _index_cache['sig']==sig and _index_cache['data'] is not None: return _index_cache['data']
    data=_index_json_compute(); _index_cache.update(sig=sig,data=data); return data
def _index_json_compute():
    root=books_root(); books=[]
    if root.exists():
        for d in sorted(root.iterdir()):
            vd=book_dir_for(d.name,None) if d.is_dir() else None
            mf=(vd/'manifest.json') if vd else d/'manifest.json'
            if d.is_dir() and mf.exists():
                try:
                    m=json.loads(mf.read_text(encoding='utf-8'))
                    b=m.get('book',{})
                    mods=m.get('modules',[]); vs=versions_of(d.name); _cls=book_class(d.name,vs); books.append({'id':b.get('id',d.name),'title':b.get('title',d.name),'author':b.get('author',''),'kind':_cls['class'],'class':_cls['class'],'class_label':_cls['label'],'class_basis':_cls['basis'],'also_kinds':_cls['also_kinds'],'kinds':_cls['kinds'],'default_kind':(vs[-1].get('kind') if vs else b.get('kind','companion')),'category':book_category(b,d.name),'pub_year':b.get('pub_year',''),'done':sum(1 for x in mods if x.get('status')=='done'),'total':len(mods),'updated':int(mf.stat().st_mtime),'versions':vs,'default_version':vs[-1]['id'] if vs else '','has_intro':(d/'intro.json').exists()})
                except Exception:
                    _cls=book_class(d.name,[]); books.append({'id':d.name,'title':d.name,'author':'','kind':_cls['class'],'class':_cls['class'],'class_label':_cls['label'],'class_basis':_cls['basis'],'also_kinds':[],'kinds':[],'category':BOOK_CATEGORIES.get(d.name,'未分类')})
    return {'books':books}

TAGS=['[基础史实]','[学界共识]','[现代修正]','[学术争议]','[跨学科框架]','[记忆待核]']

def versions_of(book):
    root=books_root()/book; out=[]
    vj=root/'versions.json'; order=[]
    if vj.exists():
        try: order=json.loads(vj.read_text(encoding='utf-8')).get('versions',[])
        except Exception: order=[]
    vdir=root/'versions'; seen=set()
    for vid in order:
        mf=vdir/vid/'manifest.json'
        if mf.exists() and vid not in seen:
            seen.add(vid)
            try:
                b=json.loads(mf.read_text(encoding='utf-8')).get('book',{})
                ent={'id':vid,'label':b.get('version_label',vid),'model':b.get('model',''),'kind':b.get('kind','companion'),'kind_label':CLASS_LABELS.get(b.get('kind','companion'),b.get('kind','companion')),'note':b.get('version_note',''),'updated':int(mf.stat().st_mtime)}
                af=mf.parent/'audit.json'
                if af.exists():
                    try: ent['audit']=json.loads(af.read_text(encoding='utf-8'))
                    except Exception: pass
                out.append(ent)
            except Exception: out.append({'id':vid,'label':vid,'model':'','note':''})
    if vdir.exists():
        for d in sorted(vdir.iterdir()):
            if d.is_dir() and not d.name.startswith('.') and (d/'manifest.json').exists() and d.name not in seen:
                out.append({'id':d.name,'label':d.name,'model':'','note':'','updated':int((d/'manifest.json').stat().st_mtime)})
    _cls=book_class(book,out)
    for _e in out:
        _e.setdefault('kind','companion'); _e.setdefault('kind_label',CLASS_LABELS.get(_e['kind'],_e['kind']))
        _e['book_class']=_cls['class']; _e['book_class_label']=_cls['label']
    if not out and (root/'manifest.json').exists():
        out.append({'id':'v1','label':'v1 · 旧版','model':'gemini-3.8-flash 样板','note':'','updated':int((root/'manifest.json').stat().st_mtime)})
    return out

def book_dir_for(book, version):
    root=books_root()/book
    if version:
        vd=root/'versions'/version
        if (vd/'manifest.json').exists(): return vd
        if version=='v1' and (root/'manifest.json').exists(): return root
        return None
    vs=versions_of(book)
    if vs:
        vd=root/'versions'/vs[-1]['id']
        if (vd/'manifest.json').exists(): return vd
    return root if (root/'manifest.json').exists() else None

def import_spec():
    return {'endpoint':'POST /api/import','content_type':'application/json',
      'body':{'book_id':'[a-z0-9][a-z0-9-]*','version_id':'[a-z0-9][a-z0-9-]*, must not already exist (409 on conflict, never overwrites)','label':'version label shown to reader','model':'model that produced this version, shown at version opening','manifest':'manifest object (schema v1)','modules':{'<file>.md':'markdown text per module file'}},
      'manifest_book_fields':['id','title','author','pub_year','source_mode','probe_verified','version_label','model','version_note'],
      'module_fields':['id','title','part(guide|companion|extension)','level(L0|L1|L2)','file','anchors','status(pending|generating|done)','source_state'],
      'compatibility':'program auto-normalizes H1->H2 and known bracket tags, then validates; only unfixable errors fail','markdown_contract':['no H1 (# ) in module files (auto-demoted on import)','companion modules open sections with > **原书靶点**：','extension modules open with > **缺口证明**：','evidence tags only from closed set, in backticks','no fabricated page numbers or fake direct quotes when source_mode=no_text','numbers that are estimates must be marked as estimates in text'],
      'tags':TAGS,
      'prompts':['/prompts/01_probe.md','/prompts/02_companion.md','/prompts/03_extension.md','/prompts/04_calibrate_pdf.md','/prompts/05_import.md'],
      'quality_gates':['companion/guide modules must start with a ## heading; meta-prompt or planning text at module start is rejected','L2 companion modules must contain at least one markdown table or code-block diagram','section tier prefixes are a closed whitelist [SOLID|LIMITED|REFUTED|BOLD|STANCE | shift]; other uppercase tier words are rejected; SOLID sections must not use the 错误或过时之处 heading; module level is aggregated from tier words (REFUTED->L2, LIMITED/BOLD->L1, else L0)','trailing ---AUDIT_LOG--- / ---CALIBRATION_LOG--- sections are split out of the body and rendered as collapsible log cards','the [记忆待核] count is recorded per module as unverified_count for targeted PDF calibration'],
      'agent_v1_workflow':'/import-v1 - layered multi-model workflow for the Muse agent, built on this base spec (base spec stays canonical and model-agnostic)',
      'workflow':['GET /import read this spec','GET each prompt','probe first: manifest with probe_verified=false, human confirms before generation','POST /api/import-start with manifest (all modules pending) to create the new version skeleton','generate modules preferably in manifest order, one at a time','after EACH module: POST /api/import-module immediately (incremental import, do NOT wait for all modules) - done modules are readable at once, later modules stay pending','out-of-order submissions are accepted (sequential order is preferred, not enforced)','POST /api/import (one-shot whole package) remains only for importing a complete existing text','program auto-validates compatibility per module and returns progress; no manual per-import inspection'],'incremental':{'start':'POST /api/import-start {book_id,version_id,label,model,manifest}','module':'POST /api/import-module {book_id,version_id,module_id,markdown}','order':'free chunking supported: import-module may create a new chunk module via module{title,part,file}; reading order preferred so earlier content is readable first, out-of-order accepted'}}

def normalize_module(txt):
    L=chr(12304); R=chr(12305)
    tagmap={L+'史实'+R:'`[基础史实]`',L+'学界共识'+R:'`[学界共识]`',L+'现代共识'+R:'`[学界共识]`',L+'现代修正'+R:'`[现代修正]`',L+'争议'+R:'`[学术争议]`',L+'基础史实'+R:'`[基础史实]`'}
    fixes=0
    for k,v in tagmap.items():
        c=txt.count(k); fixes+=c; txt=txt.replace(k,v)
    lines=[]
    for ln in txt.split('\n'):
        if ln.startswith('# '):
            lines.append('## '+ln[2:]); fixes+=1
        else:
            lines.append(ln)
    return '\n'.join(lines), fixes


META_PATTERNS=[r'先按.*起草',r'核对篇幅',r'要求区间',r'好的[，,]下面',r'以下是.*伴读',r'下面开始撰写',r'我将按.*写',r'让我先']

def split_logs(txt):
    audit=''; calib=''
    marks=[]
    for marker,slot in (('---AUDIT_LOG---','audit'),('---CALIBRATION_LOG---','calib')):
        idx=txt.rfind(marker)
        if idx>=0: marks.append((idx,marker,slot))
    if not marks: return txt,audit,calib
    marks.sort()
    body=txt[:marks[0][0]].rstrip()
    for i,(idx,marker,slot) in enumerate(marks):
        end=marks[i+1][0] if i+1<len(marks) else len(txt)
        tail=txt[idx+len(marker):end].strip()
        if slot=='audit': audit=tail
        else: calib=tail
    return body,audit,calib

def count_unverified(txt):
    return len(re.findall(r'`\[记忆待核\]`',txt))

TIER_WORDS = ('SOLID', 'LIMITED', 'REFUTED', 'BOLD', 'STANCE')
_NUM2WORD = {-2: 'REFUTED', -1: 'LIMITED', 0: 'SOLID', 1: 'BOLD', 2: 'BOLD'}

def aggregate_level(txt):
    words = re.findall(r'\[(SOLID|LIMITED|REFUTED|BOLD|STANCE)\s*[|｜]', txt)
    if not words:
        nums = [int(x) for x in re.findall(r'`\[([+-]?[0-2])\s', txt)]
        if not nums: return None, []
        words = [_NUM2WORD[x] for x in nums]
    if 'REFUTED' in words: return 'L2', words
    if 'LIMITED' in words or 'BOLD' in words: return 'L1', words
    return 'L0', words

def qc_module(txt,m):
    errs=[]; warns=[]
    first=next((ln for ln in txt.split('\n') if ln.strip()),'')
    if m.get('part') in ('companion','guide') and not first.startswith('## '):
        errs.append('module must start with a ## heading (meta-prompt leak?)')
    head=txt[:200]
    for pat in META_PATTERNS:
        if re.search(pat,head):
            errs.append('meta-prompt leak detected at module start'); break
    if m.get('level')=='L2' and m.get('part')=='companion':
        if not (re.search(r'\|\s*:?-{3,}',txt) or '```' in txt):
            errs.append('L2 companion module requires at least one markdown table or code-block diagram')
    for t in re.findall(r'`\[([^\]]+)\]`', txt):
        wm = re.match(r'^([A-Z][A-Z_]*)\b', t)
        if wm and wm.group(1) not in TIER_WORDS and '[' + t + ']' not in TAGS:
            errs.append('tier prefix not in whitelist: [' + t + ']')
            break
    for sec in re.split(r'(?m)^## ', txt)[1:]:
        wm = re.search(r'\[(SOLID|LIMITED|REFUTED|BOLD|STANCE)\s*[|｜]', sec)
        bm = re.search(r'`\[([+-]?[0-2])\s', sec)
        is_solid = (wm and wm.group(1) == 'SOLID') or (bm and int(bm.group(1)) == 0)
        if is_solid and '错误或过时之处' in sec:
            errs.append('SOLID section must use 常见误读与边界补全 instead of 错误或过时之处')
            break
    long_paras = 0
    for para in re.split(r'\n\s*\n', txt):
        pp = para.strip()
        if not pp or pp.startswith(('#', '|', '>', '```', '---')): continue
        if len(pp) > 200: long_paras += 1
    if long_paras: warns.append(str(long_paras) + ' paragraph(s) over 200 chars')
    if '证据类型是' in txt: warns.append('mechanical 证据类型是 phrase found; cite sources inline instead')
    return errs,warns

def validate_import(data):
    errs=[]; warns=[]
    book=data.get('book_id',''); ver=data.get('version_id','')
    if not safe_id(book): errs.append('bad book_id')
    if not safe_id(ver): errs.append('bad version_id')
    man=data.get('manifest') or {}; mods=data.get('modules') or {}
    b=man.get('book') or {}
    if b.get('id')!=book: errs.append('manifest.book.id != book_id')
    for f in ('title',):
        if not b.get(f): errs.append('missing book.'+f)
    if not isinstance(man.get('modules'),list) or not man['modules']: errs.append('manifest.modules empty')
    for m in man.get('modules',[]):
        f=m.get('file','')
        if m.get('status')=='done':
            txt=mods.get(f)
            if txt is None: errs.append('missing module file '+str(f)); continue
            txt,_fx=normalize_module(txt)
            txt,_al,_cl=split_logs(txt)
            if _al: m['audit_log']=_al
            if _cl: m['calibration_log']=_cl
            m['unverified_count']=count_unverified(txt)
            agg,words=aggregate_level(txt)
            if agg: m['level']=agg; m['tier_words']=words
            mods[f]=txt
            _qe,_qw=qc_module(txt,m); errs+= [f+' '+e for e in _qe]; warns+= [f+' '+w for w in _qw]
            if '<script' in txt.lower(): errs.append(f+' contains script tag')
            if m.get('part')=='companion' and '原书靶点' not in txt: warns.append(f+' missing 原书靶点')
            if m.get('part')=='extension' and '缺口证明' not in txt: warns.append(f+' missing 缺口证明')
            for t in re.findall(r'`\[([^\]]+)\]`',txt):
                if '['+t+']' not in TAGS and not re.match(r'^[+-]?[0-2](\s|｜|\|)',t) and not re.match(r'^(SOLID|LIMITED|REFUTED|BOLD|STANCE)(\s|｜|\|)',t) and t!='立场': warns.append(f+' unknown tag ['+t+']')
    validate_import.last_warns=warns
    return errs

def do_import(environ,start_response):
    try:
        n=int(environ.get('CONTENT_LENGTH') or 0)
        data=json.loads(environ['wsgi.input'].read(n).decode('utf-8'))
    except Exception:
        return send(start_response,json.dumps({'ok':False,'errors':['bad json']},ensure_ascii=False),'application/json; charset=utf-8','400 Bad Request')
    errs=validate_import(data)
    if errs: return send(start_response,json.dumps({'ok':False,'errors':errs},ensure_ascii=False),'application/json; charset=utf-8','400 Bad Request')
    _proof,_perr=_review_proof(data)
    if _perr: return send(start_response,json.dumps({'ok':False,'errors':[_perr]},ensure_ascii=False),'application/json; charset=utf-8','422 Unprocessable Entity')
    book=data['book_id']; ver=data['version_id']
    root=books_root()/book; vd=root/'versions'/ver
    man=data['manifest']
    man.setdefault('book',{})['review']=_proof
    man['book']['version_label']=data.get('label') or man['book'].get('version_label',ver)
    man['book']['model']=data.get('model') or man['book'].get('model','')
    with _file_lock(root/'.versions.lock'):
        if vd.exists():
            return send(start_response,json.dumps({'ok':False,'errors':['version exists, refusing to overwrite']},ensure_ascii=False),'application/json; charset=utf-8','409 Conflict')
        tmp=root/'versions'/('.tmp-'+ver+'-'+str(os.getpid()))
        if tmp.exists(): shutil.rmtree(tmp)
        tmp.mkdir(parents=True)
        try:
            _atomic_write(tmp/'manifest.json', json.dumps(man,ensure_ascii=False,indent=2))
            for f,txt in (data.get('modules') or {}).items():
                if re.fullmatch(r'[A-Za-z0-9._-]+',f) and f.endswith('.md'):
                    _atomic_write(tmp/f, txt)
            os.rename(tmp, vd); _fsync_dir(vd.parent)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True); raise
        vj=root/'versions.json'; order=[]
        if vj.exists():
            try: order=json.loads(vj.read_text(encoding='utf-8')).get('versions',[])
            except Exception: order=[]
        if ver not in order: order.append(ver)
        _atomic_write(vj, json.dumps({'versions':order},ensure_ascii=False,indent=2))
    return send(start_response,json.dumps({'ok':True,'book_id':book,'version_id':ver,'url':'/?book='+book+'&version='+ver,'compatibility':'auto-validated','warnings':getattr(validate_import,'last_warns',[])},ensure_ascii=False),'application/json; charset=utf-8','201 Created')

def _read_json(environ):
    n=int(environ.get('CONTENT_LENGTH') or 0)
    return json.loads(environ['wsgi.input'].read(n).decode('utf-8'))

def _progress(man):
    mods=man.get('modules',[])
    nxt=next((m.get('id') for m in mods if m.get('status')!='done'),None)
    return {'done':sum(1 for m in mods if m.get('status')=='done'),'total':len(mods),'next_module':nxt}

def do_import_audit(environ,start_response):
    try: data=_read_json(environ)
    except Exception: return send(start_response,json.dumps({'ok':False,'errors':['bad json']},ensure_ascii=False),'application/json; charset=utf-8','400 Bad Request')
    book=data.get('book_id',''); ver=data.get('version_id',''); audit=data.get('audit') or {}
    if not (safe_id(book) and safe_id(ver)): return send(start_response,json.dumps({'ok':False,'errors':['bad id']},ensure_ascii=False),'application/json; charset=utf-8','400 Bad Request')
    vd=book_dir_for(book,ver)
    if not vd: return send(start_response,json.dumps({'ok':False,'errors':['version not found']},ensure_ascii=False),'application/json; charset=utf-8','404 Not Found')
    _atomic_write(vd/'audit.json', json.dumps(audit,ensure_ascii=False,indent=2))
    return send(start_response,json.dumps({'ok':True,'book_id':book,'version_id':ver},ensure_ascii=False),'application/json; charset=utf-8')

def do_import_start(environ,start_response):
    try: data=_read_json(environ)
    except Exception: return send(start_response,json.dumps({'ok':False,'errors':['bad json']},ensure_ascii=False),'application/json; charset=utf-8','400 Bad Request')
    book=data.get('book_id',''); ver=data.get('version_id','')
    man=data.get('manifest') or {}
    man.setdefault('book',{})['version_label']=data.get('label') or man['book'].get('version_label',ver)
    man['book']['model']=data.get('model') or man['book'].get('model','')
    for m in man.get('modules',[]): m['status']='pending'
    errs=[e for e in validate_import({'book_id':book,'version_id':ver,'manifest':man,'modules':{}}) if e!='manifest.modules empty']
    if errs: return send(start_response,json.dumps({'ok':False,'errors':errs},ensure_ascii=False),'application/json; charset=utf-8','400 Bad Request')
    root=books_root()/book; vd=root/'versions'/ver
    with _file_lock(root/'.versions.lock'):
        if vd.exists(): return send(start_response,json.dumps({'ok':False,'errors':['version exists, refusing to overwrite']},ensure_ascii=False),'application/json; charset=utf-8','409 Conflict')
        tmp=root/'versions'/('.tmp-'+ver+'-'+str(os.getpid()))
        if tmp.exists(): shutil.rmtree(tmp)
        tmp.mkdir(parents=True)
        try:
            base_ver=data.get('base_version_id')
            if base_ver and safe_id(base_ver):
                bd=book_dir_for(book,base_ver)
                if bd and (bd/'manifest.json').exists():
                    bman=json.loads((bd/'manifest.json').read_text(encoding='utf-8'))
                    done={m.get('id'):m for m in bman.get('modules',[]) if m.get('status')=='done'}
                    for m in man.get('modules',[]):
                        bm=done.get(m.get('id'))
                        if bm and (bd/bm.get('file','')).exists():
                            _atomic_write(tmp/m['file'], (bd/bm['file']).read_text(encoding='utf-8')); m['status']='done'
            _atomic_write(tmp/'manifest.json', json.dumps(man,ensure_ascii=False,indent=2))
            os.rename(tmp, vd); _fsync_dir(vd.parent)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True); raise
        vj=root/'versions.json'; order=[]
        if vj.exists():
            try: order=json.loads(vj.read_text(encoding='utf-8')).get('versions',[])
            except Exception: order=[]
        if ver not in order: order.append(ver)
        _atomic_write(vj, json.dumps({'versions':order},ensure_ascii=False,indent=2))
    return send(start_response,json.dumps({'ok':True,'book_id':book,'version_id':ver,'url':'/?book='+book+'&version='+ver,'progress':_progress(man),'warnings':getattr(validate_import,'last_warns',[])},ensure_ascii=False),'application/json; charset=utf-8','201 Created')

def do_import_module(environ,start_response):
    try: data=_read_json(environ)
    except Exception: return send(start_response,json.dumps({'ok':False,'errors':['bad json']},ensure_ascii=False),'application/json; charset=utf-8','400 Bad Request')
    book=data.get('book_id',''); ver=data.get('version_id',''); mid=data.get('module_id','')
    if not (safe_id(book) and safe_id(ver)): return send(start_response,json.dumps({'ok':False,'errors':['bad id']},ensure_ascii=False),'application/json; charset=utf-8','400 Bad Request')
    vd=books_root()/book/'versions'/ver; mf=vd/'manifest.json'
    if not mf.exists(): return send(start_response,json.dumps({'ok':False,'errors':['version not started']},ensure_ascii=False),'application/json; charset=utf-8','404 Not Found')
    _proof,_perr=_review_proof(data)
    if _perr: return send(start_response,json.dumps({'ok':False,'errors':[_perr]},ensure_ascii=False),'application/json; charset=utf-8','422 Unprocessable Entity')
    man=json.loads(mf.read_text(encoding='utf-8')); mods=man.get('modules',[])
    idx=next((i for i,m in enumerate(mods) if m.get('id')==mid),None)
    if idx is None:
        nm=data.get('module') or {}
        if not safe_id(mid) or nm.get('part') not in ('guide','companion','extension') or not nm.get('title') or not re.fullmatch(r'[A-Za-z0-9._-]+',nm.get('file','') or '') or not str(nm.get('file','')).endswith('.md') or any(m.get('file')==nm.get('file') for m in mods):
            return send(start_response,json.dumps({'ok':False,'errors':['unknown module_id: provide module {title,part,file} to create a free chunk']},ensure_ascii=False),'application/json; charset=utf-8','400 Bad Request')
        mods.append({'id':mid,'title':nm['title'],'part':nm['part'],'level':nm.get('level','L1'),'file':nm['file'],'anchors':nm.get('anchors',[]),'status':'pending','source_state':nm.get('source_state','ready')})
        idx=len(mods)-1
    # same-version overwrite allowed (derived-version calibration flow)
    m=mods[idx]; txt=data.get('markdown') or ''
    txt,_fx=normalize_module(txt)
    txt,_al,_cl=split_logs(txt)
    if _al: m['audit_log']=_al
    if _cl: m['calibration_log']=_cl
    m['unverified_count']=count_unverified(txt)
    agg,words=aggregate_level(txt)
    if agg: m['level']=agg; m['tier_words']=words
    errs=[]; warns=[]
    _qe,_qw=qc_module(txt,m); errs+=_qe; warns+=_qw
    if '<script' in txt.lower(): errs.append('contains script tag')
    if not txt.strip(): errs.append('empty markdown')
    if m.get('part')=='companion' and '原书靶点' not in txt: warns.append('missing 原书靶点')
    if m.get('part')=='extension' and '缺口证明' not in txt: warns.append('missing 缺口证明')
    for t in re.findall(r'`\[([^\]]+)\]`',txt):
        if '['+t+']' not in TAGS and not re.match(r'^[+-]?[0-2](\s|｜|\|)',t) and not re.match(r'^(SOLID|LIMITED|REFUTED|BOLD|STANCE)(\s|｜|\|)',t) and t!='立场': warns.append('unknown tag ['+t+']')
    if errs: return send(start_response,json.dumps({'ok':False,'errors':errs},ensure_ascii=False),'application/json; charset=utf-8','400 Bad Request')
    f=m.get('file','')
    if not re.fullmatch(r'[A-Za-z0-9._-]+',f or ''): return send(start_response,json.dumps({'ok':False,'errors':['bad module file']},ensure_ascii=False),'application/json; charset=utf-8','400 Bad Request')
    if data.get('model'): m['model']=str(data.get('model'))[:120]
    _proof=dict(_proof); _proof['submitted_sha256']=hashlib.sha256(txt.encode('utf-8')).hexdigest()
    m['review']=_proof
    with _file_lock(vd/'.import.lock'):
        _arch=_archive_module(vd, m, mf)
        if _arch: m['previous_archive']=_arch
        m['status']='done'
        _atomic_write(vd/f, txt)
        _atomic_write(mf, json.dumps(man,ensure_ascii=False,indent=2))
    return send(start_response,json.dumps({'ok':True,'book_id':book,'version_id':ver,'module_id':mid,'progress':_progress(man),'compatibility':'auto-validated','warnings':warns,'unverified_count':m.get('unverified_count',0),'audit_log':bool(m.get('audit_log')),'calibration_log':bool(m.get('calibration_log'))},ensure_ascii=False),'application/json; charset=utf-8')




DISTILL_FORBIDDEN=['[现代修正]','[基础史实]','[学界共识]','[学术争议]','[跨学科框架]','[记忆待核]','原书靶点','现代学者认为','作者的局限','错误或过时之处','红队视角','缺口证明']
SRC_RE=re.compile(r'\[\[src:([^\]]+)\]\]')

def _ccount(t):
    return len(re.sub(r'\s','',t or ''))

def distill_spec():
    return {'kind':'distill','version':'v3.3','entry':'/distill','general_entry':'/distill-general','prompts':['distill_01_map.md','distill_02_distill.md','distill_03_audit_fidelity.md','distill_04_visual_struct.md','distill_05_import.md'],
    'endpoints':{'start':'POST /api/distill-start {book_id,version_id,label,model,manifest,source_chunks:[{id,chapter,text}]}','module':'POST /api/distill-module {book_id,version_id,module_id,markdown,model,context_ids?,models?,task_id?} - model REQUIRED: agent must write the actual main model name that produced this module; context_ids optional string array of source paragraph ids read and compressed but not anchored in body (coverage (cited union context_ids) == module source_ids and cited intersect context_ids == empty; context cap by profile+density: classical_dense 0% / fine <=40% / compact treatise <=70% modern_nonfiction <=80%; 02 emits [[ctx:id,...]] last line, importer strips into context_ids, never auto-derived); models is primary {distill,audit,fix}; model is backward-compat redundant, models.distill wins on conflict'},
    'manifest':{'schema_version':2,'book':{'id':'','title':'','author':'','era':'','strategy':'linear (default) | thematic (only aphorism/note style)','book_profile':'classical_dense|treatise|modern_nonfiction','lang_profile':'classical_zh|en_treatise|translated_zh|modern_zh','version_label':'','model':''},'original_toc':[{'id':'ch01','label':''}],'book_dropped_ids':[{'range':'ch09-p01..ch09-p40','chunk_ids':['ch09-p01'],'code':'ERA_DIGRESSION','reason':''}],'blocks':'REQUIRED for treatise/modern_nonfiction (top-level [{block_id,chunk_ids,role,confidence}]); ONLY retained blocks assigned into modules - wholly-dropped blocks must be omitted from blocks; treatise/modern allocate or drop whole blocks in 01_map, never split a block; single block must not span modules; classical_dense may omit','modules':[{'id':'','file':'.md','title':'','density':'fine|compact (REQUIRED for treatise/modern_nonfiction, omit for classical_dense)','source_chapters':['ch01'],'source_ids':['ch01-p01'],'dropped_ids':[{'chunk_ids':['ch01-p09'],'code':'RHETORICAL_FILLER','reason':'','range':'optional'}],'dropped_contract':'book_dropped_ids and modules[].dropped_ids share {chunk_ids,code,reason,range?}; legacy single id still accepted','visual_targets':[{'title':'','type':'table|chain'}]}]},
    'src_placeholder':'[[src:ch02-p03, ch02-p04]] on its own line; program backfills folded original text',
    'model_policy':'core principle: spend advanced-model intelligence on content judgment for best cost-effectiveness; advanced models only for main writing and content audit; format/gate fixes go to deterministic program cleanup first, then flash-class models; never use advanced models to rewrite a module for format errors','generation_policy':'general flow is always source-fed, no memory-first branch or field (memory-first belongs only to the classical-only /distill page); small issues fixed directly and re-imported, modules with major deviation regenerated with source text fed',
    'reference_corpus':{'repo':'https://github.com/GaoJiasheng/Hexagram','use':'optional comprehension scaffold only; anchors and coverage remain original source_chunks','paths':['scripts/authored/*-translations.json','src/data/*/classics/*.json','src/data/*/zhushi-anchored/*.json'],'authority':'original text overrides reference translation','second_corpus':{'repo':'https://huggingface.co/datasets/JiashuYang/kong','covers_incremental':['文心雕龙','论衡','管子','吕氏春秋'],'not_covered':['盐铁论','史通','日知录','明夷待访录','文史通义','纪效新书'],'use':'same scaffold-only rule as Hexagram; alignment is script-generated, sample-check per book before use; data license not stated on card, internal comprehension aid only'}},
    'anomaly_policy':'v3.1: whole-book retry budget = max(2, floor(modules*0.3)) anomaly retries; one 02-rewrite+03-recheck round OR one 04-local-rearrange+03-recheck round counts 1, per-module cap 1, persisted across restarts; budget exhausted = no second calls, module blocks; book-skip: blocked reaches max(3, ceil(modules*0.25)), or 3 consecutive blocked, skip whole book and report; 04 visual merged into 02 (in-place table/chain), no routine separate 04 call; classify root cause before any retry; persist drafts and reuse; channel auth/quota failure stops the queue',
    'routing_v3':{'book_profile':'classical_dense (<=15000 chars, paragraph slices 100-300, always source-fed in general flow) | treatise (long classic/modern treatise, block 500-1200, forced source-fed, layered fidelity) | modern_nonfiction (block 800-2000, forced source-fed, layered fidelity)','lang_profile':'classical_zh anti semi-classical | translated_zh de-translationese + claim attribution | modern_zh de-academic-padding + claim attribution','ingest':'natural paragraph p_id in source_chunks is the sole source of truth; block is only a 01_map aggregation index expanded deterministically to source_ids; flash emits structured block metadata {block_id,chunk_ids,chars,role:theory|case|mixed|lit_review|digression,confidence:high|low,summary,key_claims}; 01_map must never drop theory or mixed blocks; flash fallback ONLY for droppable roles case|lit_review|digression or invalid enum when key_claims non-empty or confidence=low or undecidable -> role=mixed; role=theory and role=mixed are preserved as-is; dual-dimension routing is decided before 00_ingest, 01_map reuses it (misjudged routing reruns 00_ingest); manifest.blocks contains only retained blocks, dropped blocks omitted; treatise/modern allocate/drop whole blocks, never split; book_dropped_ids and modules[].dropped_ids share {chunk_ids,code,reason,range?} (legacy id accepted), ranges expanded to chunk_ids; theory block needs >=1 body-anchored p_id; classical_dense reads source_chunks directly, no module size floor','density':'fine (core chapters, theory>=40% or intro/conclusion, target 45-65% of equivalent Chinese full translation, module input 5000-8000 equivalent chars, ctx<=40%, L2 keep 1-2 full key cases) | compact (case/mixed empirical chapters, target 20-30%, module input 15000-25000 equivalent chars, ctx treatise<=70% modern<=80%, L2 max 1 anchor case in 1-2 sentences); overall book target 30-45% of equivalent full translation','equivalent_chars':'en_treatise: equivalent Chinese chars = round(English words x 1.7) for module limits, block windows, ctx triggers and compression display; never divide Chinese chars by raw English chars','style_voice':'en_treatise/translated_zh: author-voice direct statement, no author name or third-person reportage; pre-noun modifier <=12 chars, split long clauses; verbs not nominalizations; no semi-classical telegraphic compression; STYLE_VOICE is big in 03 audit; fine output below 35% of effective source triggers over-flattening review','layered_fidelity':'L1 core logic 100% / L2 by density (fine 1-2 full cases, compact max 1 anchor case per claim) / L3 era shell stripped','flash_env':'read FLASH_RELAY_URL / FLASH_RELAY_TOKEN env first, ask user only if missing'},'gates':['source_ids, module dropped_ids and book_dropped_ids are pairwise disjoint and their union == all source_chunks','blocks required for treatise/modern_nonfiction (retained blocks only, dropped blocks omitted), single block must not span modules, blocks chunk_ids mutually exclusive and union == all module source_ids (reverse coverage)','density required per module for treatise/modern_nonfiction (fine|compact)','module markdown first line must start with ## ','module coverage (cited [[src:...]] union context_ids) == source_ids and cited intersect context_ids == empty; context cap classical_dense 0% / fine 40% / compact treatise 70% modern_nonfiction 80%','visual counted: tables >= declared table count; chains >= declared chain count, chain = >=3 numbered steps or >=2 arrow hops','anchor gap <= 600 chars, every ### section has an anchor','companion tags and external-evaluation phrases rejected','same version_id returns 409, never overwritten','chapter-first segmentation: CHAPTER/chapter heading is a hard boundary, never cut across chapters; long chapters split at secondary headings; segment titles must not preview content cut into the next segment','module sequence continuity: numeric module ids must be contiguous in manifest; skipped numbers require pending placeholder modules, importing a later segment over a gap is rejected (no silent segment drop)','glossary lock: book-level glossary in task instructions is binding across segments (e.g. Prudence vs Discretion must not collide); broad/narrow term distinctions and parallel-analogy sentences must not be deleted','meta-discourse stripped on import: lines like meta intro are removed programmatically; body starts directly with headings/content','src backfill non-empty: every cited chunk text must be non-empty, heading-only folds warn','compression display uses equivalent chars (English words x 1.7), never raw English chars','review proof required for ANY import (user ruling 2026-12-09): task_id with independent pass feedback covering latest round (api-batch direct-import notes rejected), or review{verdict:pass,reviewer,note} attestation; no proof = 422 review_required; batch generation must submit for review first, never generate-and-import','content hash binding (2026-12-10 batch2): mechanical gate freezes the draft BEFORE review (check_draft prints frozen_sha256); pass feedback must carry sha256:<frozen_sha256>, attestation carries review.content_sha256; import recomputes post-gate hash and rejects mismatch 422 content_hash_mismatch; credential reuse for a different module rejected; legacy feedback without hash accepted with legacy_unbound warning recorded (compatibility, to be retired)']}


def dehydrate_spec():
    _cls=load_classification()
    return {'kind':'dehydrate','version':'v1','entry':'/dehydrate',
    'positioning':'third processing kind beside distill/companion; modern tech-practice/column books only (arch-from-zero, large-website-arch, system-design-interview); translated tech monographs and modern Chinese academic monographs are NOT dehydrate',
    'classification':{'endpoint':'GET /api/classification','file':'classification.json in data dir','counts':_cls.get('counts'),'total':_cls.get('total'),'criteria':_cls.get('criteria')},
    'target_ratio':'15%-25% of source non-whitespace chars per chapter; warn outside, error below 8% or above 35%',
    'slicing':'module = chapter (hard boundary, never merge across chapters); overlong chapter splits at secondary headings into consecutive modules with chapter number in title',
    'chapter_routing':{'selection':'选型章: decision matrix (bottleneck/means/applicable condition and scale/cost)','concept':'概念章: concept-boundary table (concept/definition/excludes/confusable)','process':'流程章: stage table or numbered chain (stage/input/action/output/failure point)','evolution':'演进章: stage-evolution table (stage/scale signal/change/cost)','mixed':'混合章: per-section structure, never force a matrix'},
    'import_convention':{'version_id':'must contain dehydrate, recommended v1-dehydrate; never overwrites existing distill version (409 on same id)','version_label':'must contain 脱水, recommended v1 脱水','manifest_book':{'kind':'dehydrate','book_profile':'modern_nonfiction','lang_profile':'modern_zh','strategy':'linear','model':'real main model name, never agent'},'module':{'part':'dehydrate (set by server)','chapter_type':'selection|concept|process|evolution|mixed (required)','density':'compact (defaulted by server)','hard_anchors':'optional string array of numbers/thresholds/terms that must survive','source_ids':'all source paragraph ids of the chapter','blocks':'not required for dehydrate'},'endpoints':{'start':'POST /api/distill-start {kind:dehydrate,book_id,version_id,label,model,manifest,source_chunks}','module':'POST /api/distill-module {kind:dehydrate,book_id,version_id,module_id,markdown,model|models{dehydrate|distill,audit},context_ids?} plus independent review proof (task_id pass feedback or review attestation), no proof = 422'},'coverage':'cited union context_ids == module source_ids, disjoint; dehydrate context cap 95%'},
    'stats':'reader shows 原著 X 字 -> 脱水 Y 字 (压缩比 Z%, 目标15%-25%); partial progress uses done chapters only; distilled_chars stores output chars',
    'gates':['adjacent n-gram repeat blocked (same phrase repeated across punctuation, or >=4-char phrase repeated with no gap)','meta-transfer phrases blocked: 原文给的/原文指出/作者认为/作者指出/本章指出/书中认为 etc, use direct statement','strong dangling refs zero residue: 如前所述/见上文/上一章/下一章/前文提到/后文将 etc; weak paragraph-head refs warn','compression ratio 15%-25% target, warn outside, error <8% or >35%','verbatim copy rate: output covered by >=20-char exact source spans, warn >5%, error >15%','hard_anchors must all appear in body','parallel content as short items or bold paragraph heads; chapter-end decision order at most two lines','existing gates still apply: first line ## not identical to module.title, no H1, companion-phrase block, table column consistency, module sequence continuity, review proof + content hash; paragraph 250-char limit is warn-only for dehydrate'],
    'checker':'tools/dehydrate_check.py (standalone CLI + server import gate, same rules)'}

def _dropped_ids(mod):
    out=[]
    for d in mod.get('dropped_ids') or []:
        if isinstance(d,dict):
            out.extend(d.get('chunk_ids') or [])
            if d.get('id'): out.append(d['id'])
        elif d: out.append(d)
    return [x for x in out if x]

def _expand_range(rng,cmap):
    # expand same-prefix p_id range like ch03-p04..ch03-p11 (or ..p11)
    try:
        a,b=[x.strip() for x in str(rng).split('..',1)]
        ma=re.match(r'^(.*-p)(\d+)$',a)
        if not ma: return []
        pre,n1=ma.group(1),int(ma.group(2))
        mb=re.match(r'^(.*-p)(\d+)$',b) or re.match(r'^p(\d+)$',b)
        if not mb: return []
        n2=int(mb.group(mb.lastindex))
        width=len(ma.group(2))
        return [pre+str(i).zfill(width) for i in range(n1,n2+1) if pre+str(i).zfill(width) in cmap]
    except Exception:
        return []
def _dropped_entry_ids(d,cmap):
    if isinstance(d,dict):
        ids=list(d.get('chunk_ids') or [])
        if d.get('id'): ids.append(d['id'])
        if d.get('range'): ids+=_expand_range(d['range'],cmap)
        return [x for x in ids if x]
    return [d] if d else []


def _module_seq_gaps(mods):
    nums=[]
    for m in mods:
        mm=re.fullmatch(r'm?(\d+)',str(m.get('id') or '')) or re.fullmatch(r'(\d+)[-_].*',str(m.get('id') or ''))
        if not mm: return []
        nums.append(int(mm.group(1)))
    if len(nums)<2: return []
    return [n for n in range(min(nums),max(nums)+1) if n not in nums]

_META_RE=re.compile(r'(?m)^\s*(?:(?:本段|本节|本章|全段|以下|本文)(?:依次)?(?:讨论|介绍|涵盖|论述|讲述|分为?|分)[^。\n]{0,120}[。：:]|全段分\s*\d+\s*部分[：:][^\n]*|本段分\s*\d+\s*部分[：:][^\n]*)\s*\n?')
def _strip_meta(txt):
    return _META_RE.sub('',txt)

def do_distill_start(environ,start_response):
    def bad(errs,status='400 Bad Request'):
        return send(start_response,json.dumps({'ok':False,'errors':errs},ensure_ascii=False),'application/json; charset=utf-8',status)
    try: data=_read_json(environ)
    except Exception: return bad(['bad json'])
    book=data.get('book_id',''); ver=data.get('version_id','')
    man=data.get('manifest') or {}; chunks=data.get('source_chunks') or []
    if not (safe_id(book) and safe_id(ver)): return bad(['bad id'])
    b=man.setdefault('book',{}); b.pop('memory_first',None)
    b['version_label']=data.get('label') or b.get('version_label',ver)
    b['model']=data.get('model') or b.get('model','')
    _kind=data.get('kind') or b.get('kind') or 'distill'
    _warns=[]
    errs=[]
    if _kind not in ('distill','dehydrate'): errs.append('kind must be distill or dehydrate')
    if _kind=='dehydrate':
        if 'dehydrate' not in ver: errs.append('dehydrate version_id must contain dehydrate (e.g. v1-dehydrate)')
        if '脱水' not in str(b.get('version_label') or ''): b['version_label']=str(b.get('version_label') or ver)+' 脱水'
        if book_class(book,[])['class']!='dehydrate': _warns.append('book not classified dehydrate in classification.json: '+book)
    if b.get('id')!=book: errs.append('manifest.book.id mismatch')
    if not b.get('title'): errs.append('book.title required')
    if not b.get('model'): errs.append('book.model required')
    if b.get('strategy') not in ('linear','thematic'): errs.append('book.strategy must be linear or thematic')
    _bp=b.get('book_profile')
    if _bp in ('classical_dense','treatise','modern_nonfiction') and not b.get('source_type'):
        b['source_type']='classical' if _bp=='classical_dense' else 'modern'
    if not isinstance(chunks,list) or not chunks: errs.append('source_chunks required (distill requires source text)')
    cmap={}
    for c in chunks if isinstance(chunks,list) else []:
        cid=(c or {}).get('id','')
        if not cid or cid in cmap: errs.append('bad or duplicate chunk id: '+str(cid)); continue
        if not str(c.get('text') or '').strip(): errs.append('empty chunk text: '+cid); continue
        cmap[cid]=c
    _toc_ids={str(t.get('id')) for t in man.get('original_toc') or []}
    _toc_labels={str(t.get('label')) for t in man.get('original_toc') or []}
    for c in cmap.values():
        _ch=str(c.get('chapter') or '')
        if _ch and _ch not in _toc_ids and _ch not in _toc_labels: errs.append('source_chunks chapter not in original_toc: '+_ch)
    mods=man.get('modules') or []
    if not mods: errs.append('manifest.modules empty')
    _gaps=_module_seq_gaps(mods)
    if _gaps: errs.append('module sequence gap (silent segment drop): missing '+','.join(str(x) for x in _gaps)+' - include pending placeholder modules for skipped numbers')
    covered=set(); files=set(); _assign={}
    for m in mods:
        if not safe_id(m.get('id','')): errs.append('bad module id')
        f=m.get('file','')
        if not re.fullmatch(r'[A-Za-z0-9._-]+',f or '') or not f.endswith('.md') or f in files: errs.append('bad or duplicate module file: '+str(f))
        files.add(f)
        if not m.get('title'): errs.append('module title required: '+str(m.get('id')))
        if _kind!='dehydrate' and _bp in ('treatise','modern_nonfiction') and m.get('density') not in ('fine','compact'): errs.append('module density required (fine|compact) for '+str(_bp)+': '+str(m.get('id')))
        if _kind=='dehydrate' and m.get('chapter_type') not in CHAPTER_TYPES: errs.append('dehydrate module chapter_type required (selection|concept|process|evolution|mixed): '+str(m.get('id')))
        sids=m.get('source_ids') or []
        if not sids: errs.append('module source_ids empty: '+str(m.get('id')))
        for sid in sids:
            if sid not in cmap: errs.append('unknown source_id: '+str(sid))
            if sid in _assign: errs.append('chunk id assigned more than once (source_ids/module dropped_ids/book_dropped_ids must be disjoint): '+str(sid)+' in '+_assign[sid]+' and source_ids:'+str(m.get('id')))
            _assign[sid]='source_ids:'+str(m.get('id')); covered.add(sid)
        for d in m.get('dropped_ids') or []:
            dids=_dropped_entry_ids(d,cmap)
            if not dids: errs.append('dropped entry expands to no chunk ids: '+str(d)[:80])
            for did in dids:
                if did not in cmap: errs.append('unknown dropped id: '+str(did))
                if did in _assign: errs.append('chunk id assigned more than once (source_ids/module dropped_ids/book_dropped_ids must be disjoint): '+str(did)+' in '+_assign[did]+' and module dropped_ids:'+str(m.get('id')))
                _assign[did]='module dropped_ids:'+str(m.get('id')); covered.add(did)
            if isinstance(d,dict) and not str(d.get('reason') or '').strip(): errs.append('dropped id needs reason')
    for d in man.get('book_dropped_ids') or []:
        dids=_dropped_entry_ids(d,cmap)
        if not dids: errs.append('book_dropped entry expands to no chunk ids: '+str(d)[:80])
        for did in dids:
            if did not in cmap: errs.append('unknown book_dropped id: '+str(did))
            if did in _assign: errs.append('chunk id assigned more than once (source_ids/module dropped_ids/book_dropped_ids must be disjoint): '+str(did)+' in '+_assign[did]+' and book_dropped_ids')
            _assign[did]='book_dropped_ids'; covered.add(did)
        if isinstance(d,dict) and not str(d.get('reason') or '').strip(): errs.append('book_dropped id needs reason')
    missing=[cid for cid in cmap if cid not in covered]
    if missing: errs.append('uncovered chunk ids (source_ids + module dropped_ids + book_dropped_ids must union to all source_chunks): '+','.join(missing[:10]))
    # blocks: required for treatise/modern, single block must not span modules
    _blocks=man.get('blocks')
    if _kind!='dehydrate' and _bp in ('treatise','modern_nonfiction'):
        if not isinstance(_blocks,list) or not _blocks: errs.append('manifest.blocks required for '+str(_bp))
        _mod_of={}
        for _m in mods:
            for _sid in _m.get('source_ids') or []: _mod_of[_sid]=_m.get('id')
        _seen_blk=set(); _seen_chunk={}
        for _blk in _blocks if isinstance(_blocks,list) else []:
            if not isinstance(_blk,dict): errs.append('block must be object'); continue
            _bid=_blk.get('block_id')
            if not _bid or _bid in _seen_blk: errs.append('bad or duplicate block_id: '+str(_bid))
            _seen_blk.add(_bid)
            if _blk.get('role') not in ('theory','case','mixed','lit_review','digression'): errs.append('bad block role: '+str(_bid))
            if _blk.get('confidence') is not None and _blk.get('confidence') not in ('high','low'): errs.append('bad block confidence (high|low): '+str(_bid))
            _cids=_blk.get('chunk_ids') or []
            if not _cids: errs.append('block chunk_ids empty: '+str(_bid))
            _owners=set()
            for _cid in _cids:
                if _cid not in cmap: errs.append('unknown block chunk_id: '+str(_cid))
                elif _cid not in _mod_of: errs.append('block chunk_id not in any module source_ids (manifest.blocks must contain only retained blocks; wholly-dropped blocks must be omitted): '+str(_cid))
                else: _owners.add(_mod_of[_cid])
                if _cid in _seen_chunk: errs.append('chunk_id in multiple blocks: '+str(_cid))
                _seen_chunk[_cid]=_bid
            if len(_owners)>1: errs.append('block spans multiple modules (single block must not be split across modules): '+str(_bid)+' -> '+','.join(sorted(str(x) for x in _owners)))
        _uncovered=[sid for sid in _mod_of if sid not in _seen_chunk]
        if _uncovered: errs.append('blocks reverse coverage gap, module source_ids not in any block: '+','.join(_uncovered[:10]))
    if errs: return bad(errs)
    root=books_root()/book; vd=root/'versions'/ver
    if vd.exists(): return bad(['version exists, refusing to overwrite'],'409 Conflict')
    b['kind']=_kind
    _words=sum(len(str(c.get('text') or '').split()) for c in cmap.values())
    b['source_words']=_words if b.get('lang_profile')=='en_treatise' else 0
    b['source_equiv_chars']=round(_words*1.7) if b.get('lang_profile')=='en_treatise' else sum(_ccount(c.get('text')) for c in cmap.values())
    b['source_chars']=b['source_equiv_chars']
    b['distilled_chars']=0
    toc_ids=[t.get('id') for t in man.get('original_toc') or []]
    for m in mods:
        m['status']='pending'; m['part']=_kind
        if _kind=='dehydrate' and not m.get('density'): m['density']='compact'
        seen=[]
        for sid in m.get('source_ids') or []:
            pre=str(sid).split('-')[0]
            if pre in toc_ids and pre not in seen: seen.append(pre)
        chs=seen
        m['source_chapters']=chs; m['anchors']=chs
    with _file_lock(root/'.versions.lock'):
        if vd.exists(): return bad(['version exists, refusing to overwrite'],'409 Conflict')
        tmp=root/'versions'/('.tmp-'+ver+'-'+str(os.getpid()))
        if tmp.exists(): shutil.rmtree(tmp)
        tmp.mkdir(parents=True)
        try:
            _atomic_write(tmp/'manifest.json', json.dumps(man,ensure_ascii=False,indent=2))
            _atomic_write(tmp/'source_chunks.json', json.dumps({'chunks':[cmap[k] for k in cmap]},ensure_ascii=False,indent=2))
            os.rename(tmp, vd); _fsync_dir(vd.parent)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True); raise
        vj=root/'versions.json'; order=[]
        if vj.exists():
            try: order=json.loads(vj.read_text(encoding='utf-8')).get('versions',[])
            except Exception: order=[]
        if ver not in order: order.append(ver)
        _atomic_write(vj, json.dumps({'versions':order},ensure_ascii=False,indent=2))
    return send(start_response,json.dumps({'ok':True,'book_id':book,'version_id':ver,'url':'/?book='+book+'&version='+ver,'progress':_progress(man),'source_chars':b['source_chars'],'kind':_kind,'warnings':_warns},ensure_ascii=False),'application/json; charset=utf-8','201 Created')

_MANIFEST_LOCK=__import__('threading').Lock()

_QUEUE_MODEL={'m1':'spark','m2':'spark','m3':'spark','flashcn':'hy4-flash','flashcn2':'hy4-flash','ft':'deepseek-v4.1-flash-1017','ds':'deepseek-v4.1-flash-1017','agy':'gemini-4-hydrogen-low','a':'gemini-4-hydrogen','c':'gemini-4-hydrogen','d':'gemini-4-hydrogen','b':'gemini-4-neon','mimo':'mimo-v2.6-pro','mimo2':'mimo-v2.6-pro','mimo3':'mimo-v2.6-pro','man':'manus','man2':'manus','flash':'minimax-m4-pro','ember':'muse-ember-1.1:free','nebula':'claude-haiku-5-5','groq':'groq','gemlatch':'gemini-web'}
def _resolve_queue_model(task_id):
    # Importers historically hard-coded model='agent'; resolve the real model
    # from the task's gtask queue membership so generic labels never persist
    # when the queue (hence model) is traceable.
    if not task_id: return None
    import glob as _glob, os as _os
    hits=[]
    for f in _glob.glob('/srv/gtask/queue-*.json'):
        q=_os.path.basename(f)[6:-5]
        if q not in _QUEUE_MODEL: continue
        try:
            ids=json.load(open(f,encoding='utf-8'))
        except Exception:
            continue
        if isinstance(ids,list) and task_id in ids: hits.append(q)
    if len(hits)==1: return _QUEUE_MODEL[hits[0]]
    return None

def _review_proof(data):
    # User ruling 2026-12-09: no import without independent review.
    # Proof = gtask task_id whose latest-round feedback is a pass verdict
    # (api-batch direct-import notes do not count), or explicit attestation.
    rev=data.get('review') if isinstance(data.get('review'),dict) else {}
    tid=str(data.get('task_id') or data.get('gtask_task_id') or rev.get('task_id') or '').strip()
    if tid:
        if not re.fullmatch(r'[A-Za-z0-9._-]+',tid): return None,'bad task_id'
        try: t=json.load(open('/srv/gtask/tasks/'+tid+'.json',encoding='utf-8'))
        except Exception: return None,'review_required: gtask task not found: '+tid
        rounds=t.get('rounds') or []; fbs=t.get('feedback') or []
        cov=[f for f in fbs if int(f.get('after_round') or 0)>=len(rounds)] if rounds else []
        if not cov: return None,'review_required: no feedback covering latest round for '+tid
        txt=str(cov[-1].get('text') or '')
        if 'api-batch' in txt and '生成并导入' in txt:
            return None,'review_required: api-batch direct-import feedback is not independent review for '+tid
        if '通过' not in txt or '未达标' in txt:
            return None,'review_required: latest feedback is not a pass verdict for '+tid
        _hm=re.search(r'sha256[:= ]\s*([0-9a-fA-F]{64})', txt)
        _proof={'source':'gtask-feedback','task_id':tid,'after_round':int(cov[-1].get('after_round') or 0)}
        if _hm: _proof['content_sha256']=_hm.group(1).lower(); _proof['hash_bound']=True
        else: _proof['hash_bound']=False; _proof['legacy_unbound']=True
        return _proof,None
    if str(rev.get('verdict') or '').strip() in ('pass','passed','通过') and str(rev.get('reviewer') or '').strip():
        _proof={'source':'attestation','reviewer':str(rev.get('reviewer'))[:80],'note':str(rev.get('note') or '')[:200]}
        _ah=str(rev.get('content_sha256') or '').strip().lower()
        if _ah:
            if not re.fullmatch(r'[0-9a-f]{64}', _ah): return None,'bad review.content_sha256'
            _proof['content_sha256']=_ah; _proof['hash_bound']=True
        else: _proof['hash_bound']=False; _proof['legacy_unbound']=True
        return _proof,None
    return None,'review_required: any import needs independent review - pass task_id with pass feedback covering latest round, or review{verdict:pass,reviewer,note}'

def do_distill_module(environ,start_response):
    def bad(errs,status='400 Bad Request'):
        return send(start_response,json.dumps({'ok':False,'errors':errs},ensure_ascii=False),'application/json; charset=utf-8',status)
    try: data=_read_json(environ)
    except Exception: return bad(['bad json'])
    book=data.get('book_id',''); ver=data.get('version_id',''); mid=data.get('module_id','')
    if not (safe_id(book) and safe_id(ver)): return bad(['bad id'])
    vd=books_root()/book/'versions'/ver; mf=vd/'manifest.json'
    if not mf.exists(): return bad(['version not started'],'404 Not Found')
    _MANIFEST_LOCK.acquire()
    try:
        with _file_lock(data_dir()/'.distill-import.lock'):
            return _distill_module_locked(environ,start_response,data,book,ver,mid,vd,mf,bad)
    finally:
        _MANIFEST_LOCK.release()
def _distill_module_locked(environ,start_response,data,book,ver,mid,vd,mf,bad):
    man=json.loads(mf.read_text(encoding='utf-8'))
    _kind=(man.get('book') or {}).get('kind')
    if _kind not in ('distill','dehydrate'): return bad(['not a distill/dehydrate version'])
    mods=man.get('modules',[])
    m=next((x for x in mods if x.get('id')==mid),None)
    if m is None: return bad(['unknown module_id'],'404 Not Found')
    _proof,_perr=_review_proof(data)
    if _perr: return bad([_perr],'422 Unprocessable Entity')
    sc=vd/'source_chunks.json'
    cmap={}
    if sc.exists():
        for c in json.loads(sc.read_text(encoding='utf-8')).get('chunks') or []: cmap[c.get('id')]=c
    txt=data.get('markdown') or ''
    _gaps=_module_seq_gaps(mods)
    if _gaps: return bad(['module sequence gap (silent segment drop): missing '+','.join(str(x) for x in _gaps)+' - backfill pending placeholder modules before importing later segments'])
    txt=_strip_meta(txt)
    _gate_issues=None; _style_reasons=[]; _frozen_hash=None
    try:
        import sys as _sys
        if '/srv/gtask' not in _sys.path: _sys.path.insert(0,'/srv/gtask')
        from api_gate import gate as _gate, style_block_reasons as _sbr, frozen_sha256 as _fsh, coverage_warnings as _cov_warn
        txt,_gate_issues=_gate(txt,'')
        if not isinstance(txt,str) or not isinstance(_gate_issues,dict): raise RuntimeError('gate returned invalid result')
        _style_reasons=_sbr(txt, book=book)
        _frozen_hash=_fsh(txt)
    except Exception as _ge:
        # fail-closed (2026-12-10 batch1 #4): gate failure aborts import
        return bad(['gate_unavailable: mechanical gate failed, import aborted: '+str(_ge)[:160]],'503 Service Unavailable')
    # batch2 #1: review credential binds the frozen post-gate text hash
    _legacy_unbound=not _proof.get('hash_bound')
    if _proof.get('content_sha256') and _proof['content_sha256']!=_frozen_hash:
        return bad(['content_hash_mismatch: imported draft does not match reviewed frozen text (credential sha256 '+_proof['content_sha256'][:12]+'... != submitted '+_frozen_hash[:12]+'...); re-review the exact frozen text via check_draft'],'422 Unprocessable Entity')
    _tid=_proof.get('task_id')
    if _tid:
        for _ce in _consumed_entries():
            if _ce.get('task_id')==_tid and (_ce.get('book'),_ce.get('version'),_ce.get('module'))!=(book,ver,mid) and (not _ce.get('content_sha256') or not _proof.get('content_sha256') or _ce.get('content_sha256')==_proof.get('content_sha256')):
                return bad(['review_credential_reused: task '+_tid+' pass credential already consumed for '+str(_ce.get('book'))+'/'+str(_ce.get('version'))+'/'+str(_ce.get('module'))],'422 Unprocessable Entity')
    _override_reason=str(data.get('style_override_reason') or '').strip()
    if _style_reasons and not _override_reason:
        return bad(['style_blocked: '+','.join(_style_reasons)+' (telegraphic/fuzzy-number draft must not import; fix draft or pass style_override_reason for fluent false positive)'],'422 Unprocessable Entity')
    _ctx_line=[]
    def _strip_ctx(mm):
        _ctx_line.extend(x.strip() for x in mm.group(1).split(',') if x.strip())
        return ''
    txt=re.sub(r'(?m)^\[\[ctx:([^\]]+)\]\]\s*$',_strip_ctx,txt)
    errs=[]; warns=[]
    lines=[ln for ln in txt.splitlines() if ln.strip()]
    if not lines: errs.append('empty markdown')
    elif not lines[0].startswith('## '): errs.append('first line must start with ## ')
    if any(ln.startswith('# ') for ln in txt.splitlines()): errs.append('level-1 heading not allowed')
    if '<script' in txt.lower(): errs.append('contains script tag')
    cited=[]
    for mm in SRC_RE.finditer(txt):
        for sid in [x.strip() for x in mm.group(1).split(',') if x.strip()]:
            if sid not in cmap: errs.append('unknown src id: '+sid)
            elif not str(cmap[sid].get('text') or '').strip(): errs.append('src backfill empty chunk: '+sid)
            elif sid not in cited: cited.append(sid)
    dropped=set()
    for _d in m.get('dropped_ids') or []: dropped.update(_dropped_entry_ids(_d,cmap))
    ctx_raw=(list(data.get('context_ids')) if isinstance(data.get('context_ids'),list) else ([] if data.get('context_ids') is None else [data.get('context_ids')]))+_ctx_line
    if not isinstance(ctx_raw,list) or any(not isinstance(x,str) for x in ctx_raw):
        errs.append('context_ids must be a string array'); ctx_raw=[]
    context_ids=[]
    for sid in ctx_raw:
        if sid not in cmap: errs.append('unknown context_id: '+sid)
        elif sid not in (m.get('source_ids') or []): errs.append('context_id not in module source_ids: '+sid)
        elif sid not in context_ids: context_ids.append(sid)
    _src_set=set(m.get('source_ids') or [])
    _overlap=[sid for sid in cited if sid in context_ids]
    if _overlap: errs.append('cited and context_ids must be disjoint, overlap: '+','.join(_overlap[:10]))
    _extra=[sid for sid in cited if sid not in _src_set]
    if _extra: errs.append('cited id not in module source_ids: '+','.join(_extra[:10]))
    missing=[sid for sid in (m.get('source_ids') or []) if sid not in cited and sid not in context_ids]
    if missing: errs.append('coverage gap, (cited union context_ids) must == source_ids, missing: '+','.join(missing[:10]))
    _src_chars=sum(_ccount((cmap.get(sid) or {}).get('text')) for sid in (m.get('source_ids') or []))
    _ctx_chars=sum(_ccount((cmap.get(sid) or {}).get('text')) for sid in context_ids)
    _bp=(man.get('book') or {}).get('book_profile')
    _density=m.get('density')
    _cap=0.95 if _kind=='dehydrate' else (0.0 if _bp=='classical_dense' else (0.40 if _density=='fine' else {'treatise':0.70,'modern_nonfiction':0.80}.get(_bp,0.65)))
    if context_ids and _cap==0.0: errs.append('context_ids must be empty for classical_dense (0%)')
    elif _src_chars and _ctx_chars>_src_chars*_cap: errs.append('context_ids chars over '+str(int(_cap*100))+'% of module source chars for '+str(_bp or 'default')+' density='+str(_density))
    # theory blocks must anchor at least one p_id in body
    _blocks=list(man.get('blocks') or [])+list(m.get('blocks') or [])
    for _blk in _blocks:
        if isinstance(_blk,dict) and _blk.get('role')=='theory':
            _ids=[x for x in (_blk.get('chunk_ids') or []) if x in (m.get('source_ids') or [])]
            if _ids and not any(x in cited for x in _ids):
                errs.append('theory block without body anchor: '+str(_blk.get('block_id') or _ids[0]))
    models_raw=data.get('models')
    if models_raw is not None and not isinstance(models_raw,dict): errs.append('models must be an object {distill,audit,fix}')
    for w in DISTILL_FORBIDDEN:
        if w in txt: errs.append('forbidden companion/external phrase: '+w)
    for para in txt.split('\n\n'):
        body=SRC_RE.sub('',para).strip()
        if not body: continue
        first=body.splitlines()[0].strip()
        if first.startswith('#') or first.startswith('|') or first.startswith('- ') or first.startswith('>'): continue
        if _ccount(body)>250:
            (warns if _kind=='dehydrate' else errs).append('paragraph over 250 chars')
    segs=SRC_RE.split(txt)
    for i in range(0,len(segs),2):
        seg='\n'.join(ln for ln in segs[i].splitlines() if not ln.strip().startswith('|'))
        if _ccount(seg)>600: errs.append('src anchor gap over 600 chars')
    if '### ' in txt:
        for sec in re.split(r'(?m)^### ',txt)[1:]:
            if '[[src:' not in sec: errs.append('section without src anchor: '+sec.splitlines()[0][:20])
    _vt_types=[]
    for _vt in (m.get('visual_targets') or []):
        _vt_types.append(str(_vt.get('type') or 'table') if isinstance(_vt,dict) else 'table')
    _n_tables=len(re.findall(r'(?m)^\s*\|[\s:|-]+\|\s*$',txt))
    if _n_tables<_vt_types.count('table'): errs.append('MISSING_VISUAL_STRUCT tables '+str(_n_tables)+'<'+str(_vt_types.count('table')))
    _chain_groups=0; _run=0; _expect=1
    for _ln in txt.splitlines():
        _nm=re.match(r'^\s*(\d+)\.\s',_ln)
        if _nm and int(_nm.group(1))==_expect:
            _run+=1; _expect+=1
            if _run==3: _chain_groups+=1
        elif _nm and int(_nm.group(1))==1:
            _run=1; _expect=2
        elif _ln.strip():
            _run=0; _expect=1
    _arrow_chains=0
    for _ln in txt.splitlines():
        if re.match(r'^\s*\d+\.\s',_ln): continue
        _arrow_chains+=len(re.findall(r'[^\u2192\n]+(?:\u2192[^\u2192\n]+){2,}',_ln))
    _n_chains=_chain_groups+_arrow_chains
    if _n_chains<_vt_types.count('chain'): errs.append('MISSING_VISUAL_STRUCT chains '+str(_n_chains)+'<'+str(_vt_types.count('chain'))+' (chain = >=3 numbered steps or >=2 arrow hops)')
    if re.search(r'[\uff08(]\u5373[\u300c\u201c"][^\u300d\u201d"]{2,12}[\u300d\u201d"][\uff0c,][^\uff09)]{6,}[\uff09)]',txt): errs.append('DOUBLE_GLOSS')
    if re.search(r'\*\*[\u201c\u201d\u2018\u2019\u300c\u300d\u300e\u300f]|[\u201c\u201d\u2018\u2019\u300c\u300d\u300e\u300f]\*\*',txt): errs.append('bold glued to chinese quote')
    for ln in txt.splitlines():
        hm=re.match(r'^#{2,3}\s+(.*)$',ln)
        if hm and len(hm.group(1).strip())>36: errs.append('heading glued with body text')
    if lines and lines[0].startswith('## ') and lines[0][3:].strip()==str(m.get('title') or '').strip(): errs.append('DUPLICATE_MODULE_TITLE')
    for ln in txt.splitlines():
        if ln.strip().startswith('|') and re.search(r'\u52ff[\u5411\u9006\u4ece\u653b\u98df\u904f\u8feb]|\u5b70[\u6709\u5f97\u80fd\u884c\u5f3a\u7ec3\u660e]|\u65e0\u906d\u6b63\u6b63|\u5f52\u5e08\u52ff',ln): errs.append('classical text in table cell'); break
    _block=[]
    def _check_block(blk):
        rows=[ln for ln in blk if not re.fullmatch(r'[|\s:\-]+',ln)]
        if not rows: return False
        h=rows[0].count('|')
        return any(ln.count('|')!=h for ln in rows[1:])
    _bad=False
    for ln in txt.splitlines():
        if ln.strip().startswith('|'): _block.append(ln.strip())
        elif _block:
            if _check_block(_block): _bad=True; break
            _block=[]
    if not _bad and _block and _check_block(_block): _bad=True
    if _bad: errs.append('MALFORMED_TABLE_COLUMNS')
    if re.search(r'(?m)^#{3} [^\n]+\n+#{2,3} ',txt): errs.append('CONSECUTIVE_EMPTY_HEADINGS')
    # batch3 #5: coverage warnings (warn-first; severe anchor disorder hard-blocks)
    _cov_warnings=[]; _cov_severe=False
    try:
        _segs2=SRC_RE.split(txt); _body_by={}
        for _i in range(1,len(_segs2),2):
            _han=len(re.findall(r'[\u4e00-\u9fff]',_segs2[_i-1]))
            for _sid in [x.strip() for x in _segs2[_i].split(',') if x.strip()]:
                _body_by[_sid]=_body_by.get(_sid,0)+_han
        _draft_body=re.sub(r'(?m)^#{1,6} .*$','',SRC_RE.sub('',txt))
        _cov_warnings,_cov_severe=_cov_warn(cited,_body_by,{sid:str((cmap.get(sid) or {}).get('text') or '') for sid in cited},{sid:i for i,sid in enumerate(m.get('source_ids') or [])},src_all_text='\n'.join(str((cmap.get(sid) or {}).get('text') or '') for sid in (m.get('source_ids') or [])),draft_body=_draft_body)
    except Exception as _ce:
        return bad(['gate_unavailable: coverage check failed, import aborted: '+str(_ce)[:160]],'503 Service Unavailable')
    if _cov_severe: errs.append('anchor_order_severe: anchors severely out of source order (>=3 inversions and >=25% of pairs); fix anchor placement')
    for _w in _cov_warnings: warns.append('coverage_warn: '+str(_w.get('detail') or _w.get('type')))
    if re.search(r'([\u4e00-\u9fff]{2})\1',txt): warns.append('possible repeated word stutter')
    if _kind=='dehydrate':
        if _dehydrate_check is None: return bad(['gate_unavailable: dehydrate checker missing, import aborted'],'503 Service Unavailable')
        _src_text='\n'.join(str((cmap.get(sid) or {}).get('text') or '') for sid in (m.get('source_ids') or []))
        _chk=_dehydrate_check(txt,source_text=_src_text,source_chars=_src_chars or None,anchors=m.get('hard_anchors') or [])
        errs.extend('dehydrate_gate: '+e for e in _chk['errors'])
        warns.extend('dehydrate_gate: '+w for w in _chk['warnings'] if 'long_paragraph' not in w)
    if errs: return bad(errs)
    for sid in cited:
        _t=str((cmap.get(sid) or {}).get('text') or '').strip()
        if len(_t.split())<=8 and not re.search(r'[.!?;]',_t): warns.append('src fold heading-only chunk: '+sid)
    import html as _html
    _toc_map={str(t.get('id')):str(t.get('label')) for t in man.get('original_toc') or []}
    def _fold(mm):
        ids=[x.strip() for x in mm.group(1).split(',') if x.strip()]
        chs=[]
        for sid in ids:
            ch=_toc_map.get(str((cmap.get(sid) or {}).get('chapter','')),str((cmap.get(sid) or {}).get('chapter','')))
            if ch and ch not in chs: chs.append(ch)
        _texts=[str((cmap.get(sid) or {}).get('text','')) for sid in ids]
        if not any(_t.strip() for _t in _texts): return ''  # src fold skipped: empty chunk, no empty anchor
        body=''.join('<p>'+_html.escape(_t)+'</p>' for _t in _texts if _t.strip())
        return '<details class="srcfold"><summary>原文 · '+_html.escape('、'.join(chs))+'</summary>'+body+'</details>'
    out=SRC_RE.sub(_fold,txt)
    plain=SRC_RE.sub('',txt)
    m['distilled_chars']=_ccount(re.sub(r'[#>*`\-\s]','',plain))
    m['source_equiv_chars']=round(sum(len(str((cmap.get(sid) or {}).get('text') or '').split()) for sid in (m.get('source_ids') or []))*1.7) if (man.get('book') or {}).get('lang_profile')=='en_treatise' else sum(len(str((cmap.get(sid) or {}).get('text') or '')) for sid in (m.get('source_ids') or []))
    m['cited_ids']=cited
    f=m.get('file','')
    if not re.fullmatch(r'[A-Za-z0-9._-]+',f or ''): return bad(['bad module file'])
    _arch=_archive_module(vd, m, mf)
    if _arch: m['previous_archive']=_arch
    if data.get('model'): m['model']=str(data.get('model'))[:80]
    if context_ids: m['context_ids']=context_ids
    if isinstance(models_raw,dict) and models_raw.get('dehydrate') and not models_raw.get('distill'):
        models_raw=dict(models_raw); models_raw['distill']=models_raw['dehydrate']
    if isinstance(models_raw,dict):
        m['models']={k:str(models_raw[k])[:80] for k in ('distill','audit','fix') if models_raw.get(k)}
        if m['models'].get('distill'): m['model']=m['models']['distill']
    _resolved=_resolve_queue_model(str(data.get('task_id') or data.get('gtask_task_id') or ''))
    if _resolved and str(m.get('model') or '') in ('','agent'):
        m['model']=_resolved
        if isinstance(m.get('models'),dict) and str(m['models'].get('distill') or '') in ('','agent'):
            m['models']['distill']=_resolved
    _proof=dict(_proof); _proof['content_sha256']=_frozen_hash; _proof['consumed_at']=_now_cst()
    if _legacy_unbound: _proof['legacy_unbound']=True; warns.append('legacy_unbound_credential: pass feedback carried no sha256; accepted for compatibility, recorded')
    m['review']=_proof
    if _style_reasons and _override_reason:
        m['style_override']={'reasons':_style_reasons,'reason':_override_reason[:300],'by':str(data.get('style_override_by') or _proof.get('reviewer') or _proof.get('task_id') or '')[:80],'time':_now_cst(),'content_sha256':_frozen_hash}
        warns.append('style_override_used: '+','.join(_style_reasons))
    if _cov_warnings: m['coverage_warnings']=_cov_warnings
    else: m.pop('coverage_warnings',None)
    m['status']='done'
    man['book']['distilled_chars']=sum(int(x.get('distilled_chars') or 0) for x in mods if x.get('status')=='done')
    _atomic_write(vd/f, out)
    _atomic_write(mf, json.dumps(man,ensure_ascii=False,indent=2))
    try:
        _append_jsonl(data_dir()/'review-consumed.jsonl', {'task_id':_proof.get('task_id'),'book':book,'version':ver,'module':mid,'content_sha256':_frozen_hash,'hash_bound':bool(_proof.get('hash_bound')),'overwrite':bool(_arch),'time':_now_cst()})
        if _style_reasons and _override_reason:
            _append_jsonl(data_dir()/'style-override-log.jsonl', {'book':book,'version':ver,'module':mid,'reasons':_style_reasons,'reason':_override_reason[:300],'by':m['style_override']['by'],'content_sha256':_frozen_hash,'time':_now_cst()})
    except Exception as _le:
        warns.append('credential_log_failed: '+str(_le)[:120])
    try:
        _trace={'book':book,'version':ver,'module':mid,'title':str(m.get('title') or ''),'model':str(m.get('model') or data.get('model') or ''),'task_id':(str(data.get('task_id') or data.get('gtask_task_id')) if (data.get('task_id') or data.get('gtask_task_id')) else None),'source':'distill-module','time':datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds'),'time_source':'import'}
        with open(data_dir()/'trace-log.jsonl','a',encoding='utf-8') as _tf:
            _tf.write(json.dumps(_trace,ensure_ascii=False)+'\n')
    except Exception:
        pass
    sc_chars=int(man['book'].get('source_chars') or 0); dc=int(man['book'].get('distilled_chars') or 0)
    return send(start_response,json.dumps({'ok':True,'book_id':book,'version_id':ver,'module_id':mid,'progress':_progress(man),'warnings':warns,'gate':(_gate_issues or {}),'content_sha256':_frozen_hash,'hash_bound':bool(_proof.get('hash_bound')),'cited':len(cited),'source_chars':sc_chars,'distilled_chars':dc,'ratio':(round(dc/sc_chars,3) if sc_chars else None)},ensure_ascii=False),'application/json; charset=utf-8')


import threading as _threading
_progress_lock = _threading.Lock()
def _progress_file():
    return data_dir() / 'progress.json'
def _progress_load():
    try:
        return json.loads(_progress_file().read_text(encoding='utf-8'))
    except Exception:
        return {}
def do_progress(environ, start_response):
    qs = parse_qs(environ.get('QUERY_STRING', ''))
    if environ.get('REQUEST_METHOD') == 'POST':
        try:
            n = int(environ.get('CONTENT_LENGTH') or 0)
            data = json.loads(environ['wsgi.input'].read(n).decode('utf-8'))
        except Exception:
            return send(start_response, json.dumps({'ok': False, 'error': 'bad json'}), 'application/json; charset=utf-8', '400 Bad Request')
        book = str(data.get('book_id') or '')
        ver = str(data.get('version_id') or '')
        mid = str(data.get('module_id') or '')
        if not safe_id(book) or not mid:
            return send(start_response, json.dumps({'ok': False, 'error': 'bad book/module'}), 'application/json; charset=utf-8', '400 Bad Request')
        try:
            ratio = max(0.0, min(1.0, float(data.get('offset_ratio') or 0)))
        except Exception:
            ratio = 0.0
        key = book + '@' + ver
        with _progress_lock:
            allp = _progress_load()
            allp[key] = {'book_id': book, 'version_id': ver, 'module_id': mid, 'offset_ratio': ratio, 'updated_at': int(data.get('updated_at') or 0)}
            pf = _progress_file()
            pf.parent.mkdir(parents=True, exist_ok=True)
            tmp = pf.with_suffix('.tmp')
            tmp.write_text(json.dumps(allp, ensure_ascii=False), encoding='utf-8')
            tmp.replace(pf)
        return send(start_response, json.dumps({'ok': True}), 'application/json; charset=utf-8')
    book = (qs.get('book') or [''])[0]
    ver = (qs.get('version') or [''])[0]
    if not safe_id(book):
        return not_found(start_response)
    allp = _progress_load()
    rec = allp.get(book + '@' + ver)
    if rec is None and ver:
        cands = [v for k, v in allp.items() if k.startswith(book + '@')]
        rec = max(cands, key=lambda v: v.get('updated_at') or 0) if cands else None
    return send(start_response, json.dumps({'ok': True, 'progress': rec}, ensure_ascii=False), 'application/json; charset=utf-8')

def _clean_md(txt):
    txt=re.sub(r'<details class="srcfold">.*?</details>','',txt,flags=re.S)
    txt=re.sub(r'\[\[(?:src|ctx):[^\]]*\]\]','',txt)
    txt=re.split(r'^---(?:AUDIT_LOG|CALIBRATION_LOG)---\s*$',txt,flags=re.M)[0]
    lines=[]
    for line in txt.splitlines():
        m=re.match(r'^(#{1,5})(\s+.*)$',line)
        if m: line='#'+m.group(1)+m.group(2)
        lines.append(line.rstrip())
    return re.sub(r'\n{3,}','\n\n','\n'.join(lines)).strip()

def build_md_export(book, version):
    vd=book_dir_for(book, version)
    if vd is None: raise FileNotFoundError(book)
    man=json.loads((vd/'manifest.json').read_text(encoding='utf-8'))
    b=man.get('book',{})
    vid=version or (versions_of(book)[-1]['id'] if versions_of(book) else 'v1')
    title=b.get('title') or book
    meta=[x for x in [b.get('author'),b.get('era'),(CLASS_LABELS.get(b.get('kind') or 'companion','')+'版'),b.get('version_label') or vid,('模型 '+b['model']) if b.get('model') else ''] if x]
    parts=['# '+title,'']
    if meta: parts+=['> '+' · '.join(str(x) for x in meta),'']
    for m in man.get('modules',[]):
        parts+=['## '+(m.get('title') or m.get('id') or ''),'']
        body=''
        if m.get('status')=='done' and m.get('file'):
            p=vd/m['file']
            if p.exists() and p.parent==vd: body=_clean_md(p.read_text(encoding='utf-8'))
        parts+=[body if body else '（待生成）','']
    md='\n'.join(parts).strip()+'\n'
    fname=re.sub(r'[\\/:*?"<>|]','_',title)+'-'+vid+'.md'
    return md, fname


# --- book intro v2 (analytical guide, audit/intro decoupled) ---
INTRO_AUDIT_KEYS=['positioning','thesis','author_context','style_layout','strengths_weaknesses','reading_threshold']
INTRO_AUDIT_LABELS={
 'nonfiction':{'positioning':'定位','thesis':'命题与结论','author_context':'作者处境','style_layout':'体裁与推进','strengths_weaknesses':'洞察与警示','reading_threshold':'门槛与对照'},
 'fiction':{'positioning':'定位','thesis':'叙事视角与冲突母题','author_context':'作者处境','style_layout':'风格与叙事布局','strengths_weaknesses':'人物塑造与审美长短板','reading_threshold':'门槛与对照'}}
INTRO_BANNED=['伟大的著作','发人深省','不朽经典','必读经典','震撼人心','引人入胜','不可错过','大师之作','经典之作','开山之作']
INTRO_META_WORDS=['一句话定位','核心问题','中心论断','实践身份','成书语境','写作语境','论证骨架','论证布局','锋利处','薄弱处','历史材料局限','逻辑硬伤','作者坐标','风格体感','阅读门槛']
INTRO_VAGUE_CONTRASTS=['后世研究','相关研究','同类著作','同类书','后续研究','有关研究']
# cross-book template mould phrases: banned in intro body (2026-12-10)
INTRO_TEMPLATE_PHRASES=['反直觉难题','最硬工具','他给出的答案是','读起来不费力']
INTRO_TEMPLATE_PATTERNS=[r'照搬[^。；]{0,14}(?:会误事|容易)',r'读起来不费力[^。]{0,6}费力的是']
INTRO_SPEC_TEXT='书籍简介规格 v2：分析型导读（验收与展示解耦，双字段同出）\n定位：不是商业营销简介。合格标准：读完能在两三分钟内决定值不值得读、用什么姿态读、提防作者在哪个环节带偏。总长300-600字（服务端校验280-750字）。\n核心原则：六个分析维度只用于约束信息覆盖与质检，绝不暴露为阅读结构。一次输出两个字段：audit 按六维拆解、仅校验留底、前端不渲染；intro 是完全消化上述信息后的3段自然文本，前端只渲染 intro 与 meta 标签行。\nintro 三段分工（每段完整主语、连贯陈述，不得依赖标题补主语）：\n第1段 定位+命题+作者语境：书是什么、解决什么具体问题、作者的关键结论或机制，自然带出作者身份与当时的论敌。\n第2段 体裁+读感+推进逻辑：文本形态（体系专著/论战小册子/田野实录/论文拼盘等）、论证如何展开、读起来哪里吃力；不罗列章节目录。\n第3段 洞察+警示：这本书提供的分析工具或戳破的幻觉是什么，同时阅读时要防哪几处材料或逻辑漏洞（材料口径问题与推演问题分开写清，但用自然语言，不贴标签）。\n元词禁表（intro 正文禁止出现，命中即422）：一句话定位、核心问题、中心论断、实践身份、成书语境、写作语境、论证骨架、论证布局、锋利处、薄弱处、历史材料局限、逻辑硬伤、作者坐标、风格体感、阅读门槛。框架术语只能留在 audit，不得渗入正文写成答题腔。\naudit 六维（键齐全，值可空；positioning 与 thesis 必须非空）：\npositioning 主题+领域+文本形态；thesis 核心命题与关键结论/机制；author_context 影响本书立场的真实处境（下场做过事还是书斋推演、生计依附于谁、成书危机与论敌——只写对解释本书有用的，财富只是位置与利害的代理变量）；style_layout 体裁、修辞防卫与推进逻辑；strengths_weaknesses 独创工具 vs 材料局限与逻辑立场问题；reading_threshold 前置知识与对照坐标。\n子项留空原则：验收按上位目标查——作者维度查是否交代了影响立场的真实处境，不机械检查是否提及财富。某维度对当前书解释力弱时允许省略，禁止为填格编造弱因果，不得把制度或职业背书硬凑成个人财富解释。不确定的信息宁可留空，不虚构。\nmeta 剥离正文：meta{threshold, contrasts[]}，前端渲染为正文底部一行浅色标签。threshold 写前置知识；contrasts 必须具体书名或流派，禁止后世研究、同类著作等空泛占位，无把握宁可空数组。\n空词黑名单（正文禁止）：伟大的著作、发人深省、不朽经典、必读经典、震撼人心、引人入胜、不可错过、大师之作、经典之作、开山之作。\n小说/纯文学变体（kind=fiction）：audit 键复用，thesis 记叙事视角与核心冲突母题，strengths_weaknesses 记人物塑造机制与审美长短板，author_context 记阶层体验与情感执念；intro 同样揉成3段自然文本、同样禁用元词，meta 同样剥离。\n批量流程：GET api/intro-list 找缺口 -> GET api/intro-spec?book=<id> 拉规格与该书一级目录(toc字段) -> 逐本双字段生成 -> 独立审校（命题是否真实、作者处境是否虚构或牵强归因、正文有无元词与答题腔、对照是否具体）-> POST api/intro 导入（先审校后导入，无审校凭证422）。\n目录挂载(生成输入必备)：生成前必须取 GET api/intro-spec?book=<id> 返回的 toc(一级章标题，源自原文 chunk 章标题；提取不到章标题时 toc_source=module_headings 给模块标题抽样，toc_missing=true 表示无目录证据)。第2段的体量与推进顺序只能依据 toc 陈述，禁止凭书名与名声脑补章节结构；toc_missing 时不得断言全书布局与篇幅形态，只能写可核实的体裁与读感。\n模板句式禁列(正文命中即422)：反直觉难题、最硬工具、他给出的答案是、读起来不费力费力的是、照搬…会误事/容易…。跨篇不得复用同一句式模具。\n提交格式：POST api/intro JSON {book_id, kind:nonfiction|fiction, model:真实模型名(禁agent), reviewer, audit:{positioning,thesis,author_context,style_layout,strengths_weaknesses,reading_threshold}, intro:[段1,段2,段3], meta:{threshold,contrasts:[]}, review:{verdict:pass,reviewer,note}}。旧版 sections 格式已废止，投稿会被拒绝并提示新格式。相对路径 api/... 须保留页面所在前缀，不要拼成根路径 /api/...。\n\n可复用生成 Prompt 模板（生成任何一本书时套用，替换占位符）：\n你为《{书名}》（作者：{作者}，出版年：{出版年}，类型：{nonfiction或fiction}，领域：{领域}）写一份分析型导读。一级目录：{toc}(无目录时填缺失，此时禁止断言全书布局与篇幅，结构陈述只能依据目录)。只输出一个 JSON 对象，不要解释：{audit:{positioning,thesis,author_context,style_layout,strengths_weaknesses,reading_threshold}, intro:[段1,段2,段3], meta:{threshold,contrasts:[]}}。audit 六维只作覆盖校验与留底，键齐全、值可空（positioning 与 thesis 必填）；intro 是消化 audit 后的 3 段自然文本，总长 300-600 字；meta 的门槛与对照剥离正文，对照只写具体书名或流派，无把握留空数组。\n写法要求：段1 首句完整主语，年份+书名+定位一气呵成，再用一个具体现象切入，点名作者当时反驳的论敌或主流共识，自然带出作者的真实制度或职业处境——写清他靠什么位置与背书能说这番话，不硬凑财富因果；段2 写清文本形态与阅读阻力，推进逻辑用动词链陈述（先排除什么、再搭建什么、最终落脚何处），不罗列目录；段3 先说这本书的工具或戳破的幻觉，再写具体警示——材料问题与逻辑风险都要落到可指认的具体毛病，不写空泛套话。\n生成前自检清单（逐项过，不过先改再输出）：1 intro 正文元词零命中（禁词表见上）；2 每段主语完整、首句不依赖标题；3 子项无解释力则留空，不编因果、不虚构作者生计与依附；4 对照具体到书名或流派，无把握留空；5 intro 总字数 300-600；6 空词禁用（伟大的著作、发人深省等）；7 警示落到具体材料问题与具体逻辑风险，无空泛占位；8 结构与体量陈述与一级目录一致，模板句式禁列零命中。\n'

def _intro_toc(book):
    """Level-1 chapter headings for intro generation input.
    Source: chapter headings at source-chunk starts; fallback: module
    heading sample. toc_missing=True means no structural evidence."""
    out={'toc':[],'toc_source':'missing','toc_missing':True}
    if not book or not safe_id(book):
        return out
    d=books_root()/book
    try:
        vs=json.loads((d/'versions.json').read_text(encoding='utf-8')).get('versions') or []
    except Exception:
        vs=[]
    if not vs:
        return out
    vdir=d/'versions'/vs[-1]
    seen={}
    try:
        chunks=json.loads((vdir/'source_chunks.json').read_text(encoding='utf-8')).get('chunks') or []
    except Exception:
        chunks=[]
    for c in chunks:
        t=str((c or {}).get('text') or '').strip()
        m=re.match(r'(CHAPTER\s+(\d+)\.\s*[A-Z][A-Z ,\-]{3,70})', t)
        if m:
            seen.setdefault(int(m.group(2)), re.sub(r'\s+',' ',m.group(1)).strip())
            continue
        m=re.match(r'(第(\d+)章\s*[^\s，。；：]{2,20})\s*$', t)
        if m:
            seen.setdefault(int(m.group(2)), m.group(1).strip())
    if len(seen)>=3:
        out={'toc':[seen[k] for k in sorted(seen)],'toc_source':'source_chunks','toc_missing':False}
        return out
    heads=[]
    try:
        man=json.loads((vdir/'manifest.json').read_text(encoding='utf-8'))
        for mod in man.get('modules') or []:
            f=vdir/str(mod.get('file') or '')
            if not f.is_file():
                continue
            for line in f.read_text(encoding='utf-8',errors='ignore').splitlines()[:3]:
                if line.startswith('## '):
                    heads.append(line[3:].strip())
                    break
    except Exception:
        heads=[]
    if heads:
        step=max(1,len(heads)//24)
        sample=heads[::step][:24]
        if heads[-1] not in sample:
            sample.append(heads[-1])
        out={'toc':sample,'toc_source':'module_headings','toc_missing':False}
    return out

def intro_spec():
    return {'schema_version':2,'kind_values':['nonfiction','fiction'],'audit_keys':INTRO_AUDIT_KEYS,'audit_labels':INTRO_AUDIT_LABELS,'audit_note':'audit only for coverage check and record, never rendered; values may be empty except positioning and thesis','intro_paragraphs':3,'intro_paragraph_roles':['定位+命题+作者语境','体裁+读感+推进逻辑','洞察+警示'],'meta':{'threshold':'string, may be empty','contrasts':'list of specific book titles or schools, may be empty, vague placeholders rejected'},'total_chars':{'target':'300-600','validate':'280-750'},'banned_phrases':INTRO_BANNED,'template_phrases_banned':INTRO_TEMPLATE_PHRASES,'toc_endpoint':'GET api/intro-spec?book=<id> returns toc/toc_source/toc_missing; structure and volume claims must follow toc; toc_missing forbids layout/volume assertions','meta_words_banned_in_intro':INTRO_META_WORDS,'spec_and_prompt':INTRO_SPEC_TEXT,'endpoints':{'list':'GET api/intro-list','get':'GET api/intro?book=<id>','post':'POST api/intro','spec':'GET api/intro-spec'},'workflow':['GET api/intro-list 找缺口','GET api/intro-spec 拉规格与prompt','逐本双字段生成 audit+intro+meta','独立审校:命题真实性/作者处境是否虚构或牵强/正文元词与答题腔/对照是否具体','POST api/intro 带 review{verdict:pass,reviewer,note} 导入']}
def _intro_path(book):
    return books_root()/book/'intro.json'
def _load_intro(book):
    p=_intro_path(book)
    if not p.exists(): return None
    try: return json.loads(p.read_text(encoding='utf-8'))
    except Exception: return None
def do_intro_list(environ,start_response):
    out=[]
    for b in index_json().get('books',[]):
        intro=_load_intro(b['id'])
        out.append({'book_id':b['id'],'title':b.get('title',''),'author':b.get('author',''),'has_intro':bool(intro),'kind':(intro or {}).get('kind'),'model':(intro or {}).get('model'),'updated_at':(intro or {}).get('updated_at'),'schema_version':(intro or {}).get('schema_version')})
    return send(start_response,json.dumps({'books':out,'total':len(out),'with_intro':sum(1 for x in out if x['has_intro'])},ensure_ascii=False),'application/json; charset=utf-8')
def do_intro_get(environ,start_response,book):
    if not safe_id(book): return not_found(start_response)
    intro=_load_intro(book)
    if not intro: return send(start_response,json.dumps({'error':'intro_not_found','book_id':book},ensure_ascii=False),'application/json; charset=utf-8','404 Not Found')
    return send(start_response,json.dumps(intro,ensure_ascii=False),'application/json; charset=utf-8')
def do_intro_post(environ,start_response):
    def bad(errs,status='422 Unprocessable Entity'):
        return send(start_response,json.dumps({'errors':errs},ensure_ascii=False),'application/json; charset=utf-8',status)
    try: data=_read_json(environ)
    except Exception: return bad(['invalid json'],'400 Bad Request')
    book=data.get('book_id') or ''
    if not safe_id(book) or not (books_root()/book).is_dir(): return bad(['book_id not found'],'404 Not Found')
    review=data.get('review') or {}
    if review.get('verdict')!='pass' or not str(review.get('reviewer') or '').strip() or not str(review.get('note') or '').strip():
        return bad(['review_required: review{verdict:pass,reviewer,note} required'])
    if 'sections' in data and 'intro' not in data:
        return bad(['old schema v1 sections rejected: submit schema v2 {audit:{...}, intro:[p1,p2,p3], meta:{threshold,contrasts}}; see api/intro-spec'])
    kind=data.get('kind') or 'nonfiction'
    if kind not in INTRO_AUDIT_LABELS: return bad(['kind must be nonfiction or fiction'])
    model=str(data.get('model') or '').strip()
    if not model or model.lower()=='agent': return bad(['model must be real model name, not agent'])
    errs=[]
    raw_intro=data.get('intro')
    if isinstance(raw_intro,str):
        paras=[p.strip() for p in re.split(r'\n\s*\n',raw_intro) if p.strip()]
    elif isinstance(raw_intro,list):
        paras=[str(p).strip() for p in raw_intro]
    else:
        paras=[]
    if len(paras)!=3 or any(not p for p in paras): errs.append('intro must be exactly 3 non-empty paragraphs')
    total=sum(len(p) for p in paras)
    if paras and not (280<=total<=750): errs.append('total chars %d outside 280-750'%total)
    joined=''.join(paras)
    hits=[w for w in INTRO_META_WORDS if w in joined]
    if hits: errs.append('meta words banned in intro: '+','.join(hits))
    for w in INTRO_BANNED:
        if w in joined: errs.append('banned phrase: '+w)
    for w in INTRO_TEMPLATE_PHRASES:
        if w in joined: errs.append('template phrase banned in intro: '+w)
    for _pat in INTRO_TEMPLATE_PATTERNS:
        _m=re.search(_pat,joined)
        if _m: errs.append('template phrase banned in intro: '+_m.group(0))
    audit=data.get('audit')
    clean_audit={}
    if not isinstance(audit,dict):
        errs.append('audit object required')
    else:
        for k in audit:
            if k not in INTRO_AUDIT_KEYS: errs.append('unknown audit key '+str(k))
        for k in INTRO_AUDIT_KEYS:
            if k not in audit: errs.append('missing audit key '+k)
            v=audit.get(k)
            clean_audit[k]=str(v).strip() if v is not None else ''
        for k in ('positioning','thesis'):
            if not clean_audit.get(k): errs.append('audit.'+k+' must be non-empty')
    meta=data.get('meta')
    clean_meta={'threshold':'','contrasts':[]}
    if meta is None:
        meta={}
    if not isinstance(meta,dict):
        errs.append('meta must be object {threshold,contrasts}')
    else:
        clean_meta['threshold']=str(meta.get('threshold') or '').strip()
        contrasts=meta.get('contrasts') or []
        if not isinstance(contrasts,list) or any(not str(c).strip() for c in contrasts):
            errs.append('meta.contrasts must be list of non-empty strings')
        else:
            clean_meta['contrasts']=[str(c).strip() for c in contrasts]
            for c in clean_meta['contrasts']:
                for w in INTRO_VAGUE_CONTRASTS:
                    if w in c: errs.append('vague contrast placeholder: '+c)
    # batch4 light audit/intro consistency: warn-only, never reject.
    _cons_warn=[]
    if not errs:
        _joined=''.join(paras)
        for _k in ('positioning','thesis','strengths_weaknesses'):
            _av=clean_audit.get(_k) or ''
            _grams={_av[i:i+2] for i in range(len(_av)-1) if '\u4e00'<=_av[i]<='\u9fff'}
            if _av and _grams and not any(g in _joined for g in _grams):
                _cons_warn.append('audit.'+_k+' shares no wording with intro (check consistency)')
    if errs: return bad(errs)
    intro={'schema_version':2,'consistency_warnings':_cons_warn,'book_id':book,'kind':kind,'model':model,'reviewer':str(data.get('reviewer') or review.get('reviewer')).strip(),'updated_at':datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds'),'total_chars':total,'audit':clean_audit,'intro':paras,'meta':clean_meta,'review':{'verdict':'pass','reviewer':review.get('reviewer'),'note':review.get('note')}}
    p=_intro_path(book); tmp=p.with_suffix('.json.tmp')
    try:
        tmp.write_text(json.dumps(intro,ensure_ascii=False,indent=2),encoding='utf-8')
        import pwd; u=pwd.getpwnam('apphub'); os.chown(tmp,u.pw_uid,u.pw_gid)
        os.replace(tmp,p)
    except Exception as _ie:
        try: tmp.unlink()
        except Exception: pass
        return bad(['intro_write_failed: '+str(_ie)[:160]],'503 Service Unavailable')
    return send(start_response,json.dumps({'ok':True,'book_id':book,'total_chars':total,'schema_version':2,'consistency_warnings':_cons_warn},ensure_ascii=False),'application/json; charset=utf-8')

def app(environ,start_response):
    path=unquote(environ.get('PATH_INFO','/') or '/')
    qs=parse_qs(environ.get('QUERY_STRING',''))
    if path in ('','/','/reader.html'):
        if (qs.get('book') or [''])[0]:
            return send_cached(environ,start_response,(BASE/'reader.html').read_text(encoding='utf-8'))
        return send_cached(environ,start_response,(BASE/'home.html').read_text(encoding='utf-8'))
    if path=='/vendor/marked.min.js':
        return send_cached(environ,start_response,(BASE/'vendor/marked.min.js').read_bytes(),'application/javascript; charset=utf-8',cache='public, max-age=2592000, immutable')
    if path=='/vendor/alpine.min.js':
        return send_cached(environ,start_response,(BASE/'vendor/alpine.min.js').read_bytes(),'application/javascript; charset=utf-8',cache='public, max-age=2592000, immutable')
    if path=='/vendor/pico.classless.min.css':
        return send_cached(environ,start_response,(BASE/'vendor/pico.classless.min.css').read_bytes(),'text/css; charset=utf-8',cache='public, max-age=2592000, immutable')
    if path in ('/books/index.json','/api/books'):
        return send_cached(environ,start_response,json.dumps(index_json(),ensure_ascii=False),'application/json; charset=utf-8')
    if path=='/api/progress':
        return do_progress(environ,start_response)
    if path=='/api/export-md':
        book=(qs.get('book') or [''])[0]
        ver=(qs.get('version') or [None])[0]
        if not safe_id(book) or (ver and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*',ver)): return not_found(start_response)
        try:
            md,fname=build_md_export(book,ver)
        except Exception:
            return not_found(start_response)
        disp='attachment; filename="'+book+'.md"; filename*=UTF-8\'\''+quote(fname)
        return send(start_response,md,'text/markdown; charset=utf-8',extra=[('Content-Disposition',disp)])
    if path=='/api/export':
        book=(qs.get('book') or [''])[0]
        if not safe_id(book): return not_found(start_response)
        try:
            html=build_export(BASE/'reader.html',BASE/'vendor/marked.min.js',books_root(),book,(qs.get('version') or [None])[0])
        except Exception:
            return not_found(start_response)
        return send(start_response,html,'text/html; charset=utf-8',extra=[('Content-Disposition','attachment; filename="'+book+'.html"')])
    if path=='/import':
        return send(start_response,(BASE/'import.html').read_text(encoding='utf-8'))
    if path=='/import-v1':
        return send(start_response,(BASE/'import-v1.html').read_text(encoding='utf-8'))
    if path=='/distill':
        return send(start_response,(BASE/'distill.html').read_text(encoding='utf-8'))
    if path=='/dehydrate':
        return send(start_response,(BASE/'dehydrate.html').read_text(encoding='utf-8'))
    if path=='/distill-general':
        return send(start_response,(BASE/'distill-general.html').read_text(encoding='utf-8'))
    if path=='/intro':
        return send(start_response,(BASE/'intro.html').read_text(encoding='utf-8'))
    if path=='/api/intro-spec':
        _spec=intro_spec(); _bk=(qs.get('book') or [''])[0]
        if _bk:
            _spec['book_id']=_bk; _spec.update(_intro_toc(_bk))
        return send(start_response,json.dumps(_spec,ensure_ascii=False),'application/json; charset=utf-8')
    if path=='/api/intro-list':
        return do_intro_list(environ,start_response)
    if path=='/api/intro' and environ.get('REQUEST_METHOD')=='POST':
        return do_intro_post(environ,start_response)
    if path=='/api/intro':
        return do_intro_get(environ,start_response,(qs.get('book') or [''])[0])
    if path=='/api/dehydrate-spec':
        return send(start_response,json.dumps(dehydrate_spec(),ensure_ascii=False),'application/json; charset=utf-8')
    if path=='/api/classification':
        return send(start_response,json.dumps(load_classification(),ensure_ascii=False),'application/json; charset=utf-8')
    if path=='/api/distill-spec':
        return send(start_response,json.dumps(distill_spec(),ensure_ascii=False),'application/json; charset=utf-8')
    if path=='/api/distill-start' and environ.get('REQUEST_METHOD')=='POST':
        return do_distill_start(environ,start_response)
    if path=='/api/distill-module' and environ.get('REQUEST_METHOD')=='POST':
        return do_distill_module(environ,start_response)
    if path=='/api/import-spec':
        return send(start_response,json.dumps(import_spec(),ensure_ascii=False),'application/json; charset=utf-8')
    if path=='/api/import-audit': return do_import_audit(environ,start_response)
    if path=='/api/import-start' and environ.get('REQUEST_METHOD')=='POST':
        return do_import_start(environ,start_response)
    if path=='/api/import-module' and environ.get('REQUEST_METHOD')=='POST':
        return do_import_module(environ,start_response)
    if path=='/api/import' and environ.get('REQUEST_METHOD')=='POST':
        return do_import(environ,start_response)
    pm=re.fullmatch(r'/prompts/([A-Za-z0-9._-]+\.md)',path)
    if pm:
        pp=BASE/'prompts'/pm.group(1)
        if pp.exists(): return send(start_response,pp.read_text(encoding='utf-8'),'text/markdown; charset=utf-8')
        return not_found(start_response)
    vm=re.fullmatch(r'/books/([a-z0-9][a-z0-9-]*)/versions\.json',path)
    if vm:
        return send_cached(environ,start_response,json.dumps({'versions':versions_of(vm.group(1))},ensure_ascii=False),'application/json; charset=utf-8')
    m=re.fullmatch(r'/books/([a-z0-9][a-z0-9-]*)/([A-Za-z0-9._-]+)',path)
    if m:
        book,file=m.groups()
        if file not in ('manifest.json',) and not file.endswith('.md'): return not_found(start_response)
        bd=book_dir_for(book,(qs.get('version') or [None])[0])
        if bd is None: return not_found(start_response)
        p=bd/file
        if not p.exists() or not p.is_file(): return not_found(start_response)
        ctype='application/json; charset=utf-8' if file.endswith('.json') else 'text/markdown; charset=utf-8'
        return send_cached(environ,start_response,p.read_bytes(),ctype)
    return not_found(start_response)
