"""第 5 节与第 7 节：Schema 校验、PB v0.23+ 建表翻译护栏、写入层校验与导入清洗。"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .naming import (
    MAX_COLLECTIONS_PER_PROJECT,
    MAX_FIELDS_PER_COLLECTION,
    NamingError,
    PB_SYSTEM_FIELDS,
    is_valid_pb_record_id,
    to_physical_table,
    validate_field_name,
    validate_slug,
    validate_table_name,
)

ALLOWED_FIELD_TYPES: frozenset[str] = frozenset(
    {"text", "number", "bool", "date", "select", "email", "url"}
)

MIN_SELECT_OPTIONS = 2
MAX_SELECT_OPTIONS = 20

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
URL_RE = re.compile(r"^https?://[^\s]+$", re.IGNORECASE)


class SchemaValidationError(ValueError):
    """Schema 校验失败。"""


class RecordValidationError(ValueError):
    """数据写入或导入逐行校验失败。"""


def normalize_and_validate_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """校验并规范化 App 档 JSON Schema。

    预期结构：
    {
      "tables": [
        {
          "name": "books",
          "fields": [
            {"name": "title", "type": "text", "required": true},
            {"name": "status", "type": "select", "options": ["todo", "done"], "required": false}
          ]
        }
      ]
    }
    """
    if not isinstance(schema, dict):
        raise SchemaValidationError("schema 必须是 JSON 对象")

    tables = schema.get("tables")
    if not isinstance(tables, list) or len(tables) == 0:
        raise SchemaValidationError("schema.tables 必须是非空数组")
    if len(tables) > MAX_COLLECTIONS_PER_PROJECT:
        raise SchemaValidationError(
            f"单个项目最多允许 {MAX_COLLECTIONS_PER_PROJECT} 个集合，当前有 {len(tables)} 个"
        )

    seen_tables: set[str] = set()
    normalized_tables: list[dict[str, Any]] = []

    for idx, table in enumerate(tables):
        if not isinstance(table, dict):
            raise SchemaValidationError(f"tables[{idx}] 必须是对象")
        raw_name = table.get("name")
        try:
            tname = validate_table_name(raw_name)
        except NamingError as exc:
            raise SchemaValidationError(str(exc)) from exc

        if tname in seen_tables:
            raise SchemaValidationError(f"存在重复的逻辑表名: '{tname}'")
        seen_tables.add(tname)

        fields = table.get("fields")
        if not isinstance(fields, list) or len(fields) == 0:
            raise SchemaValidationError(f"表 '{tname}' 的 fields 必须是非空数组")
        if len(fields) > MAX_FIELDS_PER_COLLECTION:
            raise SchemaValidationError(
                f"表 '{tname}' 最多允许 {MAX_FIELDS_PER_COLLECTION} 个字段，当前有 {len(fields)} 个"
            )

        seen_fields: set[str] = set()
        normalized_fields: list[dict[str, Any]] = []
        for fidx, field in enumerate(fields):
            if not isinstance(field, dict):
                raise SchemaValidationError(f"表 '{tname}' 的 fields[{fidx}] 必须是对象")
            raw_fname = field.get("name")
            try:
                fname = validate_field_name(raw_fname)
            except NamingError as exc:
                raise SchemaValidationError(f"表 '{tname}': {exc}") from exc

            if fname in seen_fields:
                raise SchemaValidationError(f"表 '{tname}' 存在重复字段名: '{fname}'")
            seen_fields.add(fname)

            ftype = field.get("type")
            if ftype not in ALLOWED_FIELD_TYPES:
                raise SchemaValidationError(
                    f"表 '{tname}' 字段 '{fname}' 类型 '{ftype}' 不在白名单内"
                    f"（允许：{', '.join(sorted(ALLOWED_FIELD_TYPES))}）"
                )

            required = bool(field.get("required", False))
            norm_field: dict[str, Any] = {
                "name": fname,
                "type": ftype,
                "required": required,
            }
            if field.get("label"):
                norm_field["label"] = str(field["label"])
            if ftype == "number" and field.get("nonzero") is True:
                # 仅在业务明确需要非零正数时才允许开启 PB 原生 required
                norm_field["nonzero"] = True

            if ftype == "select":
                raw_opts = field.get("options") or field.get("values")
                if not isinstance(raw_opts, list):
                    raise SchemaValidationError(
                        f"表 '{tname}' 的 select 字段 '{fname}' 必须提供 options 数组"
                    )
                opts = [str(o).strip() for o in raw_opts if str(o).strip()]
                # 去重保序
                dedup_opts = list(dict.fromkeys(opts))
                if not (MIN_SELECT_OPTIONS <= len(dedup_opts) <= MAX_SELECT_OPTIONS):
                    raise SchemaValidationError(
                        f"表 '{tname}' 的 select 字段 '{fname}' 选项数必须在 "
                        f"{MIN_SELECT_OPTIONS}-{MAX_SELECT_OPTIONS} 之间，当前为 {len(dedup_opts)}"
                    )
                norm_field["options"] = dedup_opts

            normalized_fields.append(norm_field)

        norm_table: dict[str, Any] = {"name": tname, "fields": normalized_fields}
        if table.get("label"):
            norm_table["label"] = str(table["label"])
        normalized_tables.append(norm_table)

    return {"tables": normalized_tables}


def compute_schema_hash(schema: dict[str, Any] | None) -> str:
    """计算规范化 schema 的确定性 SHA-256 哈希，用于版本回滚比对。"""
    if not schema:
        return ""
    canonical = json.dumps(schema, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def field_to_pb_definition(field: dict[str, Any]) -> dict[str, Any]:
    """将单个 AI 字段翻译为 PocketBase v0.23+ `fields` 条目，强制执行建表护栏：

    1. bool 字段永远强制 `required: false`（PB 将 false 视为空值）。
    2. number 字段默认 `required: false`（PB 将 0 视为空值），仅明确 `nonzero: true` 时开启。
    3. select 字段显式写死 `maxSelect: 1`（单选）。
    4. 必填语义统一由 lightapi 写入层按 schema 校验，PB 侧不依赖 required 拦截。
    """
    ftype = field["type"]
    pb_field: dict[str, Any] = {
        "name": field["name"],
        "type": ftype,
        "required": False,
    }
    if ftype == "bool":
        pb_field["required"] = False
    elif ftype == "number":
        pb_field["required"] = bool(field.get("nonzero") is True)
    elif ftype == "select":
        pb_field["values"] = list(field["options"])
        pb_field["maxSelect"] = 1
        pb_field["required"] = False
    else:
        # text / date / email / url：统一在 lightapi 写入层校验必填，PB 侧保持 required=False
        pb_field["required"] = False

    return pb_field


def table_to_pb_collection_payload(slug: str, table: dict[str, Any]) -> dict[str, Any]:
    """生成 PocketBase v0.23+ `POST /api/collections` 请求体。"""
    validate_slug(slug)
    physical_name = to_physical_table(slug, table["name"])
    pb_fields = [field_to_pb_definition(f) for f in table["fields"]]
    return {
        "name": physical_name,
        "type": "base",
        "fields": pb_fields,
        # 新建表默认仅超级用户可访问（API rules 全为 None）
        "listRule": None,
        "viewRule": None,
        "createRule": None,
        "updateRule": None,
        "deleteRule": None,
    }


def get_table_schema(schema: dict[str, Any], logical_table: str) -> dict[str, Any]:
    for t in schema.get("tables", []):
        if t["name"] == logical_table:
            return t
    raise SchemaValidationError(f"schema 中不存在逻辑表 '{logical_table}'")


def _validate_single_value(field: dict[str, Any], value: Any) -> Any:
    fname = field["name"]
    ftype = field["type"]
    required = bool(field.get("required", False))

    if value is None:
        if required:
            raise RecordValidationError(f"字段 '{fname}' 为必填项，不能为空")
        return None

    if ftype == "text":
        if not isinstance(value, str):
            raise RecordValidationError(f"字段 '{fname}' 需要 text 字符串")
        if required and value.strip() == "":
            raise RecordValidationError(f"字段 '{fname}' 为必填项，不能为空字符串")
        return value

    if ftype == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RecordValidationError(f"字段 '{fname}' 需要数字（不允许布尔或字符串）")
        if field.get("nonzero") is True and value == 0:
            raise RecordValidationError(f"字段 '{fname}' 要求非零数字")
        return value

    if ftype == "bool":
        if not isinstance(value, bool):
            raise RecordValidationError(f"字段 '{fname}' 需要布尔值 true/false")
        return value

    if ftype == "date":
        if not isinstance(value, str):
            raise RecordValidationError(f"字段 '{fname}' 需要日期时间字符串")
        if required and value.strip() == "":
            raise RecordValidationError(f"字段 '{fname}' 为必填项，不能为空")
        return value

    if ftype == "select":
        if not isinstance(value, str):
            raise RecordValidationError(f"字段 '{fname}' 需要单选字符串")
        if value == "":
            if required:
                raise RecordValidationError(f"字段 '{fname}' 为必填单选项")
            return ""
        options = field.get("options", [])
        if value not in options:
            raise RecordValidationError(
                f"字段 '{fname}' 的值 '{value}' 不在允许选项中（{', '.join(options)}）"
            )
        return value

    if ftype == "email":
        if not isinstance(value, str):
            raise RecordValidationError(f"字段 '{fname}' 需要邮箱字符串")
        if value == "":
            if required:
                raise RecordValidationError(f"字段 '{fname}' 为必填邮箱")
            return ""
        if not EMAIL_RE.match(value):
            raise RecordValidationError(f"字段 '{fname}' 邮箱格式无效: '{value}'")
        return value

    if ftype == "url":
        if not isinstance(value, str):
            raise RecordValidationError(f"字段 '{fname}' 需要 URL 字符串")
        if value == "":
            if required:
                raise RecordValidationError(f"字段 '{fname}' 为必填 URL")
            return ""
        if not URL_RE.match(value):
            raise RecordValidationError(f"字段 '{fname}' URL 格式无效（需 http/https）: '{value}'")
        return value

    raise RecordValidationError(f"未知字段类型: {ftype}")


def validate_record_payload(
    table_schema: dict[str, Any],
    payload: dict[str, Any],
    *,
    partial: bool = False,
    allow_system_id: bool = False,
) -> dict[str, Any]:
    """在 lightapi 写入层或导入层按 schema 校验记录。

    - 只接受 schema 白名单内的字段（写入白名单 = schema 字段）。
    - `partial=False`（创建/导入）时检查所有必填字段是否存在且非空（允许 bool False 和 number 0）。
    - `partial=True`（PATCH 更新）时仅校验传入的字段。
    - `allow_system_id=True`（导入模式）时自动剥离系统元字段，并保留合法 15 位 `id`。
    """
    if not isinstance(payload, dict):
        raise RecordValidationError("记录必须是 JSON 对象")

    field_map = {f["name"]: f for f in table_schema["fields"]}
    cleaned: dict[str, Any] = {}

    if allow_system_id:
        raw_id = payload.get("id")
        if is_valid_pb_record_id(raw_id):
            cleaned["id"] = raw_id

    for key, val in payload.items():
        if key in PB_SYSTEM_FIELDS:
            if allow_system_id:
                continue  # 导入时自动剥离系统元字段
            raise RecordValidationError(f"禁止直接写入系统字段 '{key}'")
        if key not in field_map:
            if allow_system_id:
                continue  # 导入时忽略新 schema 不再定义的旧字段
            raise RecordValidationError(f"字段 '{key}' 不在表 '{table_schema['name']}' 的 schema 白名单内")
        cleaned[key] = _validate_single_value(field_map[key], val)

    if not partial:
        for fname, fdef in field_map.items():
            if fname not in cleaned:
                if fdef.get("required"):
                    raise RecordValidationError(f"缺少必填字段 '{fname}'")

    return cleaned


def diff_optional_add_fields(
    old_table: dict[str, Any], new_fields: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """校验快车道改 schema（纯新增可选字段）。

    规则：
    - 新增字段名不能与旧字段冲突
    - 所有新增字段必须 `required=False`（可选）
    - 总字段数不超过 MAX_FIELDS_PER_COLLECTION
    """
    existing_names = {f["name"] for f in old_table["fields"]}
    if not new_fields:
        raise SchemaValidationError("快车道 add-field 至少需要提供一个新字段")

    # 借用 normalize_and_validate_schema 校验新字段自身格式
    temp_schema = normalize_and_validate_schema(
        {"tables": [{"name": old_table["name"], "fields": old_table["fields"] + new_fields}]}
    )
    validated_all = temp_schema["tables"][0]["fields"]
    added = [f for f in validated_all if f["name"] not in existing_names]

    if len(added) != len(new_fields):
        raise SchemaValidationError("新增字段中包含已存在的字段名")

    for f in added:
        if f.get("required"):
            raise SchemaValidationError(
                f"快车道仅允许新增可选字段，字段 '{f['name']}' 为必填，请改用破坏性变更流程"
            )
    return added
