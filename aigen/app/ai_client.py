"""AI 层：apirelay（Gemini）客户端与提示词模板。

职责严格限定为模糊的生成工作：
- HTML 档：直接生成单文件 HTML（内联 CSS/JS，仅允许同源 /static/vendor/）
- App 档阶段 1：只输出 JSON Schema 草稿
- App 档阶段 2：基于已落库确认的 Schema 生成单文件 HTML（仅调用 AppDB 4 个方法，禁用 localStorage/sessionStorage）
- 修复循环：接收程序化验证报错，增量修复 HTML
- 迭代修改：接收上一版页面代码 + 增量修改指令（edit_instruction），避免从头盲写

进度与用量：默认走 SSE 流式输出（stream=true），边出 token 边回调
on_progress(已累积字符数)，供任务系统实时推进度条；流式一旦出错，自动回落到
一次性 POST。每次调用返回 AIGenerationResult.usage（prompt/completion/total tokens）：
流式时靠 stream_options.include_usage 从末 chunk 取，非流式直接读响应 usage；
两者都没有时由服务层按字符数估算（见 aigen_service）。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Protocol

import httpx


CODE_FENCE_RE = re.compile(r"^```(?:html|json)?\s*\n(.*?)\n```\s*$", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True)
class AIGenerationResult:
    content: str
    finish_reason: str
    model: str
    # relay 返回的真实用量；拿不到时为 None，由调用方估算
    usage: dict[str, Any] | None = None


# on_progress 回调约定：收到 int 表示已流式输出的字符数；
# 收到 str（"verifying" / "repairing"）表示阶段切换哨兵，由任务系统解释。
ProgressCallback = Callable[[Any], None]


class AIClientProtocol(Protocol):
    def generate_html(
        self,
        prompt: str,
        *,
        model: str | None = None,
        previous_html: str | None = None,
        edit_instruction: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> AIGenerationResult: ...

    def generate_schema(
        self,
        prompt: str,
        *,
        model: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> tuple[dict[str, Any], AIGenerationResult]: ...

    def generate_app_page(
        self,
        prompt: str,
        schema: dict[str, Any],
        *,
        model: str | None = None,
        previous_html: str | None = None,
        edit_instruction: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> AIGenerationResult: ...

    def repair_html(
        self,
        broken_html: str,
        errors: list[str],
        *,
        tier: str,
        schema: dict[str, Any] | None = None,
        model: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> AIGenerationResult: ...


def strip_code_fence(text: str) -> str:
    stripped = text.strip()
    m = CODE_FENCE_RE.match(stripped)
    if m:
        return m.group(1).strip()
    return stripped


def normalize_usage(raw: Any) -> dict[str, int] | None:
    """把 relay 的 usage 归一化为 {prompt_tokens, completion_tokens, total_tokens}。"""
    if not isinstance(raw, dict):
        return None
    pt = raw.get("prompt_tokens")
    ct = raw.get("completion_tokens")
    tt = raw.get("total_tokens")
    if pt is None and ct is None and tt is None:
        return None
    pt_i = int(pt or 0)
    ct_i = int(ct or 0)
    tt_i = int(tt or (pt_i + ct_i))
    return {"prompt_tokens": pt_i, "completion_tokens": ct_i, "total_tokens": tt_i}


HTML_SYSTEM_PROMPT = """你是一个单文件前端小应用生成器。请严格遵守以下规则：
1. 只输出完整的单个 HTML5 文档（以 `<!DOCTYPE html>` 开头，以 `</html>` 结尾），不要附带任何 Markdown 解释文字或代码块围栏。
2. 所有 CSS 写在 `<style>` 内，所有 JS 写在 `<script>` 内。
3. 严禁引用任何外部 HTTP/HTTPS CDN 链接（`<script src="http...">`、`<link href="http...">`、CSS `@import url(http...)` 一律禁止）。
4. 允许且仅允许引用以下同源本地基础库：
   - `<link rel="stylesheet" href="/static/vendor/pico.min.css">`（Pico.css v2.1.1 classless）
   - `<script src="/static/vendor/chart.umd.min.js"></script>`（Chart.js，仅需要图表时引入）
