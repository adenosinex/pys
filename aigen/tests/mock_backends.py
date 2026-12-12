"""内存版 Mock PocketBase v0.23+ 与 Mock apirelay，用于全链路离线测试。

MockPocketBase 刻意复刻 PocketBase 真实源码行为：
1. collectionNameRegex = `^\\w+$`（含连字符直接报错）
2. fieldNameRegex = `^\\w+$`
3. required 行为：bool=False 或 number=0 在 PB 原生 required=True 时会被拒绝！
   以此验证我们的建表翻译护栏确实生效。
"""

from __future__ import annotations

import copy
import re
import secrets
import string
from datetime import datetime, timezone
from typing import Any

from app.ai_client import AIGenerationResult
from app.pb_client import PocketBaseError

PB_WORD_RE = re.compile(r"^\w+$")
ALNUM = string.ascii_lowercase + string.digits


def _gen_pb_id() -> str:
    return "".join(secrets.choice(ALNUM) for _ in range(15))


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000Z")


class MockPocketBase:
    def __init__(self) -> None:
        self.collections: dict[str, dict[str, Any]] = {}
        self.records: dict[str, dict[str, dict[str, Any]]] = {}
        self._init_platform_collections()

    def _init_platform_collections(self) -> None:
        self.create_collection(
            {
                "name": "gen_projects",
                "type": "base",
                "fields": [
                    {"name": "slug", "type": "text", "required": True},
                    {"name": "tier", "type": "select", "values": ["html", "app"], "maxSelect": 1, "required": True},
                    {"name": "prompt", "type": "text", "required": False},
                    {"name": "prompt_version", "type": "number", "required": False},
                    {"name": "schema", "type": "json", "required": False},
                    {"name": "page_ref", "type": "text", "required": False},
                    {"name": "model", "type": "text", "required": False},
                    {"name": "status", "type": "select", "values": ["draft", "stable"], "maxSelect": 1, "required": True},
                ],
            }
        )
        self.create_collection(
            {
                "name": "gen_versions",
                "type": "base",
                "fields": [
                    {"name": "project", "type": "text", "required": True},
                    {"name": "version", "type": "number", "required": True},
                    {"name": "parent_version", "type": "number", "required": False},
                    {"name": "edit_instruction", "type": "text", "required": False},
                    {"name": "prompt", "type": "text", "required": False},
                    {"name": "schema", "type": "json", "required": False},
                    {"name": "schema_hash", "type": "text", "required": False},
                    {"name": "page_path", "type": "text", "required": False},
                    {"name": "page_hash", "type": "text", "required": False},
                    {"name": "model", "type": "text", "required": False},
                ],
            }
        )

    def list_collections(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(c) for c in self.collections.values()]

    def get_collection(self, name_or_id: str) -> dict[str, Any] | None:
        if name_or_id in self.collections:
            return copy.deepcopy(self.collections[name_or_id])
        for c in self.collections.values():
            if c["id"] == name_or_id:
                return copy.deepcopy(c)
        return None

    def create_collection(self, payload: dict[str, Any]) -> dict[str, Any]:
        name = payload.get("name", "")
        if not PB_WORD_RE.match(name):
            raise PocketBaseError(f"PB 拒绝非法集合名 '{name}' (必须匹配 ^\\w+$)", 400)
        if name in self.collections:
            raise PocketBaseError(f"集合 '{name}' 已存在", 400)
        for f in payload.get("fields", []):
            if not PB_WORD_RE.match(f.get("name", "")):
                raise PocketBaseError(f"PB 拒绝非法字段名 '{f.get('name')}'", 400)
        col = copy.deepcopy(payload)
        col["id"] = _gen_pb_id()
        self.collections[name] = col
        self.records[name] = {}
        return copy.deepcopy(col)

    def update_collection(self, name_or_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        col = self.get_collection(name_or_id)
        if not col:
            raise PocketBaseError(f"集合 '{name_or_id}' 不存在", 404)
        real_name = col["name"]
        if "fields" in payload:
            for f in payload["fields"]:
                if not PB_WORD_RE.match(f.get("name", "")):
                    raise PocketBaseError(f"PB 拒绝非法字段名 '{f.get('name')}'", 400)
            self.collections[real_name]["fields"] = copy.deepcopy(payload["fields"])
        return copy.deepcopy(self.collections[real_name])

    def delete_collection(self, name_or_id: str) -> None:
        col = self.get_collection(name_or_id)
        if not col:
            return
        real_name = col["name"]
        self.collections.pop(real_name, None)
        self.records.pop(real_name, None)

    def _enforce_pb_required(self, col: dict[str, Any], rec: dict[str, Any]) -> None:
        """真实复刻 PB 行为：required 的 bool 不接受 False，required 的 number 不接受 0。"""
        for f in col.get("fields", []):
            if not f.get("required"):
                continue
            val = rec.get(f["name"])
            if f["type"] == "bool" and val is not True:
                raise PocketBaseError(f"PB required bool 字段 '{f['name']}' 拒绝 false/空值", 400)
            if f["type"] == "number" and (val is None or val == 0):
                raise PocketBaseError(f"PB required number 字段 '{f['name']}' 拒绝 0/空值", 400)
            if f["type"] == "text" and not val:
                raise PocketBaseError(f"PB required text 字段 '{f['name']}' 不能为空", 400)

    def _match_filter(self, rec: dict[str, Any], filter_str: str) -> bool:
        if not filter_str.strip():
            return True
        clauses = [c.strip() for c in filter_str.split("&&") if c.strip()]
        for clause in clauses:
            m = re.match(r"^(\w+)\s*(=|!=|<=|>=|<|>|~)\s*(.+)$", clause)
            if not m:
                raise PocketBaseError(f"MockPB 无法解析 filter: {clause}", 400)
            field, op, raw_val = m.groups()
            raw_val = raw_val.strip()
            if raw_val.startswith("'") and raw_val.endswith("'"):
                val: Any = raw_val[1:-1].replace("\\'", "'").replace("\\\\", "\\")
            elif raw_val == "true":
                val = True
            elif raw_val == "false":
                val = False
            else:
                val = float(raw_val) if "." in raw_val else int(raw_val)

            actual = rec.get(field)
            if op == "=" and actual != val:
                return False
            elif op == "!=" and actual == val:
                return False
            elif op == "~" and str(val).lower() not in str(actual or "").lower():
                return False
            elif op == "<" and not (actual < val):
                return False
            elif op == "<=" and not (actual <= val):
                return False
            elif op == ">" and not (actual > val):
                return False
            elif op == ">=" and not (actual >= val):
                return False
        return True

    def list_records(
        self,
        collection: str,
        *,
        page: int = 1,
        per_page: int = 30,
        filter_str: str = "",
        sort_str: str = "",
    ) -> dict[str, Any]:
        if collection not in self.collections:
            raise PocketBaseError(f"集合 '{collection}' 不存在", 404)
        items = [
            copy.deepcopy(r)
            for r in self.records[collection].values()
            if self._match_filter(r, filter_str)
        ]
        if sort_str:
            for part in reversed([s.strip() for s in sort_str.split(",") if s.strip()]):
                desc = part.startswith("-")
                key = part[1:] if desc else part
                items.sort(key=lambda r: (r.get(key) is None, r.get(key)), reverse=desc)

        total_items = len(items)
        total_pages = max(1, (total_items + per_page - 1) // per_page)
        start = (page - 1) * per_page
        page_items = items[start : start + per_page]
        return {
            "page": page,
            "perPage": per_page,
            "totalItems": total_items,
            "totalPages": total_pages,
            "items": page_items,
        }

    def get_all_records(
        self, collection: str, *, filter_str: str = "", sort_str: str = ""
    ) -> list[dict[str, Any]]:
        return self.list_records(
            collection, page=1, per_page=10000, filter_str=filter_str, sort_str=sort_str
        )["items"]

    def get_record(self, collection: str, record_id: str) -> dict[str, Any]:
        if collection not in self.records or record_id not in self.records[collection]:
            raise PocketBaseError(f"记录 {collection}/{record_id} 不存在", 404)
        return copy.deepcopy(self.records[collection][record_id])

    def create_record(self, collection: str, data: dict[str, Any]) -> dict[str, Any]:
        if collection not in self.collections:
            raise PocketBaseError(f"集合 '{collection}' 不存在", 404)
        col = self.collections[collection]
        rec = copy.deepcopy(data)
        rec_id = rec.get("id") or _gen_pb_id()
        now = _now_iso()
        rec["id"] = rec_id
        rec["collectionId"] = col["id"]
        rec["collectionName"] = collection
        rec["created"] = now
        rec["updated"] = now
        self._enforce_pb_required(col, rec)
        self.records[collection][rec_id] = rec
        return copy.deepcopy(rec)

    def update_record(self, collection: str, record_id: str, data: dict[str, Any]) -> dict[str, Any]:
        if collection not in self.records or record_id not in self.records[collection]:
            raise PocketBaseError(f"记录 {collection}/{record_id} 不存在", 404)
        rec = self.records[collection][record_id]
        rec.update(copy.deepcopy(data))
        rec["updated"] = _now_iso()
        self._enforce_pb_required(self.collections[collection], rec)
        return copy.deepcopy(rec)

    def delete_record(self, collection: str, record_id: str) -> None:
        if collection not in self.records or record_id not in self.records[collection]:
            raise PocketBaseError(f"记录 {collection}/{record_id} 不存在", 404)
        del self.records[collection][record_id]


class MockAIClient:
    """可编程响应队列的 Mock apirelay 客户端。"""

    def __init__(self) -> None:
        self.html_queue: list[AIGenerationResult] = []
        self.schema_queue: list[tuple[dict[str, Any], AIGenerationResult]] = []
        self.app_page_queue: list[AIGenerationResult] = []
        self.repair_queue: list[AIGenerationResult] = []
        self.repair_calls: list[list[str]] = []

    def generate_html(self, prompt: str, **kwargs: Any) -> AIGenerationResult:
        if self.html_queue:
            return self.html_queue.pop(0)
        return AIGenerationResult(
            content=(
                "<!DOCTYPE html><html><head><meta charset='UTF-8'>"
                "<link rel='stylesheet' href='/static/vendor/pico.min.css'></head>"
                "<body><main><h1>OK</h1><input type='text'></main>"
                "<script>console.log('ok');</script></body></html>"
            ),
            finish_reason="stop",
            model=kwargs.get("model") or "gemini-3.8-flash",
        )

    def generate_schema(self, prompt: str, **kwargs: Any) -> tuple[dict[str, Any], AIGenerationResult]:
        if self.schema_queue:
            return self.schema_queue.pop(0)
        schema = {
            "tables": [
                {
                    "name": "books",
                    "fields": [
                        {"name": "title", "type": "text", "required": True},
                        {"name": "pages", "type": "number", "required": True},
                        {"name": "done", "type": "bool", "required": True},
                        {"name": "status", "type": "select", "options": ["todo", "reading", "done"], "required": True},
                    ],
                }
            ]
        }
        return schema, AIGenerationResult(content="{}", finish_reason="stop", model="gemini-3.8-flash")

    def generate_app_page(self, prompt: str, schema: dict[str, Any], **kwargs: Any) -> AIGenerationResult:
        if self.app_page_queue:
            return self.app_page_queue.pop(0)
        return AIGenerationResult(
            content=(
                "<!DOCTYPE html><html><head><meta charset='UTF-8'>"
                "<link rel='stylesheet' href='/static/vendor/pico.min.css'>"
                "<script src='/static/apphub-db.js'></script></head>"
                "<body><main><h1>Books</h1></main>"
                "<script type='module'>"
                "const uiState = { customLocalVar: 1 };"
                "export async function load(){ return await AppDB.list('books', { filter: [{ field: 'status', op: '=', value: 'done' }], sort: [{ field: 'created', dir: 'DESC' }], page: 1, perPage: 30 }); }"
                "</script></body></html>"
            ),
            finish_reason="stop",
            model=kwargs.get("model") or "gemini-3.8-flash",
        )

    def repair_html(self, broken_html: str, errors: list[str], **kwargs: Any) -> AIGenerationResult:
        self.repair_calls.append(list(errors))
        if self.repair_queue:
            return self.repair_queue.pop(0)
        return AIGenerationResult(
            content=(
                "<!DOCTYPE html><html><head><meta charset='UTF-8'></head>"
                "<body><main><h1>Repaired</h1></main><script>const x = 1;</script></body></html>"
            ),
            finish_reason="stop",
            model=kwargs.get("model") or "gemini-3.8-flash",
        )
