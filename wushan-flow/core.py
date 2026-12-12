# -*- coding: utf-8 -*-
"""巫山客流预测 v2：12306 分层采集 + 天气预报 + 评分 + SQLite 存储.

架构（2 节点极简版，已砍掉 debi 中转）：
- hwd（国内机）：api.py 本机直查 12306 并提供 HTTPS API。
- shoc（展示 + 采集 + 告警一体机）：collect.py 定时调 hwd HTTPS API，
  写入本地 SQLite，app.py 展示未来 7/14 天每日进出客流趋势与天气。

核心设计：
- 按自然日（target_date）统一采集全天进站（来巫山）与出站（离巫山）余票，
  天然覆盖平日、周末、调休与节假日，不再硬编码周末黄金时段。
- 分层滚动采集控制 12306 请求量（总计 ~108 次/天，分时段错峰跑）：
  * near（T+0 ~ T+2）：4 城全查（8 次/天），每日 2 轮
  * mid （T+3 ~ T+6）：4 城全查（8 次/天），每日 1 轮
  * far （T+7 ~ T+13）：东西 2 门户（4 次/天），每日 1 轮
- 零请求短途/长途区分：利用 12306 原始字段 f[4]/f[5]（真实始发/终到站码），
  给巫山始发终到/城际短途车加权 1.5、川渝鄂西区域车加权 1.2、跨省过路长途车降权 0.7。
- 每日天气：接入免费免 Key 的 Open-Meteo 预报接口（巫山坐标 31.0789, 109.8744），
  6 小时内自动复用缓存，失败不影响 12306 采集。
"""
import json
import os
import random
import re
import sqlite3
import ssl
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))


def _data_dir():
    env = os.environ.get("DATA_DIR")
    if env:
        return env
    link = os.path.join(BASE, "data")
    if os.path.isdir(link):
        return link
    return os.path.join(BASE, ".runtime")


def get_db_path():
    return os.path.join(_data_dir(), "wushan_flow.db")


def get_creds_path():
    return os.path.join(_data_dir(), "credentials.json")


# 兼容旧引用
DATA_DIR = _data_dir()
DB_PATH = get_db_path()
CREDS_PATH = get_creds_path()


# ---------------- 12306 出口配置（hwd HTTPS API 优先，直连兜底） ----------------
def _api_config():
    """读取 DATA_DIR/api_url 与 DATA_DIR/api_token。两者均非空时走 hwd HTTPS API。"""
    dd = _data_dir()
    try:
        with open(os.path.join(dd, "api_url"), "r", encoding="utf-8") as f:
            url = f.read().strip()
        with open(os.path.join(dd, "api_token"), "r", encoding="utf-8") as f:
            token = f.read().strip()
    except OSError:
        return None
    if not (url and token):
        return None
    return (url.rstrip("/"), token)


def _query_via_api(api_url, api_token, frm, to, date_s):
    """经 hwd HTTPS API 查一次余票，返回 data.result 原始字符串列表。"""
    payload = json.dumps({
        "from_station": frm, "to_station": to, "date": date_s,
    }).encode("utf-8")
    req = urllib.request.Request(
        api_url + "/query", data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_token,
        },
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    if not data.get("ok"):
        raise RuntimeError("hwd API 查询失败: %s" % (data.get("error") or ""))
    return data.get("result") or []


# ---------------- 城市、车站与权重 ----------------
# 12306 查询会自动带出同城站车次（如查 CUW 会返回 COE/CXW，查 HAN 会返回 ABN），按城市归类。
CITY_STATIONS = {
    "重庆": {"CUW", "CXW", "COE", "CQW"},
    "成都": {"ICW", "CDW", "CNW", "CMW"},
    "武汉": {"HKN", "WHN", "WCN"},
    "宜昌": {"HAN", "ABN", "YCN"},
}
STATION_TO_CITY = {
    code: city
    for city, codes in CITY_STATIONS.items()
    for code in codes
}

# 区域短途始发/终到站码集合（含万州北、奉节、云阳、巴东、襄阳东等郑渝川渝鄂西圈主要站）
REGIONAL_STATIONS = set(STATION_TO_CITY.keys()) | {
    "WOE",  # 巫山
    "WZE",  # 万州北
    "FJE",  # 奉节
    "YYE",  # 云阳
    "BPE",  # 巴东
    "XWN",  # 襄阳东
    "XSN",  # 兴山
}

# 近 7 天：4 城全查（8 次/天）；第 8-14 天：东西双门户（4 次/天）
NEAR_ORIGIN_CODES = ["CUW", "ICW", "HKN", "HAN"]
FAR_ORIGIN_CODES = ["CUW", "HKN"]
WOE = "WOE"  # 巫山

# 12306 result 字段下标
# [3]=车次, [4]=真实始发站码, [5]=真实终到站码, [6]=查询出发站码, [7]=查询到达站码,
# [8]=出发时间, [9]=到达时间, [26]=无座, [30]=二等座, [31]=一等座
F_TRAIN = 3
F_START = 4
F_END = 5
F_FROM = 6
F_TO = 7
F_DEP = 8
F_ARR = 9
F_NOSEAT = 26
F_SECOND = 30
F_FIRST = 31

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)