5. 界面简洁实用、中文文案清晰；必须做移动端适配（手机是主要使用场景）：
   - `<head>` 里必须有 `<meta name="viewport" content="width=device-width, initial-scale=1.0">`；
   - 布局用流式/弹性布局，窄屏（<=768px）时单列排布，禁止出现横向滚动条（表格除外）；
   - 表格必须包在横向可滚动容器里（`<div style="overflow-x:auto"><table>...</table></div>`），列宽自适应，手机上能左右滑动查看；
   - 按钮、输入框等可点元素高度不小于 44px，字号不小于 14px；
   - 日期时间只显示日期部分（如 2026-11-23），不要输出完整 ISO 时间戳。"""

SCHEMA_SYSTEM_PROMPT = """你是一个轻量数据应用 Schema 设计器。根据用户需求输出纯 JSON（不要 Markdown 围栏，不要注释）：
{
  "tables": [
    {
      "name": "逻辑表名（仅小写字母、数字、下划线，以字母开头，如 expenses）",
      "label": "中文显示名",
      "fields": [
        {"name": "字段名（仅小写字母、数字、下划线，以字母开头）", "label": "中文名", "type": "text|number|bool|date|select|email|url", "required": true},
        {"name": "category", "label": "分类", "type": "select", "options": ["餐饮", "交通", "日用"], "required": true}
      ]
    }
  ]
}
硬性约束：
1. 最多 3 张表，每张表最多 20 个字段。
2. 字段类型只允许：text, number, bool, date, select, email, url（禁止 file 与 relation）。
3. select 类型必须带 options 数组（2 到 20 个选项）。
4. 严禁使用保留字段名：id, created, updated, collectionId, collectionName, expand。"""

APP_PAGE_SYSTEM_PROMPT = """你是一个基于 AppDB SDK 的单文件轻应用生成器。请严格遵守以下规则：
1. 只输出完整的单个 HTML5 文档（以 `<!DOCTYPE html>` 开头，以 `</html>` 结尾），不要附带 Markdown 解释或代码块围栏。
2. 严禁引用任何 http(s):// 外链。同源本地库仅允许：
   - `<link rel="stylesheet" href="/static/vendor/pico.min.css">`
   - `<script src="/static/vendor/chart.umd.min.js"></script>`（可选）
   - `<script src="/static/apphub-db.js"></script>`（必引，提供全局 `AppDB`）
3. 禁止使用 `localStorage` 和 `sessionStorage`，所有持久化数据一律通过 `AppDB` 的 4 个方法读写：
   - `await AppDB.list(table, { filter: [{ field, op, value }], sort: [{ field, dir: 'DESC' }], page: 1, perPage: 30 })` -> 返回 `{ items, page, perPage, totalItems, totalPages }`
   - `await AppDB.create(table, data)` -> 返回新建记录（含 id）
   - `await AppDB.update(table, id, data)` -> 返回更新后记录
   - `await AppDB.remove(table, id)` -> 删除记录
