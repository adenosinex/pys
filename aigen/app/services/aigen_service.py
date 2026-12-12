"""第 3、7、8、13 节：aigen 控制面 + DDL 核心服务。

覆盖全部核心流程：
- HTML 档：`generate_html_project`（生成 -> 截断检测 -> 验证 -> 最多 3 轮自动修复 -> 落盘版本）
- App 档两阶段：
  1. `generate_schema`（仅出 JSON Schema 草稿，不生成页面）
  2. `provision_project`（校验确认后的 Schema，在主库 PB 建 `draft_<slug>__*` 表）
  3. `generate_app_page`（基于已确认落库 Schema 生成页面 -> 验证 -> 数据冒烟测试 -> 最多 3 轮修复 -> 落盘版本）
- 手动单轮修复：`repair_page`
- 预览渲染：`get_preview_html`（注入 `<base>`、`<meta>`、内存版 storage polyfill）
- 部署：`deploy_project`（注入 `<meta name="apphub-project">`、输出文件、登记微书签、写回 `page_ref`）
- 改 Schema：`change_schema`
  - `mode="add-field"`（快车道：仅新增可选字段，直接 PATCH PB 集合追加字段，不导出不重建）
  - `mode="destructive"`（破坏性变更：导出旧数据 + 服务端自动落盘备份 + 删表重建空集合 + 更新项目 schema）
- 导入：`import_records`（剥离系统元字段，保留合法 15 位 id，逐行校验，跳过报错行并返回明细）
- 稳定发布：`publish_project`（仅改 `gen_projects.status = "stable"`，不搬数据、不改表名）
- 版本回滚：`rollback_version`
  - HTML 档：任意版本直接回滚
  - App 档：仅当目标版本 `schema_hash == 当前线上 schema_hash` 时允许直接回滚页面快照；
    否则若传 `regenerate=True` 则复用目标版本 `prompt`/`edit_instruction` 基于当前 schema 重新生成，
    否则直接拒绝并说明原因
- 级联删除：`delete_project`（删全部 `draft_<slug>__*` 集合 + 删 gen_versions + 删 gen_projects + 删本地文件与微书签）
- 自动部署：`generate_html_project` / `generate_app_page` / `rollback_version` 默认 `auto_deploy=True`，验证通过后自动部署并记微书签（控制台一键“生成并自动部署”）
- 独立临时预览：`create_temp_preview` / `render_temp_preview`（新标签页打开，30 分钟有效；渲染用相对 api-base `/web/aigen`，与部署页一致）
"""

from __future__ import annotations

import secrets
import time
from typing import Any

from ..ai_client import AIClientProtocol, ProgressCallback
from ..config import Settings
from ..html_injector import prepare_deployed_html, prepare_preview_html
from ..naming import (
    slug_to_prefix,
    to_physical_table,
    validate_slug,
)
from ..pb_client import PBClientProtocol
from ..query_translator import escape_pb_string
from ..schema_validator import (
    RecordValidationError,
    SchemaValidationError,
    compute_schema_hash,
    diff_optional_add_fields,
    field_to_pb_definition,
    get_table_schema,
    normalize_and_validate_schema,
    table_to_pb_collection_payload,
    validate_record_payload,
)
from ..storage import LocalStorage
from ..validator import ValidationReport, run_data_smoke_test, validate_generated_page
from .lightapi_service import LightAPIService, NotFoundError


class ConflictError(RuntimeError):
    """业务状态冲突（HTTP 409）。"""


def _accumulate_usage(total: dict[str, int], result: Any) -> dict[str, int]:
    """把一次 AI 调用的 usage 累加进 total（无 usage 时原样返回）。"""
    u = getattr(result, "usage", None)
    if not isinstance(u, dict):
        return total
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        total[k] = total.get(k, 0) + int(u.get(k) or 0)
    return total


def _estimate_usage(prompt: str, html_text: str) -> dict[str, int]:
    """relay 没给 usage 时的估算：tokens ≈ 字符数 / 4。

    输入按用户 prompt + 约 1000 字符系统提示词估算，输出按最终 HTML 长度估算。
    仅为近似值，调用方须标注 usage_estimated=True。
    """
    prompt_tokens = (len(prompt) + 1000) // 4
    completion_tokens = len(html_text) // 4
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }


