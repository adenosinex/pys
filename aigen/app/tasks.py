"""异步生成任务与定价持久化（aigen 自身数据目录）。

任务：生成改为后台线程跑，任务记录落盘到 <aigen_data_dir>/tasks.json，
页面快照拷到 <aigen_data_dir>/tasks/<id>.html，刷新页面也不丢。
进度是真实的：流式输出时 on_progress 回调带已输出字符数，进度条随 token 走；
校验 / 修复阶段由服务层经 on_progress 哨兵（"verifying" / "repairing"）通知。

用量：任务记录只存原始 token 数（prompt_tokens / completion_tokens /
total_tokens）与 usage_estimated（是否估算）。成本不在服务端算，由前端
按 GET /gen/pricing 拿到的定价现算，改定价立即重算，不用重新生成。

定价：<aigen_data_dir>/pricing.json，三个正数
{input_per_1m_usd, output_per_1m_usd, usd_to_cny}，默认按 OpenRouter
上 google/gemini-3.8-flash 的实际标价（输入 0.75 / 输出 3.75
美元每 1M tokens，汇率 7.2），2026-11-23 核实（OpenRouter 标价；
3.7 Flash 也是同一价）。
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable


# 阶段 -> （中文标签，基准进度%）
STAGES: dict[str, tuple[str, int]] = {
    "queued": ("已排队", 5),
    "calling": ("正在调用 API 生成页面", 10),
    "verifying": ("正在校验页面", 80),
    "repairing": ("正在修复页面", 88),
    "done": ("完成", 100),
    "failed": ("失败", 100),
}

# 流式生成阶段的进度：10% 起，随输出字符数爬到 70%
CALLING_BASE = 10
CALLING_SPAN = 60
CALLING_CHARS_FULL = 20000  # 约 20000 字符（约 5000 tokens）视为满格

DEFAULT_PRICING: dict[str, float] = {
    "input_per_1m_usd": 0.75,
    "output_per_1m_usd": 3.75,
    "usd_to_cny": 7.2,
}
PRICING_KEYS = ("input_per_1m_usd", "output_per_1m_usd", "usd_to_cny")


def load_pricing(base_dir: Path) -> dict[str, float]:
    """读定价；文件缺失或非法时返回默认值（不抛错）。"""
    path = Path(base_dir) / "pricing.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(DEFAULT_PRICING)
    if not isinstance(data, dict):
        return dict(DEFAULT_PRICING)
    out = dict(DEFAULT_PRICING)
    for k in PRICING_KEYS:
        try:
            v = float(data.get(k))
        except (TypeError, ValueError):
            continue
        if v > 0:
            out[k] = v
    return out


def save_pricing(base_dir: Path, pricing: dict[str, Any]) -> dict[str, float]:
    """校验三个值均为正数后原子保存，返回保存后的值。"""
    vals: dict[str, float] = {}
    for k in PRICING_KEYS:
        try:
            v = float(pricing[k])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"{k} 必须是数字")
        if v <= 0:
            raise ValueError(f"{k} 必须为正数")
        vals[k] = v
    path = Path(base_dir) / "pricing.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(vals, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return vals


class TaskStore:
    """任务记录持久化（tasks.json + tasks/<id>.html），线程安全。"""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = Path(base_dir)
        self.tasks_dir = self.base_dir / "tasks"
        self.tasks_file = self.base_dir / "tasks.json"
        self._lock = threading.Lock()

    def _load(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self.tasks_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return data if isinstance(data, list) else []

    def _save(self, tasks: list[dict[str, Any]]) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.tasks_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.tasks_file)

    def create_task(self, kind: str, slug: str, prompt: str, **extra: Any) -> dict[str, Any]:
        task: dict[str, Any] = {
            "id": secrets.token_hex(4),
            "kind": kind,
            "slug": slug,
            "prompt": prompt,
            "status": "running",
            "stage": "queued",
            "stage_label": STAGES["queued"][0],
            "progress": STAGES["queued"][1],
            "chars": 0,
            "created_at": int(time.time()),
            "finished_at": None,
            "version": None,
            "page_path": "",
            "page_ref": "",
            "url": "",
            "error": "",
            "verification": None,
            "repair_rounds": 0,
            # 实际所用模型（主生成返回的 AIGenerationResult.model；遇 429 降级时会是默认模型，
            # 与创建时传的请求模型可能不同。创建时先填请求模型，完成后以实际模型覆盖。）
            "model": "",
            # 用量（原始 token 数；成本由前端按定价现算）
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "usage_estimated": False,
        }
        task.update(extra)
        with self._lock:
            tasks = self._load()
            tasks.insert(0, task)
            self._save(tasks[:50])
        return dict(task)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            for t in self._load():
                if t.get("id") == task_id:
                    return dict(t)
        return None

    def list_tasks(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(t) for t in self._load()[:limit]]

    def update_task(self, task_id: str, **fields: Any) -> None:
        with self._lock:
            tasks = self._load()
            for t in tasks:
                if t.get("id") == task_id:
                    t.update(fields)
                    break
            self._save(tasks)

    def save_task_html(self, task_id: str, html_text: str) -> str:
        self.tasks_dir.mkdir(parents=True, exist_ok=True)
        path = self.tasks_dir / (task_id + ".html")
        path.write_text(html_text, encoding="utf-8")
        return str(path)

    def read_task_html(self, task_id: str) -> str:
        path = self.tasks_dir / (task_id + ".html")
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return ""


def run_task(
    store: TaskStore,
    task_id: str,
    func: Callable[..., dict[str, Any]],
    *args: Any,
    **kwargs: Any,
) -> threading.Thread:
    """在守护线程里跑 func（服务层生成方法），用 on_progress 实时更新任务。

    func 收到 on_progress 回调：
    - int：流式已输出字符数 -> 阶段 calling，进度 10% + min(60, chars/20000*60)；
    - "verifying" / "repairing"：阶段哨兵 -> 切到校验 80% / 修复 88%。
    完成后把版本快照拷到 tasks/<id>.html 供预览，并把用量写进任务记录。
    """

    state = {"stage": "calling"}

    def _on_progress(value: Any) -> None:
        if isinstance(value, str):
            if value == "verifying":
                state["stage"] = "verifying"
                label, pct = STAGES["verifying"]
                store.update_task(task_id, stage="verifying", stage_label=label, progress=pct)
            elif value == "repairing":
                state["stage"] = "repairing"
                label, pct = STAGES["repairing"]
                store.update_task(task_id, stage="repairing", stage_label=label, progress=pct)
            return
        try:
            chars = int(value)
        except (TypeError, ValueError):
            return
        if state["stage"] == "calling":
            progress = CALLING_BASE + min(
                CALLING_SPAN, int(chars / CALLING_CHARS_FULL * CALLING_SPAN)
            )
        elif state["stage"] == "repairing":
            progress = STAGES["repairing"][1]
        else:
            progress = STAGES["verifying"][1]
        store.update_task(task_id, chars=chars, progress=progress)

    def _runner() -> None:
        try:
            label, pct = STAGES["calling"]
            store.update_task(task_id, stage="calling", stage_label=label, progress=pct)
            result = func(*args, on_progress=_on_progress, **kwargs)

            ver = result.get("version") or {}
            page_path = str(ver.get("page_path") or "")
            html_text = ""
            if page_path:
                try:
                    html_text = Path(page_path).read_text(encoding="utf-8")
                except OSError:
                    html_text = ""
            if not html_text and result.get("html"):
                html_text = str(result["html"])
            if html_text:
                store.save_task_html(task_id, html_text)

            usage = result.get("usage") or {}
            deployed = result.get("deployed") or {}
            # 实际所用模型：服务层返回的主生成模型（已含 429 降级）；若无则保留创建时填的请求模型。
            actual_model = result.get("model") or (store.get_task(task_id) or {}).get("model") or ""
            label, pct = STAGES["done"]
            store.update_task(
                task_id,
                status="done",
                stage="done",
                stage_label=label,
                progress=pct,
                finished_at=int(time.time()),
                chars=len(html_text),
                version=int(ver["version"]) if ver.get("version") is not None else None,
                page_path=page_path,
                page_ref=str(deployed.get("page_ref") or ""),
                url=str(deployed.get("url") or ""),
                verification=result.get("validation"),
                repair_rounds=int(result.get("repair_rounds") or 0),
                model=actual_model,
                prompt_tokens=int(usage.get("prompt_tokens") or 0),
                completion_tokens=int(usage.get("completion_tokens") or 0),
                total_tokens=int(usage.get("total_tokens") or 0),
                usage_estimated=bool(result.get("usage_estimated")),
            )
        except Exception as exc:  # noqa: BLE001 - 任务失败要落盘，不能让线程静默死掉
            label, pct = STAGES["failed"]
            store.update_task(
                task_id,
                status="failed",
                stage="failed",
                stage_label=label,
                progress=pct,
                finished_at=int(time.time()),
                error=str(exc),
            )

    th = threading.Thread(target=_runner, daemon=True)
    th.start()
    return th
