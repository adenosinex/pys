# AI 应用生成器（aigen v3）

基于《AI 应用生成器设计文档 v3》完整构建的轻应用生成与运行平台：**全程主库 PocketBase（v0.23+）**，支持 **HTML 档** 与 **App 档（两阶段生成）**，共用极简完备控制台（`ai.shoc.zin7.de`）。

## 目录结构

```
aigen/
├── app/
│   ├── main.py                  # FastAPI 主入口（控制面 + 数据面 + 控制台 + /static CORS）
│   ├── config.py                # 环境变量配置
│   ├── naming.py                # 第 4 节命名规范、禁 `--`、物理表名 `draft_<slug>__<table>`
│   ├── schema_validator.py      # 第 5/7 节字段白名单、PB 建表护栏、写入层校验与导入清洗
│   ├── query_translator.py      # 第 5/10 节查询白名单与类型安全 PB filter/sort 翻译
│   ├── pb_client.py             # PocketBase v0.23+ 服务端超级用户客户端
│   ├── ai_client.py             # apirelay (Gemini) 生成与修复客户端
│   ├── validator.py             # 第 11 节六步验证（截断/HTML5/CSS/JS/外链/AppDB+冒烟）
│   ├── html_injector.py         # 第 9/10 节发布 meta 注入与沙箱预览 <base>/polyfill 注入
│   ├── storage.py               # 第 7/13 节版本快照、破坏性变更自动备份与微书签
│   ├── services/
│   │   ├── aigen_service.py     # 控制面 + DDL 全流程编排
│   │   └── lightapi_service.py  # 数据面集合白名单 + 写入校验 + CRUD
│   └── routers/
│       ├── aigen.py             # /gen/* 全部接口
│       └── lightapi.py          # /api/db/* 全部数据接口
├── static/
│   ├── apphub-db.js             # 同源 AppDB SDK（直连 fetch / 预览 postMessage 双模式）
│   ├── console.html             # 两档共用控制台（沙箱 iframe 无 allow-same-origin）
│   └── vendor/                  # 本地自托管基础库（Pico.css v2.1.1 + Chart.js）
├── scripts/
│   ├── init_pb_collections.py   # 幂等初始化主库 gen_projects / gen_versions 集合
│   └── fetch_vendors.sh         # 服务器拉取 Pico.css 与 Chart.js 脚本
├── deploy/
│   ├── nginx-ai.shoc.zin7.de.conf
│   └── aigen.service
└── tests/                       # 全链路自动化测试（内置 Mock PB + Mock apirelay）
```

## 快速部署

1. 安装依赖（需 Python 3.11+ 与 Node.js 18+）：
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
2. 拉取本地基础库到 `static/vendor/`：
   ```bash
   bash scripts/fetch_vendors.sh
   ```
3. 配置环境变量并初始化主库 PocketBase 集合：
   ```bash
   cp .env.example .env
   # 编辑 .env 填入 PB_URL、PB_SUPERUSER_EMAIL/PASSWORD、APIRELAY_URL/KEY 与端口
   set -a && source .env && set +a
   python3 scripts/init_pb_collections.py
   ```
4. 启动服务：
   ```bash
   uvicorn app.main:app --host "$AIGEN_HOST" --port "$AIGEN_PORT"
   ```
5. 配置 Nginx 反代（参考 `deploy/nginx-ai.shoc.zin7.de.conf`），确保 `/static/` 返回 `Access-Control-Allow-Origin: *`。

## 运行自动化测试

无需真实 PocketBase 或 apirelay，内置完整内存 Mock 与真实 `node --check`：

```bash
python3 -m unittest discover -s tests -v
```
