# esp-behavior：ESP 家庭温光两层行为分析系统

基于分钟级（62 秒采样、秒级时间戳）家庭温光数据，将**无上下文物理信号原语（Layer 1）**与**上下文行为归因（Layer 2）**彻底解耦，支持通过 `esp-home` 接口持续增量拉取新数据并持久化到本地 SQLite。

## 架构概览

1. **接口增量同步（`src/ingest.py` + `src/pipeline.py`）**
   - 先请求 `api/data/meta` 校验远端最新时间，再结合 `ETag / Last-Modified` 原子更新本地 `data/cache/esp_clean_full.parquet`。
   - 增量更新时自动向前保留 7 天回看缓冲（`incremental_lookback_days`），确保跨午夜睡眠与 7 天滚动暗态基线 `dark_floor` 无缝衔接；仅原子替换受影响日期的 L1/L2 记录，不破坏已有的 `l2_feedback` 人工抽检数据。
2. **Layer 1 物理原语层（`src/l1_detector.py` + `config/l1_params.yaml`）**
   - 纯波形分析，不含任何人类语义。
   - 提取 9 类原语：`LIGHT_STEP_UP/DOWN`、`LIGHT_SPIKE_UP/DOWN`、`LIGHT_RAMP_UP/DOWN`、`DARK_PLATEAU`、`TEMP_SLOPE_SHIFT`、`SENSOR_GAP`。
   - 保留 `post_std`（跳变后 10 分钟平台平稳度）与动态滚动 `dark_floor_pct`，解决跨月暗态基线漂移和午后云层波动干扰。
3. **Layer 2 行为归因层（`src/l2_engine.py` + `config/l2_rules.yaml`）**
   - 仅消费 `l1_events` 与 `daily_context`，不碰原始分钟表。
   - 内置 6 类行为规则：`SLEEP_LIGHTS_OFF`、`WAKE_UP`、`DAYTIME_ACTIVITY`（区分“午休后恢复”与“午后有人进入/开灯”）、`EVENING_LIGHTS_ON`、`LIKELY_AWAY_DAY`、`THERMAL_EVENT`。
   - 修改 `config/l2_rules.yaml` 后执行 `replay --l2-only` 可在 1 秒内完成全量历史重算；每条行为均记录 `source_event_ids` 可反查 L1 原语。
4. **轻量复核看板（`web/app.py`）**
   - 单日亮度+温度分钟曲线叠加动态 `dark_floor` 与 L2 标注；点击 L2 行为高亮对应 L1 原语，支持“准/误”人工抽检落库。

## 快速启动

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 1. 首次从接口拉取并全量构建本地 SQLite（支持环境变量覆盖 ESP_HOME_TOKEN / ESP_HOME_BASE_URL）
python -m src.pipeline sync --full

# 2. 后续定时增量更新（上游无新数据时自动跳过）
python -m src.pipeline sync

# 3. 调整 config/l2_rules.yaml 后秒级重跑 Layer 2（不联网、不重算 Layer 1）
python -m src.pipeline replay --l2-only

# 4. 查看本地统计
python -m src.pipeline stats

# 5. 启动复核 Web 看板（兼容 apphub gunicorn WSGI: web.app:app）
gunicorn -w 2 -b 127.0.0.1:8092 web.app:app
```

## 定时更新（systemd）

参考 `systemd/proj-esp-behavior-sync.service` 与 `.timer`，每 2 小时自动调用 `python -m src.pipeline sync`。
