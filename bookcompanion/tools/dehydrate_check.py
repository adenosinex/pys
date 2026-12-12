#!/usr/bin/env python3
"""脱水稿质检（章级）：紧邻重复 / 元转述 / 强悬空指代 / 逐字照抄率 / 压缩比 / 硬锚点。

用法:
  dehydrate_check.py 稿.md [--source 原文.txt] [--source-chars N]
                     [--anchors 锚点1,锚点2] [--json]
退出码: 0=通过(可有警告) 1=有错误 2=用法错误。
也可被 bookcompanion app.py import: check_text(text, source_text=None,
source_chars=None, anchors=None) -> {"errors":[...],"warnings":[...],"stats":{...}}
"""
import argparse, json, re, sys

META_PHRASES = [
    "原文给的", "原文指出", "原文认为", "原文提到", "原文的参考线",
    "作者认为", "作者指出", "作者提到", "作者给的", "作者主张",
    "本章指出", "本章认为", "本章提到", "本书指出", "本书认为",
    "书中指出", "书中认为", "书中提到", "原书指出", "原书认为",
]
# 强悬空指代: 指向模块外文本, 章级脱水零残留
DANGLING_STRONG = [
    "如前所述", "如上所述", "见上文", "见下文", "前文提到", "前文所述",
    "后文将", "后文再", "上一章", "下一章", "上章", "下章",
    "前面提到", "后面会讲", "下文介绍", "上文介绍",
]
# 弱悬空: 段首出现时大概率无先行词, 只警告
DANGLING_WEAK_HEAD = ["上述", "前述", "这种方法", "这一方法", "该方法", "此方法", "上述方法"]


def _norm(t):
    return re.sub(r"\s", "", t or "")


def _plain(t):
    """去掉 markdown 标记与锚点, 保留正文字符。"""
    t = re.sub(r"\[\[src:[^\]]+\]\]", "", t or "")
    t = re.sub(r"\[\[ctx:[^\]]+\]\]", "", t)
    return t


def adjacent_repeats(text):
    """局部 n-gram 紧邻重复: 同一短语被标点/分隔符隔开紧邻出现两次,
    或 >=4 字短语无间隔紧邻重复。返回命中短语列表。"""
    hits = []
    plain = _plain(text)
    # 带分隔符: X、X / X，X / X；X / 表格单元格 X|X 等, X 为 3-12 个汉字/字母数字
    for m in re.finditer(r"([一-鿿A-Za-z0-9]{3,12})[、，,；;：:|｜/·\s]{1,3}\1(?![一-鿿])", plain):
        hits.append(m.group(1))
    # 无间隔紧邻: X X (X>=4), 排除合法叠词式短语靠长度门槛
    for m in re.finditer(r"([一-鿿]{4,10})\1", plain):
        if m.group(1) not in hits:
            hits.append(m.group(1))
    # 去掉被更长命中包含的短命中
    out = []
    for h in sorted(set(hits), key=len, reverse=True):
        if not any(h != o and h in o for o in out):
            out.append(h)
    return out


def verbatim_rate(text, source_text, n=20):
    """逐字照抄率: 输出中被 >=n 字原文连续片段覆盖的字符占比。"""
    out = _norm(re.sub(r"[#>*`\-|\s]", "", _plain(text)))
    src = _norm(re.sub(r"[#>*`\-|\s]", "", source_text or ""))
    if not out or len(src) < n:
        return None
    grams = {src[i:i + n] for i in range(len(src) - n + 1)}
    covered = [False] * len(out)
    for i in range(len(out) - n + 1):
        if out[i:i + n] in grams:
            for j in range(i, i + n):
                covered[j] = True
    return sum(covered) / len(out)


