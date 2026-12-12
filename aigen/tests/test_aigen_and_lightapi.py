"""端到端测试：aigen 控制面 + lightapi 数据面（基于 FastAPI TestClient 与 MockPB）。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.ai_client import AIGenerationResult
from app.config import Settings
from app.main import create_app
from tests.mock_backends import MockAIClient, MockPocketBase


def _install_fake_panel() -> list[dict]:
    """在 sys.modules 里放一个假的面板 services.project_manager，供部署注册用。

    真实盒子上有 /srv/apphub/panel；测试环境没有，部署的注册调用需替身。
    返回记录到的调用列表，供断言注册参数。
    """
    calls: list[dict] = []
    services_pkg = types.ModuleType("services")
    services_pkg.__path__ = []
    pm = types.ModuleType("services.project_manager")

    def create_or_update_project(*, slug, name, project_type, entrypoint):
        calls.append(
            {
                "slug": slug,
                "name": name,
                "project_type": project_type,
                "entrypoint": entrypoint,
            }
        )
        return {"slug": slug}

    pm.create_or_update_project = create_or_update_project
    services_pkg.project_manager = pm
    sys.modules["services"] = services_pkg
    sys.modules["services.project_manager"] = pm
    return calls


class TestAigenAndLightAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self.settings = Settings(
            data_dir=root / "data",
            deploy_dir=root / "deployed",
            bookmarks_file=root / "data" / "bookmarks.json",
            aigen_data_dir=root / "aigen-data",
            max_repair_rounds=3,
        )
        self.pb = MockPocketBase()
        self.ai = MockAIClient()
        self.panel_calls = _install_fake_panel()
        self.app = create_app(settings=self.settings, pb_client=self.pb, ai_client=self.ai)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _wait_task_done(self, task_id: str, timeout: float = 15.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            resp = self.client.get(f"/gen/task/{task_id}")
            self.assertEqual(resp.status_code, 200)
            task = resp.json()["task"]
            if task["status"] in ("done", "failed"):
                return task
            time.sleep(0.2)
        self.fail(f"任务 {task_id} 在 {timeout}s 内未完成")

    def test_html_tier_repair_loop_and_truncation_shortcircuit(self):
        # 1) 截断输出直接中止，不进修复循环
        self.ai.html_queue.append(
            AIGenerationResult(content="<html><body>cut off", finish_reason="MAX_TOKENS", model="gemini-3.8-flash")
        )
        resp = self.client.post("/gen/generate", json={"slug": "cut-page", "prompt": "做一个页面"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["validation"]["truncated"])
        self.assertEqual(body["repair_rounds"], 0)
        self.assertEqual(len(self.ai.repair_calls), 0)

        # 2) JS 语法错误触发自动修复，第 1 轮修好
        self.ai.html_queue.append(
            AIGenerationResult(
                content="<!DOCTYPE html><html><head></head><body><script>const = ;</script></body></html>",
                finish_reason="stop",
                model="gemini-3.8-flash",
            )
        )
        resp2 = self.client.post("/gen/generate", json={"slug": "calc-app", "prompt": "做一个计算器"})
        self.assertEqual(resp2.status_code, 200)
        b2 = resp2.json()
        self.assertTrue(b2["validation"]["ok"])
        self.assertEqual(b2["repair_rounds"], 1)

        # 3) 部署为面板 html 项目并登记微书签（links.json 格式）
        dep = self.client.post("/gen/deploy", json={"slug": "calc-app"})
        self.assertEqual(dep.status_code, 200)
        self.assertEqual(dep.json()["page_ref"], "/site/calc-app/")
        self.assertEqual(dep.json()["url"], "https://html.shoc.zin7.de/site/calc-app/")
        # 面板注册被调到，且参数正确
        self.assertEqual(len(self.panel_calls), 1)
        self.assertEqual(self.panel_calls[0]["slug"], "calc-app")
        self.assertEqual(self.panel_calls[0]["project_type"], "html")
        self.assertEqual(self.panel_calls[0]["entrypoint"], "index.html")
        # 文件写到面板 html 目录
        self.assertTrue((self.settings.deploy_dir / "calc-app" / "index.html").exists())
        # 微书签是 links.json 格式
        bm = json.loads(self.settings.bookmarks_file.read_text(encoding="utf-8"))
        self.assertEqual(len(bm), 1)
        self.assertEqual(bm[0]["name"], "calc-app")
        self.assertEqual(bm[0]["url"], "https://html.shoc.zin7.de/site/calc-app/")
        self.assertEqual(bm[0]["category"], "HTML项目")
        self.assertIn("id", bm[0])
        self.assertIn("created_at", bm[0])

    def test_async_task_html_with_progress_and_usage(self):
        # 异步任务：提交即返回 task_id，后台跑完后任务记录含用量与校验结果
        resp = self.client.post(
            "/gen/task/html", json={"slug": "task-page", "prompt": "做一个番茄炒蛋菜谱单页"}
        )
        self.assertEqual(resp.status_code, 200)
        task_id = resp.json()["task_id"]
        self.assertTrue(task_id)

        task = self._wait_task_done(task_id)
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["stage"], "done")
        self.assertEqual(task["progress"], 100)
        self.assertGreater(task["chars"], 0)
        self.assertIsNotNone(task["verification"])
        self.assertTrue(task["verification"]["ok"])
        # Mock AI 不带 usage，服务层按字符数估算并标注
        self.assertTrue(task["usage_estimated"])
        self.assertGreater(task["completion_tokens"], 0)
        self.assertGreater(task["total_tokens"], 0)
        # 任务 HTML 落盘，可预览
        task_html = (self.settings.aigen_data_dir / "tasks" / f"{task_id}.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("<h1>OK</h1>", task_html)

        # 历史任务列表含这条
        lst = self.client.get("/gen/tasks")
        self.assertEqual(lst.status_code, 200)
        ids = [t["id"] for t in lst.json()["tasks"]]
        self.assertIn(task_id, ids)

        # 部署时带 task_id，回写任务的 page_ref/url
        dep = self.client.post("/gen/deploy", json={"slug": "task-page", "task_id": task_id})
        self.assertEqual(dep.status_code, 200)
        got = self.client.get(f"/gen/task/{task_id}").json()["task"]
        self.assertEqual(got["page_ref"], "/site/task-page/")
        self.assertEqual(got["url"], "https://html.shoc.zin7.de/site/task-page/")

    def test_pricing_get_set_and_validation(self):
        # 默认定价
        g1 = self.client.get("/gen/pricing")
        self.assertEqual(g1.status_code, 200)
        self.assertEqual(g1.json()["input_per_1m_usd"], 0.10)
        self.assertEqual(g1.json()["output_per_1m_usd"], 0.40)
        self.assertEqual(g1.json()["usd_to_cny"], 7.2)

        # 保存新定价并持久化到 pricing.json
        s = self.client.post(
            "/gen/pricing",
            json={"input_per_1m_usd": 0.2, "output_per_1m_usd": 0.5, "usd_to_cny": 7.5},
        )
        self.assertEqual(s.status_code, 200)
        self.assertEqual(s.json()["input_per_1m_usd"], 0.2)
        saved = json.loads((self.settings.aigen_data_dir / "pricing.json").read_text())
        self.assertEqual(saved["usd_to_cny"], 7.5)

        # 再读即新值
        g2 = self.client.get("/gen/pricing")
        self.assertEqual(g2.json()["output_per_1m_usd"], 0.5)

        # 非正数拒绝
        bad = self.client.post(
            "/gen/pricing",
            json={"input_per_1m_usd": -1, "output_per_1m_usd": 0.5, "usd_to_cny": 7.5},
        )
        self.assertEqual(bad.status_code, 400)

    def test_app_tier_full_lifecycle_schema_change_import_rollback_delete(self):
        slug = "my-books"

        # 阶段 1：生成 Schema 草稿（不建表）
        r1 = self.client.post("/gen/schema", json={"slug": slug, "prompt": "个人书单"})
        self.assertEqual(r1.status_code, 200)
        schema = r1.json()["schema"]
        self.assertIsNone(self.pb.get_collection("draft_my_books__books"))

        # 阶段 2：确认 Schema 并建表（连字符转下划线 + PB 护栏）
        r2 = self.client.post("/gen/provision", json={"slug": slug, "schema": schema})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["collections"], ["draft_my_books__books"])
        self.assertIsNotNone(self.pb.get_collection("draft_my_books__books"))

        # 阶段 3：生成页面并跑冒烟测试（且冒烟结束后表内无残留假数据）
        r3 = self.client.post("/gen/page", json={"slug": slug})
        self.assertEqual(r3.status_code, 200)
        b3 = r3.json()
        self.assertTrue(b3["validation"]["ok"], b3["validation"]["errors"])
        self.assertTrue(b3["validation"]["smoke_passed"])
        self.assertEqual(len(self.pb.get_all_records("draft_my_books__books")), 0)

        # lightapi 数据面测试：写入 bool=False 和 number=0（PB 原生 required 会炸，验证护栏）
        c_resp = self.client.post(
            f"/api/db/{slug}/books",
            json={"title": "三体", "pages": 0, "done": False, "status": "todo"},
        )
        self.assertEqual(c_resp.status_code, 200, c_resp.text)
        rec = c_resp.json()
        self.assertEqual(rec["pages"], 0)
        self.assertIs(rec["done"], False)

        # lightapi 白名单拦截系统表与 gen_*
        for forbidden in ("gen_projects", "gen_versions", "_superusers", "other_table"):
            f_resp = self.client.post(f"/api/db/{slug}/{forbidden}/query", json={})
            self.assertEqual(f_resp.status_code, 403, f"expected 403 for {forbidden}")

        # 快车道加可选字段
        add_resp = self.client.post(
            "/gen/schema-change",
            json={
                "slug": slug,
                "mode": "add-field",
                "table": "books",
                "new_fields": [{"name": "note", "type": "text", "required": False}],
            },
        )
        self.assertEqual(add_resp.status_code, 200)

        # 跨 schema 变更直接回滚 v1 应被拒绝（409）
        rb_fail = self.client.post("/gen/rollback", json={"slug": slug, "version": 1, "regenerate": False})
        self.assertEqual(rb_fail.status_code, 409)

        # 显式 regenerate=True 允许复用 prompt 基于当前 schema 重生成
        rb_regen = self.client.post("/gen/rollback", json={"slug": slug, "version": 1, "regenerate": True})
        self.assertEqual(rb_regen.status_code, 200)
        self.assertEqual(rb_regen.json()["version"]["version"], 2)

        # 破坏性变更：导出 + 自动落盘备份 + 删表重建
        new_schema = {
            "tables": [
                {
                    "name": "books",
                    "fields": [
                        {"name": "title", "type": "text", "required": True},
                        {"name": "rating", "type": "number", "required": False},
                    ],
                }
            ]
        }
        dest = self.client.post(
            "/gen/schema-change",
            json={"slug": slug, "mode": "destructive", "new_schema": new_schema},
        )
        self.assertEqual(dest.status_code, 200)
        backup_path = Path(dest.json()["backup_paths"]["books"])
        self.assertTrue(backup_path.exists())

        # 导入：剥离系统元字段，保留 15 位 id，坏行报错跳过
        imp = self.client.post(
            "/gen/import",
            json={
                "slug": slug,
                "table": "books",
                "rows": [
                    {
                        "id": rec["id"],
                        "collectionId": "oldcol",
                        "created": "2026-01-01",
                        "title": "三体",
                        "rating": 5,
                    },
                    {"title": "", "rating": 3},  # 必填为空 -> 跳过并报错
                ],
            },
        )
        self.assertEqual(imp.status_code, 200)
        self.assertEqual(imp.json()["imported"], 1)
        self.assertEqual(imp.json()["failed"], 1)

        # 稳定发布：只改 status=stable，不改物理表名
        pub = self.client.post("/gen/publish", json={"slug": slug})
        self.assertEqual(pub.status_code, 200)
        self.assertEqual(pub.json()["project"]["status"], "stable")
        self.assertIsNotNone(self.pb.get_collection("draft_my_books__books"))

        # 删除前不确认被拒（409）
        del_no = self.client.delete(f"/gen/project?slug={slug}&confirm=false")
        self.assertEqual(del_no.status_code, 409)

        # 确认后级联删除
        del_ok = self.client.delete(f"/gen/project?slug={slug}&confirm=true")
        self.assertEqual(del_ok.status_code, 200)
        self.assertEqual(del_ok.json()["deleted_collections"], ["draft_my_books__books"])
        self.assertIsNone(self.pb.get_collection("draft_my_books__books"))


if __name__ == "__main__":
    unittest.main()
