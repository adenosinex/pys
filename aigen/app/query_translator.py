"""第 5 节与第 10 节：lightapi 查询映射与安全翻译。

前端统一查询形状：
{
  "filter": [{"field": "amount", "op": ">=", "value": 100}],
  "sort": [{"field": "created", "dir": "DESC"}],
  "page": 1,
  "perPage": 30
}

关键安全与对齐规则：
- 查询白名单 = schema 字段 ∪ {id, created, updated}
- op 枚举：=, !=, <, <=, >, >=, like（like 翻译为 PB 的 ~）
- sort dir 仅限 ASC / DESC（ASC -> field，DESC -> -field）
- page >= 1，perPage 默认 30、上限 500（PB 无 offset）
- 过滤转义按类型区分：
  - 字符串类（text/select/date/email/url 以及 id/created/updated）：单引号包裹，先转义 `\` 再转义 `'`
  - number：校验为 int/float（拒绝 bool），不加引号拼入
  - bool：校验为 bool，不加引号拼入（true/false）
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .naming import QUERY_SYSTEM_FIELDS

OP_MAP: dict[str, str] = {
    "=": "=",
    "!=": "!=",
    "<": "<",
    "<=": "<=",
    ">": ">",
    ">=": ">=",
    "like": "~",
}

STRING_LIKE_TYPES: frozenset[str] = frozenset({"text", "select", "date", "email", "url"})
DEFAULT_PAGE = 1
DEFAULT_PER_PAGE = 30
MAX_PER_PAGE = 500


class QueryTranslationError(ValueError):
    """查询参数非法或触碰白名单之外的字段。"""


@dataclass(frozen=True)
class TranslatedQuery:
    pb_filter: str
    pb_sort: str
    page: int
    per_page: int


def escape_pb_string(value: str) -> str:
    """PB filter 字符串字面量转义：先转义反斜杠 `\\`，再转义单引号 `'`。"""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _format_filter_value(field: str, field_type: str, op: str, value: Any) -> str:
    if field_type == "number":
        if op == "like":
            raise QueryTranslationError(f"number 字段 '{field}' 不支持 like 操作")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise QueryTranslationError(f"number 字段 '{field}' 的过滤值必须是数字")
        return str(value)

    if field_type == "bool":
        if op not in ("=", "!="):
            raise QueryTranslationError(f"bool 字段 '{field}' 仅支持 '=' 或 '!='")
        if not isinstance(value, bool):
            raise QueryTranslationError(f"bool 字段 '{field}' 的过滤值必须是布尔值")
        return "true" if value else "false"

    # 字符串类与系统字段（id, created, updated）
    if not isinstance(value, str):
        raise QueryTranslationError(f"字符串类字段 '{field}' 的过滤值必须是字符串")
    return escape_pb_string(value)


def translate_query(table_schema: dict[str, Any], query: dict[str, Any] | None) -> TranslatedQuery:
    """将前端统一查询对象安全翻译为 PocketBase 查询参数。"""
    q = query or {}
    if not isinstance(q, dict):
        raise QueryTranslationError("查询体必须是 JSON 对象")

    if "offset" in q:
        raise QueryTranslationError("不支持 offset，请使用 page（从 1 起）与 perPage")

    # 构建查询白名单：schema 字段 ∪ {id, created, updated}
    field_types: dict[str, str] = {f["name"]: f["type"] for f in table_schema["fields"]}
    for sys_field in QUERY_SYSTEM_FIELDS:
        field_types[sys_field] = "text"

    # 1. filter 翻译
    raw_filters = q.get("filter") or []
    if not isinstance(raw_filters, list):
        raise QueryTranslationError("filter 必须是数组")

    filter_parts: list[str] = []
    for idx, cond in enumerate(raw_filters):
        if not isinstance(cond, dict):
            raise QueryTranslationError(f"filter[{idx}] 必须是对象")
        field = cond.get("field")
        op = cond.get("op")
        if field not in field_types:
            raise QueryTranslationError(f"filter 字段 '{field}' 不在查询白名单内")
        if op not in OP_MAP:
            raise QueryTranslationError(
                f"filter 操作符 '{op}' 非法，允许：{', '.join(OP_MAP.keys())}"
            )
        if "value" not in cond:
            raise QueryTranslationError(f"filter[{idx}] 缺少 value")

        pb_op = OP_MAP[op]
        formatted_val = _format_filter_value(field, field_types[field], op, cond["value"])
        filter_parts.append(f"{field} {pb_op} {formatted_val}")

    pb_filter = " && ".join(filter_parts)

    # 2. sort 翻译
    raw_sort = q.get("sort") or []
    if not isinstance(raw_sort, list):
        raise QueryTranslationError("sort 必须是数组")

    sort_parts: list[str] = []
    for idx, item in enumerate(raw_sort):
        if not isinstance(item, dict):
            raise QueryTranslationError(f"sort[{idx}] 必须是对象")
        field = item.get("field")
        direction = str(item.get("dir", "ASC")).upper()
        if field not in field_types:
            raise QueryTranslationError(f"sort 字段 '{field}' 不在查询白名单内")
        if direction not in ("ASC", "DESC"):
            raise QueryTranslationError(f"sort dir '{direction}' 非法，仅允许 ASC 或 DESC")
        # 本机 PocketBase 0.42.2 对 sort=created/updated 返回 400；
        # 记录 id 按时间递增生成，故 created/updated 排序改走 id（语义：最新在前/在后）。
        if field in ("created", "updated"):
            field = "id"
        sort_parts.append(field if direction == "ASC" else f"-{field}")

    pb_sort = ",".join(sort_parts)

    # 3. page / perPage 强转正整数并封顶
    raw_page = q.get("page", DEFAULT_PAGE)
    raw_per_page = q.get("perPage", DEFAULT_PER_PAGE)
    try:
        if isinstance(raw_page, bool) or isinstance(raw_per_page, bool):
            raise ValueError("bool not allowed")
        page = int(raw_page)
        per_page = int(raw_per_page)
    except (TypeError, ValueError) as exc:
        raise QueryTranslationError("page 与 perPage 必须是正整数") from exc

    if page < 1:
        page = 1
    if per_page < 1:
        per_page = DEFAULT_PER_PAGE
    if per_page > MAX_PER_PAGE:
        per_page = MAX_PER_PAGE

    return TranslatedQuery(
        pb_filter=pb_filter,
        pb_sort=pb_sort,
        page=page,
        per_page=per_page,
    )
