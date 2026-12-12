"""Layer 2: Contextual behavior attribution engine consuming Layer 1 atomic events."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any


def _parse_ts(ts_str: str) -> datetime:
    return datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")


def _hour_float(dt: datetime) -> float:
    return dt.hour + dt.minute / 60.0 + dt.second / 3600.0


def _meta(ev: dict[str, Any]) -> dict[str, Any]:
    raw = ev.get("meta_json")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            return json.loads(raw)
        except Exception:
            return {}
    return {}


def infer_l2_behaviors(
    l1_events: list[dict[str, Any]],
    daily_contexts: list[dict[str, Any]],
    l2_cfg: dict[str, Any],
    target_dates: set[str] | None = None,
) -> list[dict[str, Any]]:
    """
    Pure Layer 2 engine: takes ONLY Layer 1 events + daily context and emits
    attributed human/home behaviors with full source_event_ids traceability.
    """
    version = l2_cfg["version"]
    ctx_map = {c["date"]: c for c in daily_contexts}
    all_dates = sorted(ctx_map.keys())
    if target_dates is not None:
        eval_dates = [d for d in all_dates if d in target_dates]
    else:
        eval_dates = all_dates

    # Index L1 events by type for fast contextual lookup
    dark_plateaus = [e for e in l1_events if e["event_type"] == "DARK_PLATEAU"]
    step_ups = [e for e in l1_events if e["event_type"] == "LIGHT_STEP_UP"]
    step_downs = [e for e in l1_events if e["event_type"] == "LIGHT_STEP_DOWN"]
    temp_shifts = [e for e in l1_events if e["event_type"] == "TEMP_SLOPE_SHIFT"]

    by_date_all: dict[str, list[dict[str, Any]]] = {}
    for e in l1_events:
        by_date_all.setdefault(e["date"], []).append(e)

    def find_prior_dark_plateau(ts_unix: int, max_gap_sec: int = 1800) -> dict[str, Any] | None:
        best = None
        for dp in dark_plateaus:
            # Dark plateau ended right before or overlaps ts_unix
            if dp["ts_start_unix"] <= ts_unix and (ts_unix - dp["ts_end_unix"]) <= max_gap_sec and dp["ts_end_unix"] <= ts_unix + 600:
                if best is None or dp["duration_min"] > best["duration_min"]:
                    best = dp
        return best

    def find_following_dark_plateau(ts_unix: int, max_gap_sec: int = 1800) -> dict[str, Any] | None:
        best = None
        for dp in dark_plateaus:
            if dp["ts_start_unix"] >= ts_unix - 600 and (dp["ts_start_unix"] - ts_unix) <= max_gap_sec:
                if best is None or dp["duration_min"] > best["duration_min"]:
                    best = dp
        return best

    def find_nearby_temp_shift(ts_unix: int, window_sec: int = 1500) -> dict[str, Any] | None:
        for te in temp_shifts:
            if -300 <= (te["ts_start_unix"] - ts_unix) <= window_sec:
                return te
        return None

    def find_nearby_light_step(ts_unix: int, window_sec: int = 1200) -> dict[str, Any] | None:
        for le in step_ups + step_downs:
            if abs(le["ts_start_unix"] - ts_unix) <= window_sec:
                return le
        return None

    behaviors: list[dict[str, Any]] = []
    date_has_home_activity: dict[str, bool] = {d: False for d in eval_dates}

    # 1. SLEEP_LIGHTS_OFF (20:30 ~ next day 03:30, assigned to the night's starting date)
    sl_cfg = l2_cfg.get("sleep_lights_off", {})
    if sl_cfg.get("enabled", True):
        h_start = float(sl_cfg["hour_start"])
        h_end = float(sl_cfg["hour_end"])
        min_drop = float(sl_cfg["min_drop_pct"])
        max_std = float(sl_cfg["max_post_std"])
        max_above = float(sl_cfg["max_post_above_floor"])

        night_candidates: dict[str, list[tuple[dict[str, Any], dict[str, Any] | None, float]]] = {}
        for ev in step_downs:
            dt = _parse_ts(ev["ts_start"])
            h = _hour_float(dt)
            if h >= h_start:
                logical_date = ev["date"]
                h24 = h
            elif h <= (h_end - 24.0):
                logical_date = (dt - timedelta(days=1)).strftime("%Y-%m-%d")
                h24 = h + 24.0
            else:
                continue

            if target_dates is not None and logical_date not in target_dates:
                continue
            if not (h_start <= h24 <= h_end):
                continue

            sust = float(ev["sustained_delta"] or 0.0)
            pstd = float(ev["post_std"] if ev["post_std"] is not None else 99.0)
            m = _meta(ev)
            post_above = float(m.get("post_above_floor", (ev["post_val"] or 0.0) - (ev["dark_floor_pct"] or 0.0)))

            if (-sust) >= min_drop and pstd <= max_std:
                dp = find_following_dark_plateau(ev["ts_end_unix"])
                if dp is not None or post_above <= max_above:
                    conf = 0.72
                    if dp is not None and dp["duration_min"] >= 180:
                        conf += 0.18
                    elif dp is not None:
                        conf += 0.10
                    if pstd <= 1.2:
                        conf += 0.06
                    if (-sust) >= 20.0:
                        conf += 0.04
                    night_candidates.setdefault(logical_date, []).append((ev, dp, min(0.99, round(conf, 2))))

        for logical_date, cands in night_candidates.items():
            # Pick the latest qualifying lights-off step of that night (usually the final sleep turn-off)
            cands.sort(key=lambda x: x[0]["ts_start_unix"])
            ev, dp, conf = cands[-1]
            src_ids = [ev["event_id"]] + ([dp["event_id"]] if dp else [])
            behaviors.append(
                {
                    "behavior_id": f"l2_{ev['ts_start_unix']}_SLEEP_LIGHTS_OFF",
                    "date": logical_date,
                    "behavior_type": "SLEEP_LIGHTS_OFF",
                    "sub_label": "夜间关灯入睡",
                    "ts_start": ev["ts_start"],
                    "ts_end": ev["ts_end"],
                    "ts_start_unix": ev["ts_start_unix"],
                    "confidence": conf,
                    "rule_id": "rule_sleep_lights_off",
                    "rule_version": version,
                    "source_event_ids": src_ids,
                    "detail_json": {
                        "drop_pct": ev["sustained_delta"],
                        "post_std": ev["post_std"],
                        "following_dark_min": dp["duration_min"] if dp else None,
                    },
                }
            )
            if logical_date in date_has_home_activity:
                date_has_home_activity[logical_date] = True

    # 2. WAKE_UP (05:30 ~ 11:30 step-up from dark/low baseline)
    wu_cfg = l2_cfg.get("wake_up", {})
    if wu_cfg.get("enabled", True):
        h_start = float(wu_cfg["hour_start"])
        h_end = float(wu_cfg["hour_end"])
        min_rise = float(wu_cfg["min_rise_pct"])
        max_std = float(wu_cfg["max_post_std"])
        max_pre_above = float(wu_cfg["max_pre_above_floor"])
        min_prior_dark = float(wu_cfg["min_prior_dark_min"])

        wake_cands: dict[str, list[tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None, float]]] = {}
        for ev in step_ups:
            d = ev["date"]
            if target_dates is not None and d not in target_dates:
                continue
            h = _hour_float(_parse_ts(ev["ts_start"]))
            if not (h_start <= h <= h_end):
                continue
            sust = float(ev["sustained_delta"] or 0.0)
            pstd = float(ev["post_std"] if ev["post_std"] is not None else 99.0)
            m = _meta(ev)
            pre_above = float(m.get("pre_above_floor", (ev["pre_val"] or 0.0) - (ev["dark_floor_pct"] or 0.0)))

            if sust >= min_rise and pstd <= max_std:
                dp = find_prior_dark_plateau(ev["ts_start_unix"])
                if dp is not None or pre_above <= max_pre_above:
                    conf = 0.65
                    if dp is not None and dp["duration_min"] >= min_prior_dark:
                        conf += 0.20
                    elif dp is not None:
                        conf += 0.10
                    if pstd <= 1.5:
                        conf += 0.08
                    if sust >= 18.0:
                        conf += 0.05
                    te = find_nearby_temp_shift(ev["ts_start_unix"])
                    wake_cands.setdefault(d, []).append((ev, dp, te, min(0.99, round(conf, 2))))

        for d, cands in wake_cands.items():
            # Pick the earliest strong wake-up step of the morning
            cands.sort(key=lambda x: x[0]["ts_start_unix"])
            ev, dp, te, conf = cands[0]
            src_ids = [ev["event_id"]]
            if dp:
                src_ids.append(dp["event_id"])
            sub = "起床/开灯拉帘"
            if te and (te["sustained_delta"] or 0.0) <= -1.5:
                src_ids.append(te["event_id"])
                sub = "起床+疑似开窗"
            behaviors.append(
                {
                    "behavior_id": f"l2_{ev['ts_start_unix']}_WAKE_UP",
                    "date": d,
                    "behavior_type": "WAKE_UP",
                    "sub_label": sub,
                    "ts_start": ev["ts_start"],
                    "ts_end": ev["ts_end"],
                    "ts_start_unix": ev["ts_start_unix"],
                    "confidence": conf,
                    "rule_id": "rule_wake_up",
                    "rule_version": version,
                    "source_event_ids": src_ids,
                    "detail_json": {
                        "rise_pct": ev["sustained_delta"],
                        "post_std": ev["post_std"],
                        "prior_dark_min": dp["duration_min"] if dp else None,
                        "temp_rate_c_per_hr": te["sustained_delta"] if te else None,
                    },
                }
            )
            if d in date_has_home_activity:
                date_has_home_activity[d] = True

    # 3. DAYTIME_ACTIVITY (11:30 ~ 17:30 flat artificial step-up; separates nap wake vs afternoon visitor/entry)
    da_cfg = l2_cfg.get("daytime_activity", {})
    if da_cfg.get("enabled", True):
        h_start = float(da_cfg["hour_start"])
        h_end = float(da_cfg["hour_end"])
        min_rise = float(da_cfg["min_rise_pct"])
        max_std = float(da_cfg["max_post_std"])
        nap_min, nap_max = da_cfg.get("nap_dark_min_range", [30, 180])

        for ev in step_ups:
            d = ev["date"]
            if target_dates is not None and d not in target_dates:
                continue
            h = _hour_float(_parse_ts(ev["ts_start"]))
            if not (h_start <= h <= h_end):
                continue
            sust = float(ev["sustained_delta"] or 0.0)
            pstd = float(ev["post_std"] if ev["post_std"] is not None else 99.0)
            if sust >= min_rise and pstd <= max_std:
                dp = find_prior_dark_plateau(ev["ts_start_unix"])
                src_ids = [ev["event_id"]]
                if dp and nap_min <= dp["duration_min"] <= nap_max:
                    sub = "午休后恢复/开灯"
                    src_ids.append(dp["event_id"])
                    conf = 0.82
                else:
                    sub = "午后有人进入/开灯"
                    conf = 0.74 if pstd <= 1.2 else 0.64
                if sust >= 20.0:
                    conf = min(0.95, conf + 0.08)
                behaviors.append(
                    {
                        "behavior_id": f"l2_{ev['ts_start_unix']}_DAYTIME_ACTIVITY",
                        "date": d,
                        "behavior_type": "DAYTIME_ACTIVITY",
                        "sub_label": sub,
                        "ts_start": ev["ts_start"],
                        "ts_end": ev["ts_end"],
                        "ts_start_unix": ev["ts_start_unix"],
                        "confidence": round(conf, 2),
                        "rule_id": "rule_daytime_activity",
                        "rule_version": version,
                        "source_event_ids": src_ids,
                        "detail_json": {
                            "rise_pct": ev["sustained_delta"],
                            "post_std": ev["post_std"],
                            "prior_dark_min": dp["duration_min"] if dp else None,
                        },
                    }
                )
                if d in date_has_home_activity:
                    date_has_home_activity[d] = True

    # 4. EVENING_LIGHTS_ON (17:30 ~ 22:30 flat step-up)
    ev_cfg = l2_cfg.get("evening_lights_on", {})
    if ev_cfg.get("enabled", True):
        h_start = float(ev_cfg["hour_start"])
        h_end = float(ev_cfg["hour_end"])
        min_rise = float(ev_cfg["min_rise_pct"])
        max_std = float(ev_cfg["max_post_std"])

        for ev in step_ups:
            d = ev["date"]
            if target_dates is not None and d not in target_dates:
                continue
            h = _hour_float(_parse_ts(ev["ts_start"]))
            if not (h_start <= h <= h_end):
                continue
            sust = float(ev["sustained_delta"] or 0.0)
            pstd = float(ev["post_std"] if ev["post_std"] is not None else 99.0)
            if sust >= min_rise and pstd <= max_std:
                conf = 0.80 + (0.10 if pstd <= 1.2 else 0.0) + (0.06 if sust >= 18.0 else 0.0)
                behaviors.append(
                    {
                        "behavior_id": f"l2_{ev['ts_start_unix']}_EVENING_LIGHTS_ON",
                        "date": d,
                        "behavior_type": "EVENING_LIGHTS_ON",
                        "sub_label": "傍晚/夜间开灯",
                        "ts_start": ev["ts_start"],
                        "ts_end": ev["ts_end"],
                        "ts_start_unix": ev["ts_start_unix"],
                        "confidence": min(0.98, round(conf, 2)),
                        "rule_id": "rule_evening_lights_on",
                        "rule_version": version,
                        "source_event_ids": [ev["event_id"]],
                        "detail_json": {"rise_pct": ev["sustained_delta"], "post_std": ev["post_std"]},
                    }
                )
                if d in date_has_home_activity:
                    date_has_home_activity[d] = True

    # 5. THERMAL_EVENT (significant temperature slope shift, linked with light step if co-occurring)
    th_cfg = l2_cfg.get("thermal_event", {})
    if th_cfg.get("enabled", True):
        min_rate = float(th_cfg["min_abs_rate_c_per_hr"])
        co_win = int(th_cfg["light_cooccur_window_min"]) * 60
        for te in temp_shifts:
            d = te["date"]
            if target_dates is not None and d not in target_dates:
                continue
            rate = float(te["sustained_delta"] or 0.0)
            if abs(rate) < min_rate:
                continue
            near_l = find_nearby_light_step(te["ts_start_unix"], window_sec=co_win)
            src_ids = [te["event_id"]] + ([near_l["event_id"]] if near_l else [])
            if rate < 0:
                sub = "快速降温(疑似开窗/制冷)" if near_l else "快速降温(温控/通风)"
            else:
                sub = "快速升温(制热/日晒)"
            conf = 0.70 + (0.12 if abs(rate) >= 3.0 else 0.0) + (0.10 if near_l else 0.0)
            behaviors.append(
                {
                    "behavior_id": f"l2_{te['ts_start_unix']}_THERMAL_EVENT",
                    "date": d,
                    "behavior_type": "THERMAL_EVENT",
                    "sub_label": sub,
                    "ts_start": te["ts_start"],
                    "ts_end": te["ts_end"],
                    "ts_start_unix": te["ts_start_unix"],
                    "confidence": min(0.95, round(conf, 2)),
                    "rule_id": "rule_thermal_event",
                    "rule_version": version,
                    "source_event_ids": src_ids,
                    "detail_json": {
                        "rate_c_per_hr": rate,
                        "temp_delta_c": te["peak_delta"],
                        "paired_light_event": near_l["event_type"] if near_l else None,
                    },
                }
            )

    # 6. LIKELY_AWAY_DAY (day-level absence of flat artificial light steps)
    aw_cfg = l2_cfg.get("likely_away_day", {})
    if aw_cfg.get("enabled", True):
        min_cov = float(aw_cfg["min_coverage_pct"])
        art_delta = float(aw_cfg["artificial_step_min_delta"])
        art_std = float(aw_cfg["artificial_step_max_std"])

        for d in eval_dates:
            ctx = ctx_map.get(d)
            if not ctx or ctx["coverage_pct"] < min_cov:
                continue
            if date_has_home_activity.get(d, False):
                continue
            day_evs = by_date_all.get(d, [])
            art_steps = [
                e
                for e in day_evs
                if e["event_type"] in ("LIGHT_STEP_UP", "LIGHT_STEP_DOWN")
                and abs(float(e["sustained_delta"] or 0.0)) >= art_delta
                and float(e["post_std"] if e["post_std"] is not None else 99.0) <= art_std
            ]
            if not art_steps:
                ramps = [e["event_id"] for e in day_evs if e["event_type"].startswith("LIGHT_RAMP")]
                ts_day = f"{d} 00:00:00"
                ts_unix = int(_parse_ts(ts_day).timestamp())
                behaviors.append(
                    {
                        "behavior_id": f"l2_{d}_LIKELY_AWAY_DAY",
                        "date": d,
                        "behavior_type": "LIKELY_AWAY_DAY",
                        "sub_label": "疑似离家/全天无人工光阶跃",
                        "ts_start": ts_day,
                        "ts_end": f"{d} 23:59:59",
                        "ts_start_unix": ts_unix,
                        "confidence": 0.85 if ramps else 0.78,
                        "rule_id": "rule_likely_away_day",
                        "rule_version": version,
                        "source_event_ids": ramps[:4],
                        "detail_json": {
                            "coverage_pct": ctx["coverage_pct"],
                            "natural_ramps_count": len(ramps),
                            "artificial_steps_count": 0,
                        },
                    }
                )

    behaviors.sort(key=lambda b: (b["ts_start_unix"], b["behavior_type"]))
    return behaviors
