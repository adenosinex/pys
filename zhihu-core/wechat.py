"""WeChat Official Account (mp.weixin.qq.com) article extraction.

No third-party packages, no cookie, no headless browser. The article
body is embedded in the static HTML as a JS string field
`content_noencode` (plain text, paragraphs separated by \\x0a), so a
plain fetch with a desktop User-Agent is enough -- verified from the
Mac 2026-11-19 (HTTP 200, 2.4 MB, no verification page).

Note: Lightpanda was tried for this page and does NOT work for WeChat:
WeChat serves its anti-bot verification page to Lightpanda's
non-Mozilla User-Agent, and Lightpanda deliberately forbids
impersonating other browsers (its --user-agent rejects any value
containing "Mozilla", and --http-header User-Agent is rejected too).
So the static-HTML route below is the right one for mp.weixin.qq.com.
Lightpanda remains available at /Users/zin/lightpanda for other
JS-rendered sites that do not block non-Chrome UAs.
"""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPException
import html as html_lib
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zlib

if __package__:
    from .extractor import ZhihuError
    from .parser import Doc, _build_markdown, _md_to_text, _ts_to_str
else:
    from extractor import ZhihuError
    from parser import Doc, _build_markdown, _md_to_text, _ts_to_str

WECHAT_HOSTS = {'mp.weixin.qq.com'}
MAX_HTML_BYTES = 8 * 1024 * 1024
DEFAULT_TIMEOUT = 20
UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

# JS single-quoted string: escaped chars (\\.) or anything except a raw
# quote / backslash. The body itself uses \\x0a for newlines, so no real
# newline appears inside the literal.
_CONTENT_RE = re.compile(r"content_noencode:\s*'((?:[^'\\]|\\.)*)'", re.S)
_TITLE_META_RE = re.compile(
    r'<meta\s+property="og:title"\s+content="([^"]*)"', re.I)
_TITLE_FIELD_RE = re.compile(r"\btitle:\s*'((?:[^'\\]|\\.)*)'")
_AUTHOR_RE = re.compile(r"\bnick_name:\s*'((?:[^'\\]|\\.)*)'")
_CT_RE = re.compile(r"window\.ct\s*=\s*['\"](\d{9,12})['\"]")
_CREATE_TIME_RE = re.compile(
    r"\bcreate_time:\s*'(\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}(?::\d{2})?)?)'")

# HTML detection: a '<' followed by a known tag name. Plain-text bodies
# (the common case) have no such markup and pass through untouched.
_HTML_TAG_RE = re.compile(
    r'<(?:section|p|div|span|img|br|strong|em|b|i|a|ul|ol|li|h[1-6]|'
    r'table|tr|td|th|blockquote|figure|figcaption|video|audio|'
    r'header|footer|article|aside|nav|pre|code|sub|sup|u|s)[\s/>]',
    re.I)
_BR_RE = re.compile(r'<br\s*/?>', re.I)
_BLOCK_CLOSE_RE = re.compile(
    r'</(?:p|div|section|article|li|tr|h[1-6]|blockquote|ul|ol|table|'
    r'figure|figcaption|header|footer|pre)[^>]*>', re.I)
_ANY_TAG_RE = re.compile(r'<[^>]+>')


def _html_to_text(body: str) -> str:
    """Convert an HTML article body (e.g. 135-editor output) to clean text.

    Block closings and <br> become paragraph breaks; all other tags are
    dropped (images included -- v1 is text-only); entities are unescaped.
    """
    text = _BR_RE.sub('\n', body)
    text = _BLOCK_CLOSE_RE.sub('\n', text)
    text = _ANY_TAG_RE.sub('', text)
    text = html_lib.unescape(text)
    lines = [ln.strip() for ln in text.split('\n')]
    lines = [ln for ln in lines if ln]
    return '\n\n'.join(lines)


