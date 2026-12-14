#!/usr/bin/env python3
import argparse, json, re
from pathlib import Path
L=chr(12304); R=chr(12305)
TAGMAP={L+'史实'+R:'`[基础史实]`',L+'学界共识'+R:'`[学界共识]`',L+'现代共识'+R:'`[学界共识]`',L+'现代修正'+R:'`[现代修正]`',L+'争议'+R:'`[学术争议]`',L+'基础史实'+R:'`[基础史实]`'}
FIXES={'宫��市定':'宫崎市定','带��':'带有','必然结��':'必然结果','军��管理':'军政管理','��有安排':'另有安排','绅士��的':'绅士》的','负��并':'负责并','近代��美':'近代欧美','��':'','�':''}
def clean(t):
    for k,v in FIXES.items(): t=t.replace(k,v)
    for k,v in TAGMAP.items(): t=t.replace(k,v)
    t=t.replace(L+'推算'+R,'（估算）').replace(L+'估算'+R,'（估算）').replace(L+'财政史估算'+R,'（财政史估算）')
    t=re.sub(L+r'([^'+R+r']{1,12})'+R,r'（\1）',t)
    return t
def normalize_module(body, dynasty):
    out=[]
    for ln in body.split('\n'):
        if ln.startswith('# '): continue
        m=re.match(r'^##\s*([一二三四五六]、.+)$',ln)
        if m:
            title=m.group(1)
            out.append(('#### ' if re.match(r'^[一二三四]、(钱穆|错误|难懂|争议)',title) else '### ')+title)
            continue
        m=re.match(r'^([一二三四]、(钱穆的说法定位|钱穆说法定位|错误或过时之处|难懂之处的现代解释|争议未定).*)$',ln.strip())
        if m: out.append('#### '+m.group(1)); continue
        if ln.startswith('### '): out.append('##### '+ln[4:]); continue
        if ln.startswith('## '): out.append('### '+ln[3:]); continue
        out.append(ln)
    text='\n'.join(out).strip()
    return '> **原书靶点**：'+dynasty+'章（中央政府组织、地方政府、选举制度、赋税与兵役）\n\n'+clean(text)+'\n'
def main():
    ap=argparse.ArgumentParser(); ap.add_argument('src'); ap.add_argument('--out',required=True)
    a=ap.parse_args()
    s=Path(a.src).read_text(encoding='utf-8')
    parts=re.split(r'\n# (第[一二三四五]章 [^\n]+)\n',s)
    intro=re.sub(r'^# [^\n]+\n','',parts[0])
    guide=clean(intro.strip())+'\n'
    dyn={'第一章 汉代':('01-han','汉代伴读','ch1','汉代'),'第二章 唐代':('02-tang','唐代伴读','ch2','唐代'),'第三章 宋代':('03-song','宋代伴读','ch3','宋代'),'第四章 明代':('04-ming','明代伴读','ch4','明代'),'第五章 清代':('05-qing','清代伴读','ch5','清代')}
    modules={'00-guide.md':guide}
    mods=[{'id':'00-guide','title':'导读：镜像补充说明','part':'guide','level':'L2','file':'00-guide.md','anchors':['ch1','ch2','ch3','ch4','ch5'],'status':'done','source_state':'imported'}]
    for i in range(1,len(parts),2):
        head=parts[i].strip(); body=parts[i+1]
        mid,title,anch,dname=dyn[head]
        modules[mid+'.md']=normalize_module(body,dname)
        mods.append({'id':mid,'title':title,'part':'companion','level':'L2','file':mid+'.md','anchors':[anch],'status':'done','source_state':'imported'})
    manifest={'book':{'id':'qianmu-zhengzhi-deshi','title':'中国历代政治得失','author':'钱穆','pub_year':1952,'source_mode':'imported_text','probe_verified':True,'version_label':'v2 · 镜像补充导入版','model':'用户提供文本（原始生成模型未注明）','version_note':'由 Muse 按导入规格整理导入，未改写论点'},'original_toc':[{'id':'ch1','label':'第一章 汉代'},{'id':'ch2','label':'第二章 唐代'},{'id':'ch3','label':'第三章 宋代'},{'id':'ch4','label':'第四章 明代'},{'id':'ch5','label':'第五章 清代'}],'modules':mods}
    pkg={'book_id':'qianmu-zhengzhi-deshi','version_id':'v2-imported','label':'v2 · 镜像补充导入版','model':'用户提供文本（原始生成模型未注明）','manifest':manifest,'modules':modules}
    Path(a.out).write_text(json.dumps(pkg,ensure_ascii=False),encoding='utf-8')
    print('modules', {k:len(v) for k,v in modules.items()})
if __name__=='__main__': main()
