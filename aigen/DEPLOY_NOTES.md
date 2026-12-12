# aigen v3 — 平台集成部署说明（shoc）

> 本文件记录本次平台集成改动（相对上传的 aigen-v3_0 压缩包）。
> 部署方式是**面板 web 项目**（不是压缩包自带的独立 systemd 服务）。
> 只改代码，不含任何密钥值；凭据一律从盒上文件读。

## 1. 改了什么（文件级）

| 文件 | 改动 |
|---|---|
| `app/config.py` | 默认值改成平台真实值：apirelay `http://127.0.0.1:19501/v1/chat/completions`、模型 `vertex/gemini-3.8-flash`、max_tokens 32000、deploy_dir `/srv/apphub/code/html`、bookmarks `/srv/apphub/data/projects/links/links.json`。新增 `relay_token_file`（默认 `/srv/apphub/data/projects/aigen/relay_token`）、`pb_creds_file`（默认 `/srv/apphub/data/projects/lightapi/gateway.secret.json`）、`aigen_data_dir`（默认 `/srv/apphub/data/projects/aigen`）、`deployed_base_url`（`https://html.shoc.zin7.de`）。新增 `resolve_relay_token()` / `resolve_pb_creds()`（环境变量优先，留空读文件）。环境变量覆盖仍有效。 |
| `app/ai_client.py` | 流式输出：默认 `stream=True`，SSE 解析 `data:` 行、累积 `delta.content`，`on_progress(字符数)` 节流回调（≥500 字符或 ≥0.5 秒一次）；流式请求带 `stream_options: {"include_usage": true}`，末 chunk 取 `usage`；流式失败自动回落一次性 POST。`AIGenerationResult` 增加 `usage` 字段（`{prompt_tokens, completion_tokens, total_tokens}` 或 None）。`generate_html / generate_schema / generate_app_page / repair_html` 均透传 `on_progress`。 |
| `app/pb_client.py`、`app/ai_client.py` | 两个 `httpx.Client` 加 `trust_env=False`：只调 loopback 服务，永不走代理；同时修掉沙箱 `no_proxy` 含 `[::1]` 时 httpx 解析抛 `InvalidURL` 的问题。 |
| `app/storage.py` | 平台集成重写。`deploy_page`：写 `<deploy_dir>/<slug>/index.html`（无 tier 子目录），再调面板 `create_or_update_project(slug, name=slug, project_type="html", entrypoint="index.html")` 注册，返回 `"/site/<slug>/"`；注册失败直接抛错。`upsert_bookmark` / `remove_bookmark`：直接读写平台 `links.json`（LIST，条目 `{id, created_at, name, url, note, category}`），按 url / 同 slug 去重，原子写回。`remove_project_files`：删部署目录与数据快照；面板注册不注销（需手动在控制台删项目）。 |
| `app/html_injector.py` | `prepare_deployed_html` 增加：① 把页面内 `/static/...` 引用改写为绝对地址 `https://ai.shoc.zin7.de/static/...`（部署页住在 html.shoc.zin7.de，相对路径会 404）；② 注入 `<meta name="apphub-api-base" content="https://ai.shoc.zin7.de/web/aigen">`，让 SDK 在已发布页面上把数据请求发往 aigen 服务。预览的 `<base href="https://ai.shoc.zin7.de/">` 不变。 |
| `app/services/aigen_service.py` | `on_progress` 透传到 `generate_html_project / generate_app_page / repair_page / _validate_with_repair_loop`；`_validate_with_repair_loop` 在校验开始与每轮修复前发 `"verifying"` / `"repairing"` 哨兵。累计全部 AI 调用的 usage 返回（`usage` + `usage_estimated`）；relay 没给 usage 时按字符数估算（tokens ≈ 字符数/4，输入按 prompt + 约 1000 字符系统提示词估算）并标注。`deploy_project`：微书签 URL 改用 `deployed_base_url`（`https://html.shoc.zin7.de`，不是 ai 域），返回里加 `url`；发布时把静态基址与 API 基址传给 injector。 |
| `app/tasks.py` | 新增。`TaskStore`：任务持久化到 `<aigen_data_dir>/tasks.json`（最多 50 条）+ `<aigen_data_dir>/tasks/<id>.html`，线程安全。任务字段含 `stage / stage_label / progress / chars / verification / repair_rounds / prompt_tokens / completion_tokens / total_tokens / usage_estimated / page_ref / url`。阶段进度：queued 5 → calling 10 + min(60, chars/20000×60)（随 token 走，10%→70%）→ verifying 80 → repairing 88 → done/failed 100。`run_task` 在守护线程跑服务方法，完成后把版本快照拷到 `tasks/<id>.html` 并写用量。另含定价读写：`load_pricing / save_pricing`（见第 4 节）。 |
| `app/routers/aigen.py` | 新增任务接口：`POST /gen/task/html`、`POST /gen/task/app-page`（建任务并后台跑）、`GET /gen/task/{id}`（done 时含 html）、`GET /gen/tasks`（最新 20 条，不含 html）。新增定价接口：`GET /gen/pricing`、`POST /gen/pricing`。`DeployRequest` 加可选 `task_id`，部署成功后回写该任务的 `page_ref` / `url`。其余同步接口（schema/provision/deploy/publish/rollback/delete/export/import/schema-change/repair）原样保留。 |
| `app/main.py` | `create_app`：relay token 与 PB 凭据改走 `config.resolve_*`（环境变量优先，留空读盒上文件）；创建 `TaskStore` 挂到 `app.state.task_store`。CORS 中间件扩展到 `/api/db/`（已发布页面跨域调数据）与 `/static/`（沙箱预览），均加 `Access-Control-Allow-Origin: *`。 |
| `static/console.html` | 全部 fetch 改相对路径（`BASE = location.pathname` 去尾斜杠 + `/`，`api()` 去掉前导 `/` 后拼接），适配面板 `/web/aigen/` 挂载。生成按钮改走新任务接口，新增进度卡（进度条 + 阶段文字 + 已输出字符 + 百分比，1.5 秒轮询）。新增「历史任务」区（时间、prompt 摘要、状态、字符数、用量成本、查看结果 / 跟进进度、已部署链接）。项目列表里已部署项目显示「打开 ↗」快捷链接（`https://html.shoc.zin7.de/site/<slug>/`）。部署成功后显示可点链接。模型默认值改为 `vertex/gemini-3.8-flash`。prompt 占位为中性示例（番茄炒蛋菜谱），无巫山内容。新增定价面板（见第 4 节）。 |
| `static/apphub-db.js` | `callDirect` 读 `<meta name="apphub-api-base">` 作为数据接口基址（已发布页面用）；无该 meta 时走同源相对路径（原有行为不变，测试不受影响）。 |
| `scripts/init_pb_collections.py` | 改用 `config.resolve_pb_creds()`，环境变量留空时读 lightapi 网关密钥文件（与服务一致）。 |
| `.env.example` | 按平台真实默认值重写；凭据项留空并注明从盒上文件读，不要把真实值写进 .env。 |
| `tests/test_aigen_and_lightapi.py` | 部署断言改成平台值：`page_ref == "/site/<slug>/"`、`url == "https://html.shoc.zin7.de/site/<slug>/"`、微书签按 links.json 格式断言（`name / url / category / id / created_at`），另断言面板注册被调到且参数正确、文件落到面板 html 目录。新增：异步任务端到端测试（提交 → 轮询 → done，含用量估算标注、任务 HTML 落盘、部署回写任务 URL）与定价接口测试（默认 / 保存 / 再读 / 非正数 400）。测试里用 `sys.modules` 假面板 `services.project_manager` 替身（真实盒子上有面板，不用替身）。 |