def _js_decode(raw: str) -> str:
    """Decode a JS single-quoted string literal's escapes."""
    def _hex(match):
        return chr(int(match.group(1), 16))
    text = re.sub(r'\\x([0-9a-fA-F]{2})', _hex, raw)
    text = re.sub(r'\\u([0-9a-fA-F]{4})', _hex, text)
    text = (text.replace("\\'", "'").replace('\\"', '"')
                .replace('\\n', '\n').replace('\\r', '\r')
                .replace('\\t', '\t').replace('\\\\', '\\'))
    return text


def wechat_url(value: str) -> str:
    """Accept mp.weixin.qq.com article links; return the canonical URL.

    Short form ``/s/<id>`` is canonicalised to just that path (the id
    alone resolves). Long form ``/s?__biz=...&mid=...&sn=...`` is kept
    as-is, since the query identifies the article.
    """
    error = ZhihuError('请提供有效的微信公众号文章链接。', 'invalid_url', 400)
    if not isinstance(value, str) or len(value) > 8000:
        raise error
    value = value.strip()
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise error
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in {'http', 'https'} or parsed.hostname != 'mp.weixin.qq.com'
                or parsed.username or parsed.password
                or parsed.port not in (None, 80 if parsed.scheme == 'http' else 443)):
            raise error
    except ValueError:
        raise error from None
    path = parsed.path.rstrip('/')
    if re.fullmatch(r'/s/[0-9A-Za-z_-]+', path or ''):
        return 'https://mp.weixin.qq.com' + path
    if path == '/s' and parsed.query:
        return 'https://mp.weixin.qq.com/s?' + parsed.query
    raise error


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_wechat_html(url: str, *, timeout=DEFAULT_TIMEOUT,
                      max_bytes=MAX_HTML_BYTES) -> str:
    canonical = wechat_url(url)
    opener = build_opener(_NoRedirect())
    deadline = time.monotonic() + timeout
    for _ in range(4):
        request = Request(canonical, headers={
            'User-Agent': UA,
            'Accept': 'text/html,application/xhtml+xml',
            'Accept-Encoding': 'gzip',
            'Accept-Language': 'zh-CN,zh;q=0.9',
        })
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ZhihuError('微信页面读取超时。', 'upstream_timeout', 504)
            try:
                response = opener.open(request, timeout=remaining)
            except HTTPError as exc:
                response = exc
            with closing(response):
                status = response.code
                if status in {301, 302, 303, 307, 308}:
                    location = response.headers.get('Location')
                    if not location:
                        raise ZhihuError('微信页面重定向缺少目标。', 'upstream_redirect', 502)
                    canonical = wechat_url(
                        location if location.startswith('http')
                        else 'https://mp.weixin.qq.com' + location)
                    continue
                if status in {401, 403}:
                    raise ZhihuError('微信拒绝访问，请稍后重试。', 'login_required', 422)
                if status == 404:
                    raise ZhihuError('文章不存在或已删除。', 'not_found', 404)
                if status == 429:
                    raise ZhihuError('微信请求过于频繁，请稍后重试。', 'rate_limited', 429)
                if status != 200:
                    raise ZhihuError('微信返回 HTTP ' + str(status) + '。', 'upstream_response', 502)
                encoding = (response.headers.get('Content-Encoding') or 'identity').lower().strip()
                if encoding not in {'identity', 'gzip'}:
                    raise ZhihuError('微信返回了不支持的压缩格式。', 'upstream_response', 502)
                content_type = (response.headers.get('Content-Type') or '').lower()
                if content_type and 'text/html' not in content_type:
                    raise ZhihuError('微信未返回 HTML 页面。', 'upstream_response', 502)
                length = response.headers.get('Content-Length')
                if length and length.isdigit() and int(length) > max_bytes:
                    raise ZhihuError('页面超过大小上限。', 'page_too_large', 413)
                chunks, size = [], 0
                read = getattr(response, 'read1', response.read)
                while True:
                    if time.monotonic() >= deadline:
                        raise ZhihuError('微信页面读取超时。', 'upstream_timeout', 504)
                    chunk = read(min(65536, max_bytes + 1 - size))
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_bytes:
                        raise ZhihuError('页面超过大小上限。', 'page_too_large', 413)
                    chunks.append(chunk)
                body = b''.join(chunks)
                if encoding == 'gzip':
                    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    body = decoder.decompress(body, max_bytes + 1)
                    if len(body) > max_bytes or decoder.unconsumed_tail:
                        raise ZhihuError('解压后的页面超过大小上限。', 'page_too_large', 413)
                    if not decoder.eof or decoder.unused_data:
                        raise ZhihuError('页面压缩数据不完整或格式不支持。', 'upstream_response', 502)
                return body.decode('utf-8-sig', errors='replace')
        except (URLError, OSError, EOFError, HTTPException, zlib.error):
            raise ZhihuError('连接微信失败、超时或响应不完整，请检查节点网络。', 'network_error', 502) from None
    raise ZhihuError('无法完成页面请求。', 'upstream_response', 502)


