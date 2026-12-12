#!/usr/bin/env python3
import argparse, json
from pathlib import Path

def _esc_script(s):
    return s.replace('</script>', '<\\/script>')

def build_export(reader_path, vendor_path, books_root, book_id, version=None):
    reader_path=Path(reader_path); vendor_path=Path(vendor_path); books_root=Path(books_root)
    book_dir=books_root/book_id
    # batch4: manifest/modules live under versions/<ver>/ (export was 404)
    ver_dir=book_dir
    if not (book_dir/'manifest.json').exists():
        cand=None
        if version and (book_dir/'versions'/version/'manifest.json').exists():
            cand=book_dir/'versions'/version
        else:
            vj=book_dir/'versions.json'
            if vj.exists():
                try:
                    vs=json.loads(vj.read_text(encoding='utf-8'))
                    vid=(vs[-1].get('id') if isinstance(vs,list) and vs else None)
                    if vid and (book_dir/'versions'/vid/'manifest.json').exists():
                        cand=book_dir/'versions'/vid
                except Exception: pass
            if cand is None:
                subs=sorted((book_dir/'versions').glob('*/manifest.json')) if (book_dir/'versions').exists() else []
                if subs: cand=subs[-1].parent
        if cand is None: raise FileNotFoundError('manifest not found for '+book_id)
        ver_dir=cand
    manifest=json.loads((ver_dir/'manifest.json').read_text(encoding='utf-8'))
    contents={}
    for m in manifest.get('modules',[]):
        if m.get('status')=='done':
            p=ver_dir/m['file']
            if p.exists(): contents[m['id']]=p.read_text(encoding='utf-8')
    html=reader_path.read_text(encoding='utf-8')
    vendor=vendor_path.read_text(encoding='utf-8')
    start='<!-- __VENDOR_INJECT_START__ -->'; end='<!-- __VENDOR_INJECT_END__ -->'
    i=html.index(start); j=html.index(end)+len(end)
    alpine=(vendor_path.parent/'alpine.min.js').read_text(encoding='utf-8')
    html=html[:i]+'<script>\n'+_esc_script(vendor)+'\n</script><script>\n'+_esc_script(alpine)+'\n</script>'+html[j:]
    pico=(vendor_path.parent/'pico.classless.min.css').read_text(encoding='utf-8')
    cs='<!-- __CSS_INJECT_START__ -->'; ce='<!-- __CSS_INJECT_END__ -->'
    ci=html.index(cs); cj=html.index(ce)+len(ce)
    html=html[:ci]+'<style>'+pico+'</style>'+html[cj:]
    intro=None
    ip=book_dir/'intro.json'
    if ip.exists():
        try: intro=json.loads(ip.read_text(encoding='utf-8'))
        except Exception: intro=None
    bundle={'manifest':manifest,'contents':contents,'intro':intro}
    payload=_esc_script(json.dumps(bundle,ensure_ascii=False,separators=(',',':')))
    html=html.replace('<!-- __BUNDLE_INJECT__ -->','<script>window.__BOOK_BUNDLE__ = '+payload+';</script>',1)
    return html

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--book',required=True)
    ap.add_argument('--books-dir',default=None,help='books data directory; defaults to <project>/books')
    ap.add_argument('--reader',default=None)
    ap.add_argument('--vendor',default=None)
    ap.add_argument('--out',default=None)
    a=ap.parse_args()
    root=Path(__file__).resolve().parents[1]
    books=Path(a.books_dir) if a.books_dir else root/'books'
    reader=Path(a.reader) if a.reader else root/'reader.html'
    vendor=Path(a.vendor) if a.vendor else root/'vendor/marked.min.js'
    out=Path(a.out) if a.out else Path(a.book+'.html')
    out.write_text(build_export(reader,vendor,books,a.book),encoding='utf-8')
    print(out)

if __name__=='__main__': main()
