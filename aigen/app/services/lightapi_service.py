"""第 8 节与第 10 节：lightapi 纯数据面服务。

职责：
- 集合白名单拦截：只放行本项目 `draft_<slug>__*` 表与现有 allowlist；
  PB 系统表与 `gen_projects` / `gen_versions` 一律拒绝（403）。
- 写入层按 schema 强制校验必填、类型与 select 选项（允许 bool False 和 number 0）。
- 查询层调用 query_translator 将统一查询形状翻成 PB filter / sort 串。
"""

from __future__ import annotations

from typing import Any

from ..naming import (
    FORBIDDEN_COLLECTIONS,
    NamingError,
    is_project_physical_table,
    to_physical_table,
    validate_slug,
    validate_table_name,
)
from ..pb_client import PBClientProtocol
from ..query_translator import QueryTranslationError, escape_pb_string, translate_query
from ..schema_validator import (
    RecordValidationError,
    SchemaValidationError,
    get_table_schema,
    validate_record_payload,
)


class AccessDeniedError(PermissionError):
    """命中集合白名单或系统表拦截（HTTP 403）。"""


class NotFoundError(LookupError):
    """项目或表不存在（HTTP 404）。"""


class LightAPIService:
    def __init__(
        self,
        pb: PBClientProtocol,
        *,
        extra_allowlist: frozenset[str] = frozenset(),
    ) -> None:
        self.pb = pb
        self.extra_allowlist = extra_allowlist

    def _get_project_by_slug(self, slug: str) -> dict[str, Any]:
        validate_slug(slug)
        res = self.pb.list_records(
            "gen_projects",
            page=1,
            per_page=1,
            filter_str=f"slug = {escape_pb_string(slug)}",
        )
        items = res.get("items") or []
        if not items:
            raise NotFoundError(f"项目 '{slug}' 不存在")
        return items[0]

    def resolve_and_authorize(self, slug: str, logical_table: str) -> tuple[str, dict[str, Any]]:
        """校验集合白名单并返回 (physical_collection_name, table_schema)。"""
        # 显式拦截系统表与 gen_* 表
        if (
            logical_table in FORBIDDEN_COLLECTIONS
            or logical_table.startswith("_")
            or logical_table.startswith("gen_")
        ):
            raise AccessDeniedError(f"禁止访问系统集合或平台元表 '{logical_table}'")

        try:
            validate_slug(slug)
            validate_table_name(logical_table)
        except NamingError as exc:
            raise AccessDeniedError(str(exc)) from exc

        physical_name = to_physical_table(slug, logical_table)
        if physical_name in FORBIDDEN_COLLECTIONS or physical_name.startswith("gen_"):
            raise AccessDeniedError(f"禁止访问集合 '{physical_name}'")

        if not (
            is_project_physical_table(slug, physical_name)
            or physical_name in self.extra_allowlist
        ):
            raise AccessDeniedError(f"集合 '{physical_name}' 不在项目 '{slug}' 白名单内")

        project = self._get_project_by_slug(slug)
        if project.get("tier") != "app":
            raise AccessDeniedError(f"项目 '{slug}' 不是 App 档，不提供数据接口")
        schema = project.get("schema")
        if not isinstance(schema, dict) or not schema.get("tables"):
            raise NotFoundError(f"项目 '{slug}' 尚未确认 schema")

        try:
            table_schema = get_table_schema(schema, logical_table)
        except SchemaValidationError as exc:
            raise AccessDeniedError(f"表 '{logical_table}' 不属于项目 '{slug}' 的已定义 schema") from exc

        return physical_name, table_schema

    def check_direct_collection_access(self, slug: str, physical_name: str) -> None:
        """供底层直连校验：拒绝系统表、gen_* 以及不属于本项目的表。"""
        if (
            physical_name in FORBIDDEN_COLLECTIONS
            or physical_name.startswith("_")
            or physical_name.startswith("gen_")
        ):
            raise AccessDeniedError(f"禁止访问系统集合 '{physical_name}'")
        if physical_name in self.extra_allowlist:
            return
        try:
            if not is_project_physical_table(slug, physical_name):
                raise AccessDeniedError(f"集合 '{physical_name}' 不属于项目 '{slug}'")
        except NamingError as exc:
            raise AccessDeniedError(str(exc)) from exc

    # ---------- CRUD ----------

    def query_records(
        self, slug: str, logical_table: str, query: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        physical_name, table_schema = self.resolve_and_authorize(slug, logical_table)
        translated = translate_query(table_schema, query)
        return self.pb.list_records(
            physical_name,
            page=translated.page,
            per_page=translated.per_page,
            filter_str=translated.pb_filter,
            sort_str=translated.pb_sort,
        )

    def get_record(self, slug: str, logical_table: str, record_id: str) -> dict[str, Any]:
        physical_name, _ = self.resolve_and_authorize(slug, logical_table)
        return self.pb.get_record(physical_name, record_id)

    def create_record(
        self, slug: str, logical_table: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        physical_name, table_schema = self.resolve_and_authorize(slug, logical_table)
        cleaned = validate_record_payload(table_schema, payload, partial=False)
        return self.pb.create_record(physical_name, cleaned)

    def update_record(
        self, slug: str, logical_table: str, record_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        physical_name, table_schema = self.resolve_and_authorize(slug, logical_table)
        cleaned = validate_record_payload(table_schema, payload, partial=True)
        if not cleaned:
            raise RecordValidationError("更新请求未包含任何合法字段")
        return self.pb.update_record(physical_name, record_id, cleaned)

    def delete_record(self, slug: str, logical_table: str, record_id: str) -> None:
        physical_name, _ = self.resolve_and_authorize(slug, logical_table)
        self.pb.delete_record(physical_name, record_id)