def parse_wechat(html: str, url: str) -> Doc:
    """Parse already-fetched HTML into a Doc. No network or file I/O."""
    canonical = wechat_url(url)
    if not isinstance(html, str) or len(html.encode('utf-8')) > MAX_HTML_BYTES:
        raise ZhihuError('HTML 为空、类型不正确或超过 8 MiB。', 'invalid_html', 400)
    if 'secitptpage' in html or 'verify' in html.lower()[:2000] and 'js_content' not in html:
        raise ZhihuError('微信返回了验证页面，请稍后重试或换个网络。', 'login_required', 422)
    match = _CONTENT_RE.search(html)
    if not match:
        raise ZhihuError('页面中没有找到文章正文，微信页面结构可能已变化。', 'parse_failed', 422)
    raw_body = _js_decode(match.group(1))
    if _HTML_TAG_RE.search(raw_body):
        # 135-editor and similar rich-text bodies embed HTML in
        # content_noencode; strip it to clean paragraphs.
        body = _html_to_text(raw_body)
        if not body:
            raise ZhihuError('文章正文为空。', 'parse_failed', 422)
    else:
        paragraphs = [line.strip() for line in raw_body.split('\n')]
        paragraphs = [p for p in paragraphs if p]
        if not paragraphs:
            raise ZhihuError('文章正文为空。', 'parse_failed', 422)
        body = '\n\n'.join(paragraphs)
    title = ''
    meta = _TITLE_META_RE.search(html)
    if meta:
        title = meta.group(1).strip()
    if not title:
        field = _TITLE_FIELD_RE.search(html)
        if field:
            title = _js_decode(field.group(1)).strip()
    author = ''
    author_match = _AUTHOR_RE.search(html)
    if author_match:
        author = _js_decode(author_match.group(1)).strip()
    published = ''
    ct = _CT_RE.search(html)
    if ct:
        published = _ts_to_str(ct.group(1))
    if not published:
        # Some articles (e.g. 135-editor ones) carry no window.ct but do
        # have a human-readable create_time field.
        create = _CREATE_TIME_RE.search(html)
        if create:
            published = create.group(1).strip()
    article_id = ''
    path = urlsplit(canonical).path.rstrip('/')
    short = re.fullmatch(r'/s/([0-9A-Za-z_-]+)', path or '')
    if short:
        article_id = short.group(1)
    markdown = _build_markdown(title=title, source='微信公众号文章', body=body,
                               author=author, published=published, url=canonical)
    return Doc(url=canonical, kind='article', id=article_id, title=title,
               author=author, published=published, markdown=markdown,
               text=_md_to_text(markdown), source='微信公众号文章')


def extract_wechat(url: str, *, timeout=DEFAULT_TIMEOUT,
                   max_bytes=MAX_HTML_BYTES, keep_images=True) -> Doc:
    """Fetch and parse a WeChat Official Account article.

    ``keep_images`` is accepted for interface consistency; this version
    extracts text only (the embedded body field is plain text -- article
    images are not included).
    """
    canonical = wechat_url(url)
    return parse_wechat(fetch_wechat_html(canonical, timeout=timeout,
                                          max_bytes=max_bytes), canonical)