## 2. 部署步骤（盒上，面板项目）

1. 把代码放到面板项目目录（例如 `/srv/apphub/code/python/aigen/`），入口 `app:app`。
2. 面板注册 / 更新项目 aigen：类型 web，启动命令用 uvicorn：
   `{python} -m uvicorn app.main:app --host 127.0.0.1 --port {port}`
   （面板分配端口；不要用压缩包里的 `deploy/aigen.service`，那是独立 systemd 部署，不走面板。）
3. 装依赖：进项目 venv 装 `requirements.txt`（fastapi、uvicorn、httpx、pydantic、html5lib、tinycss2）。盒上有 node v18.19.1，JS 检查可用。
4. 初始化 PB 集合（只需一次，幂等）：
   `python3 scripts/init_pb_collections.py`
   凭据自动读 lightapi 网关密钥文件，不用另外传。
5. 确认两个凭据文件存在（只读，不打印值）：
   - `/srv/apphub/data/projects/aigen/relay_token`
   - `/srv/apphub/data/projects/lightapi/gateway.secret.json`
6. 重启 aigen 服务，访问 `https://ai.shoc.zin7.de/`（面板门禁后进 `/web/aigen/`）验证。

## 3. .env（盒上实际需要的值）

面板启动时一般不需要 .env，默认值已是平台真实值。如需覆盖：

| 变量 | 默认值（已正确，一般不用设） |
|---|---|
| `APIRELAY_URL` | `http://127.0.0.1:19501/v1/chat/completions` |
| `AIGEN_DEFAULT_MODEL` | `vertex/gemini-3.8-flash` |
| `AIGEN_MAX_OUTPUT_TOKENS` | `32000` |
| `AIGEN_DATA_DIR` | `/srv/apphub/data` |
| `AIGEN_DEPLOY_DIR` | `/srv/apphub/code/html` |
| `AIGEN_BOOKMARKS_FILE` | `/srv/apphub/data/projects/links/links.json` |
| `AIGEN_PROJECT_DATA_DIR` | `/srv/apphub/data/projects/aigen` |
| `AIGEN_PUBLIC_BASE_URL` | `https://ai.shoc.zin7.de` |
| `AIGEN_DEPLOYED_BASE_URL` | `https://html.shoc.zin7.de` |
| `PB_URL` | `http://127.0.0.1:8090` |
| `PB_CREDS_FILE` | `/srv/apphub/data/projects/lightapi/gateway.secret.json` |
| `RELAY_TOKEN_FILE` | `/srv/apphub/data/projects/aigen/relay_token` |

