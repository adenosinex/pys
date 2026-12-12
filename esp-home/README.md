# ESP 家庭温度与光照多年监控分析项目

本项目针对 ESP + DS18B20 温度传感器 + 10-bit 光敏电阻（原始 ADC 值越大越暗，`0=最亮`、`1024=全黑`）积累的多年每日 `.log` 文本数据，提供从**原始日志清洗、异常过滤、特征提取、多格式存储**到**高清图表与纯离线交互式看板**的一站式工程化方案。

## 目录结构

```text
esp_home_monitor/
├── README.md                              # 项目说明与使用指南
├── requirements.txt                       # Python 依赖（pandas / numpy / pyarrow / matplotlib）
├── src/
│   ├── etl_pipeline.py                    # 原始日志递归清洗、亮度换算、作息/降温率计算与多格式导出
│   └── build_charts_and_dashboard.py      # 生成 5 张高清 PNG 图表与离线交互式 HTML 看板
├── data/
│   └── processed/
│       ├── esp_clean_full.parquet         # 132.8 万条清洗后全量分钟级数据（Zstd 压缩，Python/DuckDB 秒级读取）
│       ├── esp_hourly.csv                 # 小时级聚合数据（UTF-8-SIG，Excel 直接打开不乱码）
│       ├── esp_daily_summary.csv          # 每日汇总（温度极值、平均亮度、推算关灯/亮灯时间、深夜降温斜率、疑似离家标记）
│       ├── esp_monthly_summary.csv        # 月度/年度同比统计汇总
│       ├── esp_data.db                    # SQLite 数据库（含 hourly_readings / daily_summary / monthly_summary / metadata）
│       └── data_quality_report.json       # 数据质量与清洗统计体检报告
├── charts/                                # 5 张 220 DPI 中文分析图（历年叠加、年度热力图、作息趋势、四季日内节律、设备体检）
└── dashboard/
    └── index.html                         # 纯离线交互式中文数据看板（无需联网或启服务，浏览器双击即开）
```

## 快速上手

1. **直接查看分析结果**：双击打开 `dashboard/index.html` 即可交互式浏览历年温度、亮度、关灯作息、四季节律与每日明细；静态高清图在 `charts/` 目录。
2. **用 Excel / SQL 二次分析**：
   - Excel 直接打开 `data/processed/esp_daily_summary.csv` 或 `esp_monthly_summary.csv`。
   - SQLite 客户端（如 DB Browser for SQLite）打开 `data/processed/esp_data.db`。
   - Python / DuckDB 高速读取全量分钟级数据：
     ```python
     import pandas as pd
     df = pd.read_parquet("data/processed/esp_clean_full.parquet")
     ```
3. **后续有新日志时一键增量重跑**：
   ```bash
   pip install -r requirements.txt
   python3 src/etl_pipeline.py --input-dir /你的原始日志文件夹 --output-dir data/processed
   python3 src/build_charts_and_dashboard.py --processed-dir data/processed --charts-dir charts --dashboard-path dashboard/index.html
   ```

## 数据清洗与特征说明

- **容错解析**：同时兼容 4 列标准格式与早期 3 列无光照格式，自动跳过固件断包乱码行（如 `532 / C,L`），并按 Unix 时间戳去重（自动消除 NAS/网盘同步冲突副本）。
- **传感器错误码过滤**：自动将 DS18B20 掉线错误码 `-127.0°C` 与上电复位错误码 `85.0°C` 置空（保留原始 `temp_raw_c` 与 `is_temp_valid` 标记便于溯源）。
- **光敏电阻反向换算**：因原始 ADC 数值越大越暗，采用 `brightness_pct = (1024 - light_adc) / 1024 * 100` 转为 `0%`（全黑）至 `100%`（最亮），并划分 `bright_daylight` / `indoor_lit` / `dim_ambient` / `dark` 四档状态。
- **作息与离家推算**：
  - `lights_off_hour`：以晚间 20:00 至次日 05:30 为窗口，定位最后一次显著亮态（`ADC < 950`）转入稳定黑暗（`ADC >= 980`）的时刻（超过 24.0 表示次日凌晨，如 `24.5` = 次日 `00:30`）。
  - `night_cooling_c_per_hr`：每日 00:30–05:30 室温线性回归斜率（°C/小时），用于量化不同季节/年份的房屋保温性能。
  - `is_likely_away`：当晚间 19:30–23:30 超过 95% 时间处于全黑（`ADC >= 990`）且波动极小时标记为疑似离家日。
