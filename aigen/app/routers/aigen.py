"""第 8 节：aigen 控制面 HTTP 路由。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from ..naming import NamingError
from ..pb_client import PocketBaseError
from ..schema_validator import RecordValidationError, SchemaValidationError
from ..services.aigen_service import AigenService, ConflictError
from ..tasks import load_pricing, run_task, save_pricing
from ..services.lightapi_service import NotFoundError

router = APIRouter(prefix="/gen", tags=["aigen"])


def _svc(request: Request) -> AigenService:
    return request.app.state.aigen_service


def _task_store(request: Request):
    return request.app.state.task_store


def _handle_exc(exc: Exception) -> HTTPException:
    if isinstance(exc, (NamingError, SchemaValidationError, RecordValidationError, ValueError)):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, NotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, PocketBaseError):
        return HTTPException(status_code=exc.status_code, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


# ---------- 请求体模型 ----------

class GenerateHTMLRequest(BaseModel):
    slug: str
    prompt: str
    model: str | None = None
    edit_instruction: str = ""
    parent_version: int = 0
    auto_deploy: bool = True


class GenerateSchemaRequest(BaseModel):
    slug: str
    prompt: str
    model: str | None = None


class ProvisionRequest(BaseModel):
    slug: str
    schema_def: dict[str, Any] = Field(..., alias="schema")
    prompt: str | None = None
    model: str | None = None

    model_config = {"populate_by_name": True}


class GenerateAppPageRequest(BaseModel):
    slug: str
    prompt: str | None = None
    model: str | None = None
    edit_instruction: str = ""
    parent_version: int = 0
    auto_deploy: bool = True


class RepairRequest(BaseModel):
    slug: str
    errors: list[str] | None = None
    model: str | None = None


class DeployRequest(BaseModel):
    slug: str
    version: int | None = None
    title: str | None = None
    task_id: str | None = None  # 传入时部署成功后回写该任务的 page_ref/url


class SchemaChangeRequest(BaseModel):
    slug: str
    mode: str  # "add-field" | "destructive"
    table: str | None = None
    new_fields: list[dict[str, Any]] | None = None
    new_schema: dict[str, Any] | None = None


class ImportRequest(BaseModel):
    slug: str
    table: str
    rows: list[dict[str, Any]]


class PublishRequest(BaseModel):
    slug: str


class RollbackRequest(BaseModel):
    slug: str
    version: int
    regenerate: bool = False
    auto_deploy: bool = True


class DeleteProjectRequest(BaseModel):
    slug: str
    confirm: bool = False


class TaskHTMLRequest(BaseModel):
    slug: str
    prompt: str
    model: str | None = None
    edit_instruction: str = ""
    parent_version: int = 0


class TaskAppPageRequest(BaseModel):
    slug: str
    prompt: str | None = None
    model: str | None = None
    edit_instruction: str = ""
    parent_version: int = 0


class PricingRequest(BaseModel):
    input_per_1m_usd: float
    output_per_1m_usd: float
    usd_to_cny: float


# ---------- 路由实现 ----------

@router.get("/projects")
def list_projects(request: Request) -> dict[str, Any]:
    try:
        return {"items": _svc(request).list_projects()}
    except Exception as exc:
        raise _handle_exc(exc)


@router.get("/projects/{slug}")
def get_project(slug: str, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).get_project_detail(slug)
    except Exception as exc:
        raise _handle_exc(exc)


@router.post("/projects/{slug}/preview-link")
def create_preview_link(
    slug: str,
    request: Request,
    version: int | None = Query(default=None),
) -> dict[str, Any]:
    """签发独立临时预览页 URL（新标签页全屏打开）。"""
    try:
        return _svc(request).create_temp_preview(slug, version=version)
    except Exception as exc:
        raise _handle_exc(exc)


@router.get("/preview/{preview_id}", response_class=HTMLResponse)
def render_temp_preview(preview_id: str, request: Request) -> HTMLResponse:
    """独立临时预览页面（新标签页完整视口展示，禁止被缓存）。"""
    try:
        html_doc = _svc(request).render_temp_preview(preview_id)
        return HTMLResponse(
            content=html_doc,
            headers={
                "Cache-Control": "no-store, max-age=0",
                "X-Robots-Tag": "noindex, nofollow",
            },
        )
    except Exception as exc:
        raise _handle_exc(exc)


@router.get("/projects/{slug}/preview", response_class=HTMLResponse)
def preview_project(
    slug: str,
    request: Request,
    version: int | None = Query(default=None),
) -> HTMLResponse:
    try:
        html_doc = _svc(request).get_preview_html(slug, version=version)
        return HTMLResponse(content=html_doc)
    except Exception as exc:
        raise _handle_exc(exc)


@router.get("/projects/{slug}/export/{table}")
def export_table(slug: str, table: str, request: Request) -> dict[str, Any]:
    try:
        records = _svc(request).export_table_records(slug, table)
        return {"slug": slug, "table": table, "count": len(records), "items": records}
    except Exception as exc:
        raise _handle_exc(exc)


# ---------- 异步任务（带流式进度） ----------

@router.post("/task/html")
def create_html_task(req: TaskHTMLRequest, request: Request) -> dict[str, Any]:
    try:
        svc = _svc(request)
        store = _task_store(request)
        task = store.create_task("html", req.slug, req.prompt, model=req.model or svc.settings.default_model)
        run_task(
            store,
            task["id"],
            svc.generate_html_project,
            req.slug,
            req.prompt,
            model=req.model,
            edit_instruction=req.edit_instruction,
            parent_version=req.parent_version,
        )
        return {"ok": True, "task_id": task["id"]}
    except Exception as exc:
        raise _handle_exc(exc)


@router.post("/task/app-page")
def create_app_page_task(req: TaskAppPageRequest, request: Request) -> dict[str, Any]:
    try:
        svc = _svc(request)
        store = _task_store(request)
        task = store.create_task("app_page", req.slug, req.prompt or "", model=req.model or svc.settings.default_model)
        run_task(
            store,
            task["id"],
            svc.generate_app_page,
            req.slug,
            prompt=req.prompt,
            model=req.model,
            edit_instruction=req.edit_instruction,
            parent_version=req.parent_version,
        )
        return {"ok": True, "task_id": task["id"]}
    except Exception as exc:
        raise _handle_exc(exc)


@router.get("/task/{task_id}")
def get_task(task_id: str, request: Request) -> dict[str, Any]:
    store = _task_store(request)
    task = store.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    out = dict(task)
    if task.get("status") == "done":
        out["html"] = store.read_task_html(task_id)
    return {"ok": True, "task": out}


@router.get("/tasks")
def list_tasks(request: Request) -> dict[str, Any]:
    store = _task_store(request)
    return {"ok": True, "tasks": store.list_tasks(limit=20)}


# ---------- 定价（服务端 pricing.json） ----------

@router.get("/pricing")
def get_pricing(request: Request) -> dict[str, Any]:
    store = _task_store(request)
    return load_pricing(store.base_dir)


@router.post("/pricing")
def set_pricing(req: PricingRequest, request: Request) -> dict[str, Any]:
    store = _task_store(request)
    try:
        return save_pricing(store.base_dir, req.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/generate")
def generate_html(req: GenerateHTMLRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).generate_html_project(
            req.slug,
            req.prompt,
            model=req.model,
            edit_instruction=req.edit_instruction,
            parent_version=req.parent_version,
            auto_deploy=req.auto_deploy,
        )
    except Exception as exc:
        raise _handle_exc(exc)


@router.post("/schema")
def generate_schema(req: GenerateSchemaRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).generate_schema_draft(req.slug, req.prompt, model=req.model)
    except Exception as exc:
        raise _handle_exc(exc)


@router.post("/provision")
def provision(req: ProvisionRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).provision_project(
            req.slug, req.schema_def, prompt=req.prompt, model=req.model
        )
    except Exception as exc:
        raise _handle_exc(exc)


@router.post("/page")
def generate_page(req: GenerateAppPageRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).generate_app_page(
            req.slug,
            prompt=req.prompt,
            model=req.model,
            edit_instruction=req.edit_instruction,
            parent_version=req.parent_version,
            auto_deploy=req.auto_deploy,
        )
    except Exception as exc:
        raise _handle_exc(exc)


@router.post("/repair")
def repair(req: RepairRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).repair_page(req.slug, errors=req.errors, model=req.model)
    except Exception as exc:
        raise _handle_exc(exc)


@router.post("/deploy")
def deploy(req: DeployRequest, request: Request) -> dict[str, Any]:
    try:
        result = _svc(request).deploy_project(req.slug, version=req.version, title=req.title)
        if req.task_id:
            store = _task_store(request)
            store.update_task(
                req.task_id,
                page_ref=result.get("page_ref", ""),
                url=result.get("url", ""),
            )
        return result
    except Exception as exc:
        raise _handle_exc(exc)


@router.post("/schema-change")
def schema_change(req: SchemaChangeRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).change_schema(
            req.slug,
            mode=req.mode,
            table=req.table,
            new_fields=req.new_fields,
            new_schema=req.new_schema,
        )
    except Exception as exc:
        raise _handle_exc(exc)


@router.post("/import")
def import_rows(req: ImportRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).import_records(req.slug, req.table, req.rows)
    except Exception as exc:
        raise _handle_exc(exc)


@router.post("/publish")
def publish(req: PublishRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).publish_project(req.slug)
    except Exception as exc:
        raise _handle_exc(exc)


@router.post("/rollback")
def rollback(req: RollbackRequest, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).rollback_version(
            req.slug, req.version, regenerate=req.regenerate, auto_deploy=req.auto_deploy
        )
    except Exception as exc:
        raise _handle_exc(exc)


@router.delete("/project")
def delete_project(
    request: Request,
    slug: str | None = Query(default=None),
    confirm: bool = Query(default=False),
    body: DeleteProjectRequest | None = None,
) -> dict[str, Any]:
    try:
        use_slug = (body.slug if body else None) or slug
        use_confirm = (body.confirm if body else False) or confirm
        if not use_slug:
            raise ValueError("必须提供 slug")
        return _svc(request).delete_project(use_slug, confirm=use_confirm)
    except Exception as exc:
        raise _handle_exc(exc)