`APIRELAY_API_KEY` / `PB_SUPERUSER_EMAIL` / `PB_SUPERUSER_PASSWORD` 留空即可（服务读上面两个文件）。不要把真实 token / 密码写进 .env。

## 4. 定价与成本显示（新增需求）

- **默认值**：输入价 0.10 美元/1M tokens、输出价 0.40 美元/1M tokens、汇率 7.2。控制台定价面板注明“默认按 OpenRouter 同类 Flash 模型估算，可自行修改”。定价是公开模型价格，不是密钥。
- **存储**：服务端 `/srv/apphub/data/projects/aigen/pricing.json`，不存浏览器 localStorage，跨浏览器持久。
- **接口**：`GET /gen/pricing` 返回三个值；`POST /gen/pricing {input_per_1m_usd, output_per_1m_usd, usd_to_cny}`，三个值须为正数，否则 400。
- **成本计算在前端做**：`cost_cny = (prompt_tokens/1e6 × input_per_1m_usd + completion_tokens/1e6 × output_per_1m_usd) × usd_to_cny`，四舍五入到 0.1 元。任务记录只存原始 token 数，不存金额；改完定价立即重算，不用重新生成。
- **显示格式**：输入 token 以 M 为单位，精确到 0.01M；成本人民币精确到 0.1 元。示例：`输入 0.01M · 输出 0.01M · 约 ¥0.1`（“约”表示用量是估算的）。任务结果区与历史任务列表都显示。
- **用量来源**：relay 非流式响应自带 usage；流式靠 `stream_options.include_usage` 从末 chunk 取。两者都没有时按字符数估算（tokens ≈ 字符数/4），并在任务记录里置 `usage_estimated=true`，显示时加“约”。
- **注意**：单页生成通常只有几千 token，按默认定价成本约 ¥0.03，四舍五入到 0.1 元后显示为 ¥0.0，这是正常的（不是算错）。

## 5. 没改 / 已知缺口

- **压缩包里的 `deploy/`（`aigen.service`、`nginx-ai.shoc.zin7.de.conf`）没动**：那是独立 systemd + 直连 uvicorn 的部署形态，与面板部署冲突，不要用。面板部署沿用已有的 ai.shoc.zin7.de nginx（→面板 :17800）。
- **nginx 需补一条 `/static/` 规则**（部署页与沙箱预览都要从 ai 域加载 `/static/`，而面板只把 `/web/aigen/` 指到本服务，ai 域根路径的 `/static/` 默认是面板自己的静态目录，会 404）。在 ai.shoc.zin7.de 的 nginx 里加：
  ```nginx
  # aigen 静态文件（SDK 与 vendor 库），直接指到 aigen 项目端口，不走面板门禁
  location /static/ {
      proxy_pass http://127.0.0.1:<aigen实际端口>/static/;
      proxy_set_header Host $host;
      add_header Access-Control-Allow-Origin "*" always;
  }
  ```
  `<aigen实际端口>` 填面板给 aigen 分配的端口。没加这条时：控制台本身能打开（它走 `/web/aigen/`），但部署页的 Pico.css / Chart.js / AppDB SDK 加载不到，App 档已发布页的数据调用也会受影响。
- **面板门禁与数据接口**：已发布页经 `https://ai.shoc.zin7.de/web/aigen/api/db/...` 调数据（跨域，服务已加 CORS）。若 aigen 项目的面板访问级别要求登录，未登录访客打不开已发布 App 页的数据功能；如需公开访问，把 aigen 的访问级别设为低（open）或在面板放行。HTML 档页面不受影响（无数据调用）。
- **面板注册不注销**：删除项目时只删文件、PB 集合与微书签，面板里的 html 项目注册需手动在控制台删除（`storage.remove_project_files` 有注释）。
- **JS 语法检查依赖盒上 node**：已确认盒上有 node v18.19.1，`node --check` 可用。
- **流式 `stream_options.include_usage`**：按 OpenAI 兼容约定发；若 relay 不支持该字段，流式会失败并自动回落一次性 POST（用量仍从响应取，不影响生成，只丢实时进度）。

## 6. 测试

本地 venv（Python 3.12，requirements.txt）+ node v24：

```
python -m unittest discover -s tests -v
# Ran 18 tests in ~1.3s — OK
```

含：命名/schema、查询翻译、validator、SDK 双模式（node 实测）、injector、
aigen+lightapi 全链路（HTML 档修复循环/截断短路、App 档全生命周期、部署+微书签）、
异步任务（提交→轮询→完成、用量估算、部署回写任务 URL）、定价接口（默认/保存/再读/非法值 400）。

另单独验证过流式路径（MockTransport 模拟 SSE）：`stream_options.include_usage` 正确发出，
末 chunk 的 usage 被捕获，`on_progress` 按字符数回调；流式 500 时回落一次性 POST 且用量正常。
