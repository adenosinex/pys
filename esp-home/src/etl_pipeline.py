#!/usr/bin/env python3
"""
ESP 家庭温度与光照监控数据处理流水线 (ETL Pipeline)
----------------------------------------------------
功能：
1. 递归读取目录及子目录下全部 temp_record *.log 原始文本（兼容早期 3 列无光照格式，自动过滤断包乱码）
2. 清洗 DS18B20 硬件错误码（-127.0C / 85.0C / 超出合理范围 [-20, 60]C 的异常值）
3. 将光敏电阻原始 ADC 值（0-1024，越大越暗）转换为直观亮度指标 brightness_pct (0%-100%)
4. 生成：
   - data/processed/esp_clean_full.parquet    (全量清洗后的分钟级数据)
   - data/processed/esp_hourly.csv            (小时级聚合数据)
   - data/processed/esp_daily_summary.csv     (每日统计 + 作息推算 + 夜间降温率 + 疑似离家标记)
   - data/processed/esp_monthly_summary.csv   (月度汇总)
   - data/processed/esp_data.db               (SQLite 数据库，含索引与汇总视图)
   - data/processed/data_quality_report.json  (数据质量体检报告)

用法：
  python3 src/etl_pipeline.py --input-dir <原始日志目录> --output-dir data/processed
"""

import argparse
import glob
import json
import os
import re
import sqlite3
from datetime import datetime

import numpy as np
import pandas as pd

LINE_4COL_RE = re.compile(
    r"^(\d+),(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(-?\d+(?:\.\d+)?)C,(-?\d+(?:\.\d+)?)L?$"
)
LINE_3COL_RE = re.compile(
    r"^(\d+),(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(-?\d+(?:\.\d+)?)C?$"
)

LIGHT_ADC_MAX = 1024.0


def parse_raw_logs(input_dir: str):
    files = sorted(glob.glob(os.path.join(input_dir, "**", "*.log"), recursive=True))
    if not files:
        raise FileNotFoundError(f"在 {input_dir} 下未找到任何 .log 文件")

    timestamps = []
    dt_strings = []
    temps = []
    lights = []

    stats = {
        "total_files": len(files),
        "total_nonempty_lines": 0,
        "parsed_4col_lines": 0,
        "parsed_3col_legacy_lines": 0,
        "malformed_skipped_lines": 0,
    }

    for fpath in files:
        with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                stats["total_nonempty_lines"] += 1
                m4 = LINE_4COL_RE.match(s)
                if m4:
                    timestamps.append(int(m4.group(1)))
                    dt_strings.append(m4.group(2))
                    temps.append(float(m4.group(3)))
                    lights.append(float(m4.group(4)))
                    stats["parsed_4col_lines"] += 1
                    continue
                m3 = LINE_3COL_RE.match(s)
                if m3:
                    timestamps.append(int(m3.group(1)))
                    dt_strings.append(m3.group(2))
                    temps.append(float(m3.group(3)))
                    lights.append(np.nan)
                    stats["parsed_3col_legacy_lines"] += 1
                    continue
                stats["malformed_skipped_lines"] += 1

    df = pd.DataFrame(
        {
            "timestamp": np.array(timestamps, dtype=np.int64),
            "datetime": pd.to_datetime(dt_strings, format="%Y-%m-%d %H:%M:%S"),
            "temp_raw_c": np.array(temps, dtype=np.float32),
            "light_raw_adc": np.array(lights, dtype=np.float32),
        }
    )

    before_dedup = len(df)
    df = df.sort_values("timestamp").drop_duplicates(subset=["timestamp"], keep="first").reset_index(drop=True)
    stats["duplicate_timestamps_removed"] = int(before_dedup - len(df))

    return df, stats


