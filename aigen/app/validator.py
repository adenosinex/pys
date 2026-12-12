"""第 11 节：程序化验证层。

严格按 v3 顺序与规则执行：
1. 先查输出截断（finish_reason == MAX_TOKENS/length，或未以 `</html>` 闭合）；
   一旦命中截断，立即返回 truncated=True，不进入 AI 修复循环。
2. HTML5 解析（优先 html5lib；环境未装时使用 HTML5 void-element 感知解析器，
   input/meta/br/img/hr 等空元素绝不误报未闭合）。
3. CSS 语法检查（tinycss2 解析全部 `<style>` 块）。
4. JS 语法检查：抽取实际下发页面里的 `<script>` 块，按 `type` 决定命令：
   - 普通脚本 -> `node --check <tmp.js>`
   - `<script type="module">` -> `node --check <tmp.mjs>`
5. 外链扫描：拦截所有 http(s):// 及协议相对 `//` 外链（script src、link href、
   CSS @import、CSS url(...)、img/iframe/source src 等）；放行同源 `/static/vendor/` 与 `/static/apphub-db.js`。
6. App 档精准 Schema 核对：只抽取 `AppDB.list/create/update/remove` 第 1 参数（表名）
   以及 `filter`/`sort` 里的 `field` 值核对 schema（∪ {id, created, updated}），绝不全文件扫标识符。
7. App 档数据冒烟测试：POST -> GET(带 filter) -> PATCH -> DELETE 闭环，全程 `try/finally`
   确保无论成败都在 finally 中按新建 id 清理测试数据。
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable

import tinycss2

from .naming import QUERY_SYSTEM_FIELDS

try:
    import html5lib  # type: ignore
except ImportError:  # pragma: no cover - 沙箱环境回退
    html5lib = None

HTML5_VOID_ELEMENTS: frozenset[str] = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)

TRUNCATION_REASONS: frozenset[str] = frozenset({"MAX_TOKENS", "max_tokens", "length", "LENGTH"})

EXTERNAL_URL_RE = re.compile(r"^\s*(?:https?:)?//", re.IGNORECASE)
CSS_IMPORT_EXTERNAL_RE = re.compile(
    r"""@import\s+(?:url\(\s*)?['"]?\s*((?:https?:)?//[^'")\s]+)""",
    re.IGNORECASE,
)
CSS_URL_EXTERNAL_RE = re.compile(
    r"""url\(\s*['"]?\s*((?:https?:)?//[^'")\s]+)""",
    re.IGNORECASE,
)

# 精确提取 AppDB.list/create/update/remove 的第一个字符串参数（表名）
APPDB_CALL_RE = re.compile(
    r"""\bAppDB\.(list|create|update|remove)\s*\(\s*(['"])([^'"]+)\2""",
    re.MULTILINE,
)

# 提取 filter / sort 数组块中 `{ field: '...' }` 形式的字段名
FILTER_OR_SORT_BLOCK_RE = re.compile(
    r"""\b(?:filter|sort)\s*:\s*\[([^\]]*)\]""",
    re.DOTALL,
)
FIELD_PROP_RE = re.compile(
    r"""(?:['"]?field['"]?)\s*:\s*(['"])([^'"]+)\1"""
)


@dataclass
class ValidationReport:
    ok: bool
    truncated: bool = False
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    smoke_passed: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "truncated": self.truncated,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "smoke_passed": self.smoke_passed,
        }


