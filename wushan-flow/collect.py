# -*- coding: utf-8 -*-
"""巫山客流预测 v2：shoc 本地定时采集与统一告警入口（已砍掉 debi 中转）。

推荐 systemd timer 错峰排程（总计 108 次/天，单轮 6-8 分钟）：
  09:00 -> python3 collect.py --mode near            # T+0~T+2 (4城, 24次)
  12:30 -> python3 collect.py --mode mid             # T+3~T+6 (4城, 32次)
  16:00 -> python3 collect.py --mode far             # T+7~T+13 (2门户, 28次)
  20:30 -> python3 collect.py --mode near            # T+0~T+2 (4城, 24次)

其他实用命令：
  python3 collect.py --date 2026-12-05               # 补采指定某一天（4城）
  python3 collect.py --weather-only                  # 仅刷新未来 14 天天气
"""
import argparse
import os
import sys
from datetime import date

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from core import (  # noqa: E402
    collect_day,
    collect_range,
    consecutive_failures,
    init_db,
    refresh_weather_if_needed,
)



def main(argv=None):
    parser = argparse.ArgumentParser(description="巫山客流预测 v2 定时采集")
    parser.add_argument(
        "--mode",
        choices=("near", "mid", "far", "week", "all"),
        default="near",
        help="分层采集模式：near(T+0~2, 4城) / mid(T+3~6, 4城) / far(T+7~13, 2门户) / week / all",
    )
    parser.add_argument("--date", help="仅补采指定某一天（YYYY-MM-DD，4城）")
    parser.add_argument("--weather-only", action="store_true", help="仅强制刷新未来 14 天天气")
    args = parser.parse_args(argv)

    init_db()
    today = date.today()
    today_s = today.isoformat()

    if args.weather_only:
        ok = refresh_weather_if_needed(days=14, force=True)
        print("collect: weather_only ok=%s" % ok)
        return 0 if ok else 1

    if args.date:
        refresh_weather_if_needed(max_age_hours=6, days=14)
        res = collect_day(args.date, scope="full", today=today)
        print(
            "collect: date=%s level=%s in=%s(%d/%d) out=%s(%d/%d)"
            % (
                res["target_date"], res["level"],
                res["in_score"], res["in_tight"], res["in_trains"],
                res["out_score"], res["out_tight"], res["out_trains"],
            )
        )
        return 0

    try:
        summary = collect_range(mode=args.mode, today=today, refresh_weather=True)
    except Exception as exc:  # noqa: BLE001
        fails = consecutive_failures()
        print("collect: mode=%s failed (%s); consecutive=%d" % (args.mode, exc, fails))
        return 1

    print(
        "collect: mode=%s ok days=%d trains=%d errors=%d"
        % (
            args.mode,
            len(summary["results"]),
            summary["total_trains"],
            len(summary["errors"]),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
