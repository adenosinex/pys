#!/usr/bin/env python3
"""全库书籍分类: 生成 data/classification.json (书目主分类 + 依据)。

分类口径 (2026-12-10):
- dehydrate 脱水: 现代技术实务/专栏型, 价值在可执行判断与选型, 章级脱水
  15%-25%。仅用户点名三本; 译介技术系统专著不归此类。
- distill 精简: 经典/译介/古籍及现代学术专著 (含现代中文学术专著,
  如《中国法律与中国社会》), 走精简规格, 不归脱水。
- companion 伴读: 现存版本为伴读 (导读+伴读+扩展) 且无精简版。
- pdf_only 仅PDF: 无任何版本/模块, 只在 pdfview 留原文。当前全库为 0。
双版书 (精简+伴读并存) 主分类记 distill, also_kinds 记 companion。
用法: DATA_DIR=/srv/apphub/data/projects/bookcompanion classify_books.py
"""
import collections, json, os
from datetime import datetime, timezone, timedelta
from pathlib import Path

DEHYDRATE = {
    "arch-from-zero": "现代技术实务/专栏型(架构专栏成书), 用户点名脱水; 现版 v1-zh 精简保留, 脱水版另建不覆盖",
    "large-website-arch": "现代技术实务型(网站架构原理与案例), 用户点名脱水; 现版 v1-zh 精简保留, 脱水版另建不覆盖",
    "system-design-interview": "现代技术实务型(系统设计面试指南), 用户点名脱水; 现版 v1-zh 精简保留, 脱水版另建不覆盖",
}
MODERN_ACADEMIC_COMPANION = {"zhishen-shinei", "xianxiang-zhongguo",
                             "zhou-xueguang-zhidu-luoji", "zuzhi-shehuixue-shijiang",
                             "xiangtu-zhongguo"}
LABELS = {"dehydrate": "脱水", "distill": "精简", "companion": "伴读", "pdf_only": "仅PDF"}
CRITERIA = {
    "dehydrate": "现代技术实务/专栏型: 铺陈与案例占比高, 价值在可执行判断/选型/流程, 章级脱水压缩比15%-25%; 仅点名三本, 译介技术系统专著(如数据密集型应用系统设计/编码/网络是怎样连接的/人月神话)仍精简",
    "distill": "经典/译介/古籍及现代学术专著: 论证与文本本身是价值, 走精简规格; 现代中文学术专著(如中国法律与中国社会/置身事内类)不归脱水",
    "companion": "现存版本为伴读(导读+伴读+扩展)且无精简版; 现代中文学术专著的伴读版同样不归脱水",
    "pdf_only": "无版本/模块, 仅在 pdfview 保留原文 PDF; 当前书目库内为0本",
    "mixed": "精简与伴读双版并存时主分类记精简, also_kinds 记伴读, 计数只计主分类",
}


def classify(data_dir):
    root = Path(data_dir) / "books"
    books = {}
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        order = []
        vj = d / "versions.json"
        if vj.exists():
            order = json.loads(vj.read_text(encoding="utf-8")).get("versions", [])
        kinds, title, author, prof = [], d.name, "", {}
        for vid in order:
            mf = d / "versions" / vid / "manifest.json"
            if not mf.exists():
                continue
            b = json.loads(mf.read_text(encoding="utf-8")).get("book") or {}
            kinds.append(b.get("kind") or "companion")
            title = b.get("title") or title
            author = b.get("author") or author
            prof = b
        uniq = sorted(set(kinds))
        if d.name in DEHYDRATE:
            cls, basis = "dehydrate", DEHYDRATE[d.name]
            also = [k for k in uniq if k != "dehydrate"]
        elif not kinds:
            cls, basis, also = "pdf_only", "无版本/模块, 仅保留原文 PDF", []
        elif uniq == ["companion"]:
            cls, also = "companion", []
            basis = "现存版本为伴读(导读+伴读+扩展), 无精简版"
            if d.name in MODERN_ACADEMIC_COMPANION:
                basis += "; 现代中文学术专著, 不归脱水"
        else:
            cls = "distill"
            also = [k for k in uniq if k != "distill"]
            if prof.get("source_type") == "classical" or prof.get("lang_profile") == "classical_zh":
                basis = "古籍/古典文本, 精简转译"
            elif prof.get("category") in ("计算机", "软件工程"):
                basis = "译介技术系统专著(非专栏实务), 精简不脱水"
            elif prof.get("lang_profile") == "modern_zh":
                basis = "现代中文学术专著, 精简, 不归脱水"
            elif prof.get("lang_profile") == "en_treatise":
                basis = "译介经典/近代巨著, 精简"
            else:
                basis = "现代专著, 精简"
            if also:
                basis += "; 另有伴读版并存"
        books[d.name] = {"id": d.name, "title": title, "author": author,
                         "class": cls, "class_label": LABELS[cls], "basis": basis,
                         "existing_kinds": uniq, "also_kinds": also,
                         "versions": order}
    counts = dict(collections.Counter(b["class"] for b in books.values()))
    for k in LABELS:
        counts.setdefault(k, 0)
    return {"schema_version": 1,
            "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
            "criteria": CRITERIA, "labels": LABELS, "counts": counts,
            "total": len(books), "books": books}


if __name__ == "__main__":
    data_dir = os.environ.get("DATA_DIR", "/srv/apphub/data/projects/bookcompanion")
    out = classify(data_dir)
    p = Path(data_dir) / "classification.json"
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    print("total", out["total"], "counts", out["counts"], "->", p)
    for cls in ("dehydrate", "companion", "pdf_only", "distill"):
        ids = [b["id"] for b in out["books"].values() if b["class"] == cls]
        print(cls, len(ids), ",".join(ids))