4. `table` 参数必须严格使用给定 schema 中的**逻辑表名**（不要加 `draft_` 前缀）。
5. filter 的 `op` 仅限 `=, !=, <, <=, >, >=, like`；filter/sort 的 `field` 只能使用 schema 字段或 `id`, `created`, `updated`；sort 的 `dir` 仅限 `ASC` 或 `DESC`。
6. 注意类型匹配：number 字段传数字（不要传字符串），bool 字段传布尔值，select 字段只能传 schema 定义的 options 之一。
7. 必须做移动端适配（手机是主要使用场景）：
   - `<head>` 里必须有 `<meta name="viewport" content="width=device-width, initial-scale=1.0">`；
   - 布局用流式/弹性布局，窄屏（<=768px）时单列排布，禁止出现横向滚动条（表格除外）；
   - 表格必须包在横向可滚动容器里（`<div style="overflow-x:auto"><table>...</table></div>`），列宽自适应，手机上能左右滑动查看；
   - 按钮、输入框等可点元素高度不小于 44px，字号不小于 14px；
   - 日期只显示日期部分（如 2026-11-23），不要输出完整 ISO 时间戳（如 2026-11-23 00:00:00.000Z）；
   - 删除、确认类操作不要用原生 confirm()/alert() 对话框（部分浏览器环境弹不出），改用页面内两步确认（点一下变“确认删除？”，3 秒内再点才执行）或行内确认。"""


def _is_rate_limit(exc: BaseException) -> bool:
    """是否上游 429 限流。限流时不再用同一模型重试（会一直被拒还占着连接），
    直接交给上层降级到默认模型；若默认模型也被限流，直接报错。"""
    return "429" in str(exc)


class ApiRelayClient:
    """OpenAI 兼容接口的 apirelay（Gemini）客户端。"""

    def __init__(
        self,
        relay_url: str,
        api_key: str,
        default_model: str = "vertex/gemini-3.8-flash",
        max_output_tokens: int = 32000,
        timeout: float = 90.0,
    ) -> None:
        self.relay_url = relay_url
        self.api_key = api_key
        self.default_model = default_model
        self.max_output_tokens = max_output_tokens
        self._http = httpx.Client(timeout=timeout, trust_env=False)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _payload(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: str,
        temperature: float,
        stream: bool,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "temperature": temperature,
            "max_tokens": self.max_output_tokens,
            "stream": stream,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if stream:
            # 让 relay 在流结束时附带 usage（末 chunk 的 usage 字段）
            payload["stream_options"] = {"include_usage": True}
        return payload

    def _chat_once(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: str,
        temperature: float,
        on_progress: ProgressCallback | None = None,
    ) -> AIGenerationResult:
        """一次性 POST（流式失败时的回落路径）。"""
        payload = self._payload(
            system_prompt, user_prompt, model=model, temperature=temperature, stream=False
        )
        resp = self._http.post(self.relay_url, headers=self._headers(), json=payload)
        if resp.status_code >= 400:
            raise RuntimeError(f"apirelay 调用失败: HTTP {resp.status_code} {resp.text[:300]}")
        body = resp.json()
        choices = body.get("choices") or []
        if not choices:
            raise RuntimeError("apirelay 返回空 choices")
        choice = choices[0]
        raw_content = (choice.get("message") or {}).get("content") or ""
        finish_reason = str(choice.get("finish_reason") or "stop")
        if on_progress is not None:
            on_progress(len(raw_content))
        return AIGenerationResult(
            content=strip_code_fence(raw_content),
            finish_reason=finish_reason,
            model=model,
            usage=normalize_usage(body.get("usage")),
        )

    def _chat_stream(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: str,
        temperature: float,
        on_progress: ProgressCallback | None = None,
    ) -> AIGenerationResult:
        """SSE 流式输出：逐 chunk 累积 delta.content，节流回调 on_progress；末 chunk 取 usage。"""
        payload = self._payload(
            system_prompt, user_prompt, model=model, temperature=temperature, stream=True
        )
        parts: list[str] = []
        total_chars = 0
        finish_reason = "stop"
        usage: dict[str, int] | None = None
        last_cb_time = 0.0
        last_cb_chars = 0

        def _maybe_emit(force: bool = False) -> None:
            nonlocal last_cb_time, last_cb_chars
            if on_progress is None:
                return
            now = time.monotonic()
            if force or (total_chars - last_cb_chars >= 500) or (now - last_cb_time >= 0.5):
                on_progress(total_chars)
                last_cb_time = now
                last_cb_chars = total_chars

        with self._http.stream(
            "POST", self.relay_url, headers=self._headers(), json=payload
        ) as resp:
            if resp.status_code >= 400:
                detail = resp.read().decode("utf-8", "replace")[:300]
                raise RuntimeError(f"apirelay 调用失败: HTTP {resp.status_code} {detail}")
            for line in resp.iter_lines():
                if not line:
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                # include_usage 时 usage 在末 chunk（choices 可能为空）
                maybe_usage = normalize_usage(chunk.get("usage"))
                if maybe_usage is not None:
                    usage = maybe_usage
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                delta = choice.get("delta") or {}
                piece = delta.get("content") or ""
                if piece:
                    parts.append(piece)
                    total_chars += len(piece)
                    _maybe_emit()
                fr = choice.get("finish_reason")
                if fr:
                    finish_reason = str(fr)

        content = "".join(parts)
        if not content:
            raise RuntimeError("apirelay 流式输出为空")
        _maybe_emit(force=True)
        return AIGenerationResult(
            content=strip_code_fence(content),
            finish_reason=finish_reason,
            model=model,
            usage=usage,
        )

    def _chat_with_model(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: str,
        temperature: float,
        on_progress: ProgressCallback | None = None,
        stream: bool = True,
    ) -> AIGenerationResult:
        """用指定模型调一次：流式优先，流式失败回落到一次性 POST。
        但 429 限流不回落——同一模型再发一次只会被再拒一次，直接抛给上层降级。"""
        if stream:
            try:
                return self._chat_stream(
                    system_prompt,
                    user_prompt,
                    model=model,
                    temperature=temperature,
                    on_progress=on_progress,
                )
            except Exception as exc:
                if _is_rate_limit(exc):
                    raise
                # 其他流式失败：回落到一次性 POST（不断言具体原因，避免把一次网络抖动变成整体失败）
                pass
        return self._chat_once(
            system_prompt,
            user_prompt,
            model=model,
            temperature=temperature,
            on_progress=on_progress,
        )

    def _chat(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: str | None = None,
        temperature: float = 0.2,
        on_progress: ProgressCallback | None = None,
        stream: bool = True,
    ) -> AIGenerationResult:
        use_model = model or self.default_model
        try:
            return self._chat_with_model(
                system_prompt,
                user_prompt,
                model=use_model,
                temperature=temperature,
                on_progress=on_progress,
                stream=stream,
            )
        except Exception as exc:
            # 429 限流：不再重试同一模型，降级到默认模型（3.8 Flash）只试一次；
            # 若已是默认模型或降级也失败，直接报错，不再循环请求。
            if _is_rate_limit(exc) and use_model != self.default_model:
                return self._chat_with_model(
                    system_prompt,
                    user_prompt,
                    model=self.default_model,
                    temperature=temperature,
                    on_progress=on_progress,
                    stream=stream,
                )
            raise

    def generate_html(
        self,
        prompt: str,
        *,
        model: str | None = None,
        previous_html: str | None = None,
        edit_instruction: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> AIGenerationResult:
        if previous_html and edit_instruction:
            user_prompt = (
                f"原始需求：{prompt}\n\n"
                f"上一版完整 HTML：\n{previous_html}\n\n"
                f"本次增量修改指令：{edit_instruction}\n"
                "请在保留原有可用功能的基础上完成修改，输出完整单文件 HTML。"
            )
        else:
            user_prompt = f"请按以下需求生成单文件 HTML 页面：\n{prompt}"
        return self._chat(HTML_SYSTEM_PROMPT, user_prompt, model=model, on_progress=on_progress)

    def generate_schema(
        self,
        prompt: str,
        *,
        model: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> tuple[dict[str, Any], AIGenerationResult]:
        user_prompt = f"用户应用需求：\n{prompt}\n\n请只返回符合规范的 JSON Schema。"
        res = self._chat(SCHEMA_SYSTEM_PROMPT, user_prompt, model=model, temperature=0.1, on_progress=on_progress)
        try:
            parsed = json.loads(res.content)
        except json.JSONDecodeError as exc:
            raise ValueError(f"AI 返回的 Schema 不是合法 JSON: {exc}") from exc
        return parsed, res

    def generate_app_page(
        self,
        prompt: str,
        schema: dict[str, Any],
        *,
        model: str | None = None,
        previous_html: str | None = None,
        edit_instruction: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> AIGenerationResult:
        schema_json = json.dumps(schema, ensure_ascii=False, indent=2)
        if previous_html and edit_instruction:
            user_prompt = (
                f"原始需求：{prompt}\n\n"
                f"已确认落库的数据 Schema（必须严格匹配）：\n{schema_json}\n\n"
                f"上一版完整 HTML：\n{previous_html}\n\n"
                f"本次增量修改指令：{edit_instruction}\n"
                "请在上一版基础上完成修改，输出完整单文件 HTML。"
            )
        else:
            user_prompt = (
                f"应用需求：{prompt}\n\n"
                f"已确认落库的数据 Schema（必须严格匹配）：\n{schema_json}\n\n"
                "请生成完整单文件轻应用 HTML。"
            )
        return self._chat(APP_PAGE_SYSTEM_PROMPT, user_prompt, model=model, on_progress=on_progress)

    def repair_html(
        self,
        broken_html: str,
        errors: list[str],
        *,
        tier: str,
        schema: dict[str, Any] | None = None,
        model: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> AIGenerationResult:
        err_text = "\n".join(f"- {e}" for e in errors)
        sys_prompt = APP_PAGE_SYSTEM_PROMPT if tier == "app" else HTML_SYSTEM_PROMPT
        schema_part = ""
        if schema:
            schema_part = f"\n\n已确认 Schema：\n{json.dumps(schema, ensure_ascii=False, indent=2)}"
        user_prompt = (
            f"以下单文件 HTML 未通过程序化验证，请修复所有报错并输出完整 HTML：\n\n"
            f"验证报错：\n{err_text}{schema_part}\n\n"
            f"待修复 HTML：\n{broken_html}"
        )
        return self._chat(sys_prompt, user_prompt, model=model, temperature=0.1, on_progress=on_progress)