class Ticket12306:
    """12306 查询客户端（shoc 走 hwd HTTPS API；hwd 本机直连 12306）。"""

    def _headers(self, referer=None):
        h = {"User-Agent": UA}
        if referer:
            h["Referer"] = referer
        return h

    def query(self, frm, to, date_s, retries=2):
        last_exc = None
        for attempt in range(retries + 1):
            try:
                api = _api_config()
                if api:
                    return _query_via_api(api[0], api[1], frm, to, date_s)
                import http.cookiejar
                cj = http.cookiejar.CookieJar()
                op = urllib.request.build_opener(
                    urllib.request.HTTPCookieProcessor(cj)
                )
                init_url = (
                    "https://kyfw.12306.cn/otn/leftTicket/init"
                    "?linktypeid=dc&fs={}&ts={}&date={}&flag=N,N,Y"
                    .format(frm, to, date_s)
                )
                req = urllib.request.Request(init_url, headers=self._headers())
                with op.open(req, timeout=20) as r:
                    html = r.read().decode("utf-8-sig", "replace")
                m = re.search(r"var CLeftTicketUrl\s*=\s*'([^']+)'", html)
                if not m:
                    raise RuntimeError("init 未返回 CLeftTicketUrl")
                params = {
                    "leftTicketDTO.train_date": date_s,
                    "leftTicketDTO.from_station": frm,
                    "leftTicketDTO.to_station": to,
                    "purpose_codes": "ADULT",
                }
                url = (
                    "https://kyfw.12306.cn/otn/" + m.group(1) + "?"
                    + urllib.parse.urlencode(params)
                )
                req = urllib.request.Request(
                    url,
                    headers=self._headers(
                        "https://kyfw.12306.cn/otn/leftTicket/init"
                    ),
                )
                with op.open(req, timeout=20) as r:
                    raw = r.read()
                try:
                    data = json.loads(raw.decode("utf-8-sig", "replace"))
                except ValueError:
                    raise RuntimeError(
                        "12306 返回非 JSON（前 120 字节）: %r" % raw[:120]
                    )
                if not data.get("status"):
                    raise RuntimeError(
                        "12306 查询 status=False: %s"
                        % (data.get("messages") or "")
                    )
                return (data.get("data") or {}).get("result") or []
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                time.sleep(2 if attempt == 0 else 5)
        raise RuntimeError("12306 查询失败: %s" % last_exc)


