"""全局配置管理（环境变量驱动）。

平台默认值（盒子 shoc）：
- apirelay 在 127.0.0.1:19501，模型 id 带 vertex/ 前缀；
- 发布目录就是面板 html 项目目录 /srv/apphub/code/html；
- 微书签就是 links.json；
- relay token 与 PB 超级用户凭据均从盒上文件读，不进 .env、不进代码。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


# 部署产物对外域名（面板 html 项目实际挂载域；按档位分流）
# HTML 档（纯静态页）-> html 视图；App 档（轻应用）-> app 视图。
DEPLOYED_BASE_URL = "https://html.shoc.zin7.de"
APP_BASE_URL = "https://app.shoc.zin7.de"
# 控制台自身域名（aigen 服务）
CONSOLE_BASE_URL = "https://ai.shoc.zin7.de"


@dataclass(frozen=True)
class Settings:
    # 服务基础配置
    host: str = os.getenv("AIGEN_HOST", "127.0.0.1")
    port: int = int(os.getenv("AIGEN_PORT", "8095"))
    public_base_url: str = os.getenv("AIGEN_PUBLIC_BASE_URL", CONSOLE_BASE_URL).rstrip("/")
    # 部署页面对外域名（微书签 URL 用）；App 档用 app 域，见 deploy_project
    deployed_base_url: str = os.getenv("AIGEN_DEPLOYED_BASE_URL", DEPLOYED_BASE_URL).rstrip("/")
    app_base_url: str = os.getenv("AIGEN_APP_BASE_URL", APP_BASE_URL).rstrip("/")

    # PocketBase 主库配置（v0.23+）
    pb_url: str = os.getenv("PB_URL", "http://127.0.0.1:8090").rstrip("/")
    pb_superuser_email: str = os.getenv("PB_SUPERUSER_EMAIL", "")
    pb_superuser_password: str = os.getenv("PB_SUPERUSER_PASSWORD", "")
    # PB 超级用户凭据文件（lightapi 网关密钥；环境变量优先，留空时读此文件）
    pb_creds_file: Path = Path(
        os.getenv("PB_CREDS_FILE", "/srv/apphub/data/projects/lightapi/gateway.secret.json")
    )

    # apirelay（Gemini）配置
    apirelay_url: str = os.getenv("APIRELAY_URL", "http://127.0.0.1:19501/v1/chat/completions")
    apirelay_api_key: str = os.getenv("APIRELAY_API_KEY", "")
    # relay token 文件（环境变量 APIRELAY_API_KEY 优先，留空时读此文件）
    relay_token_file: Path = Path(
        os.getenv("RELAY_TOKEN_FILE", "/srv/apphub/data/projects/aigen/relay_token")
    )
    default_model: str = os.getenv("AIGEN_DEFAULT_MODEL", "vertex/gemini-3.8-flash")
    max_output_tokens: int = int(os.getenv("AIGEN_MAX_OUTPUT_TOKENS", "32000"))
    max_repair_rounds: int = int(os.getenv("AIGEN_MAX_REPAIR_ROUNDS", "3"))

    # 本地落盘目录（版本快照、破坏性变更自动备份、发布页面、微书签）
    data_dir: Path = Path(os.getenv("AIGEN_DATA_DIR", "/srv/apphub/data"))
    deploy_dir: Path = Path(os.getenv("AIGEN_DEPLOY_DIR", "/srv/apphub/code/html"))
    bookmarks_file: Path = Path(
        os.getenv("AIGEN_BOOKMARKS_FILE", "/srv/apphub/data/projects/links/links.json")
    )
    # aigen 自身任务数据目录（tasks.json + tasks/<id>.html）
    aigen_data_dir: Path = Path(
        os.getenv("AIGEN_PROJECT_DATA_DIR", "/srv/apphub/data/projects/aigen")
    )

    # lightapi 既有 allowlist（逗号分隔，除本项目 draft_<slug>__* 外额外放行的集合）
    lightapi_allowlist_raw: str = os.getenv("LIGHTAPI_ALLOWLIST", "")

    # Node 可执行路径（用于 node --check）
    node_bin: str = os.getenv("NODE_BIN", "node")

    @property
    def lightapi_allowlist(self) -> frozenset[str]:
        items = [s.strip() for s in self.lightapi_allowlist_raw.split(",") if s.strip()]
        return frozenset(items)


def resolve_relay_token(cfg: "Settings") -> str:
    """relay token：环境变量 APIRELAY_API_KEY 优先，留空时读 relay_token 文件。

    返回值是密钥本身，调用方不得打印、不得记日志。
    """
    if cfg.apirelay_api_key:
        return cfg.apirelay_api_key
    try:
        return Path(cfg.relay_token_file).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def resolve_pb_creds(cfg: "Settings") -> tuple[str, str]:
    """PB 超级用户：环境变量优先，留空时读 lightapi 网关密钥文件。

    网关密钥文件是 JSON，键为 email / password。返回值不得打印、不得记日志。
    """
    if cfg.pb_superuser_email and cfg.pb_superuser_password:
        return cfg.pb_superuser_email, cfg.pb_superuser_password
    try:
        import json as _json

        data = _json.loads(Path(cfg.pb_creds_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    return str(data.get("email") or ""), str(data.get("password") or "")


def load_settings() -> Settings:
    """每次调用按当前环境变量重新构建 Settings，便于测试覆盖。"""
    return Settings(
        host=os.getenv("AIGEN_HOST", "127.0.0.1"),
        port=int(os.getenv("AIGEN_PORT", "8095")),
        public_base_url=os.getenv("AIGEN_PUBLIC_BASE_URL", CONSOLE_BASE_URL).rstrip("/"),
        deployed_base_url=os.getenv("AIGEN_DEPLOYED_BASE_URL", DEPLOYED_BASE_URL).rstrip("/"),
        pb_url=os.getenv("PB_URL", "http://127.0.0.1:8090").rstrip("/"),
        pb_superuser_email=os.getenv("PB_SUPERUSER_EMAIL", ""),
        pb_superuser_password=os.getenv("PB_SUPERUSER_PASSWORD", ""),
        pb_creds_file=Path(
            os.getenv("PB_CREDS_FILE", "/srv/apphub/data/projects/lightapi/gateway.secret.json")
        ),
        apirelay_url=os.getenv("APIRELAY_URL", "http://127.0.0.1:19501/v1/chat/completions"),
        apirelay_api_key=os.getenv("APIRELAY_API_KEY", ""),
        relay_token_file=Path(
            os.getenv("RELAY_TOKEN_FILE", "/srv/apphub/data/projects/aigen/relay_token")
        ),
        default_model=os.getenv("AIGEN_DEFAULT_MODEL", "vertex/gemini-3.8-flash"),
        max_output_tokens=int(os.getenv("AIGEN_MAX_OUTPUT_TOKENS", "32000")),
        max_repair_rounds=int(os.getenv("AIGEN_MAX_REPAIR_ROUNDS", "3")),
        data_dir=Path(os.getenv("AIGEN_DATA_DIR", "/srv/apphub/data")),
        deploy_dir=Path(os.getenv("AIGEN_DEPLOY_DIR", "/srv/apphub/code/html")),
        bookmarks_file=Path(
            os.getenv("AIGEN_BOOKMARKS_FILE", "/srv/apphub/data/projects/links/links.json")
        ),
        aigen_data_dir=Path(
            os.getenv("AIGEN_PROJECT_DATA_DIR", "/srv/apphub/data/projects/aigen")
        ),
        lightapi_allowlist_raw=os.getenv("LIGHTAPI_ALLOWLIST", ""),
        node_bin=os.getenv("NODE_BIN", "node"),
    )
