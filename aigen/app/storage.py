"""第 7 节与第 13 节：本地落盘存储（版本快照、破坏性变更自动备份、发布页面与微书签）。

平台集成（盒子 shoc）：
- 页面版本快照：`<data_dir>/projects/<slug>/versions/v<N>.html`
- 破坏性变更前自动快照：`<data_dir>/projects/<slug>/backups/<table>-<timestamp>.json`
- 发布：写面板 html 项目目录 `<deploy_dir>/<slug>/index.html`
  （deploy_dir 默认就是 /srv/apphub/code/html），再调面板注册
  `create_or_update_project(slug, name=slug, project_type="html", entrypoint="index.html")`，
  返回 page_ref "/site/<slug>/"。注册失败直接抛错，不静默成功。
- 微书签：直接写平台 links.json（JSON LIST，条目为
  {id, created_at, name, url, note, category}），按 url / 同 slug 去重，原子写回。
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class LocalStorage:
    def __init__(self, data_dir: Path, deploy_dir: Path, bookmarks_file: Path) -> None:
        self.data_dir = Path(data_dir)
        self.deploy_dir = Path(deploy_dir)
        self.bookmarks_file = Path(bookmarks_file)

    def _versions_dir(self, slug: str) -> Path:
        p = self.data_dir / "projects" / slug / "versions"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _backups_dir(self, slug: str) -> Path:
        p = self.data_dir / "projects" / slug / "backups"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def save_version_html(self, slug: str, version: int, html_content: str) -> tuple[str, str]:
        """落盘页面快照，返回 (page_path, page_hash)。"""
        path = self._versions_dir(slug) / f"v{version}.html"
        path.write_text(html_content, encoding="utf-8")
        page_hash = hashlib.sha256(html_content.encode("utf-8")).hexdigest()[:16]
        return str(path), page_hash

    def read_version_html(self, page_path: str) -> str:
        p = Path(page_path)
        if not p.exists():
            raise FileNotFoundError(f"页面快照不存在: {page_path}")
        return p.read_text(encoding="utf-8")

    def save_table_backup(self, slug: str, table_name: str, records: list[dict[str, Any]]) -> str:
        """破坏性改 schema 删表前，服务端自动落盘旧数据快照。"""
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path = self._backups_dir(slug) / f"{table_name}-{ts}.json"
        path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(path)

    def deploy_page(self, slug: str, tier: str, final_html: str) -> str:
        """发布页面为面板 html 项目，返回 page_ref "/site/<slug>/"。

        两个档位都发布为面板 html 项目（无 tier 子目录），因为面板只认
        /srv/apphub/code/html/<slug>/index.html。写文件后调面板注册；
        注册失败直接抛错，调用方不得把这次部署当成功。
        """
        target_dir = self.deploy_dir / slug
        target_dir.mkdir(parents=True, exist_ok=True)
        index_path = target_dir / "index.html"
        index_path.write_text(final_html, encoding="utf-8")

        sys.path.insert(0, "/srv/apphub/panel")
        from services.project_manager import create_or_update_project

        create_or_update_project(
            slug=slug, name=slug, project_type="html", entrypoint="index.html"
        )
        return f"/site/{slug}/"

    def remove_project_files(self, slug: str) -> None:
        """删除项目的部署目录与本地快照目录。

        deploy_dir 默认就是面板 html 目录，所以删 deploy_dir/<slug> 即删面板项目文件。
        另清理旧版 tier 子目录（deploy_dir/html/<slug>、deploy_dir/app/<slug>）。
        注意：面板注册本身不注销（需手动在控制台删项目），这里只删文件与微书签。
        """
        for d in (
            self.deploy_dir / slug,
            self.deploy_dir / "html" / slug,
            self.deploy_dir / "app" / slug,
        ):
            if d.exists():
                shutil.rmtree(d)
        proj_dir = self.data_dir / "projects" / slug
        if proj_dir.exists():
            shutil.rmtree(proj_dir)

    # ---------- 微书签登记（平台 links.json） ----------

    def _load_bookmarks(self) -> list[dict[str, Any]]:
        try:
            raw = self.bookmarks_file.read_text(encoding="utf-8")
        except OSError:
            return []
        try:
            data = json.loads(raw)
        except ValueError:
            return []
        return data if isinstance(data, list) else []

    def _save_bookmarks(self, items: list[dict[str, Any]]) -> None:
        self.bookmarks_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.bookmarks_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.bookmarks_file)

    def upsert_bookmark(self, slug: str, *, title: str, url: str, category: str) -> None:
        """幂等写入一条微书签（links.json 格式）。

        去重：同一 url 视为同一条；同一 slug 下改标题也视为同一条
        （name 相同且 url 是该 slug 的 /site/<slug>/ 地址）。
        其余条目原样保留。
        """
        items = self._load_bookmarks()
        site_suffix = f"/site/{slug}/"
        kept: list[dict[str, Any]] = []
        for it in items:
            it_url = str(it.get("url") or "")
            it_name = str(it.get("name") or "")
            if it_url == url:
                continue
            if it_name == title and it_url.endswith(site_suffix):
                continue
            kept.append(it)
        kept.append(
            {
                "id": secrets.token_hex(4),
                "created_at": time.time(),
                "name": title,
                "url": url,
                "note": "AI 生成器生成",
                "category": category,
            }
        )
        self._save_bookmarks(kept)

    def remove_bookmark(self, slug: str) -> None:
        if not self.bookmarks_file.exists():
            return
        items = self._load_bookmarks()
        site_suffix = f"/site/{slug}/"
        kept = [
            it
            for it in items
            if not (
                str(it.get("url") or "").endswith(site_suffix)
                or str(it.get("name") or "") == slug
            )
        ]
        self._save_bookmarks(kept)