def clean_and_enrich(df: pd.DataFrame, stats: dict) -> pd.DataFrame:
    # 1. 识别 DS18B20 硬件错误码与超限异常值
    is_err_neg127 = df["temp_raw_c"] <= -100.0
    is_err_85 = df["temp_raw_c"] == 85.0
    is_err_range = (df["temp_raw_c"] < -20.0) | (df["temp_raw_c"] > 60.0)
    is_temp_invalid = is_err_neg127 | is_err_85 | is_err_range

    stats["temp_err_neg127_count"] = int(is_err_neg127.sum())
    stats["temp_err_85_count"] = int(is_err_85.sum())
    stats["temp_err_other_range_count"] = int((is_err_range & ~is_err_neg127 & ~is_err_85).sum())
    stats["temp_total_invalid_count"] = int(is_temp_invalid.sum())

    df["temp_c"] = df["temp_raw_c"].where(~is_temp_invalid, np.nan)
    df["is_temp_valid"] = ~is_temp_invalid

    # 2. 光敏电阻 ADC 清洗与亮度换算（原始值越大越暗：0=最亮, 1024=全黑）
    light_invalid = (df["light_raw_adc"] < 0) | (df["light_raw_adc"] > 1024)
    stats["light_invalid_count"] = int(light_invalid.sum())
    df["light_adc"] = df["light_raw_adc"].where(~light_invalid, np.nan)

    # 直观亮度百分比：0% = 全黑 (1024), 100% = 最亮 (0)
    df["brightness_pct"] = ((LIGHT_ADC_MAX - df["light_adc"]) / LIGHT_ADC_MAX * 100.0).astype(np.float32)

    # 光照状态分级（基于 10-bit ADC 分布：>=990 基本全黑，850-990 微光/屏幕，600-850 室内灯光/阴天，<600 明亮自然光/强光）
    df["light_state"] = pd.cut(
        df["light_adc"],
        bins=[-1, 600, 850, 990, 1025],
        labels=["bright_daylight", "indoor_lit", "dim_ambient", "dark"],
    ).astype(object)
    df.loc[df["light_adc"].isna(), "light_state"] = "missing"

    df["date"] = df["datetime"].dt.strftime("%Y-%m-%d")
    df["year"] = df["datetime"].dt.year.astype(np.int16)
    df["month"] = df["datetime"].dt.month.astype(np.int8)
    df["hour"] = df["datetime"].dt.hour.astype(np.int8)
    df["dayofweek"] = df["datetime"].dt.dayofweek.astype(np.int8)

    return df


def compute_daily_features(df: pd.DataFrame) -> pd.DataFrame:
    daily_basic = (
        df.groupby("date", sort=True)
        .agg(
            records_total=("timestamp", "count"),
            temp_valid_records=("is_temp_valid", "sum"),
            temp_mean_c=("temp_c", "mean"),
            temp_min_c=("temp_c", "min"),
            temp_max_c=("temp_c", "max"),
            temp_std_c=("temp_c", "std"),
            light_adc_mean=("light_adc", "mean"),
            light_adc_min=("light_adc", "min"),
            light_adc_max=("light_adc", "max"),
            brightness_mean_pct=("brightness_pct", "mean"),
            dark_minutes=("light_adc", lambda s: int((s >= 990).sum())),
            lit_minutes=("light_adc", lambda s: int((s < 900).sum())),
        )
        .reset_index()
    )
    daily_basic["temp_range_c"] = daily_basic["temp_max_c"] - daily_basic["temp_min_c"]
    daily_basic["coverage_pct"] = (daily_basic["records_total"] / 1393.0 * 100.0).clip(upper=100.0).round(2)

    # 1. 夜间关灯/入睡时间推算 & 晚间疑似离家判定
    light_df = df[["datetime", "light_adc"]].dropna().copy()
    light_df["sleep_night_date"] = (light_df["datetime"] - pd.Timedelta(hours=12)).dt.strftime("%Y-%m-%d")
    light_df["shifted_hour"] = (
        light_df["datetime"].dt.hour
        + light_df["datetime"].dt.minute / 60.0
        + np.where(light_df["datetime"].dt.hour < 12, 24.0, 0.0)
    )

    lights_off_map = {}
    evening_away_map = {}

    for ndate, grp in light_df.groupby("sleep_night_date", sort=False):
        eve = grp[(grp["shifted_hour"] >= 19.5) & (grp["shifted_hour"] <= 23.5)]
        if len(eve) >= 30:
            dark_ratio = (eve["light_adc"] >= 990).mean()
            evening_away_map[ndate] = bool(dark_ratio >= 0.95 and eve["light_adc"].std() < 15)
        else:
            evening_away_map[ndate] = pd.NA

        win = grp[(grp["shifted_hour"] >= 20.0) & (grp["shifted_hour"] <= 29.5)].sort_values("shifted_hour")
        if len(win) < 40:
            continue
        adc = win["light_adc"].to_numpy()
        hrs = win["shifted_hour"].to_numpy()
        dark_mask = adc >= 980
        lit_idx = np.where(adc < 950)[0]
        if len(lit_idx) == 0:
            continue
        last_lit = lit_idx[-1]
        if last_lit < len(adc) - 15:
            after_dark_ratio = dark_mask[last_lit + 1 : last_lit + 21].mean()
            if after_dark_ratio >= 0.85:
                lights_off_map[ndate] = round(float(hrs[last_lit]), 2)

    # 2. 早间转亮时间检测 (05:00 - 11:30)
    morning_bright_map = {}
    morning_df = light_df[(light_df["datetime"].dt.hour >= 5) & (light_df["datetime"].dt.hour <= 11)].copy()
    morning_df["mdate"] = morning_df["datetime"].dt.strftime("%Y-%m-%d")
    morning_df["hr_float"] = morning_df["datetime"].dt.hour + morning_df["datetime"].dt.minute / 60.0
    for mdate, grp in morning_df.groupby("mdate", sort=False):
        if len(grp) < 30:
            continue
        adc = grp["light_adc"].to_numpy()
        hrs = grp["hr_float"].to_numpy()
        if (adc[:15] >= 970).mean() < 0.5:
            continue
        bright_idx = np.where(adc < 940)[0]
        for idx in bright_idx:
            if idx + 10 < len(adc) and (adc[idx : idx + 10] < 950).mean() >= 0.8:
                morning_bright_map[mdate] = round(float(hrs[idx]), 2)
                break

    # 3. 深夜降温速率 (00:30 - 05:30 线性回归斜率, 单位 °C/小时)
    cooling_rate_map = {}
    night_t = df[(df["hour"] >= 0) & (df["hour"] <= 5) & df["temp_c"].notna()].copy()
    night_t["hr_float"] = night_t["datetime"].dt.hour + night_t["datetime"].dt.minute / 60.0
    night_t = night_t[(night_t["hr_float"] >= 0.5) & (night_t["hr_float"] <= 5.5)]
    for ndate, grp in night_t.groupby("date", sort=False):
        if len(grp) >= 60:
            x = grp["hr_float"].to_numpy()
            y = grp["temp_c"].to_numpy()
            if x.max() - x.min() >= 3.0:
                slope = np.polyfit(x, y, 1)[0]
                cooling_rate_map[ndate] = round(float(slope), 4)

    daily_basic["lights_off_hour"] = daily_basic["date"].map(lights_off_map)
    daily_basic["morning_bright_hour"] = daily_basic["date"].map(morning_bright_map)
    daily_basic["night_cooling_c_per_hr"] = daily_basic["date"].map(cooling_rate_map)
    daily_basic["is_likely_away"] = daily_basic["date"].map(evening_away_map).astype("boolean")

    def fmt_hr(val):
        if pd.isna(val):
            return ""
        h = int(val)
        m = int(round((val - h) * 60))
        if m == 60:
            h += 1
            m = 0
        if h >= 24:
            return f"次日 {h - 24:02d}:{m:02d}"
        return f"{h:02d}:{m:02d}"

    daily_basic["lights_off_str"] = daily_basic["lights_off_hour"].apply(fmt_hr)
    daily_basic["morning_bright_str"] = daily_basic["morning_bright_hour"].apply(fmt_hr)

    for col in [
        "temp_mean_c",
        "temp_min_c",
        "temp_max_c",
        "temp_std_c",
        "temp_range_c",
        "light_adc_mean",
        "brightness_mean_pct",
    ]:
        daily_basic[col] = daily_basic[col].round(2)

    return daily_basic


