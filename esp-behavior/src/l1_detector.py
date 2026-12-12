"""Layer 1: Context-free physical signal primitive extractor."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd


def compute_daily_context(df: pd.DataFrame, l1_cfg: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """Compute per-day summary stats and rolling dark_floor_pct to handle baseline drift."""
    df_cfg = l1_cfg["dark_floor"]
    night_hours = set(df_cfg["night_hours"])
    rolling_days = int(df_cfg["rolling_days"])
    pct = float(df_cfg["percentile"])
    version = l1_cfg["version"]

    work = df[["datetime", "brightness_pct", "temp_c"]].copy()
    work["date"] = work["datetime"].dt.strftime("%Y-%m-%d")
    work["hour"] = work["datetime"].dt.hour

    # Per-day nighttime low percentile
    night = work[work["hour"].isin(night_hours)].dropna(subset=["brightness_pct"])
    night_p = (
        night.groupby("date")["brightness_pct"]
        .agg(lambda s: float(np.percentile(s, pct)))
        .sort_index()
    )

    all_dates = sorted(work["date"].unique())
    night_series = night_p.reindex(all_dates)
    # Rolling median of night_p across trailing/centered window, then ffill/bfill
    rolled = (
        night_series.rolling(window=rolling_days, min_periods=1, center=True)
        .median()
        .ffill()
        .bfill()
        .fillna(0.0)
    )
    floor_map = {d: round(float(v), 2) for d, v in rolled.items()}

    # Daily stats (62s sampling => ~1393.5 samples/day)
    expected_per_day = 86400.0 / 62.0
    grouped = work.groupby("date")
    rows: list[dict[str, Any]] = []
    for date_str, g in grouped:
        cnt = int(len(g))
        cov = min(100.0, round(cnt / expected_per_day * 100.0, 1))
        t_valid = g["temp_c"].dropna()
        b_valid = g["brightness_pct"].dropna()
        rows.append(
            {
                "date": date_str,
                "records_total": cnt,
                "coverage_pct": cov,
                "dark_floor_pct": floor_map.get(date_str, 0.0),
                "temp_mean_c": round(float(t_valid.mean()), 2) if len(t_valid) else None,
                "temp_min_c": round(float(t_valid.min()), 2) if len(t_valid) else None,
                "temp_max_c": round(float(t_valid.max()), 2) if len(t_valid) else None,
                "bright_mean_pct": round(float(b_valid.mean()), 2) if len(b_valid) else None,
                "l1_version": version,
            }
        )
    return rows, floor_map


def _fmt_ts(ts_ns: np.datetime64) -> tuple[str, int, str]:
    p = pd.Timestamp(ts_ns)
    return p.strftime("%Y-%m-%d %H:%M:%S"), int(p.value // 10**9), p.strftime("%Y-%m-%d")


def extract_l1_events(
    df: pd.DataFrame,
    floor_map: dict[str, float],
    l1_cfg: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    Extract pure physical primitives from sorted minute-level DataFrame:
      - LIGHT_STEP_UP / LIGHT_STEP_DOWN
      - LIGHT_SPIKE_UP / LIGHT_SPIKE_DOWN
      - LIGHT_RAMP_UP / LIGHT_RAMP_DOWN
      - DARK_PLATEAU
      - TEMP_SLOPE_SHIFT
      - SENSOR_GAP
    """
    if df.empty:
        return []

    df = df.sort_values("datetime").reset_index(drop=True)
    ts = df["datetime"].values
    ts_sec = df["datetime"].astype("int64").values // 10**9
    b = df["brightness_pct"].to_numpy(dtype=np.float64)
    t = df["temp_c"].to_numpy(dtype=np.float64)
    dates = df["datetime"].dt.strftime("%Y-%m-%d").to_numpy()
    floors = np.array([floor_map.get(d, 0.0) for d in dates], dtype=np.float64)

    n = len(df)
    version = l1_cfg["version"]
    events: list[dict[str, Any]] = []

    # 1. SENSOR_GAP
    gap_min = float(l1_cfg["sensor_gap"]["min_gap_sec"])
    dt_all = np.diff(ts_sec)
    gap_idx = np.where(dt_all > gap_min)[0]
    for idx in gap_idx:
        s_str, s_unix, d_str = _fmt_ts(ts[idx])
        e_str, e_unix, _ = _fmt_ts(ts[idx + 1])
        dur = round((e_unix - s_unix) / 60.0, 2)
        events.append(
            {
                "event_id": f"l1_{s_unix}_SENSOR_GAP",
                "date": d_str,
                "event_type": "SENSOR_GAP",
                "ts_start": s_str,
                "ts_end": e_str,
                "ts_start_unix": s_unix,
                "ts_end_unix": e_unix,
                "duration_min": dur,
                "pre_val": None,
                "post_val": None,
                "peak_delta": None,
                "sustained_delta": None,
                "post_std": None,
                "dark_floor_pct": round(float(floors[idx]), 2),
                "is_flat_plateau": 0,
                "meta_json": {"gap_sec": int(e_unix - s_unix)},
                "l1_version": version,
            }
        )

    # 2. DARK_PLATEAU (contiguous brightness <= dark_floor + margin for >= min_plateau_minutes)
    dp_margin = float(l1_cfg["dark_floor"]["plateau_margin_pct"])
    dp_min_min = float(l1_cfg["dark_floor"]["min_plateau_minutes"])
    is_dark = (~np.isnan(b)) & (b <= (floors + dp_margin))
    # Bridge isolated 1-2 sample noise glitches
    in_dark = False
    start_i = 0
    bright_run = 0
    for i in range(n):
        if i > 0 and (ts_sec[i] - ts_sec[i - 1]) > 600:
            if in_dark:
                end_i = i - 1 - bright_run
                if end_i > start_i:
                    dur_min = (ts_sec[end_i] - ts_sec[start_i]) / 60.0
                    if dur_min >= dp_min_min:
                        s_str, s_unix, d_str = _fmt_ts(ts[start_i])
                        e_str, e_unix, _ = _fmt_ts(ts[end_i])
                        seg = b[start_i : end_i + 1]
                        events.append(
                            {
                                "event_id": f"l1_{s_unix}_DARK_PLATEAU",
                                "date": d_str,
                                "event_type": "DARK_PLATEAU",
                                "ts_start": s_str,
                                "ts_end": e_str,
                                "ts_start_unix": s_unix,
                                "ts_end_unix": e_unix,
                                "duration_min": round(dur_min, 1),
                                "pre_val": round(float(np.nanmedian(seg)), 2),
                                "post_val": round(float(np.nanmedian(seg)), 2),
                                "peak_delta": 0.0,
                                "sustained_delta": 0.0,
                                "post_std": round(float(np.nanstd(seg)), 2),
                                "dark_floor_pct": round(float(floors[start_i]), 2),
                                "is_flat_plateau": 1,
                                "meta_json": {"end_date": str(dates[end_i])},
                                "l1_version": version,
                            }
                        )
            in_dark = False
            bright_run = 0

        if is_dark[i]:
            if not in_dark:
                in_dark = True
                start_i = i
            bright_run = 0
        else:
            if in_dark:
                bright_run += 1
                if bright_run > 2:
                    end_i = i - bright_run
                    if end_i > start_i:
                        dur_min = (ts_sec[end_i] - ts_sec[start_i]) / 60.0
                        if dur_min >= dp_min_min:
                            s_str, s_unix, d_str = _fmt_ts(ts[start_i])
                            e_str, e_unix, _ = _fmt_ts(ts[end_i])
                            seg = b[start_i : end_i + 1]
                            events.append(
                                {
                                    "event_id": f"l1_{s_unix}_DARK_PLATEAU",
                                    "date": d_str,
                                    "event_type": "DARK_PLATEAU",
                                    "ts_start": s_str,
                                    "ts_end": e_str,
                                    "ts_start_unix": s_unix,
                                    "ts_end_unix": e_unix,
                                    "duration_min": round(dur_min, 1),
                                    "pre_val": round(float(np.nanmedian(seg)), 2),
                                    "post_val": round(float(np.nanmedian(seg)), 2),
                                    "peak_delta": 0.0,
                                    "sustained_delta": 0.0,
                                    "post_std": round(float(np.nanstd(seg)), 2),
                                    "dark_floor_pct": round(float(floors[start_i]), 2),
                                    "is_flat_plateau": 1,
                                    "meta_json": {"end_date": str(dates[end_i])},
                                    "l1_version": version,
                                }
                            )
                    in_dark = False
                    bright_run = 0

    # Close trailing dark plateau
    if in_dark:
        end_i = n - 1 - bright_run
        if end_i > start_i:
            dur_min = (ts_sec[end_i] - ts_sec[start_i]) / 60.0
            if dur_min >= dp_min_min:
                s_str, s_unix, d_str = _fmt_ts(ts[start_i])
                e_str, e_unix, _ = _fmt_ts(ts[end_i])
                seg = b[start_i : end_i + 1]
                events.append(
                    {
                        "event_id": f"l1_{s_unix}_DARK_PLATEAU",
                        "date": d_str,
                        "event_type": "DARK_PLATEAU",
                        "ts_start": s_str,
                        "ts_end": e_str,
                        "ts_start_unix": s_unix,
                        "ts_end_unix": e_unix,
                        "duration_min": round(dur_min, 1),
                        "pre_val": round(float(np.nanmedian(seg)), 2),
                        "post_val": round(float(np.nanmedian(seg)), 2),
                        "peak_delta": 0.0,
                        "sustained_delta": 0.0,
                        "post_std": round(float(np.nanstd(seg)), 2),
                        "dark_floor_pct": round(float(floors[start_i]), 2),
                        "is_flat_plateau": 1,
                        "meta_json": {"end_date": str(dates[end_i])},
                        "l1_version": version,
                    }
                )

    # 3. LIGHT_STEP_UP / DOWN & LIGHT_SPIKE_UP / DOWN
    ls = l1_cfg["light_step"]
    min_delta = float(ls["min_peak_delta_pct"])
    max_steps = int(ls["max_transition_steps"])
    max_span_sec = float(ls["max_transition_sec"])
    post_win = int(ls["post_window_samples"])
    sust_ratio = float(ls["sustained_ratio"])
    flat_std_max = float(ls["flat_plateau_std_max"])
    cooldown = int(ls["cooldown_samples"])

    i = 3
    while i < n - 4:
        if np.isnan(b[i]) or np.isnan(b[i - 1]):
            i += 1
            continue
        if (ts_sec[i] - ts_sec[i - 1]) > max_span_sec:
            i += 1
            continue

        # Fast pre-check before median calculation
        quick_diff = abs(b[i] - b[i - 1])
        if quick_diff < min_delta * 0.45:
            # Also check 2-step if i+1 exists
            if i + 1 >= n or np.isnan(b[i + 1]) or abs(b[i + 1] - b[i - 1]) < min_delta * 0.7:
                i += 1
                continue

        pre_slice = b[max(0, i - 4) : i]
        if np.all(np.isnan(pre_slice)):
            i += 1
            continue
        pre_med = float(np.nanmedian(pre_slice))

        best_j = -1
        best_delta = 0.0
        for k in range(1, max_steps + 1):
            j = i + k - 1
            if j >= n or (ts_sec[j] - ts_sec[i - 1]) > max_span_sec:
                break
            val = b[j]
            if np.isnan(val):
                continue
            delta = val - pre_med
            if abs(delta) > abs(best_delta):
                best_delta = delta
                best_j = j

        if best_j >= 0 and abs(best_delta) >= min_delta:
            post_end = min(n, best_j + post_win + 1)
            post_slice = b[best_j:post_end]
            valid_post = post_slice[~np.isnan(post_slice)]
            if len(valid_post) < 3:
                i += 1
                continue
            post_med = float(np.median(valid_post))
            post_std = float(np.std(valid_post))
            sustained_delta = post_med - pre_med

            if best_delta > 0:
                etype = "LIGHT_STEP_UP" if sustained_delta >= sust_ratio * best_delta else "LIGHT_SPIKE_UP"
            else:
                etype = "LIGHT_STEP_DOWN" if sustained_delta <= sust_ratio * best_delta else "LIGHT_SPIKE_DOWN"

            is_flat = 1 if (etype.startswith("LIGHT_STEP") and post_std <= flat_std_max) else 0
            s_str, s_unix, d_str = _fmt_ts(ts[i - 1])
            e_str, e_unix, _ = _fmt_ts(ts[best_j])
            dur = round((e_unix - s_unix) / 60.0, 2)
            fl = float(floors[i - 1])

            events.append(
                {
                    "event_id": f"l1_{s_unix}_{etype}",
                    "date": d_str,
                    "event_type": etype,
                    "ts_start": s_str,
                    "ts_end": e_str,
                    "ts_start_unix": s_unix,
                    "ts_end_unix": e_unix,
                    "duration_min": dur,
                    "pre_val": round(pre_med, 2),
                    "post_val": round(post_med, 2),
                    "peak_delta": round(best_delta, 2),
                    "sustained_delta": round(sustained_delta, 2),
                    "post_std": round(post_std, 2),
                    "dark_floor_pct": round(fl, 2),
                    "is_flat_plateau": is_flat,
                    "meta_json": {
                        "pre_above_floor": round(pre_med - fl, 2),
                        "post_above_floor": round(post_med - fl, 2),
                    },
                    "l1_version": version,
                }
            )
            i = best_j + cooldown
        else:
            i += 1

    # 4. LIGHT_RAMP_UP / DOWN (smooth natural sunrise/sunset drifts)
    lr = l1_cfg["light_ramp"]
    ramp_steps = max(10, int(round(float(lr["window_minutes"]) * 60.0 / 62.0)))
    ramp_min_delta = float(lr["min_total_delta_pct"])
    ramp_max_step = float(lr["max_single_step_pct"])
    mono_min = float(lr["monotonic_ratio_min"])

    i = 0
    stride = max(5, ramp_steps // 3)
    while i + ramp_steps < n:
        span_sec = ts_sec[i + ramp_steps] - ts_sec[i]
        if span_sec > ramp_steps * 85:
            i += stride
            continue
        seg = b[i : i + ramp_steps + 1]
        if np.isnan(seg).mean() > 0.1:
            i += stride
            continue
        diffs = np.diff(seg)
        diffs = diffs[~np.isnan(diffs)]
        if len(diffs) < 10:
            i += stride
            continue
        total_delta = float(seg[-1] - seg[0])
        max_step = float(np.max(np.abs(diffs)))
        if abs(total_delta) >= ramp_min_delta and max_step <= ramp_max_step:
            if total_delta > 0:
                mono = float(np.mean(diffs >= -0.2))
                etype = "LIGHT_RAMP_UP"
            else:
                mono = float(np.mean(diffs <= 0.2))
                etype = "LIGHT_RAMP_DOWN"
            if mono >= mono_min:
                s_str, s_unix, d_str = _fmt_ts(ts[i])
                e_str, e_unix, _ = _fmt_ts(ts[i + ramp_steps])
                events.append(
                    {
                        "event_id": f"l1_{s_unix}_{etype}",
                        "date": d_str,
                        "event_type": etype,
                        "ts_start": s_str,
                        "ts_end": e_str,
                        "ts_start_unix": s_unix,
                        "ts_end_unix": e_unix,
                        "duration_min": round(span_sec / 60.0, 1),
                        "pre_val": round(float(seg[0]), 2),
                        "post_val": round(float(seg[-1]), 2),
                        "peak_delta": round(total_delta, 2),
                        "sustained_delta": round(total_delta, 2),
                        "post_std": round(max_step, 2),
                        "dark_floor_pct": round(float(floors[i]), 2),
                        "is_flat_plateau": 0,
                        "meta_json": {"monotonic_ratio": round(mono, 2), "max_single_step": round(max_step, 2)},
                        "l1_version": version,
                    }
                )
                i += ramp_steps
                continue
        i += stride

    # 5. TEMP_SLOPE_SHIFT (significant thermal rate-of-change inflection)
    tc = l1_cfg["temp_slope"]
    t_win = max(8, int(round(float(tc["window_minutes"]) * 60.0 / 62.0)))
    min_rate = float(tc["min_rate_c_per_hr"])
    min_shift = float(tc["min_slope_shift_c_per_hr"])
    min_pts = int(tc["min_valid_points"])
    t_cool_sec = float(tc["cooldown_minutes"]) * 60.0

    last_temp_ev_sec = -10**12
    i = t_win
    step_t = max(3, t_win // 4)
    while i + t_win < n:
        if (ts_sec[i] - last_temp_ev_sec) < t_cool_sec:
            i += step_t
            continue
        if (ts_sec[i + t_win] - ts_sec[i - t_win]) > (2 * t_win * 85):
            i += step_t
            continue
        t_pre = t[i - t_win : i + 1]
        t_post = t[i : i + t_win + 1]
        m_pre = ~np.isnan(t_pre)
        m_post = ~np.isnan(t_post)
        if m_pre.sum() < min_pts or m_post.sum() < min_pts:
            i += step_t
            continue
        # Linear slope in °C/hr
        x_pre = (ts_sec[i - t_win : i + 1][m_pre] - ts_sec[i]) / 3600.0
        x_post = (ts_sec[i : i + t_win + 1][m_post] - ts_sec[i]) / 3600.0
        if (x_pre[-1] - x_pre[0]) < 0.2 or (x_post[-1] - x_post[0]) < 0.2:
            i += step_t
            continue
        slope_pre = float(np.polyfit(x_pre, t_pre[m_pre], 1)[0])
        slope_post = float(np.polyfit(x_post, t_post[m_post], 1)[0])
        slope_diff = slope_post - slope_pre

        if abs(slope_post) >= min_rate and abs(slope_diff) >= min_shift:
            s_str, s_unix, d_str = _fmt_ts(ts[i])
            e_str, e_unix, _ = _fmt_ts(ts[i + t_win])
            delta_c = float(t_post[m_post][-1] - t_post[m_post][0])
            events.append(
                {
                    "event_id": f"l1_{s_unix}_TEMP_SLOPE_SHIFT",
                    "date": d_str,
                    "event_type": "TEMP_SLOPE_SHIFT",
                    "ts_start": s_str,
                    "ts_end": e_str,
                    "ts_start_unix": s_unix,
                    "ts_end_unix": e_unix,
                    "duration_min": round((e_unix - s_unix) / 60.0, 1),
                    "pre_val": round(float(t_post[m_post][0]), 2),
                    "post_val": round(float(t_post[m_post][-1]), 2),
                    "peak_delta": round(delta_c, 2),
                    "sustained_delta": round(slope_post, 2),
                    "post_std": round(abs(slope_diff), 2),
                    "dark_floor_pct": round(float(floors[i]), 2),
                    "is_flat_plateau": 0,
                    "meta_json": {
                        "slope_pre_c_per_hr": round(slope_pre, 2),
                        "slope_post_c_per_hr": round(slope_post, 2),
                        "slope_shift_c_per_hr": round(slope_diff, 2),
                    },
                    "l1_version": version,
                }
            )
            last_temp_ev_sec = int(ts_sec[i])
            i += t_win
        else:
            i += step_t

    events.sort(key=lambda e: (e["ts_start_unix"], e["event_type"]))
    return events