class _HTML5Extractor(HTMLParser):
    """HTML5 感知解析器：收集 <style>、<script>、外部资源引用，并检查非 void 标签闭合。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.structure_errors: list[str] = []
        self.styles: list[str] = []
        self.scripts: list[tuple[str, str]] = []  # (script_type, code)
        self.external_refs: list[str] = []
        self._in_style = False
        self._in_script = False
        self._current_script_type = ""
        self._buf: list[str] = []
        self.has_html_close = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        # 检查外链属性
        if t == "script" and "src" in attr_map:
            src = attr_map["src"].strip()
            if EXTERNAL_URL_RE.match(src):
                self.external_refs.append(f"<script src='{src}'>")
        elif t == "link" and "href" in attr_map:
            href = attr_map["href"].strip()
            if EXTERNAL_URL_RE.match(href):
                self.external_refs.append(f"<link href='{href}'>")
        elif t in ("img", "iframe", "source", "audio", "video", "embed") and "src" in attr_map:
            src = attr_map["src"].strip()
            if EXTERNAL_URL_RE.match(src):
                self.external_refs.append(f"<{t} src='{src}'>")

        if t not in HTML5_VOID_ELEMENTS:
            self.stack.append(t)

        if t == "style":
            self._in_style = True
            self._buf = []
        elif t == "script" and "src" not in attr_map:
            self._in_script = True
            self._current_script_type = attr_map.get("type", "").strip().lower()
            self._buf = []

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "link" and "href" in attr_map:
            href = attr_map["href"].strip()
            if EXTERNAL_URL_RE.match(href):
                self.external_refs.append(f"<link href='{href}'>")
        elif t in ("img", "source", "embed") and "src" in attr_map:
            src = attr_map["src"].strip()
            if EXTERNAL_URL_RE.match(src):
                self.external_refs.append(f"<{t} src='{src}'>")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "html":
            self.has_html_close = True
        if t == "style" and self._in_style:
            self.styles.append("".join(self._buf))
            self._in_style = False
            self._buf = []
        elif t == "script" and self._in_script:
            self.scripts.append((self._current_script_type, "".join(self._buf)))
            self._in_script = False
            self._current_script_type = ""
            self._buf = []

        if t in HTML5_VOID_ELEMENTS:
            return
        if t in self.stack:
            # HTML5 允许部分可选闭合标签（p/li/td/tr/option 等），仅在核心结构标签严重错配时记录
            while self.stack:
                top = self.stack.pop()
                if top == t:
                    break

    def handle_data(self, data: str) -> None:
        if self._in_style or self._in_script:
            self._buf.append(data)


def check_truncation(html_text: str, finish_reason: str | None = None) -> str | None:
    """第一步：先查输出截断。命中返回报错原因，未命中返回 None。"""
    if finish_reason and finish_reason in TRUNCATION_REASONS:
        return (
            f"检测到 AI 输出被截断（finish_reason={finish_reason}），请精简需求或调大输出上限后重试"
        )
    if not html_text or not html_text.strip():
        return "生成的 HTML 内容为空"
    if not re.search(r"</html\s*>\s*$", html_text.strip(), re.IGNORECASE):
        return "检测到 HTML 输出未以 </html> 正常闭合（疑似触发 token 上限截断），请精简需求或调大输出上限"
    return None


def _check_html5_parse(html_text: str) -> tuple[_HTML5Extractor, list[str]]:
    errors: list[str] = []
    extractor = _HTML5Extractor()
    try:
        extractor.feed(html_text)
        extractor.close()
    except Exception as exc:
        errors.append(f"HTML5 解析异常: {exc}")
        return extractor, errors

    if html5lib is not None:
        parser = html5lib.HTMLParser(strict=False)
        parser.parse(html_text)
        # 仅报告严重未闭合的 script/style/html/body 结构错误
        for _pos, err_code, _datavars in parser.errors:
            if err_code in ("eof-in-script-html-comment-like-text", "eof-in-tag", "eof-in-comment"):
                errors.append(f"HTML5 语法错误: {err_code}")

    for critical_tag in ("script", "style"):
        if critical_tag in extractor.stack:
            errors.append(f"HTML5 结构错误: <{critical_tag}> 标签未闭合")

    return extractor, errors


def _check_css(styles: list[str]) -> tuple[list[str], list[str]]:
    """使用 tinycss2 检查 CSS 语法错误，并扫描 CSS @import / url() 外链。"""
    errors: list[str] = []
    external_refs: list[str] = []

    for idx, css_text in enumerate(styles, start=1):
        for m in CSS_IMPORT_EXTERNAL_RE.finditer(css_text):
            external_refs.append(f"CSS @import '{m.group(1)}'")
        for m in CSS_URL_EXTERNAL_RE.finditer(css_text):
            external_refs.append(f"CSS url('{m.group(1)}')")

        rules = tinycss2.parse_stylesheet(css_text, skip_whitespace=True, skip_comments=True)
        for node in rules:
            if node.type == "error":
                errors.append(
                    f"CSS 语法错误（第 {idx} 个 <style>，行 {node.source_line}）: {node.message}"
                )
            elif getattr(node, "content", None):
                for tok in node.content:
                    if tok.type == "error":
                        errors.append(
                            f"CSS 声明语法错误（第 {idx} 个 <style>，行 {tok.source_line}）: {tok.message}"
                        )
    return errors, external_refs


def _check_js_scripts(scripts: list[tuple[str, str]], node_bin: str = "node") -> list[str]:
    """抽取页面里的内联脚本并用 node --check 检查语法。
    普通脚本用 .js，`<script type="module">` 用 .mjs。
    """
    errors: list[str] = []
    for idx, (script_type, code) in enumerate(scripts, start=1):
        if script_type and script_type not in ("text/javascript", "application/javascript", "module"):
            # 例如 application/json 数据块跳过
            continue
        if not code.strip():
            continue

        suffix = ".mjs" if script_type == "module" else ".js"
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=suffix, encoding="utf-8", delete=False
            ) as tf:
                tf.write(code)
                tmp_path = tf.name

            proc = subprocess.run(
                [node_bin, "--check", tmp_path],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode != 0:
                stderr = (proc.stderr or proc.stdout or "").strip()
                # 清理临时文件路径噪音
                stderr = stderr.replace(tmp_path, f"<script#{idx}{suffix}>")
                errors.append(f"JS 语法错误（第 {idx} 个脚本，type={script_type or 'classic'}）: {stderr}")
        except FileNotFoundError:
            errors.append(f"未找到 Node 可执行文件 '{node_bin}'，无法执行 JS 语法检查")
            break
        except subprocess.TimeoutExpired:
            errors.append(f"JS 语法检查超时（第 {idx} 个脚本）")
        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)
    return errors


def _check_appdb_references(scripts: list[tuple[str, str]], schema: dict[str, Any]) -> list[str]:
    """第 11 节精确核对规则：
    只抽取 `AppDB.list/create/update/remove` 第 1 参数（逻辑表名）以及 `filter`/`sort` 里的 `field` 值，
    绝不全文件扫描标识符，避免误报 UI 状态变量或 CSS 类名。
    """
    errors: list[str] = []
    valid_tables = {t["name"] for t in schema.get("tables", [])}
    all_valid_query_fields: set[str] = set(QUERY_SYSTEM_FIELDS)
    for t in schema.get("tables", []):
        for f in t["fields"]:
            all_valid_query_fields.add(f["name"])

    for _stype, code in scripts:
        for m in APPDB_CALL_RE.finditer(code):
            method, _quote, table_name = m.groups()
            if table_name not in valid_tables:
                errors.append(
                    f"AppDB.{method}('{table_name}') 引用了未在 schema 中定义的逻辑表"
                    f"（允许：{', '.join(sorted(valid_tables))}）"
                )
        for bm in FILTER_OR_SORT_BLOCK_RE.finditer(code):
            block = bm.group(1)
            for fm in FIELD_PROP_RE.finditer(block):
                fname = fm.group(2)
                if fname not in all_valid_query_fields:
                    errors.append(
                        f"AppDB 查询 filter/sort 引用了未定义字段 '{fname}'"
                    )
    return errors


def _build_synthetic_record(table_schema: dict[str, Any]) -> dict[str, Any]:
    """根据表 schema 构造一条合法合成记录，用于 App 档冒烟测试。"""
    rec: dict[str, Any] = {}
    for f in table_schema["fields"]:
        fname = f["name"]
        ftype = f["type"]
        if ftype == "text":
            rec[fname] = f"__smoke_{fname}__"
        elif ftype == "number":
            rec[fname] = 1 if f.get("nonzero") else 0
        elif ftype == "bool":
            rec[fname] = False
        elif ftype == "date":
            rec[fname] = "2026-11-23 00:00:00.000Z"
        elif ftype == "select":
            rec[fname] = f["options"][0]
        elif ftype == "email":
            rec[fname] = "smoke@example.com"
        elif ftype == "url":
            rec[fname] = "https://example.com"
    return rec


def run_data_smoke_test(
    slug: str,
    schema: dict[str, Any],
    *,
    create_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]],
    query_fn: Callable[[str, str, dict[str, Any]], dict[str, Any]],
    update_fn: Callable[[str, str, str, dict[str, Any]], dict[str, Any]],
    delete_fn: Callable[[str, str, str], None],
) -> list[str]:
    """第 11 节数据冒烟测试：POST -> GET(带 filter) -> PATCH -> DELETE，全程 try/finally 清理。"""
    errors: list[str] = []
    for table in schema.get("tables", []):
        tname = table["name"]
        created_id: str | None = None
        try:
            payload = _build_synthetic_record(table)
            created = create_fn(slug, tname, payload)
            created_id = created.get("id")
            if not created_id:
                errors.append(f"冒烟测试失败（表 {tname}）: POST 未返回记录 id")
                continue

            # GET 带 filter
            # 注意：本机 PocketBase 0.42.2 对 sort=created/updated 返回 400
            # （sort=id / 常规字段正常），故冒烟测试按 id 倒序查（id 本身按时间递增）。
            listed = query_fn(
                slug,
                tname,
                {
                    "filter": [{"field": "id", "op": "=", "value": created_id}],
                    "sort": [{"field": "id", "dir": "DESC"}],
                    "page": 1,
                    "perPage": 5,
                },
            )
            items = listed.get("items") or []
            if not any(item.get("id") == created_id for item in items):
                errors.append(f"冒烟测试失败（表 {tname}）: GET(filter id) 未查到新建记录 {created_id}")
                continue

            # PATCH
            first_field = table["fields"][0]
            patch_data = {first_field["name"]: payload[first_field["name"]]}
            if first_field["type"] == "text":
                patch_data[first_field["name"]] = f"__smoke_updated_{first_field['name']}__"
            elif first_field["type"] == "number":
                patch_data[first_field["name"]] = 42
            elif first_field["type"] == "bool":
                patch_data[first_field["name"]] = True
            update_fn(slug, tname, created_id, patch_data)
        except Exception as exc:
            errors.append(f"冒烟测试异常（表 {tname}）: {exc}")
        finally:
            if created_id:
                try:
                    delete_fn(slug, tname, created_id)
                except Exception as cleanup_exc:
                    errors.append(
                        f"冒烟测试清理失败（表 {tname}, id={created_id}）: {cleanup_exc}"
                    )
    return errors


def validate_generated_page(
    html_text: str,
    *,
    tier: str,
    finish_reason: str | None = None,
    schema: dict[str, Any] | None = None,
    node_bin: str = "node",
    smoke_runner: Callable[[], list[str]] | None = None,
) -> ValidationReport:
    """执行完整程序化验证流程。"""
    # 1. 先查输出截断
    trunc_err = check_truncation(html_text, finish_reason)
    if trunc_err:
        return ValidationReport(ok=False, truncated=True, errors=[trunc_err])

    errors: list[str] = []

    # 2. HTML5 解析
    extractor, html_errors = _check_html5_parse(html_text)
    errors.extend(html_errors)

    # 3. CSS 解析与 CSS 外链
    css_errors, css_ext = _check_css(extractor.styles)
    errors.extend(css_errors)

    # 4. JS 语法检查（node --check，区分 classic / module）
    js_errors = _check_js_scripts(extractor.scripts, node_bin=node_bin)
    errors.extend(js_errors)

    # 5. 外链扫描（仅放行同源 /static/...）
    all_ext = extractor.external_refs + css_ext
    for ref in all_ext:
        errors.append(f"禁止外部链接引用（仅允许同源 /static/vendor/ 与 /static/apphub-db.js）: {ref}")

    # 6. App 档精准 AppDB 表名与 filter/sort 字段核对
    if tier == "app" and schema:
        errors.extend(_check_appdb_references(extractor.scripts, schema))

    # 7. App 档数据冒烟测试（静态检查通过后执行，或按传入 runner 执行）
    smoke_passed: bool | None = None
    if tier == "app" and smoke_runner is not None:
        smoke_errors = smoke_runner()
        smoke_passed = len(smoke_errors) == 0
        errors.extend(smoke_errors)

    return ValidationReport(
        ok=len(errors) == 0,
        truncated=False,
        errors=errors,
        smoke_passed=smoke_passed,
    )
