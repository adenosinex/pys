#!/usr/bin/env python3
import argparse, json, os, urllib.request
from pathlib import Path

def save_manifest(path, manifest):
    tmp=path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    tmp.replace(path)

def relay_token():
    p=Path('/srv/apirelay/data/credentials.json')
    if p.exists(): return json.loads(p.read_text(encoding='utf-8')).get('relay_token') or ''
    return os.environ.get('APIRelay_TOKEN','')

def call_flash(prompt, model):
    payload=json.dumps({'model':model,'messages':[{'role':'user','content':prompt}],'temperature':0.35}).encode()
    req=urllib.request.Request('http://127.0.0.1:19501/v1/chat/completions',data=payload,headers={'Content-Type':'application/json','Authorization':'Bearer '+relay_token()})
    with urllib.request.urlopen(req,timeout=180) as r: data=json.load(r)
    return data['choices'][0]['message']['content'].strip()

def valid(m,text):
    if any(line.startswith('# ') for line in text.splitlines()): return False
    if m['part']=='companion' and '原书靶点' not in text: return False
    if m['part']=='extension' and not text.startswith('> **缺口证明**'): return False
    return len(text)>=700

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--book',required=True)
    ap.add_argument('--books-dir',required=True)
    ap.add_argument('--prompts-dir',default=str(Path(__file__).resolve().parents[1]/'prompts'))
    ap.add_argument('--model',default='vertex/gemini-3.8-flash')
    ap.add_argument('--force',action='store_true')
    a=ap.parse_args()
    bookdir=Path(a.books_dir)/a.book
    mpath=bookdir/'manifest.json'
    manifest=json.loads(mpath.read_text(encoding='utf-8'))
    prompts={p.name:p.read_text(encoding='utf-8') for p in Path(a.prompts_dir).glob('*.md')}
    summary=json.dumps({'book':manifest['book'],'probe':manifest['probe'],'original_toc':manifest['original_toc'],'modules':[{k:m[k] for k in ('id','part','title','level','anchors','gap_type')} for m in manifest['modules']]},ensure_ascii=False)
    for m in manifest['modules']:
        if m.get('status')=='done' and not a.force: continue
        m['status']='generating'; save_manifest(mpath,manifest)
        base=prompts['03_extension.md'] if m['part']=='extension' else prompts['02_companion.md']
        prompt=base.replace('{{BOOK_TITLE}}',manifest['book']['title']).replace('{{BOOK_AUTHOR}}',manifest['book']['author']).replace('{{MANIFEST_SUMMARY_JSON}}',summary).replace('{{TARGET_MODULE_JSON}}',json.dumps(m,ensure_ascii=False)).replace('{{PDF_EXCERPT}}','')
        prompt += '\n\n本次生成要求：输出完整模块正文，约1200-1800字；只输出 Markdown 正文。'
        text=call_flash(prompt,a.model)
        if not valid(m,text): text=call_flash(prompt+'\n\n上一版不合格：必须无一级标题；companion 每节含原书靶点，extension 必须以缺口证明开头；篇幅至少900字。重写。',a.model)
        if not valid(m,text): raise RuntimeError('invalid '+m['id'])
        out=bookdir/m['file']; tmp=out.with_suffix('.md.tmp'); tmp.write_text(text+'\n',encoding='utf-8'); tmp.replace(out)
        m['status']='done'; m['source_state']=m.get('source_state') or manifest['book'].get('source_mode','no_text'); save_manifest(mpath,manifest)
        print(m['id'],len(text),flush=True)

if __name__=='__main__': main()
