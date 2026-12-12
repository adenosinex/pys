"""aigen 服务主入口（FastAPI）。

同时提供：
- `/`：两档共用控制台页面（`static/console.html`）
- `/static/*`：同源 SDK（`apphub-db.js`）与本地基础库（`/static/vendor/`），自动附加 `Access-Control-Allow-Origin: *` 供沙箱预览 `<script type="module">` 使用
- `/gen/*`：aigen 控制面 + DDL 接口（含异步任务 /gen/task/* 与定价 /gen/pricing）
- `/api/db/*`：lightapi 纯数据面接口（已发布页面跨域调用时同样附加 CORS 头）
- `/healthz`：健康检查

凭据只从盒上文件读，不进代码、不进 .env、不打印：
- relay token：环境变量 APIRELAY_API_KEY 优先，留空时读 relay_token 文件；
- PB 超级用户：环境变量 PB_SUPERUSER_EMAIL/PASSWORD 优先，留空时读
  lightapi 网关密钥文件（JSON，键为 email / password）。
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .ai_client import AIClientProtocol, ApiRelayClient
from .config import Settings, load_settings, resolve_pb_creds, resolve_relay_token
from .pb_client import PBClientProtocol, PocketBaseClient
from .routers import aigen as aigen_router
from .routers import lightapi as lightapi_router
from .services.aigen_service import AigenService
from .services.lightapi_service import LightAPIService
from .storage import LocalStorage
from .tasks import TaskStore

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"


def create_app(
    *,
    settings: Settings | None = None,
    pb_client: PBClientProtocol | None = None,
    ai_client: AIClientProtocol | None = None,
) -> FastAPI:
    cfg = settings or load_settings()
    pb_email, pb_password = resolve_pb_creds(cfg)
    pb = pb_client or PocketBaseClient(cfg.pb_url, pb_email, pb_password)
    ai = ai_client or ApiRelayClient(
        cfg.apirelay_url,
        resolve_relay_token(cfg),
        default_model=cfg.default_model,
        max_output_tokens=cfg.max_output_tokens,
    )
    storage = LocalStorage(cfg.data_dir, cfg.deploy_dir, cfg.bookmarks_file)
    lightapi_svc = LightAPIService(pb, extra_allowlist=cfg.lightapi_allowlist)
    aigen_svc = AigenService(cfg, pb, ai, storage, lightapi_svc)
    task_store = TaskStore(cfg.aigen_data_dir)

    app = FastAPI(title="AI 应用生成器 (aigen)", version="3.0.0")
    app.state.settings = cfg
    app.state.pb = pb
    app.state.ai = ai
    app.state.storage = storage
    app.state.lightapi_service = lightapi_svc
    app.state.aigen_service = aigen_svc
    app.state.task_store = task_store

    # CORS：/static/（沙箱预览加载 SDK/基础库）与 /api/db/（已发布页面跨域调数据）
    # 均附加 Access-Control-Allow-Origin: *；与 Nginx 配置双保险。
    @app.middleware("http")
    async def static_cors_middleware(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith(("/static/", "/api/db/")):
            response.headers["Access-Control-Allow-Origin"] = "*"
        return response

    app.include_router(aigen_router.router)
    app.include_router(lightapi_router.router)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    def console_index():
        return FileResponse(str(STATIC_DIR / "console.html"))

    @app.get("/healthz")
    def healthz():
        return JSONResponse({"status": "ok", "service": "aigen", "version": "3.0.0"})

    return app


app = create_app()
