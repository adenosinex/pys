#!/usr/bin/env python3
"""
ESP 家庭温度与光照监控：可视化图表与离线交互式看板生成器
------------------------------------------------------
输入：data/processed/ 下的清洗结果
输出：
  - charts/01_yearly_temp_overlay.png        历年同月/同日室温叠加对比图
  - charts/02_temp_calendar_heatmap.png      多年室温年度日历热力图
  - charts/03_sleep_schedule_trend.png       基于光敏电阻推算的夜间关灯与早间亮灯作息趋势
  - charts/04_thermal_diurnal_profile.png    四季 24 小时温度与亮度日内曲线 + 夜间降温率分布
  - charts/05_data_quality_and_anomalies.png 传感器健康度、硬件错误码与数据覆盖率月度体检
  - dashboard/index.html                     纯离线自包含交互式中文数据看板（双击即开，零外部依赖）
"""

import argparse
import json
import os
from datetime import datetime

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import matplotlib.colors as mcolors
from matplotlib import font_manager
import numpy as np
import pandas as pd


def setup_chinese_font():
    candidates = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
    ]
    for path in candidates:
        if os.path.exists(path):
            font_manager.fontManager.addfont(path)
            prop = font_manager.FontProperties(fname=path)
            plt.rcParams["font.family"] = prop.get_name()
            break
    else:
        plt.rcParams["font.sans-serif"] = ["Noto Sans CJK SC", "SimHei", "WenQuanYi Micro Hei", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    plt.rcParams["figure.dpi"] = 150
    plt.rcParams["savefig.dpi"] = 220


def style_ax(ax, grid_axis="y"):
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color("#CBD5E1")
    ax.spines["bottom"].set_color("#CBD5E1")
    ax.tick_params(colors="#475569", labelsize=9.5)
    if grid_axis:
        ax.grid(axis=grid_axis, linestyle="--", alpha=0.4, color="#CBD5E1")


def chart_01_yearly_temp_overlay(daily: pd.DataFrame, out_path: str):
    d = daily.copy()
    d["dt"] = pd.to_datetime(d["date"])
    d["year"] = d["dt"].dt.year
    d["doy"] = d["dt"].dt.dayofyear
    d["smooth_temp"] = d["temp_mean_c"].rolling(7, min_periods=3, center=True).mean()

    colors = {2023: "#94A3B8", 2024: "#0EA5E9", 2025: "#F59E0B", 2026: "#EF4444"}
    fig, ax = plt.subplots(figsize=(12, 5.2))
    fig.patch.set_facecolor("white")

    for yr, grp in d.groupby("year"):
        grp = grp.sort_values("doy")
        lw = 2.4 if yr == 2026 else 1.8
        alpha = 0.95 if yr >= 2025 else 0.8
        ax.plot(grp["doy"], grp["smooth_temp"], label=f"{yr}年（7日滑动均温）", color=colors.get(yr, "#334155"), linewidth=lw, alpha=alpha)
        ax.fill_between(
            grp["doy"],
            grp["temp_min_c"].rolling(7, min_periods=3, center=True).mean(),
            grp["temp_max_c"].rolling(7, min_periods=3, center=True).mean(),
            color=colors.get(yr, "#334155"),
            alpha=0.07,
        )

    month_starts = [1, 32, 60, 91, 121, 152, 182, 213, 244, 274, 305, 335]
    month_labels = [f"{m}月" for m in range(1, 13)]
    ax.set_xticks(month_starts)
    ax.set_xticklabels(month_labels)
    ax.set_xlim(1, 366)
    ax.set_ylabel("室内日均温度 (°C)", fontsize=10.5, color="#1E293B", fontweight="bold")
    ax.set_title("历年室内温度同比叠加曲线（2023–2026，7日滑动均值与日内温差带）", fontsize=13.5, fontweight="bold", color="#0F172A", pad=14)
    style_ax(ax, "both")
    ax.legend(frameon=True, facecolor="white", edgecolor="#E2E8F0", loc="upper left", ncol=4, fontsize=9.5)
    plt.tight_layout()
    plt.savefig(out_path, bbox_inches="tight")
    plt.close(fig)


def chart_02_temp_calendar_heatmap(daily: pd.DataFrame, out_path: str):
    d = daily.copy()
    d["dt"] = pd.to_datetime(d["date"])
    years = sorted([y for y in d["dt"].dt.year.unique() if y >= 2024])
    vmin, vmax = np.nanpercentile(d["temp_mean_c"].dropna(), [2, 98])

    fig, axes = plt.subplots(len(years), 1, figsize=(13, 2.35 * len(years) + 0.8), gridspec_kw={"hspace": 0.45})
    fig.patch.set_facecolor("white")
    if len(years) == 1:
        axes = [axes]

    cmap = plt.cm.RdYlBu_r.copy()
    cmap.set_bad("#F1F5F9")

    for ax, yr in zip(axes, years):
        start = pd.Timestamp(f"{yr}-01-01")
        end = pd.Timestamp(f"{yr}-12-31")
        full = pd.date_range(start, end, freq="D")
        s = d.set_index("dt")["temp_mean_c"].reindex(full)

        grid = np.full((7, 53), np.nan)
        for dt_i, val in s.items():
            # 周索引：以当年1月1日所在周为0
            week = int((dt_i.dayofyear - 1 + start.dayofweek) // 7)
            dow = dt_i.dayofweek
            if week < 53:
                grid[dow, week] = val

        im = ax.imshow(grid, aspect="auto", cmap=cmap, vmin=vmin, vmax=vmax, interpolation="nearest")
        ax.set_yticks(range(7))
        ax.set_yticklabels(["一", "二", "三", "四", "五", "六", "日"], fontsize=8.5, color="#475569")
        ax.set_title(f"{yr} 年每日室内均温日历（浅灰为缺测日）", loc="left", fontsize=11, fontweight="bold", color="#1E293B", pad=6)

        m_ticks, m_labels = [], []
        for m in range(1, 13):
            first = pd.Timestamp(f"{yr}-{m:02d}-01")
            wk = int((first.dayofyear - 1 + start.dayofweek) // 7)
            m_ticks.append(wk)
            m_labels.append(f"{m}月")
        ax.set_xticks(m_ticks)
        ax.set_xticklabels(m_labels, fontsize=9, color="#475569")
        for spine in ax.spines.values():
            spine.set_visible(False)

    cbar = fig.colorbar(im, ax=axes, orientation="vertical", fraction=0.018, pad=0.02)
    cbar.set_label("日均温度 (°C)", fontsize=10, color="#1E293B")
    fig.suptitle("多年室内温度年度日历热力图（2024–2026）", fontsize=14, fontweight="bold", color="#0F172A", y=0.98)
    plt.savefig(out_path, bbox_inches="tight")
    plt.close(fig)


def chart_03_sleep_schedule_trend(daily: pd.DataFrame, out_path: str):
    d = daily.copy()
    d["dt"] = pd.to_datetime(d["date"])
    d = d.sort_values("dt")

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(12, 6.8), sharex=True, gridspec_kw={"hspace": 0.25})
    fig.patch.set_facecolor("white")

    # 上图：夜间关灯时间
    off = d.dropna(subset=["lights_off_hour"]).copy()
    off["roll14"] = off["lights_off_hour"].rolling(14, min_periods=5, center=True).median()
    ax1.scatter(off["dt"], off["lights_off_hour"], s=14, alpha=0.45, color="#6366F1", label="单日推算关灯时刻")
    ax1.plot(off["dt"], off["roll14"], color="#312E81", linewidth=2.2, label="14日中位趋势线")
    ax1.axhline(24.0, color="#EF4444", linestyle=":", linewidth=1.2, alpha=0.75, label="午夜 00:00 分界线")
    ax1.set_yticks([21, 22, 23, 24, 25, 26, 27])
    ax1.set_yticklabels(["21:00", "22:00", "23:00", "00:00", "01:00", "02:00", "03:00"])
    ax1.set_ylim(20.5, 27.5)
    ax1.set_ylabel("夜间关灯/入睡时刻", fontsize=10, fontweight="bold", color="#1E293B")
    ax1.set_title("基于光敏电阻推算的夜间关灯与早间转亮作息趋势（数值越大越暗）", fontsize=13.5, fontweight="bold", color="#0F172A", pad=12)
    style_ax(ax1, "both")
    ax1.legend(loc="upper left", frameon=True, facecolor="white", edgecolor="#E2E8F0", ncol=3, fontsize=9)

    # 下图：早间转亮时间
    morn = d.dropna(subset=["morning_bright_hour"]).copy()
    morn["roll14"] = morn["morning_bright_hour"].rolling(14, min_periods=5, center=True).median()
    ax2.scatter(morn["dt"], morn["morning_bright_hour"], s=14, alpha=0.45, color="#F59E0B", label="单日早间转亮时刻")
    ax2.plot(morn["dt"], morn["roll14"], color="#B45309", linewidth=2.2, label="14日中位趋势线")
    ax2.set_yticks([5, 6, 7, 8, 9, 10])
    ax2.set_yticklabels(["05:00", "06:00", "07:00", "08:00", "09:00", "10:00"])
    ax2.set_ylim(4.8, 10.5)
    ax2.set_ylabel("早间首次转亮时刻", fontsize=10, fontweight="bold", color="#1E293B")
    ax2.xaxis.set_major_locator(mdates.MonthLocator(interval=3))
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    style_ax(ax2, "both")
    ax2.legend(loc="upper left", frameon=True, facecolor="white", edgecolor="#E2E8F0", ncol=2, fontsize=9)

    plt.tight_layout()
    plt.savefig(out_path, bbox_inches="tight")
    plt.close(fig)


def chart_04_thermal_diurnal_profile(hourly: pd.DataFrame, daily: pd.DataFrame, out_path: str):
    h = hourly.copy()
    h["dt"] = pd.to_datetime(h["datetime_hour"])
    h["month"] = h["dt"].dt.month
    h["hour"] = h["dt"].dt.hour

    def map_season(m):
        if m in (3, 4, 5):
            return "春季 (3-5月)"
        if m in (6, 7, 8):
            return "夏季 (6-8月)"
        if m in (9, 10, 11):
            return "秋季 (9-11月)"
        return "冬季 (12-2月)"

    h["season"] = h["month"].apply(map_season)
    season_order = ["春季 (3-5月)", "夏季 (6-8月)", "秋季 (9-11月)", "冬季 (12-2月)"]
    season_colors = {
        "春季 (3-5月)": "#10B981",
        "夏季 (6-8月)": "#EF4444",
        "秋季 (9-11月)": "#F59E0B",
        "冬季 (12-2月)": "#3B82F6",
    }

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13, 5.0))
    fig.patch.set_facecolor("white")

    for s in season_order:
        sub = h[h["season"] == s].groupby("hour")["temp_mean_c"].mean()
        ax1.plot(sub.index, sub.values, marker="o", markersize=4, linewidth=2.2, label=s, color=season_colors[s])
    ax1.set_xticks(range(0, 24, 3))
    ax1.set_xticklabels([f"{x:02d}:00" for x in range(0, 24, 3)])
    ax1.set_xlabel("时刻", fontsize=10, color="#334155")
    ax1.set_ylabel("平均室温 (°C)", fontsize=10.5, fontweight="bold", color="#1E293B")
    ax1.set_title("四季 24 小时室内温度日内节律", fontsize=12.5, fontweight="bold", color="#0F172A", pad=10)
    style_ax(ax1, "both")
    ax1.legend(frameon=True, facecolor="white", edgecolor="#E2E8F0", fontsize=9)

    for s in season_order:
        sub = h[h["season"] == s].groupby("hour")["brightness_mean_pct"].mean()
        ax2.plot(sub.index, sub.values, marker="s", markersize=4, linewidth=2.2, label=s, color=season_colors[s])
    ax2.set_xticks(range(0, 24, 3))
    ax2.set_xticklabels([f"{x:02d}:00" for x in range(0, 24, 3)])
    ax2.set_xlabel("时刻", fontsize=10, color="#334155")
    ax2.set_ylabel("平均相对亮度 (%，0%=全黑)", fontsize=10.5, fontweight="bold", color="#1E293B")
    ax2.set_title("四季 24 小时室内亮度日内节律（光敏换算）", fontsize=12.5, fontweight="bold", color="#0F172A", pad=10)
    style_ax(ax2, "both")
    ax2.legend(frameon=True, facecolor="white", edgecolor="#E2E8F0", fontsize=9)

    plt.tight_layout()
    plt.savefig(out_path, bbox_inches="tight")
    plt.close(fig)


