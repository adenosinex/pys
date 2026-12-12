# -*- coding: utf-8 -*-
"""巫山客流预测 v2（shoc）：Flask 展示页面与轻量 API.

- 首屏展示未来 7 天 / 14 天每日进出双柱趋势 + 巫山天气预报 + 进出态势。
- 点击任意一天（或通过日期选择器回溯历史某天），下方展开该日随提前天数的
  售票爬坡曲线（叠加与上周同星期同提前量的虚线对比）及分城市逐车明细。
- 已砍掉 debi 中转与 /api/ingest，保留手动触发采集与邮箱设置。
"""
from datetime import date, datetime

from flask import Flask, jsonify, render_template, request

from core import (
    available_dates,
    collect_day,
    collect_range,
    date_progression,
    get_setting,
    init_db,
    last_successful_crawl,
    latest_horizon,
    refresh_weather_if_needed,
    set_setting,
)

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False

LEVEL_COLOR = {
    "极高": "#c0392b",
    "高": "#e67e22",
    "中": "#d4ac0d",
    "低": "#27ae60",
    "未知": "#7f8c8d",
}


def _stale(last_crawl):
    """最近成功采集超过 12 小时视为过期（适配每日 4 轮错峰排程）。"""
    if not last_crawl:
        return True
    try:
        t = datetime.fromisoformat(last_crawl)
    except ValueError:
        return True
    return (datetime.now() - t).total_seconds() > 12 * 3600


@app.route("/")
def index():
    init_db()
    today = date.today()
    horizon = latest_horizon(days=14, today=today)
    last = last_successful_crawl()
    stale = _stale(last)
    dates = available_dates(limit=60)

    # 默认选中日期：URL 参数 ?day=YYYY-MM-DD -> 未来 7 天中最高紧缺日 -> 今天
    req_day = (request.args.get("day") or "").strip()
    selected_day = None
    if req_day:
        try:
            date.fromisoformat(req_day)
            selected_day = req_day
        except ValueError:
            selected_day = None
    if not selected_day:
        with_data = [d for d in horizon[:7] if d["has_data"]]
        if with_data:
            best = max(
                with_data,
                key=lambda x: max(x["in_score"] or 0, x["out_score"] or 0),
            )
            selected_day = best["target_date"]
        else:
            selected_day = today.isoformat()

    day_detail = date_progression(selected_day)
    return render_template(
        "index.html",
        horizon=horizon,
        day_detail=day_detail,
        selected_day=selected_day,
        available_dates=dates,
        last_crawl=last,
        stale=stale,
        level_color=LEVEL_COLOR,
    )


@app.route("/api/horizon")
def api_horizon():
    init_db()
    try:
        days = max(1, min(14, int(request.args.get("days", "14"))))
    except ValueError:
        days = 14
    last = last_successful_crawl()
    return jsonify({
        "days": days,
        "horizon": latest_horizon(days=days),
        "last_crawl": last,
        "stale": _stale(last),
    })


@app.route("/api/day/<target_date>")
def api_day(target_date):
    init_db()
    try:
        date.fromisoformat(target_date)
    except ValueError:
        return jsonify({"ok": False, "error": "invalid date"}), 400
    return jsonify({"ok": True, **date_progression(target_date)})


@app.route("/api/collect", methods=["POST"])
def api_collect():
    """手动触发采集（支持 mode=near/mid/far/week/all，或 date=YYYY-MM-DD，或 weather_only=true）。"""
    data = request.get_json(force=True, silent=True) or {}
    try:
        if data.get("date"):
            res = collect_day(str(data["date"]).strip(), scope="full")
            return jsonify({"ok": True, "result": res})
        mode = str(data.get("mode") or "near").strip()
        summary = collect_range(mode=mode, refresh_weather=True)
        return jsonify({
            "ok": True,
            "mode": mode,
            "days": len(summary["results"]),
            "total_trains": summary["total_trains"],
            "errors": summary["errors"],
        })
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)[:300]}), 500


@app.route("/api/session")
def api_session():
    return jsonify({"authenticated": True})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=19000)
