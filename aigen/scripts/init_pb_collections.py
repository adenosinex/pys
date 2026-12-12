#!/usr/bin/env python3
"""第 13 节：主库 PocketBase（v0.23+）集合初始化脚本（幂等）。

创建两个平台元表集合：
1. gen_projects
2. gen_versions

用法：
  PB_URL=http://127.0.0.1:8090 \
  PB_SUPERUSER_EMAIL=admin@example.com \
  PB_SUPERUSER_PASSWORD=secret \
  python3 scripts/init_pb_collections.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import load_settings, resolve_pb_creds
from app.pb_client import PocketBaseClient


def build_gen_projects_payload() -> dict:
    return {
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
        "indexes": ["CREATE UNIQUE INDEX idx_gen_projects_slug ON gen_projects (slug)"],
        "listRule": None,
        "viewRule": None,
        "createRule": None,
        "updateRule": None,
        "deleteRule": None,
    }


def build_gen_versions_payload(projects_collection_id: str) -> dict:
    return {
        "name": "gen_versions",
        "type": "base",
        "fields": [
            {
                "name": "project",
                "type": "relation",
                "collectionId": projects_collection_id,
                "maxSelect": 1,
                "cascadeDelete": True,
                "required": True,
            },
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
        "listRule": None,
        "viewRule": None,
        "createRule": None,
        "updateRule": None,
        "deleteRule": None,
    }


def main() -> None:
    cfg = load_settings()
    # 凭据优先读环境变量，留空时读 lightapi 网关密钥文件（与服务一致）
    pb_email, pb_password = resolve_pb_creds(cfg)
    pb = PocketBaseClient(cfg.pb_url, pb_email, pb_password)

    proj_col = pb.get_collection("gen_projects")
    if proj_col is None:
        proj_col = pb.create_collection(build_gen_projects_payload())
        print(f"[CREATED] gen_projects (id={proj_col['id']})")
    else:
        print(f"[OK] gen_projects already exists (id={proj_col['id']})")

    ver_col = pb.get_collection("gen_versions")
    if ver_col is None:
        ver_col = pb.create_collection(build_gen_versions_payload(proj_col["id"]))
        print(f"[CREATED] gen_versions (id={ver_col['id']})")
    else:
        print(f"[OK] gen_versions already exists (id={ver_col['id']})")


if __name__ == "__main__":
    main()