# ---------------- 评分与车次分类 ----------------
def _seat_value(raw):
    """余票归一化：'有'->999, '无'->0, 数字->int, '*'/'--'/''->None（未起售/停运）。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if s in ("", "--", "*"):
        return None
    if s == "有":
        return 999
    if s == "无":
        return 0
    try:
        return int(s)
    except ValueError:
        return None


def _train_score(second_raw, first_raw):
    """单车次紧缺分：双无 100，仅二等无 75，余 1-20 张 40，有 0；异常返回 None 排除。"""
    second = _seat_value(second_raw)
    first = _seat_value(first_raw)
    if second is None and first is None:
        return None
    if second == 0 and first == 0:
        return 100
    if second == 0:
        return 75
    if second is not None and 0 < second <= 20:
        return 40
    if second is not None and second > 20:
        return 0
    if first == 0:
        return 75
    if first is not None and 0 < first <= 20:
        return 40
    return 0


def classify_train(train_no, start_code, end_code):
    """基于车次号与真实始发/终到站码（f[4]/f[5]）零请求分类并返回 (kind, weight)。

    - local (1.5): C 字头城际车，或巫山始发/终到车（强本地客流信号）
    - regional (1.2): 始发与终到均在川渝/鄂西核心客源圈内（受锁短保长干扰极小）
    - transit (0.7): 跨省干线过路长途车（降权，减弱长途客流噪声）
    """
    if (train_no or "").startswith("C") or start_code == WOE or end_code == WOE:
        return "local", 1.5
    if start_code in REGIONAL_STATIONS and end_code in REGIONAL_STATIONS:
        return "regional", 1.2
    return "transit", 0.7


# 客流等级按实际人数（估算到达/出发峰值）定，不按票务紧缺分：加开车次后
# 紧缺分会降，但实际来的人只增不减，景区承载才是真正的约束（2026-11-19
# 小三峡门票售罄、车辆限流提前启动）。基线 = 巫山站日均到达约 2500 人
# （官方日均到发约 5000 人次的一半）。紧缺分保留展示为票务信号。
_BASELINE_PAX = 2500


def volume_level(in_est, out_est):
    vals = [v for v in (in_est, out_est) if v]
    if not vals:
        return "未知"
    ratio = max(vals) / _BASELINE_PAX
    if ratio >= 2.0:
        return "极高"
    if ratio >= 1.5:
        return "高"
    if ratio >= 1.1:
        return "中"
    return "低"


def day_level(in_score, out_score, in_est=None, out_est=None):
    """单日客流等级：以估算人数峰值对平日基线的倍数定级；
    人数不可得时退回紧缺分口径。"""
    if in_est or out_est:
        return volume_level(in_est, out_est)
    vals = [v for v in (in_score, out_score) if v is not None]
    if not vals:
        return "未知"
    peak = max(vals)
    if peak >= 75:
        return "极高"
    if peak >= 55:
        return "高"
    if peak >= 35:
        return "中"
    return "低"


def flow_balance_label(in_score, out_score):
    """判断当日进出态势（净流入/净流出/均衡）。"""
    if in_score is None or out_score is None:
        return "单边数据"
    diff = in_score - out_score
    if diff >= 12:
        return "净流入（进强）"
    if diff <= -12:
        return "净流出（出强）"
    return "进出均衡"


def _parse_trains(result_rows, direction):
    """解析 12306 返回行，按城市归类并计算单车紧缺分与权重，排除未起售/停运车次。"""
    seen = {}
    for row in result_rows:
        f = row.split("|")
        if len(f) <= F_FIRST:
            continue
        train_no = f[F_TRAIN]
        start_code = f[F_START]
        end_code = f[F_END]
        frm = f[F_FROM]
        to = f[F_TO]
        second_raw = f[F_SECOND]
        first_raw = f[F_FIRST]
        score = _train_score(second_raw, first_raw)
        if score is None:
            continue
        key = (train_no, frm, to)
        if key in seen:
            continue
        city = STATION_TO_CITY.get(frm if direction == "inbound" else to, "")
        kind, weight = classify_train(train_no, start_code, end_code)
        seen[key] = {
            "train_no": train_no,
            "start_code": start_code,
            "end_code": end_code,
            "from_code": frm,
            "to_code": to,
            "dep_time": f[F_DEP],
            "arr_time": f[F_ARR],
            "second_raw": second_raw,
            "first_raw": first_raw,
            "score": score,
            "kind": kind,
            "weight": weight,
            "city": city,
        }
    return list(seen.values())


def _dedupe_trains(trains):
    """同日同方向按车次去重：同一趟车经停同城多站时，保留最早出发的一条。"""
    seen = {}
    for t in trains:
        key = t["train_no"]
        if key not in seen or (t.get("dep_time") or "") < (seen[key].get("dep_time") or ""):
            seen[key] = t
    return sorted(seen.values(), key=lambda x: x.get("dep_time") or "")


def _direction_summary(trains):
    """计算单方向加权紧缺分、有效趟数与紧张趟数（score >= 75）。"""
    if not trains:
        return None, 0, 0
    total = 0.0
    w_sum = 0.0
    tight = 0
    for t in trains:
        w = float(t.get("weight") or 1.0)
        total += t["score"] * w
        w_sum += w
        if t["score"] >= 75:
            tight += 1
    score = round(total / w_sum, 1) if w_sum else None
    return score, len(trains), tight


# ---------------- 巫山天气预报（Open-Meteo 免费免 Key） ----------------
WUSHAN_LAT = 31.0789
WUSHAN_LON = 109.8744
WEATHER_URL = "https://api.open-meteo.com/v1/forecast"

# WMO 天气代码映射（中文 + 图标 + 是否降雨预警）
WMO_WEATHER = {
    0: ("晴", "☀️", False),
    1: ("大部晴", "🌤️", False),
    2: ("多云", "⛅", False),
    3: ("阴", "☁️", False),
    45: ("雾", "🌫️", False),
    48: ("冻雾", "🌫️", False),
    51: ("毛毛雨", "🌦️", True),
    53: ("小雨", "🌦️", True),
    55: ("中细雨", "🌧️", True),
    61: ("小雨", "🌧️", True),
    63: ("中雨", "🌧️", True),
    65: ("大雨", "⛈️", True),
    66: ("冻雨", "🌧️", True),
    67: ("强冻雨", "⛈️", True),
    71: ("小雪", "🌨️", True),
    73: ("中雪", "🌨️", True),
    75: ("大雪", "❄️", True),
    77: ("雪粒", "🌨️", True),
    80: ("阵雨", "🌦️", True),
    81: ("强阵雨", "🌧️", True),
    82: ("暴雨", "⛈️", True),
    85: ("阵雪", "🌨️", True),
    86: ("强阵雪", "❄️", True),
    95: ("雷阵雨", "⛈️", True),
    96: ("雷雨伴冰雹", "⛈️", True),
    99: ("强雷暴", "⛈️", True),
}


def decode_wmo_code(code):
    """返回 (中文描述, 图标, 是否明显降水)。"""
    if code is None:
        return ("未知", "—", False)
    return WMO_WEATHER.get(int(code), ("多云", "⛅", False))


def fetch_wushan_weather(days=14):
    """调用 Open-Meteo 拉取巫山未来 N 天天气预报（免费免 Key，每日 1 次即可）。"""
    params = urllib.parse.urlencode({
        "latitude": WUSHAN_LAT,
        "longitude": WUSHAN_LON,
        "daily": (
            "weather_code,temperature_2m_max,temperature_2m_min,"
            "precipitation_probability_max,precipitation_sum"
        ),
        "timezone": "Asia/Shanghai",
        "forecast_days": max(1, min(16, int(days))),
    })
    req = urllib.request.Request(
        WEATHER_URL + "?" + params,
        headers={"User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    daily = data.get("daily") or {}
    times = daily.get("time") or []
    codes = daily.get("weather_code") or []
    tmax = daily.get("temperature_2m_max") or []
    tmin = daily.get("temperature_2m_min") or []
    pprob = daily.get("precipitation_probability_max") or []
    psum = daily.get("precipitation_sum") or []
    rows = []
    now_s = datetime.now().isoformat(timespec="seconds")
    for i, d_str in enumerate(times):
        code = codes[i] if i < len(codes) else None
        text, icon, _ = decode_wmo_code(code)
        rows.append({
            "target_date": d_str,
            "weather_code": code,
            "weather_text": text,
            "weather_icon": icon,
            "temp_min": tmin[i] if i < len(tmin) else None,
            "temp_max": tmax[i] if i < len(tmax) else None,
            "precip_prob": pprob[i] if i < len(pprob) else None,
            "precip_mm": psum[i] if i < len(psum) else None,
            "updated_at": now_s,
        })
    return rows


def save_weather(rows):
    """将天气预报写入 daily_weather 表。"""
    if not rows:
        return 0
    con = _connect()
    try:
        for w in rows:
            con.execute(
                "INSERT INTO daily_weather("
                "target_date,weather_code,weather_text,weather_icon,"
                "temp_min,temp_max,precip_prob,precip_mm,updated_at"
                ") VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(target_date) DO UPDATE SET "
                "weather_code=excluded.weather_code,"
                "weather_text=excluded.weather_text,"
                "weather_icon=excluded.weather_icon,"
                "temp_min=excluded.temp_min,"
                "temp_max=excluded.temp_max,"
                "precip_prob=excluded.precip_prob,"
                "precip_mm=excluded.precip_mm,"
                "updated_at=excluded.updated_at",
                (
                    w["target_date"], w["weather_code"], w["weather_text"],
                    w["weather_icon"], w["temp_min"], w["temp_max"],
                    w["precip_prob"], w["precip_mm"], w["updated_at"],
                ),
            )
        con.commit()
        return len(rows)
    finally:
        con.close()


def refresh_weather_if_needed(max_age_hours=6, days=14, force=False):
    """距上次天气更新超过 max_age_hours（或 force=True）时拉取一次天气，失败静默返回 False。"""
    init_db()
    if not force:
        con = _connect()
        try:
            row = con.execute("SELECT MAX(updated_at) FROM daily_weather").fetchone()
            last_u = row[0] if row else None
        finally:
            con.close()
        if last_u:
            try:
                age = (datetime.now() - datetime.fromisoformat(last_u)).total_seconds()
                if age < max_age_hours * 3600:
                    return False
            except ValueError:
                pass
    try:
        rows = fetch_wushan_weather(days=days)
        save_weather(rows)
        return True
    except Exception as exc:  # noqa: BLE001
        print("weather refresh failed: %s" % exc)
        return False


# ---------------- SQLite 存储 ----------------
def _connect():
    dd = _data_dir()
    os.makedirs(dd, exist_ok=True)
    con = sqlite3.connect(get_db_path())
    con.row_factory = sqlite3.Row
    return con


def init_db():
    con = _connect()
    try:
        con.execute("""
            CREATE TABLE IF NOT EXISTS daily_flow (
                target_date TEXT NOT NULL,
                crawl_date TEXT NOT NULL,
                crawl_time TEXT NOT NULL,
                lead_days INTEGER NOT NULL,
                scope TEXT NOT NULL DEFAULT 'full',
                in_score REAL,
                out_score REAL,
                in_trains INTEGER DEFAULT 0,
                in_tight INTEGER DEFAULT 0,
                out_trains INTEGER DEFAULT 0,
                out_tight INTEGER DEFAULT 0,
                level TEXT,
                in_detail TEXT,
                out_detail TEXT,
                PRIMARY KEY (target_date, crawl_time)
            )
        """)
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_daily_flow_target "
            "ON daily_flow(target_date, crawl_time)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_daily_flow_lead "
            "ON daily_flow(lead_days, target_date)"
        )
        con.execute("""
            CREATE TABLE IF NOT EXISTS daily_weather (
                target_date TEXT PRIMARY KEY,
                weather_code INTEGER,
                weather_text TEXT,
                weather_icon TEXT,
                temp_min REAL,
                temp_max REAL,
                precip_prob INTEGER,
                precip_mm REAL,
                updated_at TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS crawl_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                crawl_time TEXT NOT NULL,
                ok INTEGER NOT NULL,
                error TEXT,
                trains INTEGER DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS notification_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                key TEXT NOT NULL,
                sent_at TEXT NOT NULL,
                UNIQUE(kind, key)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        con.commit()
    finally:
        con.close()


def get_setting(key, default=""):
    con = _connect()
    try:
        row = con.execute(
            "SELECT value FROM settings WHERE key=?", (key,)
        ).fetchone()
        return row[0] if row and row[0] is not None else default
    finally:
        con.close()


def set_setting(key, value):
    con = _connect()
    try:
        con.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        con.commit()
    finally:
        con.close()


def notified(kind, key):
    con = _connect()
    try:
        return con.execute(
            "SELECT 1 FROM notification_log WHERE kind=? AND key=?",
            (kind, key),
        ).fetchone() is not None
    finally:
        con.close()


def mark_notified(kind, key):
    con = _connect()
    try:
        con.execute(
            "INSERT OR IGNORE INTO notification_log(kind,key,sent_at) "
            "VALUES(?,?,?)",
            (kind, key, datetime.now().isoformat(timespec="seconds")),
        )
        con.commit()
    finally:
        con.close()


def last_successful_crawl():
    con = _connect()
    try:
        row = con.execute(
            "SELECT MAX(crawl_time) AS t FROM crawl_log WHERE ok=1"
        ).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def consecutive_failures():
    con = _connect()
    try:
        rows = con.execute(
            "SELECT ok FROM crawl_log ORDER BY id DESC LIMIT 10"
        ).fetchall()
        n = 0
        for r in rows:
            if r[0] == 1:
                break
            n += 1
        return n
    finally:
        con.close()


# ---------------- 邮件发送（shoc 经本地 alert-relay） ----------------
RELAY_URL = "http://127.0.0.1:18500/send"


def _mail_send(token, to, subject, text):
    payload = json.dumps({
        "to": to, "from": "noreply@zin7.de",
        "subject": subject, "text": text,
    }).encode("utf-8")
    req = urllib.request.Request(
        RELAY_URL, data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + token,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        status = r.status
        body = r.read().decode("utf-8", "replace")
    try:
        data = json.loads(body)
    except ValueError:
        data = {}
    ok = 200 <= status < 300
    if data.get("queued") is True or status == 202:
        via = "mailapi"
    elif "id" in data:
        via = "resend"
    else:
        via = "unknown"
    return ok, via


def _mail_token():
    try:
        with open(get_creds_path(), "r", encoding="utf-8") as f:
            return (json.load(f) or {}).get("mailapi_token", "") or ""
    except (OSError, ValueError):
        return ""


# ---------------- 核心采集：按自然日全天进出 ----------------
def _latest_for_date(con, target_date_s):
    row = con.execute(
        "SELECT * FROM daily_flow WHERE target_date=? "
        "ORDER BY crawl_time DESC LIMIT 1",
        (target_date_s,),
    ).fetchone()
    return dict(row) if row else None


def collect_day(target_date, scope="full", today=None, client=None,
                sleep_range=(12, 18)):
    """采集单个自然日的全天进站（来巫山）与出站（离巫山）车次并写入 daily_flow。

    scope='full' 查 4 城（8 次请求）；scope='portal' 查东西 2 门户（4 次请求）。
    单边偶发全失败时沿用该日上一次有效分，避免页面断崖。
    """
    init_db()
    if isinstance(target_date, str):
        target_date = date.fromisoformat(target_date)
    today = today or date.today()
    target_s = target_date.isoformat()
    today_s = today.isoformat()
    lead_days = (target_date - today).days
    crawl_time = datetime.now().isoformat(timespec="seconds")
    origins = NEAR_ORIGIN_CODES if scope == "full" else FAR_ORIGIN_CODES
    client = client or Ticket12306()

    inbound_raw = []
    outbound_raw = []
    failed = []

    def _pause():
        if sleep_range and sleep_range[1] > 0:
            time.sleep(random.uniform(sleep_range[0], sleep_range[1]))

    # 进站：各地 -> 巫山
    for idx, origin in enumerate(origins):
        try:
            rows = client.query(origin, WOE, target_s)
            inbound_raw.extend(_parse_trains(rows, "inbound"))
        except Exception as exc:  # noqa: BLE001
            failed.append("%s->WOE %s: %s" % (origin, target_s, exc))
        if idx < len(origins) - 1 or origins:
            _pause()

    # 出站：巫山 -> 各地
    for idx, origin in enumerate(origins):
        try:
            rows = client.query(WOE, origin, target_s)
            outbound_raw.extend(_parse_trains(rows, "outbound"))
        except Exception as exc:  # noqa: BLE001
            failed.append("WOE->%s %s: %s" % (origin, target_s, exc))
        if idx < len(origins) - 1:
            _pause()

    inbound = _dedupe_trains(inbound_raw)
    outbound = _dedupe_trains(outbound_raw)

    if not inbound and not outbound:
        raise RuntimeError(
            "日期 %s 全部查询失败: %s" % (target_s, "; ".join(failed[:3]))
        )

    in_score, in_trains, in_tight = _direction_summary(inbound)
    out_score, out_trains, out_tight = _direction_summary(outbound)

    con = _connect()
    try:
        # 单边缺失时沿用同日最近一次有效记录
        if in_score is None or out_score is None:
            prev = _latest_for_date(con, target_s)
            if prev:
                if in_score is None and prev.get("in_score") is not None:
                    in_score = prev["in_score"]
                    in_trains = prev["in_trains"]
                    in_tight = prev["in_tight"]
                    try:
                        inbound = json.loads(prev.get("in_detail") or "[]")
                    except ValueError:
                        pass
                if out_score is None and prev.get("out_score") is not None:
                    out_score = prev["out_score"]
                    out_trains = prev["out_trains"]
                    out_tight = prev["out_tight"]
                    try:
                        outbound = json.loads(prev.get("out_detail") or "[]")
                    except ValueError:
                        pass

        _in_est = sum(_PAX_BY_SCORE.get(t.get("score"), 90) for t in inbound) if inbound else None
        _out_est = sum(_PAX_BY_SCORE.get(t.get("score"), 90) for t in outbound) if outbound else None
        level = day_level(in_score, out_score, _in_est, _out_est)
        con.execute(
            "INSERT OR REPLACE INTO daily_flow("
            "target_date,crawl_date,crawl_time,lead_days,scope,"
            "in_score,out_score,in_trains,in_tight,out_trains,out_tight,"
            "level,in_detail,out_detail"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                target_s, today_s, crawl_time, lead_days, scope,
                in_score, out_score, in_trains, in_tight,
                out_trains, out_tight, level,
                json.dumps(inbound, ensure_ascii=False),
                json.dumps(outbound, ensure_ascii=False),
            ),
        )
        con.commit()
    finally:
        con.close()

    return {
        "target_date": target_s,
        "crawl_date": today_s,
        "crawl_time": crawl_time,
        "lead_days": lead_days,
        "scope": scope,
        "in_score": in_score,
        "out_score": out_score,
        "in_trains": in_trains,
        "in_tight": in_tight,
        "out_trains": out_trains,
        "out_tight": out_tight,
        "level": level,
        "failed": failed,
    }


def plan_dates(mode, today=None):
    """按分层模式生成待采集的 [(target_date, scope), ...] 列表。"""
    today = today or date.today()
    if mode == "near":
        # T+0 ~ T+2：4 城（3天 × 8次 = 24次）
        return [(today + timedelta(days=i), "full") for i in range(0, 3)]
    if mode == "mid":
        # T+3 ~ T+6：4 城（4天 × 8次 = 32次）
        return [(today + timedelta(days=i), "full") for i in range(3, 7)]
    if mode == "far":
        # T+7 ~ T+13：东西 2 门户（7天 × 4次 = 28次）
        return [(today + timedelta(days=i), "portal") for i in range(7, 14)]
    if mode == "week":
        # T+0 ~ T+6：4 城（7天 × 8次 = 56次）
        return [(today + timedelta(days=i), "full") for i in range(0, 7)]
    if mode == "all":
        # T+0 ~ T+13 混合分层（84次）
        return (
            [(today + timedelta(days=i), "full") for i in range(0, 7)]
            + [(today + timedelta(days=i), "portal") for i in range(7, 14)]
        )
    raise ValueError("未知采集模式: %s" % mode)


def collect_range(mode="near", today=None, client=None, sleep_range=(12, 18),
                  refresh_weather=True):
    """按分层模式采集一批自然日，记录 crawl_log，并按需顺手刷新天气。"""
    init_db()
    today = today or date.today()
    plan = plan_dates(mode, today=today)
    crawl_time = datetime.now().isoformat(timespec="seconds")
    client = client or Ticket12306()

    if refresh_weather:
        refresh_weather_if_needed(max_age_hours=6, days=14)

    results = []
    errors = []
    total_trains = 0
    for idx, (d, scope) in enumerate(plan):
        try:
            res = collect_day(
                d, scope=scope, today=today, client=client,
                sleep_range=sleep_range,
            )
            results.append(res)
            total_trains += (res["in_trains"] or 0) + (res["out_trains"] or 0)
        except Exception as exc:  # noqa: BLE001
            errors.append("%s: %s" % (d.isoformat(), exc))
        if idx < len(plan) - 1 and sleep_range and sleep_range[1] > 0:
            time.sleep(random.uniform(sleep_range[0], sleep_range[1]))

    con = _connect()
    try:
        if results:
            con.execute(
                "INSERT INTO crawl_log(crawl_time,ok,error,trains) VALUES(?,?,?,?)",
                (crawl_time, 1, "; ".join(errors)[:500], total_trains),
            )
            con.commit()
        else:
            con.execute(
                "INSERT INTO crawl_log(crawl_time,ok,error,trains) VALUES(?,?,?,?)",
                (crawl_time, 0, "; ".join(errors)[:500], 0),
            )
            con.commit()
            raise RuntimeError(
                "本轮（%s）全部日期采集失败: %s" % (mode, "; ".join(errors[:3]))
            )
    finally:
        con.close()

    return {
        "mode": mode,
        "crawl_time": crawl_time,
        "results": results,
        "errors": errors,
        "total_trains": total_trains,
    }


# ---------------- 前端与简报查询接口 ----------------
WEEKDAY_ZH = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def _weather_map(con, dates):
    if not dates:
        return {}
    placeholders = ",".join("?" for _ in dates)
    rows = con.execute(
        "SELECT * FROM daily_weather WHERE target_date IN (%s)" % placeholders,
        tuple(dates),
    ).fetchall()
    return {r["target_date"]: dict(r) for r in rows}



# 人数映射按官方基线重校（2026-11-28）：巫山站日均到发约 5000 人次（重庆市政府网
# 2025-11 红叶季），到达单向约 2500/天、约 27 趟，平均每趟约 90 人在巫山下车。
# 旧映射有票车按 180 人算，平日估算已等于官方到发总量，高估约一倍。
_PAX_BY_SCORE = {100: 550, 75: 420, 40: 280, 0: 90}
_SEATS_PER_TRAIN = 550

def weather_factor(w):
    """天气对出行的折损系数（2026-11-30 用户裁定：天气不展示，只修正预测人数）。

    按当日降水量分档：无雨 1.0；小雨 0.92；中雨 0.82；大雨及以上 0.72。
    无降水量数据时退回天气代码的降水标记与降水概率。
    """
    if not w:
        return 1.0
    mm = w.get("precip_mm")
    if mm is not None:
        if mm >= 10:
            return 0.72
        if mm >= 2.5:
            return 0.82
        if mm >= 0.1:
            return 0.92
        return 1.0
    _, _, wet = decode_wmo_code(w.get("weather_code"))
    if not wet:
        return 1.0
    prob = w.get("precip_prob") or 0
    return 0.82 if prob >= 70 else 0.92


def _capacity(detail_json):
    """容量口径：逐车估算人数之和 / 总运力（趟数 x 550 座）。加开车次时分子分母同步增长。"""
    try:
        trains = json.loads(detail_json or "[]")
    except Exception:
        return None, None
    if not trains:
        return None, None
    est = sum(_PAX_BY_SCORE.get(t.get("score"), 90) for t in trains)
    cap = len(trains) * _SEATS_PER_TRAIN
    return est, round(est / cap * 100, 1) if cap else None

def latest_horizon(days=14, today=None):
    """返回从 today 起未来 N 天每天的最新客流快照 + 天气预报。"""
    init_db()
    today = today or date.today()
    date_list = [(today + timedelta(days=i)).isoformat() for i in range(days)]
    con = _connect()
    try:
        placeholders = ",".join("?" for _ in date_list)
        rows = con.execute(
            "SELECT f.target_date, f.crawl_date, f.crawl_time, f.lead_days, "
            "f.scope, f.in_score, f.out_score, f.in_trains, f.in_tight, "
            "f.out_trains, f.out_tight, f.level, f.in_detail, f.out_detail "
            "FROM daily_flow f "
            "INNER JOIN ("
            "  SELECT target_date, MAX(crawl_time) AS max_ct "
            "  FROM daily_flow WHERE target_date IN (%s) GROUP BY target_date"
            ") m ON f.target_date = m.target_date AND f.crawl_time = m.max_ct"
            % placeholders,
            tuple(date_list),
        ).fetchall()
        flow_by_date = {r["target_date"]: dict(r) for r in rows}
        w_by_date = _weather_map(con, date_list)
    finally:
        con.close()

    out = []
    for i, d_str in enumerate(date_list):
        d_obj = date.fromisoformat(d_str)
        wd = d_obj.weekday()
        f = flow_by_date.get(d_str) or {}
        w = w_by_date.get(d_str) or {}
        in_s = f.get("in_score")
        out_s = f.get("out_score")
        net = round(in_s - out_s, 1) if (in_s is not None and out_s is not None) else None
        wf = weather_factor(w)
        in_est_raw = _capacity(f.get("in_detail"))[0]
        out_est_raw = _capacity(f.get("out_detail"))[0]
        in_est = round(in_est_raw * wf) if in_est_raw is not None else None
        out_est = round(out_est_raw * wf) if out_est_raw is not None else None
        out.append({
            "target_date": d_str,
            "short_date": d_str[5:],
            "weekday": WEEKDAY_ZH[wd],
            "is_weekend": wd >= 5,
            "offset": i,
            "has_data": bool(f),
            "scope": f.get("scope") or ("full" if i < 7 else "portal"),
            "in_score": in_s,
            "out_score": out_s,
            "in_trains": f.get("in_trains") or 0,
            "in_tight": f.get("in_tight") or 0,
            "out_trains": f.get("out_trains") or 0,
            "out_tight": f.get("out_tight") or 0,
            "level": volume_level(in_est, out_est) if f else "未知",
            "net_pressure": net,
            "in_est": in_est,
            "in_cap_ratio": _capacity(f.get("in_detail"))[1],
            "out_est": out_est,
            "out_cap_ratio": _capacity(f.get("out_detail"))[1],
            "w_factor": wf,
            "vol_ratio": (round(max(in_est or 0, out_est or 0)
                                / _BASELINE_PAX, 2) if f else None),
            "balance": flow_balance_label(in_s, out_s) if f else "待采集",
            "crawl_time": f.get("crawl_time"),
        })
    return out


def date_progression(target_date_s):
    """返回指定日期的完整历史爬坡曲线、上周同星期同提前量参考、最新车次明细与天气。"""
    init_db()
    d_obj = date.fromisoformat(target_date_s)
    prev_week_s = (d_obj - timedelta(days=7)).isoformat()
    con = _connect()
    try:
        rows = con.execute(
            "SELECT target_date, crawl_date, crawl_time, lead_days, scope, "
            "in_score, out_score, in_trains, in_tight, out_trains, out_tight, level "
            "FROM daily_flow WHERE target_date=? ORDER BY crawl_time ASC",
            (target_date_s,),
        ).fetchall()
        history = [dict(r) for r in rows]

        # 上周同星期按 lead_days 取每天最后一条，用作虚线对照
        prev_rows = con.execute(
            "SELECT lead_days, in_score, out_score, crawl_time "
            "FROM daily_flow WHERE target_date=? ORDER BY crawl_time ASC",
            (prev_week_s,),
        ).fetchall()
        prev_by_lead = {}
        for r in prev_rows:
            prev_by_lead[r["lead_days"]] = {
                "lead_days": r["lead_days"],
                "in_score": r["in_score"],
                "out_score": r["out_score"],
            }
        prev_week = sorted(prev_by_lead.values(), key=lambda x: -x["lead_days"])

        latest = con.execute(
            "SELECT * FROM daily_flow WHERE target_date=? "
            "ORDER BY crawl_time DESC LIMIT 1",
            (target_date_s,),
        ).fetchone()
        latest_d = dict(latest) if latest else None
        if latest_d:
            latest_d["in_est"], latest_d["in_cap_ratio"] = _capacity(latest_d.get("in_detail"))
            latest_d["out_est"], latest_d["out_cap_ratio"] = _capacity(latest_d.get("out_detail"))
            _wf = weather_factor(_weather_map(con, [target_date_s]).get(target_date_s))
            if latest_d["in_est"] is not None:
                latest_d["in_est"] = round(latest_d["in_est"] * _wf)
            if latest_d["out_est"] is not None:
                latest_d["out_est"] = round(latest_d["out_est"] * _wf)
            latest_d["level"] = volume_level(latest_d["in_est"], latest_d["out_est"])

        w_row = con.execute(
            "SELECT * FROM daily_weather WHERE target_date=?",
            (target_date_s,),
        ).fetchone()
        weather = dict(w_row) if w_row else None
    finally:
        con.close()

    in_detail = []
    out_detail = []
    if latest_d:
        try:
            in_detail = json.loads(latest_d.get("in_detail") or "[]")
        except ValueError:
            in_detail = []
        try:
            out_detail = json.loads(latest_d.get("out_detail") or "[]")
        except ValueError:
            out_detail = []

    def _group_by_city(detail):
        by_c = {}
        for t in detail:
            c = t.get("city") or "其他"
            by_c.setdefault(c, {"city": c, "trains": 0, "tight": 0, "scores": [], "list": []})
            by_c[c]["trains"] += 1
            if (t.get("score") or 0) >= 75:
                by_c[c]["tight"] += 1
            by_c[c]["scores"].append(t.get("score") or 0)
            by_c[c]["list"].append(t)
        res = []
        for c, v in sorted(by_c.items()):
            v["avg"] = round(sum(v["scores"]) / len(v["scores"]), 1) if v["scores"] else None
            v["list"].sort(key=lambda x: x.get("dep_time") or "")
            res.append(v)
        return res

    return {
        "target_date": target_date_s,
        "weekday": WEEKDAY_ZH[d_obj.weekday()],
        "prev_week_date": prev_week_s,
        "latest": dict(
            {k: latest_d[k] for k in (
                "target_date", "crawl_time", "lead_days", "scope",
                "in_score", "out_score", "in_trains", "in_tight",
                "out_trains", "out_tight",
                "in_est", "in_cap_ratio", "out_est", "out_cap_ratio",
            )},
            level=volume_level(latest_d.get("in_est"), latest_d.get("out_est")),
        ) if latest_d else None,
        "history": history,
        "prev_week": prev_week,
        "inbound_cities": _group_by_city(in_detail),
        "outbound_cities": _group_by_city(out_detail),
    }


def available_dates(limit=60):
    """返回库中有采集记录的日期列表（倒序，供历史回溯选择）。"""
    init_db()
    con = _connect()
    try:
        rows = con.execute(
            "SELECT DISTINCT target_date FROM daily_flow "
            "ORDER BY target_date DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [r[0] for r in rows]
    finally:
        con.close()
