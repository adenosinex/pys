"""PocketBase v0.23+ 服务端客户端。

说明：
- 仅在服务端使用超级用户 Token，永不下发到浏览器。
- 集合建表与改表严格使用 PB v0.23+ 的 `fields` 数组结构。
- 支持通过自定义 httpx.Client 或 Mock 实现依赖注入以便离线测试。
"""

from __future__ import annotations

from typing import Any, Protocol
from urllib.parse import quote

import httpx


class PocketBaseError(RuntimeError):
    """PocketBase HTTP 调用失败。"""

    def __init__(self, message: str, status_code: int = 500, detail: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail


class PBClientProtocol(Protocol):
    def list_collections(self) -> list[dict[str, Any]]: ...
    def get_collection(self, name_or_id: str) -> dict[str, Any] | None: ...
    def create_collection(self, payload: dict[str, Any]) -> dict[str, Any]: ...
    def update_collection(self, name_or_id: str, payload: dict[str, Any]) -> dict[str, Any]: ...
    def delete_collection(self, name_or_id: str) -> None: ...
    def list_records(
        self,
        collection: str,
        *,
        page: int = 1,
        per_page: int = 30,
        filter_str: str = "",
        sort_str: str = "",
    ) -> dict[str, Any]: ...
    def get_all_records(self, collection: str, *, filter_str: str = "", sort_str: str = "") -> list[dict[str, Any]]: ...
    def get_record(self, collection: str, record_id: str) -> dict[str, Any]: ...
    def create_record(self, collection: str, data: dict[str, Any]) -> dict[str, Any]: ...
    def update_record(self, collection: str, record_id: str, data: dict[str, Any]) -> dict[str, Any]: ...
    def delete_record(self, collection: str, record_id: str) -> None: ...


class PocketBaseClient:
    """面向 PocketBase v0.23+ 的轻量同步 HTTP 客户端。"""

    def __init__(
        self,
        base_url: str,
        superuser_email: str,
        superuser_password: str,
        *,
        timeout: float = 20.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.superuser_email = superuser_email
        self.superuser_password = superuser_password
        self._token: str | None = None
        self._http = httpx.Client(base_url=self.base_url, timeout=timeout, trust_env=False)

    def _authenticate(self) -> str:
        if not self.superuser_email or not self.superuser_password:
            raise PocketBaseError("未配置 PB_SUPERUSER_EMAIL 或 PB_SUPERUSER_PASSWORD", 500)
        resp = self._http.post(
            "/api/collections/_superusers/auth-with-password",
            json={
                "identity": self.superuser_email,
                "password": self.superuser_password,
            },
        )
        if resp.status_code >= 400:
            raise PocketBaseError(
                f"PocketBase 超级用户登录失败: HTTP {resp.status_code}",
                status_code=resp.status_code,
                detail=resp.text,
            )
        token = resp.json().get("token")
        if not token:
            raise PocketBaseError("PocketBase 认证响应缺少 token", 500)
        self._token = token
        return token

    def _headers(self) -> dict[str, str]:
        if not self._token:
            self._authenticate()
        return {"Authorization": f"Bearer {self._token}"}

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = kwargs.pop("headers", {})
        headers = {**self._headers(), **headers}
        resp = self._http.request(method, path, headers=headers, **kwargs)
        # Token 过期时自动重登一次
        if resp.status_code == 401:
            self._token = None
            headers = {**self._headers()}
            resp = self._http.request(method, path, headers=headers, **kwargs)
        if resp.status_code >= 400:
            try:
                detail = resp.json()
            except Exception:
                detail = resp.text
            raise PocketBaseError(
                f"PocketBase {method} {path} 失败: HTTP {resp.status_code}",
                status_code=resp.status_code,
                detail=detail,
            )
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    # ---------- Collections DDL ----------

    def list_collections(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            data = self._request("GET", "/api/collections", params={"page": page, "perPage": 200})
            batch = data.get("items", [])
            items.extend(batch)
            if page >= int(data.get("totalPages", 1)) or not batch:
                break
            page += 1
        return items

    def get_collection(self, name_or_id: str) -> dict[str, Any] | None:
        try:
            return self._request("GET", f"/api/collections/{quote(name_or_id, safe='')}")
        except PocketBaseError as exc:
            if exc.status_code == 404:
                return None
            raise

    def create_collection(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/api/collections", json=payload)

    def update_collection(self, name_or_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", f"/api/collections/{quote(name_or_id, safe='')}", json=payload)

    def delete_collection(self, name_or_id: str) -> None:
        try:
            self._request("DELETE", f"/api/collections/{quote(name_or_id, safe='')}")
        except PocketBaseError as exc:
            if exc.status_code == 404:
                return
            raise

    # ---------- Records CRUD ----------

    def list_records(
        self,
        collection: str,
        *,
        page: int = 1,
        per_page: int = 30,
        filter_str: str = "",
        sort_str: str = "",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page": page, "perPage": per_page}
        if filter_str:
            params["filter"] = filter_str
        if sort_str:
            params["sort"] = sort_str
        return self._request("GET", f"/api/collections/{quote(collection, safe='')}/records", params=params)

    def get_all_records(
        self,
        collection: str,
        *,
        filter_str: str = "",
        sort_str: str = "",
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            data = self.list_records(
                collection,
                page=page,
                per_page=500,
                filter_str=filter_str,
                sort_str=sort_str,
            )
            batch = data.get("items", [])
            items.extend(batch)
            if page >= int(data.get("totalPages", 1)) or not batch:
                break
            page += 1
        return items

    def get_record(self, collection: str, record_id: str) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/collections/{quote(collection, safe='')}/records/{quote(record_id, safe='')}",
        )

    def create_record(self, collection: str, data: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/collections/{quote(collection, safe='')}/records",
            json=data,
        )

    def update_record(self, collection: str, record_id: str, data: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "PATCH",
            f"/api/collections/{quote(collection, safe='')}/records/{quote(record_id, safe='')}",
            json=data,
        )

    def delete_record(self, collection: str, record_id: str) -> None:
        self._request(
            "DELETE",
            f"/api/collections/{quote(collection, safe='')}/records/{quote(record_id, safe='')}",
        )