def check_text(text, source_text=None, source_chars=None, anchors=None):
    errors, warnings = [], []
    plain = _plain(text)
    for h in adjacent_repeats(text):
        errors.append("adjacent_repeat: 紧邻重复「%s、%s」" % (h, h))
    for w in META_PHRASES:
        if w in plain:
            errors.append("meta_transfer: 元转述词「%s」须改直接陈述" % w)
    for w in DANGLING_STRONG:
        if w in plain:
            errors.append("dangling_ref: 强悬空指代「%s」零残留" % w)
    for para in re.split(r"\n\s*\n", plain):
        head = para.strip().lstrip("#> -*0123456789.、")
        for w in DANGLING_WEAK_HEAD:
            if head.startswith(w):
                warnings.append("dangling_weak: 段首弱悬空指代「%s」请核先行词" % w)
    for para in re.split(r"\n\s*\n", plain):
        body = para.strip()
        if body and not body.startswith(("#", "|", "-", ">")) and len(_norm(body)) > 320:
            warnings.append("long_paragraph: 段落 %d 字, 并列内容宜拆短条目/段首加粗" % len(_norm(body)))
    out_chars = len(_norm(plain))  # 非空白字符口径, 与试点 21069->3150 一致
    stats = {"output_chars": out_chars}
    src_chars = source_chars
    if src_chars is None and source_text:
        src_chars = len(_norm(source_text))
    if src_chars:
        ratio = out_chars / src_chars
        stats.update(source_chars=src_chars, ratio=round(ratio, 4))
        if (ratio < 0.08 or ratio > 0.35) and src_chars > 1000:
            errors.append("ratio: 压缩比 %.1f%% 远离脱水口径 15%%-25%%" % (ratio * 100))
        elif ratio < 0.15 or ratio > 0.25 or ratio < 0.08 or ratio > 0.35:
            warnings.append("ratio: 压缩比 %.1f%% 不在目标 15%%-25%% 内" % (ratio * 100))
    if source_text:
        vr = verbatim_rate(text, source_text)
        if vr is not None:
            stats["verbatim_rate"] = round(vr, 4)
            if vr > 0.15:
                errors.append("verbatim: 逐字照抄率 %.1f%% > 15%%" % (vr * 100))
            elif vr > 0.05:
                warnings.append("verbatim: 逐字照抄率 %.1f%% > 5%%" % (vr * 100))
    for a in anchors or []:
        if a and a not in plain:
            errors.append("hard_anchor_missing: 硬锚点「%s」未保留" % a)
    return {"ok": not errors, "errors": errors, "warnings": warnings, "stats": stats}


def main(argv=None):
    ap = argparse.ArgumentParser(description="脱水稿质检")
    ap.add_argument("files", nargs="+")
    ap.add_argument("--source", help="原文文件(算压缩比与逐字照抄率)")
    ap.add_argument("--source-chars", type=int, help="原文等效字数(无原文文件时)")
    ap.add_argument("--anchors", help="硬锚点, 逗号分隔")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    source_text = open(args.source, encoding="utf-8").read() if args.source else None
    anchors = [a.strip() for a in (args.anchors or "").split(",") if a.strip()]
    all_ok = True
    for f in args.files:
        text = open(f, encoding="utf-8").read()
        r = check_text(text, source_text=source_text, source_chars=args.source_chars, anchors=anchors)
        all_ok = all_ok and r["ok"]
        if args.json:
            print(json.dumps({"file": f, **r}, ensure_ascii=False))
        else:
            s = r["stats"]
            line = "%s: %s 输出%d字" % (f, "PASS" if r["ok"] else "FAIL", s["output_chars"])
            if "ratio" in s:
                line += " 原文%d字 压缩比%.1f%%" % (s["source_chars"], s["ratio"] * 100)
            if "verbatim_rate" in s:
                line += " 逐字照抄率%.1f%%" % (s["verbatim_rate"] * 100)
            print(line)
            for e in r["errors"]:
                print("  ERROR", e)
            for w in r["warnings"]:
                print("  WARN ", w)
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