TEMP_PREVIEW_TTL_SECONDS = 1800  # 临时预览链接有效期 30 分钟


class AigenService:
    def __init__(
        self,
        settings: Settings,
        pb: PBClientProtocol,
        ai: AIClientProtocol,
        storage: LocalStorage,
        lightapi: LightAPIService,
    ) -> None:
        self.settings = settings
        self.pb = pb
        self.ai = ai
        self.storage = storage
        self.lightapi = lightapi
        # 临时预览令牌表：token -> {"slug": str, "version": int, "expires_at": float}
        self._temp_previews: dict[str, dict[str, Any]] = {}

    # ---------- 项目与版本查询 ----------

    def list_projects(self) -> list[dict[str, Any]]:
        # 本机 PocketBase 0.42.2 对 sort=created/updated 返回 400；id 按时间递增，-id 即最新在前。
        return self.pb.get_all_records("gen_projects", sort_str="-id")

    def get_project_by_slug(self, slug: str) -> dict[str, Any] | None:
        validate_slug(slug)
        res = self.pb.list_records(
            "gen_projects",
            page=1,
            per_page=1,
            filter_str=f"slug = {escape_pb_string(slug)}",
        )
        items = res.get("items") or []
        return items[0] if items else None

    def require_project(self, slug: str) -> dict[str, Any]:
        proj = self.get_project_by_slug(slug)
        if not proj:
            raise NotFoundError(f"项目 '{slug}' 不存在")
        return proj

    def list_versions(self, project_id: str) -> list[dict[str, Any]]:
        return self.pb.get_all_records(
            "gen_versions",
            filter_str=f"project = {escape_pb_string(project_id)}",
            sort_str="-version",
        )

    def get_project_detail(self, slug: str) -> dict[str, Any]:
        proj = self.require_project(slug)
        versions = self.list_versions(proj["id"])
        latest_html = ""
        if versions and versions[0].get("page_path"):
            try:
                latest_html = self.storage.read_version_html(versions[0]["page_path"])
            except FileNotFoundError:
                latest_html = ""
        return {
            "project": proj,
            "current_schema_hash": compute_schema_hash(proj.get("schema")),
            "versions": versions,
            "latest_html": latest_html,
        }

    def _upsert_project(
        self,
        slug: str,
        *,
        tier: str,
        prompt: str,
        model: str,
        schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        existing = self.get_project_by_slug(slug)
        if existing:
            if existing.get("tier") != tier:
                raise ConflictError(
                    f"项目 '{slug}' 已存在且档位为 '{existing.get('tier')}'，无法切换为 '{tier}'"
                )
            next_pv = int(existing.get("prompt_version") or 0) + 1
            patch: dict[str, Any] = {
                "prompt": prompt,
                "prompt_version": next_pv,
                "model": model,
            }
            if schema is not None:
                patch["schema"] = schema
            return self.pb.update_record("gen_projects", existing["id"], patch)

        payload: dict[str, Any] = {
            "slug": slug,
            "tier": tier,
            "prompt": prompt,
            "prompt_version": 1,
            "schema": schema or {},
            "page_ref": "",
            "model": model,
            "status": "draft",
        }
        return self.pb.create_record("gen_projects", payload)

    def _save_version_record(
        self,
        project: dict[str, Any],
        *,
        prompt: str,
        schema: dict[str, Any] | None,
        html_content: str,
        model: str,
        parent_version: int = 0,
        edit_instruction: str = "",
    ) -> dict[str, Any]:
        versions = self.list_versions(project["id"])
        next_ver = (int(versions[0]["version"]) + 1) if versions else 1
        page_path, page_hash = self.storage.save_version_html(
            project["slug"], next_ver, html_content
        )
        record = {
            "project": project["id"],
            "version": next_ver,
            "parent_version": parent_version,
            "edit_instruction": edit_instruction,
            "prompt": prompt,
            "schema": schema or {},
            "schema_hash": compute_schema_hash(schema),
            "page_path": page_path,
            "page_hash": page_hash,
            "model": model,
        }
        return self.pb.create_record("gen_versions", record)

    # ---------- 内部：验证与最多 3 轮自动修复循环 ----------

    def _validate_with_repair_loop(
        self,
        initial_html: str,
        initial_finish_reason: str,
        *,
        tier: str,
        slug: str,
        schema: dict[str, Any] | None,
        model: str,
        on_progress: ProgressCallback | None = None,
        usage_acc: dict[str, int] | None = None,
    ) -> tuple[str, ValidationReport, int]:
        """执行验证；若未截断且验证失败，喂回 AI 修复，最多 `max_repair_rounds`（默认 3）轮。

        on_progress 收到 "verifying" / "repairing" 哨兵时，任务系统据此切阶段；
        修复轮次的用量累加进 usage_acc。
        """
        if on_progress is not None:
            on_progress("verifying")
        smoke_runner = None
        if tier == "app" and schema:
            smoke_runner = lambda: run_data_smoke_test(
                slug,
                schema,
                create_fn=self.lightapi.create_record,
                query_fn=self.lightapi.query_records,
                update_fn=self.lightapi.update_record,
                delete_fn=self.lightapi.delete_record,
            )

        current_html = initial_html
        report = validate_generated_page(
            current_html,
            tier=tier,
            finish_reason=initial_finish_reason,
            schema=schema,
            node_bin=self.settings.node_bin,
            smoke_runner=smoke_runner,
        )

        # 截断直接中止，绝不白烧 3 轮修复
        if report.ok or report.truncated:
            return current_html, report, 0

        rounds = 0
        for round_idx in range(1, self.settings.max_repair_rounds + 1):
            rounds = round_idx
            if on_progress is not None:
                on_progress("repairing")
            repaired = self.ai.repair_html(
                current_html,
                report.errors,
                tier=tier,
                schema=schema,
                model=model,
                on_progress=on_progress,
            )
            if usage_acc is not None:
                _accumulate_usage(usage_acc, repaired)
            current_html = repaired.content
            report = validate_generated_page(
                current_html,
                tier=tier,
                finish_reason=repaired.finish_reason,
                schema=schema,
                node_bin=self.settings.node_bin,
                smoke_runner=smoke_runner,
            )
            if report.ok or report.truncated:
                break

        return current_html, report, rounds

    # ---------- HTML 档：POST /gen/generate ----------

    def generate_html_project(
        self,
        slug: str,
        prompt: str,
        *,
        model: str | None = None,
        edit_instruction: str = "",
        parent_version: int = 0,
        auto_deploy: bool = True,
        on_progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        validate_slug(slug)
        use_model = model or self.settings.default_model
        existing = self.get_project_by_slug(slug)

        previous_html: str | None = None
        if existing and edit_instruction:
            versions = self.list_versions(existing["id"])
            if parent_version:
                target = next((v for v in versions if int(v["version"]) == parent_version), None)
                if target and target.get("page_path"):
                    previous_html = self.storage.read_version_html(target["page_path"])
            elif versions and versions[0].get("page_path"):
                parent_version = int(versions[0]["version"])
                previous_html = self.storage.read_version_html(versions[0]["page_path"])

        project = self._upsert_project(slug, tier="html", prompt=prompt, model=use_model)
        usage_total: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        gen = self.ai.generate_html(
            prompt,
            model=use_model,
            previous_html=previous_html,
            edit_instruction=edit_instruction or None,
            on_progress=on_progress,
        )
        _accumulate_usage(usage_total, gen)
        final_html, report, repair_rounds = self._validate_with_repair_loop(
            gen.content,
            gen.finish_reason,
            tier="html",
            slug=slug,
            schema=None,
            model=use_model,
            on_progress=on_progress,
            usage_acc=usage_total,
        )
        usage_estimated = usage_total["total_tokens"] == 0
        if usage_estimated:
            usage_total = _estimate_usage(prompt, final_html)
        ver_record = self._save_version_record(
            project,
            prompt=prompt,
            schema=None,
            html_content=final_html,
            model=use_model,
            parent_version=parent_version,
            edit_instruction=edit_instruction,
        )
        deployed = None
        if auto_deploy and report.ok:
            deployed = self.deploy_project(slug, version=int(ver_record["version"]))
            project = deployed["project"]
        return {
            "project": project,
            "version": ver_record,
            "html": final_html,
            "validation": report.to_dict(),
            "repair_rounds": repair_rounds,
            "model": gen.model,
            "usage": usage_total,
            "usage_estimated": usage_estimated,
            "deployed": deployed,
        }

    # ---------- App 档阶段 1：POST /gen/schema ----------

    def generate_schema_draft(
        self,
        slug: str,
        prompt: str,
        *,
        model: str | None = None,
    ) -> dict[str, Any]:
        """App 档阶段 1：只出 JSON schema 草稿，不建表、不生成页面。"""
        validate_slug(slug)
        use_model = model or self.settings.default_model
        raw_schema, _res = self.ai.generate_schema(prompt, model=use_model)
        normalized = normalize_and_validate_schema(raw_schema)
        project = self._upsert_project(
            slug, tier="app", prompt=prompt, model=use_model, schema=normalized
        )
        return {
            "project": project,
            "schema": normalized,
            "schema_hash": compute_schema_hash(normalized),
            "model": _res.model,
        }

    # ---------- App 档阶段 2：POST /gen/provision ----------

    def provision_project(
        self,
        slug: str,
        schema: dict[str, Any],
        *,
        prompt: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """按用户审核确认后的 schema 在主库 PB 建 `draft_<slug>__*` 集合。"""
        validate_slug(slug)
        normalized = normalize_and_validate_schema(schema)
        existing = self.get_project_by_slug(slug)
        use_model = model or (existing.get("model") if existing else None) or self.settings.default_model
        use_prompt = prompt or (existing.get("prompt") if existing else "")

        project = self._upsert_project(
            slug, tier="app", prompt=use_prompt, model=use_model, schema=normalized
        )

        created_collections: list[str] = []
        for table in normalized["tables"]:
            physical_name = to_physical_table(slug, table["name"])
            if self.pb.get_collection(physical_name) is not None:
                raise ConflictError(
                    f"物理集合 '{physical_name}' 已存在，如需改表请使用 /gen/schema-change"
                )
            payload = table_to_pb_collection_payload(slug, table)
            self.pb.create_collection(payload)
            created_collections.append(physical_name)

        return {
            "project": project,
            "schema": normalized,
            "schema_hash": compute_schema_hash(normalized),
            "collections": created_collections,
        }

    # ---------- App 档阶段 3：POST /gen/page ----------

    def generate_app_page(
        self,
        slug: str,
        *,
        prompt: str | None = None,
        model: str | None = None,
        edit_instruction: str = "",
        parent_version: int = 0,
        auto_deploy: bool = True,
        on_progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """基于已确认落库的最终 schema 生成单文件页面，并运行验证与数据冒烟测试。"""
        project = self.require_project(slug)
        if project.get("tier") != "app":
            raise ConflictError(f"项目 '{slug}' 不是 App 档")
        schema = project.get("schema")
        if not isinstance(schema, dict) or not schema.get("tables"):
            raise ConflictError(f"项目 '{slug}' 尚未确认 schema，请先执行 /gen/schema 与 /gen/provision")

        # 确保物理表均已存在
        for table in schema["tables"]:
            phys = to_physical_table(slug, table["name"])
            if self.pb.get_collection(phys) is None:
                raise ConflictError(f"物理表 '{phys}' 尚未建表，请先调用 /gen/provision")

        use_prompt = prompt or project.get("prompt") or ""
        use_model = model or project.get("model") or self.settings.default_model

        previous_html: str | None = None
        if edit_instruction:
            versions = self.list_versions(project["id"])
            if parent_version:
                target = next((v for v in versions if int(v["version"]) == parent_version), None)
                if target and target.get("page_path"):
                    previous_html = self.storage.read_version_html(target["page_path"])
            elif versions and versions[0].get("page_path"):
                parent_version = int(versions[0]["version"])
                previous_html = self.storage.read_version_html(versions[0]["page_path"])

        if prompt and prompt != project.get("prompt"):
            project = self._upsert_project(
                slug, tier="app", prompt=use_prompt, model=use_model, schema=schema
            )

        usage_total: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        gen = self.ai.generate_app_page(
            use_prompt,
            schema,
            model=use_model,
            previous_html=previous_html,
            edit_instruction=edit_instruction or None,
            on_progress=on_progress,
        )
        _accumulate_usage(usage_total, gen)
        final_html, report, repair_rounds = self._validate_with_repair_loop(
            gen.content,
            gen.finish_reason,
            tier="app",
            slug=slug,
            schema=schema,
            model=use_model,
            on_progress=on_progress,
            usage_acc=usage_total,
        )
        usage_estimated = usage_total["total_tokens"] == 0
        if usage_estimated:
            usage_total = _estimate_usage(use_prompt, final_html)
        ver_record = self._save_version_record(
            project,
            prompt=use_prompt,
            schema=schema,
            html_content=final_html,
            model=use_model,
            parent_version=parent_version,
            edit_instruction=edit_instruction,
        )
        deployed = None
        if auto_deploy and report.ok:
            deployed = self.deploy_project(slug, version=int(ver_record["version"]))
            project = deployed["project"]
        return {
            "project": project,
            "version": ver_record,
            "html": final_html,
            "validation": report.to_dict(),
            "repair_rounds": repair_rounds,
            "model": gen.model,
            "usage": usage_total,
            "usage_estimated": usage_estimated,
            "deployed": deployed,
        }

    # ---------- 手动单轮修复：POST /gen/repair ----------

    def repair_page(
        self,
        slug: str,
        *,
        errors: list[str] | None = None,
        model: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        project = self.require_project(slug)
        versions = self.list_versions(project["id"])
        if not versions:
            raise NotFoundError(f"项目 '{slug}' 尚无已生成的页面版本")
        latest = versions[0]
        broken_html = self.storage.read_version_html(latest["page_path"])
        tier = project["tier"]
        schema = project.get("schema") if tier == "app" else None
        use_model = model or project.get("model") or self.settings.default_model

        if not errors:
            pre_report = validate_generated_page(
                broken_html,
                tier=tier,
                schema=schema,
                node_bin=self.settings.node_bin,
            )
            errors = pre_report.errors or ["请检查并修复页面中的潜在错误"]

        repaired = self.ai.repair_html(
            broken_html,
            errors,
            tier=tier,
            schema=schema,
            model=use_model,
            on_progress=on_progress,
        )
        smoke_runner = None
        if tier == "app" and schema:
            smoke_runner = lambda: run_data_smoke_test(
                slug,
                schema,
                create_fn=self.lightapi.create_record,
                query_fn=self.lightapi.query_records,
                update_fn=self.lightapi.update_record,
                delete_fn=self.lightapi.delete_record,
            )
        report = validate_generated_page(
            repaired.content,
            tier=tier,
            finish_reason=repaired.finish_reason,
            schema=schema,
            node_bin=self.settings.node_bin,
            smoke_runner=smoke_runner,
        )
        ver_record = self._save_version_record(
            project,
            prompt=project.get("prompt") or "",
            schema=schema,
            html_content=repaired.content,
            model=use_model,
            parent_version=int(latest["version"]),
            edit_instruction="manual repair",
        )
        usage_total: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        _accumulate_usage(usage_total, repaired)
        usage_estimated = usage_total["total_tokens"] == 0
        if usage_estimated:
            usage_total = _estimate_usage(project.get("prompt") or "", repaired.content)
        return {
            "project": project,
            "version": ver_record,
            "html": repaired.content,
            "validation": report.to_dict(),
            "model": repaired.model,
            "usage": usage_total,
            "usage_estimated": usage_estimated,
        }

    # ---------- 预览与部署 ----------

    def get_preview_html(self, slug: str, *, version: int | None = None) -> str:
        project = self.require_project(slug)
        versions = self.list_versions(project["id"])
        if not versions:
            raise NotFoundError(f"项目 '{slug}' 尚无页面快照")
        if version is not None:
            target = next((v for v in versions if int(v["version"]) == version), None)
            if not target:
                raise NotFoundError(f"项目 '{slug}' 不存在版本 v{version}")
        else:
            target = versions[0]
        raw_html = self.storage.read_version_html(target["page_path"])
        return prepare_preview_html(raw_html, slug, self.settings.public_base_url)

    # ---------- 独立临时预览页：POST /gen/projects/{slug}/preview-link ----------

    def _cleanup_expired_previews(self) -> None:
        now = time.time()
        expired = [k for k, v in self._temp_previews.items() if v["expires_at"] <= now]
        for k in expired:
            self._temp_previews.pop(k, None)

    def create_temp_preview(self, slug: str, *, version: int | None = None) -> dict[str, Any]:
        """签发独立临时预览链接（新标签页全屏打开，30 分钟有效）。"""
        project = self.require_project(slug)
        versions = self.list_versions(project["id"])
        if not versions:
            raise NotFoundError(f"项目 '{slug}' 尚无可预览的页面版本")
        if version is not None:
            target = next((v for v in versions if int(v["version"]) == version), None)
            if not target:
                raise NotFoundError(f"项目 '{slug}' 不存在版本 v{version}")
            resolved_ver = int(target["version"])
        else:
            resolved_ver = int(versions[0]["version"])

        self._cleanup_expired_previews()
        token = secrets.token_urlsafe(18)
        self._temp_previews[token] = {
            "slug": slug,
            "version": resolved_ver,
            "expires_at": time.time() + TEMP_PREVIEW_TTL_SECONDS,
        }
        return {
            "preview_id": token,
            "url": f"/gen/preview/{token}",
            "slug": slug,
            "version": resolved_ver,
            "expires_in": TEMP_PREVIEW_TTL_SECONDS,
        }

    def render_temp_preview(self, preview_id: str) -> str:
        """渲染独立临时预览页 HTML（完整视口，注入 apphub-project meta）。"""
        self._cleanup_expired_previews()
        meta = self._temp_previews.get(preview_id)
        if not meta:
            raise NotFoundError("临时预览链接不存在或已过期，请从控制台重新打开预览")
        project = self.require_project(meta["slug"])
        versions = self.list_versions(project["id"])
        target = next((v for v in versions if int(v["version"]) == meta["version"]), None)
        if not target:
            raise NotFoundError("对应的页面版本已被删除")
        raw_html = self.storage.read_version_html(target["page_path"])
        # 相对 api-base：预览页经面板代理打开，同源请求自带会话 cookie；
        # 绝对 ai 域地址是跨域，cookie 发不出去会 401（与部署页同一处理）。
        return prepare_deployed_html(raw_html, meta["slug"], api_base_url="/web/aigen")

    def deploy_project(
        self,
        slug: str,
        *,
        version: int | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        project = self.require_project(slug)
        versions = self.list_versions(project["id"])
        if not versions:
            raise NotFoundError(f"项目 '{slug}' 尚无可部署的页面版本")
        if version is not None:
            target = next((v for v in versions if int(v["version"]) == version), None)
            if not target:
                raise NotFoundError(f"项目 '{slug}' 不存在版本 v{version}")
        else:
            target = versions[0]

        raw_html = self.storage.read_version_html(target["page_path"])
        final_html = prepare_deployed_html(
            raw_html,
            slug,
            static_base_url=self.settings.public_base_url,
            # 相对路径：部署页住在 html.shoc.zin7.de，/web/aigen/ 经该域面板代理到本服务；
            # 同源请求自带面板会话 cookie，门禁放行。绝对 ai 域地址是跨域，cookie 发不出去会 401。
            api_base_url="/web/aigen",
        )
        page_ref = self.storage.deploy_page(slug, project["tier"], final_html)
        updated = self.pb.update_record("gen_projects", project["id"], {"page_ref": page_ref})

        # 微书签 URL 必须用页面归属视图的域名，不能用 ai 域：
        # HTML 档 -> html.shoc.zin7.de；App 档（轻应用）-> app.shoc.zin7.de。
        base_url = (
            self.settings.app_base_url
            if project["tier"] == "app"
            else self.settings.deployed_base_url
        )
        deployed_url = f"{base_url}{page_ref}"
        self.storage.upsert_bookmark(
            slug,
            title=title or slug,
            url=deployed_url,
            category="轻应用" if project["tier"] == "app" else "HTML项目",
        )
        return {
            "project": updated,
            "page_ref": page_ref,
            "url": deployed_url,
            "deployed_version": int(target["version"]),
        }

    # ---------- 改 Schema：POST /gen/schema-change ----------

    def export_table_records(self, slug: str, logical_table: str) -> list[dict[str, Any]]:
        project = self.require_project(slug)
        if project.get("tier") != "app":
            raise ConflictError("仅 App 档支持导出表数据")
        get_table_schema(project["schema"], logical_table)
        phys = to_physical_table(slug, logical_table)
        return self.pb.get_all_records(phys)

    def change_schema(
        self,
        slug: str,
        *,
        mode: str,
        table: str | None = None,
        new_fields: list[dict[str, Any]] | None = None,
        new_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        project = self.require_project(slug)
        if project.get("tier") != "app":
            raise ConflictError("仅 App 档支持改 schema")
        current_schema = project.get("schema")
        if not isinstance(current_schema, dict) or not current_schema.get("tables"):
            raise ConflictError("当前项目尚未建表")

        if mode == "add-field":
            if not table or not new_fields:
                raise SchemaValidationError("add-field 模式必须提供 table 与 new_fields")
            old_table = get_table_schema(current_schema, table)
            added = diff_optional_add_fields(old_table, new_fields)

            phys = to_physical_table(slug, table)
            col = self.pb.get_collection(phys)
            if not col:
                raise NotFoundError(f"物理集合 '{phys}' 不存在")

            existing_pb_fields = list(col.get("fields") or [])
            for f in added:
                existing_pb_fields.append(field_to_pb_definition(f))
            self.pb.update_collection(phys, {"fields": existing_pb_fields})

            # 更新 gen_projects.schema
            updated_tables = []
            for t in current_schema["tables"]:
                if t["name"] == table:
                    updated_tables.append({**t, "fields": list(t["fields"]) + added})
                else:
                    updated_tables.append(t)
            updated_schema = {"tables": updated_tables}
            updated_proj = self.pb.update_record(
                "gen_projects", project["id"], {"schema": updated_schema}
            )
            return {
                "mode": "add-field",
                "project": updated_proj,
                "added_fields": added,
                "schema_hash": compute_schema_hash(updated_schema),
            }

        if mode == "destructive":
            if not new_schema:
                raise SchemaValidationError("destructive 模式必须提供 new_schema")
            validated_new = normalize_and_validate_schema(new_schema)

            # 1 & 2. 导出旧表数据 + 服务端自动快照落盘
            exported_data: dict[str, list[dict[str, Any]]] = {}
            backup_paths: dict[str, str] = {}
            for old_t in current_schema["tables"]:
                tname = old_t["name"]
                phys = to_physical_table(slug, tname)
                if self.pb.get_collection(phys) is not None:
                    records = self.pb.get_all_records(phys)
                    exported_data[tname] = records
                    backup_paths[tname] = self.storage.save_table_backup(slug, tname, records)
                    # 3. 删旧集合
                    self.pb.delete_collection(phys)

            # 按新 schema 重建空集合
            rebuilt_collections: list[str] = []
            for new_t in validated_new["tables"]:
                payload = table_to_pb_collection_payload(slug, new_t)
                self.pb.create_collection(payload)
                rebuilt_collections.append(payload["name"])

            updated_proj = self.pb.update_record(
                "gen_projects", project["id"], {"schema": validated_new}
            )
            return {
                "mode": "destructive",
                "project": updated_proj,
                "schema": validated_new,
                "schema_hash": compute_schema_hash(validated_new),
                "exported_data": exported_data,
                "backup_paths": backup_paths,
                "rebuilt_collections": rebuilt_collections,
            }

        raise SchemaValidationError(f"不支持的 schema-change mode: '{mode}'（仅支持 add-field / destructive）")

    # ---------- 导入：POST /gen/import ----------

    def import_records(
        self,
        slug: str,
        logical_table: str,
        rows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """第 7 节导入接口：
        写入 PB 前自动剥离系统元字段（collectionId/collectionName/created/updated/expand），
        保留合法 15 位 id，按 schema 逐行校验，不过的行报错并跳过，不静默丢数据。
        """
        project = self.require_project(slug)
        if project.get("tier") != "app":
            raise ConflictError("仅 App 档支持导入数据")
        table_schema = get_table_schema(project["schema"], logical_table)
        phys = to_physical_table(slug, logical_table)
        if not isinstance(rows, list):
            raise RecordValidationError("rows 必须是 JSON 数组")

        imported_count = 0
        row_errors: list[dict[str, Any]] = []

        for idx, row in enumerate(rows):
            try:
                cleaned = validate_record_payload(
                    table_schema, row, partial=False, allow_system_id=True
                )
                self.pb.create_record(phys, cleaned)
                imported_count += 1
            except Exception as exc:
                row_errors.append({"row_index": idx, "error": str(exc), "row": row})

        return {
            "table": logical_table,
            "total": len(rows),
            "imported": imported_count,
            "failed": len(row_errors),
            "errors": row_errors,
        }

    # ---------- 稳定发布：POST /gen/publish ----------

    def publish_project(self, slug: str) -> dict[str, Any]:
        """第 7 节发布（稳定）：只改 gen_projects.status 为 stable，不改表名、不搬数据。"""
        project = self.require_project(slug)
        updated = self.pb.update_record("gen_projects", project["id"], {"status": "stable"})
        return {"project": updated}

    # ---------- 版本回滚：POST /gen/rollback ----------

    def rollback_version(
        self,
        slug: str,
        target_version: int,
        *,
        regenerate: bool = False,
        auto_deploy: bool = True,
    ) -> dict[str, Any]:
        """第 13 节回滚规则：
        - HTML 档：任意版本自由回滚页面快照。
        - App 档：仅允许直接回滚到 schema_hash 与当前线上表一致的版本；
          跨 schema 变更的历史版本必须显式传 `regenerate=True`，复用其 prompt/edit_instruction
          基于当前线上 schema 重新生成页面。
        """
        project = self.require_project(slug)
        versions = self.list_versions(project["id"])
        target = next((v for v in versions if int(v["version"]) == target_version), None)
        if not target:
            raise NotFoundError(f"项目 '{slug}' 不存在版本 v{target_version}")

        tier = project["tier"]
        if tier == "app":
            current_hash = compute_schema_hash(project.get("schema"))
            target_hash = str(target.get("schema_hash") or "")
            if target_hash != current_hash:
                if not regenerate:
                    raise ConflictError(
                        f"版本 v{target_version} 的 schema_hash ({target_hash}) 与当前线上表 ({current_hash}) 不一致，"
                        "禁止直接回滚旧页面快照；请传入 regenerate=true 复用其 prompt 基于当前 schema 重新生成"
                    )
                return self.generate_app_page(
                    slug,
                    prompt=target.get("prompt") or project.get("prompt"),
                    edit_instruction=target.get("edit_instruction") or "",
                    auto_deploy=auto_deploy,
                )

        # 直接回滚页面快照（生成一条新版本记录指向回滚后的内容，保证版本链可追溯）
        restored_html = self.storage.read_version_html(target["page_path"])
        new_ver = self._save_version_record(
            project,
            prompt=target.get("prompt") or project.get("prompt") or "",
            schema=project.get("schema") if tier == "app" else None,
            html_content=restored_html,
            model=target.get("model") or project.get("model") or self.settings.default_model,
            parent_version=int(target["version"]),
            edit_instruction=f"rollback to v{target_version}",
        )
        deployed = None
        if auto_deploy:
            deployed = self.deploy_project(slug, version=int(new_ver["version"]))
            project = deployed["project"]
        return {
            "mode": "direct_snapshot",
            "project": project,
            "version": new_ver,
            "html": restored_html,
            "deployed": deployed,
        }

    # ---------- 级联删除：DELETE /gen/project ----------

    def delete_project(self, slug: str, *, confirm: bool = False) -> dict[str, Any]:
        """第 4/7 节级联删除：先确认，再删全部 `draft_<slug>__*` 集合、版本、项目记录与本地文件。"""
        if not confirm:
            raise ConflictError("删除项目前必须显式确认（confirm=true）")
        project = self.require_project(slug)
        prefix = slug_to_prefix(slug)

        deleted_collections: list[str] = []
        for col in self.pb.list_collections():
            cname = str(col.get("name") or "")
            if cname.startswith(prefix):
                self.pb.delete_collection(cname)
                deleted_collections.append(cname)

        versions = self.list_versions(project["id"])
        for v in versions:
            self.pb.delete_record("gen_versions", v["id"])

        self.pb.delete_record("gen_projects", project["id"])
        self.storage.remove_project_files(slug)
        self.storage.remove_bookmark(slug)

        # 顺带清理该项目的临时预览链接
        for tok in [k for k, v in self._temp_previews.items() if v["slug"] == slug]:
            self._temp_previews.pop(tok, None)

        return {
            "deleted_slug": slug,
            "deleted_collections": deleted_collections,
            "deleted_versions": len(versions),
        }