def chart_05_data_quality_and_anomalies(hourly: pd.DataFrame, monthly: pd.DataFrame, out_path: str):
    h = hourly.copy()
    h["ym"] = h["datetime_hour"].str.slice(0, 7)
    err_m = h.groupby("ym")["temp_invalid_cnt"].sum().reindex(monthly["year_month"]).fillna(0)

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(12.5, 6.2), sharex=True, gridspec_kw={"hspace": 0.25})
    fig.patch.set_facecolor("white")

    x = np.arange(len(monthly))
    bars1 = ax1.bar(x, monthly["days_recorded"], color="#0EA5E9", alpha=0.85, width=0.68, label="月度有记录天数")
    ax1.axhline(30, color="#94A3B8", linestyle="--", linewidth=1, alpha=0.7)
    ax1.set_ylabel("有效记录天数 (天)", fontsize=10, fontweight="bold", color="#1E293B")
    ax1.set_title("设备运行稳定性与传感器异常月度体检（2023-12 至 2026-11）", fontsize=13.5, fontweight="bold", color="#0F172A", pad=12)
    style_ax(ax1, "y")
    ax1.legend(loc="lower right", frameon=True, facecolor="white", edgecolor="#E2E8F0", fontsize=9)

    ax2.bar(x, err_m.values, color="#EF4444", alpha=0.82, width=0.68, label="DS18B20 异常读数条数（-127°C / 85°C）")
    ax2.set_ylabel("异常读数条数", fontsize=10, fontweight="bold", color="#1E293B")
    ax2.set_xticks(x[::2])
    ax2.set_xticklabels(monthly["year_month"].iloc[::2], rotation=40, ha="right", fontsize=8.8)
    style_ax(ax2, "y")
    ax2.legend(loc="upper right", frameon=True, facecolor="white", edgecolor="#E2E8F0", fontsize=9)

    plt.tight_layout()
    plt.savefig(out_path, bbox_inches="tight")
    plt.close(fig)


