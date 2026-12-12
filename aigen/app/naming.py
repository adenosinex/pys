"""第 4 节：命名规范与物理表名映射。

所有命名规则在此集中定义，严格遵循设计文档 v3：
- 项目 slug：`^[a-z][a-z0-9-]{0,31}$`，且不允许连续两个连字符 `--`
- 逻辑表名：`^[a-z][a-z0-9_]*$`（不以 `_` 开头）
- 物理表名：`draft_<slug_underscore>__<table>`（`-` 统一转 `_`，`draft_` 永久保留）
- 字段名：`^[a-z][a-z0-9_]*$`（不以 `_` 开头），禁止 PB 系统字段黑名单
- 上限：单项目最多 3 个集合，单集合最多 20 个字段
"""

from __future__ import annotations

import re

SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
IDENT_RE = re.compile(r"^[a-z][a-z0-9_]*$")
PB_ID_RE = re.compile(r"^[a-zA-Z0-9]{15}$")

PB_SYSTEM_FIELDS: frozenset[str] = frozenset(
    {
        "id",
        "created",
        "updated",
        "collectionId",
        "collectionName",
        "expand",
    }
)

# 查询层额外允许的系统字段（用于 filter / sort，例如按 created 倒序）
QUERY_SYSTEM_FIELDS: frozenset[str] = frozenset({"id", "created", "updated"})

# 禁止被 lightapi 触碰的平台内部表与 PB 系统表前缀
FORBIDDEN_COLLECTIONS: frozenset[str] = frozenset(
    {
        "gen_projects",
        "gen_versions",
        "users",
        "_superusers",
        "_externalAuths",
        "_mfas",
        "_otps",
        "_authOrigins",
    }
)

MAX_COLLECTIONS_PER_PROJECT = 3
MAX_FIELDS_PER_COLLECTION = 20


class NamingError(ValueError):
    """命名不符合 v3 规范时抛出。"""


def validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise NamingError(
            f"项目 slug '{slug}' 不合法：必须匹配 ^[a-z][a-z0-9-]{{0,31}}$"
        )
    if "--" in slug:
        raise NamingError(
            f"项目 slug '{slug}' 不允许包含连续连字符 '--'（转义后会与分隔符 '__' 冲突）"
        )
    if slug.endswith("-"):
        raise NamingError(f"项目 slug '{slug}' 不允许以连字符 '-' 结尾")
    return slug


def validate_table_name(table: str) -> str:
    if not isinstance(table, str) or not IDENT_RE.match(table):
        raise NamingError(
            f"逻辑表名 '{table}' 不合法：必须匹配 ^[a-z][a-z0-9_]*$ 且不以 '_' 开头"
        )
    if table in FORBIDDEN_COLLECTIONS or table.startswith("gen_") or table.startswith("draft_"):
        raise NamingError(f"逻辑表名 '{table}' 命中系统保留名称或保留前缀")
    return table


def validate_field_name(field: str) -> str:
    if not isinstance(field, str) or not IDENT_RE.match(field):
        raise NamingError(
            f"字段名 '{field}' 不合法：必须匹配 ^[a-z][a-z0-9_]*$ 且不以 '_' 开头"
        )
    if field in PB_SYSTEM_FIELDS:
        raise NamingError(f"字段名 '{field}' 为 PocketBase 系统保留字段，禁止定义")
    return field


def slug_to_prefix(slug: str) -> str:
    """将合法 slug 转为物理表前缀 `draft_<slug_underscore>__`。"""
    validate_slug(slug)
    return f"draft_{slug.replace('-', '_')}__"


def to_physical_table(slug: str, logical_table: str) -> str:
    """生成 PocketBase 物理集合名：`draft_<slug_underscore>__<table>`。"""
    prefix = slug_to_prefix(slug)
    validate_table_name(logical_table)
    return f"{prefix}{logical_table}"


def is_project_physical_table(slug: str, physical_name: str) -> bool:
    """判断物理集合名是否属于指定项目。"""
    prefix = slug_to_prefix(slug)
    if not physical_name.startswith(prefix):
        return False
    logical = physical_name[len(prefix) :]
    try:
        validate_table_name(logical)
        return True
    except NamingError:
        return False


def is_valid_pb_record_id(value: object) -> bool:
    """判断是否为格式合法的 15 位 PocketBase 记录 ID。"""
    return isinstance(value, str) and bool(PB_ID_RE.match(value))