def build_hourly_and_monthly(df: pd.DataFrame, daily: pd.DataFrame):
    df_h = df.copy()
    df_h["hour_ts"] = df_h["datetime"].dt.floor("h")
    hourly = (
        df_h.groupby("hour_ts", sort=True)
        .agg(
            records=("timestamp", "count"),
            temp_mean_c=("temp_c", "mean"),
            temp_min_c=("temp_c", "min"),
            temp_max_c=("temp_c", "max"),
            light_adc_mean=("light_adc", "mean"),
            brightness_mean_pct=("brightness_pct", "mean"),
            temp_invalid_cnt=("is_temp_valid", lambda s: int((~s).sum())),
        )
        .reset_index()
    )
    hourly["hour_str"] = hourly["hour_ts"].dt.strftime("%Y-%m-%d %H:00:00")
    for col in ["temp_mean_c", "temp_min_c", "temp_max_c", "light_adc_mean", "brightness_mean_pct"]:
        hourly[col] = hourly[col].round(2)

    daily_m = daily.copy()
    daily_m["year_month"] = daily_m["date"].str.slice(0, 7)
    monthly = (
        daily_m.groupby("year_month", sort=True)
        .agg(
            days_recorded=("date", "count"),
            records_total=("records_total", "sum"),
            temp_mean_c=("temp_mean_c", "mean"),
            temp_min_c=("temp_min_c", "min"),
            temp_max_c=("temp_max_c", "max"),
            avg_daily_range_c=("temp_range_c", "mean"),
            brightness_mean_pct=("brightness_mean_pct", "mean"),
            median_lights_off_hr=("lights_off_hour", "median"),
            median_morning_bright_hr=("morning_bright_hour", "median"),
            avg_night_cooling_c_per_hr=("night_cooling_c_per_hr", "mean"),
            likely_away_days=("is_likely_away", lambda s: int(s.fillna(False).sum())),
        )
        .reset_index()
    )
    for col in [
        "temp_mean_c",
        "temp_min_c",
        "temp_max_c",
        "avg_daily_range_c",
        "brightness_mean_pct",
        "median_lights_off_hr",
        "median_morning_bright_hr",
    ]:
        monthly[col] = monthly[col].round(2)
    monthly["avg_night_cooling_c_per_hr"] = monthly["avg_night_cooling_c_per_hr"].round(4)

    return hourly, monthly