def build_offline_dashboard(daily: pd.DataFrame, monthly: pd.DataFrame, hourly: pd.DataFrame, report: dict, out_html: str):
    # 准备精简 JSON 数据嵌入 HTML，实现完全离线交互（零 CDN 依赖）
    daily_records = []
    for _, r in daily.iterrows():
        daily_records.append(
            {
                "d": r["date"],
                "t_avg": None if pd.isna(r["temp_mean_c"]) else float(r["temp_mean_c"]),
                "t_min": None if pd.isna(r["temp_min_c"]) else float(r["temp_min_c"]),
                "t_max": None if pd.isna(r["temp_max_c"]) else float(r["temp_max_c"]),
                "br": None if pd.isna(r["brightness_mean_pct"]) else float(r["brightness_mean_pct"]),
                "off": None if pd.isna(r["lights_off_hour"]) else float(r["lights_off_hour"]),
                "off_s": "" if pd.isna(r["lights_off_str"]) else str(r["lights_off_str"]),
                "morn": None if pd.isna(r["morning_bright_hour"]) else float(r["morning_bright_hour"]),
                "cool": None if pd.isna(r["night_cooling_c_per_hr"]) else float(r["night_cooling_c_per_hr"]),
                "away": bool(r["is_likely_away"]) if pd.notna(r["is_likely_away"]) else False,
                "cov": float(r["coverage_pct"]),
            }
        )

    monthly_records = monthly.where(pd.notna(monthly), None).to_dict(orient="records")

    # 计算四季 24 小时平均曲线
    h = hourly.copy()
    h["dt"] = pd.to_datetime(h["datetime_hour"])
    h["month"] = h["dt"].dt.month
    h["hour"] = h["dt"].dt.hour
    diurnal = {}
    for name, months in [("春(3-5月)", [3, 4, 5]), ("夏(6-8月)", [6, 7, 8]), ("秋(9-11月)", [9, 10, 11]), ("冬(12-2月)", [12, 1, 2])]:
        sub = h[h["month"].isin(months)].groupby("hour").agg(t=("temp_mean_c", "mean"), b=("brightness_mean_pct", "mean"))
        diurnal[name] = {
            "t": [round(float(sub.loc[hr, "t"]), 2) if hr in sub.index else None for hr in range(24)],
            "b": [round(float(sub.loc[hr, "b"]), 2) if hr in sub.index else None for hr in range(24)],
        }

    # 查找极值日期
    d_valid = daily.dropna(subset=["temp_mean_c"])
    coldest_row = d_valid.loc[d_valid["temp_min_c"].idxmin()]
    hottest_row = d_valid.loc[d_valid["temp_max_c"].idxmax()]

    payload = {
        "report": report,
        "daily": daily_records,
        "monthly": monthly_records,
        "diurnal": diurnal,
        "extremes": {
            "coldest_date": coldest_row["date"],
            "coldest_temp": float(coldest_row["temp_min_c"]),
            "hottest_date": hottest_row["date"],
            "hottest_temp": float(hottest_row["temp_max_c"]),
        },
    }

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>ESP 家庭温控与光照多年数据分析看板</title>
<style>
  :root {{
    --bg: #F8FAFC; --card: #FFFFFF; --text: #0F172A; --muted: #64748B;
    --border: #E2E8F0; --accent: #0EA5E9; --warm: #EF4444; --amber: #F59E0B; --indigo: #6366F1; --green: #10B981;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.55;
  }}
  header {{
    background: linear-gradient(135deg, #0F172A 0%, #1E293B 100%);
    color: #F8FAFC; padding: 28px 32px 24px;
  }}
  header h1 {{ margin: 0 0 6px; font-size: 24px; font-weight: 700; letter-spacing: -0.01em; }}
  header p {{ margin: 0; color: #94A3B8; font-size: 14px; }}
  .container {{ max-width: 1320px; margin: 0 auto; padding: 24px 24px 48px; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 16px; margin-bottom: 24px; }}
  .kpi {{
    background: var(--card); border: 1px solid var(--border); border-radius: 12px;
    padding: 16px 18px; box-shadow: 0 1px 2px rgba(15,23,42,0.04);
  }}
  .kpi .label {{ font-size: 12.5px; color: var(--muted); font-weight: 500; }}
  .kpi .val {{ font-size: 26px; font-weight: 700; margin: 4px 0 2px; color: var(--text); }}
  .kpi .sub {{ font-size: 12px; color: var(--muted); }}
  .card {{
    background: var(--card); border: 1px solid var(--border); border-radius: 12px;
    padding: 20px 22px; margin-bottom: 20px; box-shadow: 0 1px 2px rgba(15,23,42,0.04);
  }}
  .card-head {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 14px; }}
  .card-head h2 {{ margin: 0; font-size: 16.5px; font-weight: 700; }}
  .controls {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
  select, input[type="text"], button {{
    font-size: 13px; padding: 6px 11px; border-radius: 8px; border: 1px solid var(--border);
    background: #FFF; color: var(--text); cursor: pointer;
  }}
  button.active {{ background: #0F172A; color: #FFF; border-color: #0F172A; }}
  canvas {{ width: 100%; display: block; }}
  .two-col {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(460px, 1fr)); gap: 20px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ padding: 9px 10px; border-bottom: 1px solid var(--border); text-align: right; }}
  th:first-child, td:first-child {{ text-align: left; }}
  th {{ background: #F8FAFC; color: #475569; font-weight: 600; position: sticky; top: 0; }}
  .table-wrap {{ max-height: 360px; overflow: auto; border: 1px solid var(--border); border-radius: 8px; }}
  .badge {{ display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 11.5px; font-weight: 600; }}
  .badge-away {{ background: #FEF3C7; color: #92400E; }}
  .badge-home {{ background: #DCFCE7; color: #166534; }}
  .gallery {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(380px, 1fr)); gap: 16px; }}
  .gallery img {{ width: 100%; border-radius: 8px; border: 1px solid var(--border); cursor: zoom-in; }}
  .note {{ font-size: 12.5px; color: var(--muted); margin-top: 8px; }}
  .tooltip {{
    position: fixed; pointer-events: none; background: rgba(15,23,42,0.92); color: #F8FAFC;
    padding: 8px 11px; border-radius: 8px; font-size: 12px; display: none; z-index: 999; line-height: 1.5;
  }}
</style>
</head>
<body>
<header>
  <h1>ESP 家庭温控与光照多年数据分析看板</h1>
  <p id="header-sub"></p>
</header>

<div class="container">
  <div class="kpi-grid" id="kpi-grid"></div>

  <div class="card">
    <div class="card-head">
      <h2>每日温度 / 亮度 / 关灯作息交互式趋势图</h2>
      <div class="controls">
        <select id="year-filter">
          <option value="ALL">全部年份 (2023–2026)</option>
          <option value="2026">2026 年</option>
          <option value="2025">2025 年</option>
          <option value="2024">2024 年</option>
          <option value="2023">2023 年</option>
        </select>
        <button class="metric-btn active" data-metric="temp">室内日均温 (°C)</button>
        <button class="metric-btn" data-metric="bright">平均亮度 (%)</button>
        <button class="metric-btn" data-metric="sleep">夜间关灯时刻</button>
        <button class="metric-btn" data-metric="cool">深夜降温速率 (°C/h)</button>
      </div>
    </div>
    <canvas id="main-chart" height="310"></canvas>
    <div class="note">提示：将鼠标移至曲线上方可查看当日精确温度、最高/最低温、推算关灯时间及是否疑似离家。</div>
  </div>

  <div class="two-col">
    <div class="card">
      <div class="card-head"><h2>四季 24 小时温度节律</h2></div>
      <canvas id="diurnal-temp-chart" height="250"></canvas>
    </div>
    <div class="card">
      <div class="card-head"><h2>四季 24 小时亮度节律（光敏反向换算）</h2></div>
      <canvas id="diurnal-bright-chart" height="250"></canvas>
    </div>
  </div>

  <div class="card">
    <div class="card-head">
      <h2>月度统计汇总表</h2>
    </div>
    <div class="table-wrap">
      <table id="monthly-table">
        <thead>
          <tr>
            <th>月份</th><th>记录天数</th><th>均温 (°C)</th><th>最低 (°C)</th><th>最高 (°C)</th>
            <th>日均温差 (°C)</th><th>平均亮度 (%)</th><th>中位关灯时刻</th><th>深夜降温 (°C/h)</th><th>疑似离家(天)</th>
          </tr>
        </thead>
        <tbody></tbody>
      </table>
    </div>
  </div>

  <div class="card">
    <div class="card-head">
      <h2>每日明细检索</h2>
      <div class="controls">
        <input type="text" id="date-search" placeholder="输入日期筛选，如 2025-07 或 2026-11" />
        <label style="font-size:13px;color:#475569;"><input type="checkbox" id="away-only" /> 仅看疑似离家日</label>
      </div>
    </div>
    <div class="table-wrap">
      <table id="daily-table">
        <thead>
          <tr>
            <th>日期</th><th>均温 (°C)</th><th>最低 (°C)</th><th>最高 (°C)</th>
            <th>亮度 (%)</th><th>推算关灯</th><th>深夜降温 (°C/h)</th><th>状态</th><th>覆盖率</th>
          </tr>
        </thead>
        <tbody></tbody>
      </table>
    </div>
  </div>

  <div class="card">
    <div class="card-head"><h2>静态高清分析图集（位于 charts/ 目录）</h2></div>
    <div class="gallery">
      <img src="../charts/01_yearly_temp_overlay.png" alt="历年温度叠加" />
      <img src="../charts/02_temp_calendar_heatmap.png" alt="年度热力图" />
      <img src="../charts/03_sleep_schedule_trend.png" alt="作息趋势图" />
      <img src="../charts/04_thermal_diurnal_profile.png" alt="四季日内曲线" />
      <img src="../charts/05_data_quality_and_anomalies.png" alt="传感器体检" />
    </div>
  </div>
</div>

<div class="tooltip" id="tooltip"></div>

<script>
const DATA = {json.dumps(payload, ensure_ascii=False)};

function fmtHour24Plus(v) {{
  if (v === null || v === undefined) return "—";
  let h = Math.floor(v), m = Math.round((v - h) * 60);
  if (m === 60) {{ h += 1; m = 0; }}
  const pad = n => String(n).padStart(2, "0");
  return h >= 24 ? `次日 ${{pad(h - 24)}}:${{pad(m)}}` : `${{pad(h)}}:${{pad(m)}}`;
}}

// 1. 头部与 KPI
const r = DATA.report;
document.getElementById("header-sub").textContent =
  `数据范围：${{r.date_start}} 至 ${{r.date_end}} ｜ 共解析 ${{r.total_files}} 个日志、${{r.final_rows_count.toLocaleString()}} 条清洗后分钟级记录 ｜ 生成时间：${{r.generated_at}}`;

const kpis = [
  {{ label: "实录天数 / 跨度", val: `${{r.days_with_data}} 天`, sub: `总跨度 ${{r.calendar_days_span}} 天（缺测 ${{r.missing_days_count}} 天）` }},
  {{ label: "全期平均室温", val: `${{r.temp_overall_mean_c}} °C`, sub: `中位数 ${{r.temp_overall_median_c}} °C` }},
  {{ label: "历史最低 / 最高温", val: `${{DATA.extremes.coldest_temp}} / ${{DATA.extremes.hottest_temp}} °C`, sub: `极冷 ${{DATA.extremes.coldest_date}} · 极热 ${{DATA.extremes.hottest_date}}` }},
  {{ label: "中位夜间关灯时刻", val: fmtHour24Plus(r.median_lights_off_hour_24plus), sub: `成功识别 ${{r.lights_off_detected_days}} 个夜晚` }},
  {{ label: "疑似晚间离家天数", val: `${{r.likely_away_days_total}} 天`, sub: `19:30–23:30 持续全黑无灯光波动` }},
  {{ label: "传感器温度有效率", val: `${{r.temp_valid_ratio_pct}}%`, sub: `已清洗 -127°C(${{r.temp_err_neg127_count}}) 与 85°C(${{r.temp_err_85_count}})` }},
];
document.getElementById("kpi-grid").innerHTML = kpis.map(k =>
  `<div class="kpi"><div class="label">${{k.label}}</div><div class="val">${{k.val}}</div><div class="sub">${{k.sub}}</div></div>`
).join("");

// 2. 轻量 Canvas 折线图引擎（纯离线零依赖）
let currentYear = "ALL", currentMetric = "temp";
const mainCanvas = document.getElementById("main-chart");
const tooltip = document.getElementById("tooltip");
let lastPoints = [];

function drawMainChart() {{
  const dpr = window.devicePixelRatio || 1;
  const W = mainCanvas.clientWidth || 1000, H = 310;
  mainCanvas.width = W * dpr; mainCanvas.height = H * dpr;
  const ctx = mainCanvas.getContext("2d");
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, W, H);

  const filtered = DATA.daily.filter(x => currentYear === "ALL" || x.d.startsWith(currentYear));
  const getter = {{
    temp: x => x.t_avg,
    bright: x => x.br,
    sleep: x => x.off,
    cool: x => x.cool
  }}[currentMetric];
  const color = {{ temp: "#EF4444", bright: "#F59E0B", sleep: "#6366F1", cool: "#0EA5E9" }}[currentMetric];
  const vals = filtered.map(getter).filter(v => v !== null && !Number.isNaN(v));
  if (!vals.length) return;

  let ymin = Math.min(...vals), ymax = Math.max(...vals);
  const padY = (ymax - ymin) * 0.12 || 1;
  ymin -= padY; ymax += padY;
  const M = {{ l: 56, r: 22, t: 18, b: 34 }};
  const pw = W - M.l - M.r, ph = H - M.t - M.b;

  // 网格
  ctx.strokeStyle = "#E2E8F0"; ctx.lineWidth = 1;
  ctx.fillStyle = "#64748B"; ctx.font = "11.5px sans-serif";
  for (let i = 0; i <= 5; i++) {{
    const y = M.t + ph * (i / 5);
    const v = ymax - (ymax - ymin) * (i / 5);
    ctx.beginPath(); ctx.moveTo(M.l, y); ctx.lineTo(W - M.r, y); ctx.stroke();
    const lbl = currentMetric === "sleep" ? fmtHour24Plus(v) : v.toFixed(currentMetric === "cool" ? 2 : 1);
    ctx.textAlign = "right"; ctx.fillText(lbl, M.l - 8, y + 4);
  }}

  // X轴刻度
  const step = Math.max(1, Math.floor(filtered.length / 8));
  ctx.textAlign = "center";
  for (let i = 0; i < filtered.length; i += step) {{
    const x = M.l + (i / Math.max(1, filtered.length - 1)) * pw;
    ctx.fillText(filtered[i].d.slice(0, 7), x, H - 10);
  }}

  // 数据线
  lastPoints = [];
  ctx.strokeStyle = color; ctx.lineWidth = currentMetric === "sleep" ? 1.2 : 1.9;
  ctx.beginPath();
  let started = false;
  filtered.forEach((row, i) => {{
    const v = getter(row);
    if (v === null) {{ started = false; return; }}
    const x = M.l + (i / Math.max(1, filtered.length - 1)) * pw;
    const y = M.t + (1 - (v - ymin) / (ymax - ymin)) * ph;
    lastPoints.push({{ x, y, row, v }});
    if (currentMetric === "sleep") {{
      ctx.fillStyle = color; ctx.globalAlpha = 0.6;
      ctx.fillRect(x - 1.8, y - 1.8, 3.6, 3.6);
      ctx.globalAlpha = 1;
    }} else {{
      if (!started) {{ ctx.moveTo(x, y); started = true; }} else ctx.lineTo(x, y);
    }}
  }});
  if (currentMetric !== "sleep") ctx.stroke();
}}

mainCanvas.addEventListener("mousemove", e => {{
  const rect = mainCanvas.getBoundingClientRect();
  const mx = e.clientX - rect.left;
  let best = null, minD = 9999;
  for (const p of lastPoints) {{
    const dist = Math.abs(p.x - mx);
    if (dist < minD) {{ minD = dist; best = p; }}
  }}
  if (best && minD < 25) {{
    const r = best.row;
    tooltip.style.display = "block";
    tooltip.style.left = (e.clientX + 14) + "px";
    tooltip.style.top = (e.clientY - 12) + "px";
    tooltip.innerHTML = `<strong>${{r.d}}</strong> ${{r.away ? "（疑似离家）" : ""}}<br>
      温度：${{r.t_avg ?? "—"}}°C（${{r.t_min ?? "—"}} ~ ${{r.t_max ?? "—"}}°C）<br>
      平均亮度：${{r.br ?? "—"}}% ｜ 关灯：${{r.off_s || "—"}}<br>
      深夜降温：${{r.cool !== null ? r.cool + " °C/h" : "—"}}`;
  }} else {{
    tooltip.style.display = "none";
  }}
}});
mainCanvas.addEventListener("mouseleave", () => tooltip.style.display = "none");

document.getElementById("year-filter").addEventListener("change", e => {{ currentYear = e.target.value; drawMainChart(); }});
document.querySelectorAll(".metric-btn").forEach(btn => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll(".metric-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    currentMetric = btn.dataset.metric;
    drawMainChart();
  }});
}});

// 3. 四季 24 小时图
function drawDiurnal(canvasId, key, unit) {{
  const cv = document.getElementById(canvasId);
  const dpr = window.devicePixelRatio || 1;
  const W = cv.clientWidth || 500, H = 250;
  cv.width = W * dpr; cv.height = H * dpr;
  const ctx = cv.getContext("2d"); ctx.scale(dpr, dpr);
  const colors = {{ "春(3-5月)": "#10B981", "夏(6-8月)": "#EF4444", "秋(9-11月)": "#F59E0B", "冬(12-2月)": "#3B82F6" }};
  const allV = Object.values(DATA.diurnal).flatMap(s => s[key]).filter(v => v !== null);
  let ymin = Math.min(...allV), ymax = Math.max(...allV);
  const pad = (ymax - ymin) * 0.15 || 1; ymin -= pad; ymax += pad;
  const M = {{ l: 44, r: 16, t: 28, b: 30 }}, pw = W - M.l - M.r, ph = H - M.t - M.b;

  ctx.strokeStyle = "#E2E8F0"; ctx.fillStyle = "#64748B"; ctx.font = "11px sans-serif";
  for (let i = 0; i <= 4; i++) {{
    const y = M.t + ph * (i / 4), v = ymax - (ymax - ymin) * (i / 4);
    ctx.beginPath(); ctx.moveTo(M.l, y); ctx.lineTo(W - M.r, y); ctx.stroke();
    ctx.textAlign = "right"; ctx.fillText(v.toFixed(0) + unit, M.l - 6, y + 4);
  }}
  ctx.textAlign = "center";
  for (let h = 0; h < 24; h += 4) {{
    const x = M.l + (h / 23) * pw;
    ctx.fillText(String(h).padStart(2, "0") + ":00", x, H - 8);
  }}

  let lx = M.l;
  Object.entries(DATA.diurnal).forEach(([name, obj]) => {{
    const c = colors[name];
    ctx.strokeStyle = c; ctx.lineWidth = 2.1; ctx.beginPath();
    obj[key].forEach((v, hr) => {{
      if (v === null) return;
      const x = M.l + (hr / 23) * pw, y = M.t + (1 - (v - ymin) / (ymax - ymin)) * ph;
      hr === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y);
    }});
    ctx.stroke();
    ctx.fillStyle = c; ctx.fillRect(lx, 8, 12, 4);
    ctx.fillStyle = "#334155"; ctx.textAlign = "left"; ctx.fillText(name, lx + 16, 14);
    lx += 88;
  }});
}}

// 4. 填充月度表 & 每日明细表
document.querySelector("#monthly-table tbody").innerHTML = DATA.monthly.slice().reverse().map(m => `
  <tr>
    <td><strong>${{m.year_month}}</strong></td>
    <td>${{m.days_recorded}}</td>
    <td>${{m.temp_mean_c ?? "—"}}</td>
    <td>${{m.temp_min_c ?? "—"}}</td>
    <td>${{m.temp_max_c ?? "—"}}</td>
    <td>${{m.avg_daily_range_c ?? "—"}}</td>
    <td>${{m.brightness_mean_pct ?? "—"}}%</td>
    <td>${{fmtHour24Plus(m.median_lights_off_hr)}}</td>
    <td>${{m.avg_night_cooling_c_per_hr ?? "—"}}</td>
    <td>${{m.likely_away_days}}</td>
  </tr>`).join("");

function renderDailyTable() {{
  const q = document.getElementById("date-search").value.trim();
  const awayOnly = document.getElementById("away-only").checked;
  const rows = DATA.daily.slice().reverse().filter(r =>
    (!q || r.d.includes(q)) && (!awayOnly || r.away)
  ).slice(0, 200);
  document.querySelector("#daily-table tbody").innerHTML = rows.map(r => `
    <tr>
      <td><strong>${{r.d}}</strong></td>
      <td>${{r.t_avg ?? "—"}}</td>
      <td>${{r.t_min ?? "—"}}</td>
      <td>${{r.t_max ?? "—"}}</td>
      <td>${{r.br ?? "—"}}%</td>
      <td>${{r.off_s || "—"}}</td>
      <td>${{r.cool ?? "—"}}</td>
      <td>${{r.away ? '<span class="badge badge-away">疑似离家</span>' : '<span class="badge badge-home">常规在家</span>'}}</td>
      <td>${{r.cov}}%</td>
    </tr>`).join("");
}}
document.getElementById("date-search").addEventListener("input", renderDailyTable);
document.getElementById("away-only").addEventListener("change", renderDailyTable);

window.addEventListener("resize", () => {{
  drawMainChart();
  drawDiurnal("diurnal-temp-chart", "t", "°");
  drawDiurnal("diurnal-bright-chart", "b", "%");
}});
drawMainChart();
drawDiurnal("diurnal-temp-chart", "t", "°");
drawDiurnal("diurnal-bright-chart", "b", "%");
renderDailyTable();
</script>
</body>
</html>
"""
    os.makedirs(os.path.dirname(out_html), exist_ok=True)
    with open(out_html, "w", encoding="utf-8") as fh:
        fh.write(html)


def main():
    parser = argparse.ArgumentParser(description="生成 ESP 温控与光照分析图表及离线交互看板")
    parser.add_argument("--processed-dir", default="data/processed", help="ETL 处理后的目录")
    parser.add_argument("--charts-dir", default="charts", help="PNG 图表输出目录")
    parser.add_argument("--dashboard-path", default="dashboard/index.html", help="HTML 看板输出路径")
    args = parser.parse_args()

    setup_chinese_font()
    os.makedirs(args.charts_dir, exist_ok=True)

    daily = pd.read_csv(os.path.join(args.processed_dir, "esp_daily_summary.csv"))
    monthly = pd.read_csv(os.path.join(args.processed_dir, "esp_monthly_summary.csv"))
    hourly = pd.read_csv(os.path.join(args.processed_dir, "esp_hourly.csv"))
    with open(os.path.join(args.processed_dir, "data_quality_report.json"), "r", encoding="utf-8") as fh:
        report = json.load(fh)

    print("[1/6] 绘制历年温度叠加对比图 ...")
    chart_01_yearly_temp_overlay(daily, os.path.join(args.charts_dir, "01_yearly_temp_overlay.png"))
    print("[2/6] 绘制多年温度日历热力图 ...")
    chart_02_temp_calendar_heatmap(daily, os.path.join(args.charts_dir, "02_temp_calendar_heatmap.png"))
    print("[3/6] 绘制夜间关灯与早间转亮作息趋势图 ...")
    chart_03_sleep_schedule_trend(daily, os.path.join(args.charts_dir, "03_sleep_schedule_trend.png"))
    print("[4/6] 绘制四季 24 小时温度与亮度节律图 ...")
    chart_04_thermal_diurnal_profile(hourly, daily, os.path.join(args.charts_dir, "04_thermal_diurnal_profile.png"))
    print("[5/6] 绘制设备健康度与传感器异常体检图 ...")
    chart_05_data_quality_and_anomalies(hourly, monthly, os.path.join(args.charts_dir, "05_data_quality_and_anomalies.png"))
    print("[6/6] 生成离线交互式 HTML 看板 ...")
    build_offline_dashboard(daily, monthly, hourly, report, args.dashboard_path)
    print("全部图表与看板生成完毕！")


if __name__ == "__main__":
    main()
