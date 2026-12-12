"""第 8 节：lightapi 数据面 HTTP 路由。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ..naming import NamingError
from ..pb_client import PocketBaseError
from ..query_translator import QueryTranslationError
from ..schema_validator import RecordValidationError, SchemaValidationError
from ..services.lightapi_service import AccessDeniedError, LightAPIService, NotFoundError

router = APIRouter(prefix="/api/db", tags=["lightapi"])


def _svc(request: Request) -> LightAPIService:
    return request.app.state.lightapi_service


def _handle_exc(exc: Exception) -> HTTPException:
    if isinstance(exc, AccessDeniedError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, NotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(
        exc,
        (NamingError, SchemaValidationError, RecordValidationError, QueryTranslationError, ValueError),
    ):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, PocketBaseError):
        return HTTPException(status_code=exc.status_code, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


class QueryRequest(BaseModel):
    filter: list[dict[str, Any]] | None = None
    sort: list[dict[str, Any]] | None = None
    page: int = 1
    perPage: int = 30


@router.post("/{slug}/{table}/query")
def query_records(slug: str, table: str, req: QueryRequest, request: Request) -> dict[str, Any]:
    try:
        payload = req.model_dump() if hasattr(req, "model_dump") else req.dict()
        return _svc(request).query_records(slug, table, payload)
    except Exception as exc:
        raise _handle_exc(exc)


@router.get("/{slug}/{table}/{record_id}")
def get_record(slug: str, table: str, record_id: str, request: Request) -> dict[str, Any]:
    try:
        return _svc(request).get_record(slug, table, record_id)
    except Exception as exc:
        raise _handle_exc(exc)


@router.post("/{slug}/{table}")
def create_record(
    slug: str, table: str, payload: dict[str, Any], request: Request
) -> dict[str, Any]:
    try:
        return _svc(request).create_record(slug, table, payload)
    except Exception as exc:
        raise _handle_exc(exc)


@router.patch("/{slug}/{table}/{record_id}")
def update_record(
    slug: str, table: str, record_id: str, payload: dict[str, Any], request: Request
) -> dict[str, Any]:
    try:
        return _svc(request).update_record(slug, table, record_id, payload)
    except Exception as exc:
        raise _handle_exc(exc)


@router.delete("/{slug}/{table}/{record_id}")
def delete_record(slug: str, table: str, record_id: str, request: Request) -> dict[str, Any]:
    try:
        _svc(request).delete_record(slug, table, record_id)
        return {"ok": True, "id": record_id}
    except Exception as exc:
        raise _handle_exc(exc)
