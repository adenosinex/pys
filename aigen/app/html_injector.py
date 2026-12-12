"""第 9 节与第 10 节：发布与预览 HTML 注入器。

- 发布（HTML / App 档）：
  1. 在 `<head>` 中注入 `<meta name="apphub-project" content="<slug>">`（若已存在则替换）；
  2. 把页面内所有 `/static/...` 引用（SDK 与 vendor 库）改写为绝对地址
     `https://ai.shoc.zin7.de/static/...`——部署后的页面住在 html.shoc.zin7.de，
     相对路径会在该域下 404，只有指回 ai 域才能加载到 aigen 的静态文件；
  3. 注入 `<meta name="apphub-api-base" content="https://ai.shoc.zin7.de/web/aigen">`，
     让 AppDB SDK 在已发布页面上把数据请求发往 aigen 服务（经面板挂载 /web/aigen/），
     而不是相对当前域的 /api/db/。
- 控制台沙箱预览（iframe srcdoc，无 allow-same-origin）：
  1. 在 `<head>` 顶部注入 `<base href="https://ai.shoc.zin7.de/">`，避免 `/static/...` 在 `about:srcdoc` 下 404；
  2. 注入 `<meta name="apphub-project" content="<slug>">` 与 `<meta name="apphub-preview" content="1">`；
  3. 注入内存版 `localStorage` / `sessionStorage` polyfill 兜底，防止 AI 代码触碰时在 `null` 源下抛 `SecurityError` 白屏。

注意：绝对地址依赖 ai.shoc.zin7.de 的 nginx 把 /static/ 指到 aigen 服务
（或面板能响应 /static/），见 DEPLOY_NOTES.md。
"""

from __future__ import annotations

import html
import re

HEAD_OPEN_RE = re.compile(r"(<head\b[^>]*>)", re.IGNORECASE)
META_PROJECT_RE = re.compile(
    r"""<meta\s+name=["']apphub-project["'][^>]*>\s*""", re.IGNORECASE
)
META_PREVIEW_RE = re.compile(
    r"""<meta\s+name=["']apphub-preview["'][^>]*>\s*""", re.IGNORECASE
)
META_API_BASE_RE = re.compile(
    r"""<meta\s+name=["']apphub-api-base["'][^>]*>\s*""", re.IGNORECASE
)
BASE_TAG_RE = re.compile(r"""<base\b[^>]*>\s*""", re.IGNORECASE)
# src="/static/..." 或 href='/static/...'（仅改写以 /static/ 开头的相对引用）
STATIC_REF_RE = re.compile(r"""((?:src|href)\s*=\s*["'])/static/""", re.IGNORECASE)

# 控制台域名与面板挂载点（部署默认值；服务层会用 settings 覆盖）
DEFAULT_STATIC_BASE_URL = "https://ai.shoc.zin7.de"
DEFAULT_API_BASE_URL = "https://ai.shoc.zin7.de/web/aigen"

STORAGE_POLYFILL_SCRIPT = """<script>
(function(){
  function makeMemStorage(){
    var s = Object.create(null);
    return {
      getItem: function(k){ return Object.prototype.hasOwnProperty.call(s, k) ? s[k] : null; },
      setItem: function(k, v){ s[String(k)] = String(v); },
      removeItem: function(k){ delete s[String(k)]; },
      clear: function(){ s = Object.create(null); },
      key: function(i){ return Object.keys(s)[i] || null; },
      get length(){ return Object.keys(s).length; }
    };
  }
  ["localStorage", "sessionStorage"].forEach(function(name){
    try {
      var test = window[name];
      test.setItem("__apphub_probe__", "1");
      test.removeItem("__apphub_probe__");
    } catch (e) {
      try {
        Object.defineProperty(window, name, {
          value: makeMemStorage(),
          configurable: true,
          writable: false
        });
      } catch (_ignored) {}
    }
  });
})();
</script>"""


def _inject_into_head(raw_html: str, snippet: str) -> str:
    match = HEAD_OPEN_RE.search(raw_html)
    if match:
        idx = match.end()
        return raw_html[:idx] + "\n" + snippet + "\n" + raw_html[idx:]
    # 若缺少 <head>，前置补全
    return f"<head>\n{snippet}\n</head>\n{raw_html}"


def _absolutize_static_refs(raw_html: str, static_base_url: str) -> str:
    """把 src/href="/static/..." 改写为 static_base_url + "/static/..."。"""
    base = static_base_url.rstrip("/")

    def _repl(m: re.Match[str]) -> str:
        return m.group(1) + base + "/static/"

    return STATIC_REF_RE.sub(_repl, raw_html)


def prepare_deployed_html(
    raw_html: str,
    slug: str,
    static_base_url: str = DEFAULT_STATIC_BASE_URL,
    api_base_url: str = DEFAULT_API_BASE_URL,
) -> str:
    """用于正式发布：注入项目 meta + API 基址，并把 /static/ 引用改为绝对地址。"""
    cleaned = META_PROJECT_RE.sub("", raw_html)
    cleaned = META_PREVIEW_RE.sub("", cleaned)
    cleaned = META_API_BASE_RE.sub("", cleaned)
    cleaned = _absolutize_static_refs(cleaned, static_base_url)
    safe_slug = html.escape(slug, quote=True)
    safe_api_base = html.escape(api_base_url.rstrip("/"), quote=True)
    snippet = "\n".join(
        [
            f'<meta name="apphub-project" content="{safe_slug}">',
            f'<meta name="apphub-api-base" content="{safe_api_base}">',
        ]
    )
    return _inject_into_head(cleaned, snippet)


def prepare_preview_html(raw_html: str, slug: str, public_base_url: str) -> str:
    """用于控制台 `<iframe sandbox="allow-scripts allow-forms allow-modals" srcdoc=...>` 预览。"""
    cleaned = META_PROJECT_RE.sub("", raw_html)
    cleaned = META_PREVIEW_RE.sub("", cleaned)
    cleaned = META_API_BASE_RE.sub("", cleaned)
    cleaned = BASE_TAG_RE.sub("", cleaned)

    base_href = public_base_url.rstrip("/") + "/"
    safe_base = html.escape(base_href, quote=True)
    safe_slug = html.escape(slug, quote=True)

    snippet = "\n".join(
        [
            f'<base href="{safe_base}">',
            f'<meta name="apphub-project" content="{safe_slug}">',
            '<meta name="apphub-preview" content="1">',
            STORAGE_POLYFILL_SCRIPT,
        ]
    )
    return _inject_into_head(cleaned, snippet)