def export_sqlite(db_path: str, hourly: pd.DataFrame, daily: pd.DataFrame, monthly: pd.DataFrame, report: dict):
    if os.path.exists(db_path):
        os.remove(db_path)
    conn = sqlite3.connect(db_path)
    hourly_out = hourly.drop(columns=["hour_ts"]).rename(columns={"hour_str": "datetime_hour"})
    hourly_out.to_sql("hourly_readings", conn, index=False)

    daily_out = daily.copy()
    daily_out["is_likely_away"] = daily_out["is_likely_away"].astype("Int64")
    daily_out.to_sql("daily_summary", conn, index=False)
    monthly.to_sql("monthly_summary", conn, index=False)

    meta_rows = [(k, json.dumps(v, ensure_ascii=False)) for k, v in report.items()]
    conn.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT)")
    conn.executemany("INSERT INTO metadata VALUES (?, ?)", meta_rows)

    conn.execute("CREATE INDEX idx_hourly_dt ON hourly_readings(datetime_hour)")
    conn.execute("CREATE INDEX idx_daily_date ON daily_summary(date)")
    conn.execute("CREATE INDEX idx_monthly_ym ON monthly_summary(year_month)")
    conn.commit()
    conn.close()


def main():
    parser = argparse.ArgumentParser(description="ESP 家庭温控/光照日志清洗与多格式导出流水线")
    parser.add_argument("--input-dir", required=True, help="包含每日 .log 文件的根目录")
    parser.add_argument("--output-dir", default="data/processed", help="输出目录")
    args = parser.parse_args()

    os.makedirs(args.output_dir, exist_ok=True)
    print(f"[1/5] 正在递归解析原始日志目录: {args.input_dir} ...")
    df, stats = parse_raw_logs(args.input_dir)

    print(f"[2/5] 正在清洗异常值与换算光敏亮度（共 {len(df):,} 条记录）...")
    df = clean_and_enrich(df, stats)

    print("[3/5] 正在计算每日作息、夜间降温速率与离家特征...")
    daily = compute_daily_features(df)
    hourly, monthly = build_hourly_and_monthly(df, daily)

    all_dates = pd.date_range(daily["date"].min(), daily["date"].max(), freq="D").strftime("%Y-%m-%d")
    missing_dates = sorted(set(all_dates) - set(daily["date"]))

    valid_temps = df["temp_c"].dropna()
    report = {
        **stats,
        "date_start": str(daily["date"].min()),
        "date_end": str(daily["date"].max()),
        "calendar_days_span": len(all_dates),
        "days_with_data": int(len(daily)),
        "missing_days_count": len(missing_dates),
        "missing_dates_sample": missing_dates[:20],
        "final_rows_count": int(len(df)),
        "temp_valid_ratio_pct": round(float(df["is_temp_valid"].mean() * 100), 2),
        "temp_overall_min_c": round(float(valid_temps.min()), 2),
        "temp_overall_max_c": round(float(valid_temps.max()), 2),
        "temp_overall_mean_c": round(float(valid_temps.mean()), 2),
        "temp_overall_median_c": round(float(valid_temps.median()), 2),
        "lights_off_detected_days": int(daily["lights_off_hour"].notna().sum()),
        "median_lights_off_hour_24plus": round(float(daily["lights_off_hour"].median()), 2),
        "likely_away_days_total": int(daily["is_likely_away"].fillna(False).sum()),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    print("[4/5] 正在导出 Parquet / CSV / SQLite / JSON ...")
    parquet_cols = [
        "timestamp",
        "datetime",
        "temp_c",
        "temp_raw_c",
        "is_temp_valid",
        "light_adc",
        "brightness_pct",
        "light_state",
    ]
    df[parquet_cols].to_parquet(
        os.path.join(args.output_dir, "esp_clean_full.parquet"),
        index=False,
        compression="zstd",
    )
    hourly.drop(columns=["hour_ts"]).rename(columns={"hour_str": "datetime_hour"}).to_csv(
        os.path.join(args.output_dir, "esp_hourly.csv"), index=False, encoding="utf-8-sig"
    )
    daily.to_csv(os.path.join(args.output_dir, "esp_daily_summary.csv"), index=False, encoding="utf-8-sig")
    monthly.to_csv(os.path.join(args.output_dir, "esp_monthly_summary.csv"), index=False, encoding="utf-8-sig")
    with open(os.path.join(args.output_dir, "data_quality_report.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)

    export_sqlite(os.path.join(args.output_dir, "esp_data.db"), hourly, daily, monthly, report)

    print("[5/5] ETL 完成！核心指标摘要：")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
