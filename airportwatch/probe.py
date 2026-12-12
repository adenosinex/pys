"""airportwatch producer: run by external timer, writes daily probe rows.

只探测各家官网的公开可达性，不登录、不订阅、不连任何代理节点、
不测速、不下单。host 为空的条目跳过（域名未核实，见 catalog.py）。

测量口径（与 vpswatch 同一套境内出口栈，2026-11-30 适配）：
- 机房延迟：华为云广州出口 tcp-probe（ICMP 优先），失败回退本机直连；
- 官网可达：crawlmd 经华为云出口抓首页，失败回退直连；
- 家庭宽带：用户 ping 同步接口（配置在数据目录 home_probe.json）；
- 第三方：Globalping 境内探针。
没有历史事件抓取：机场没有公开 status 页，稳定性只按每日探测行计算。
晚高峰（北京时间 20:00–23:00）单独记 evening_ms / home_evening_ms。
"""
import json
import os
import socket
import sqlite3
import statistics
import time
import urllib.request
from datetime import date, datetime, timezone, timedelta

from catalog import CATALOG

DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data")
DB = os.path.join(DATA_DIR, "airportwatch.db")


def tcp_ms(host, port=443, tries=3):
    vals = []
    ip = ""
    for _ in range(tries):
        try:
            t0 = time.time()
            infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
            ip = infos[0][4][0]
            with socket.create_connection((ip, port), timeout=6):
                pass
            vals.append((time.time() - t0) * 1000)
        except OSError:
            pass
    return (round(statistics.median(vals)) if vals else None), ip


CRAWLMD = "http://127.0.0.1:19672/api/fetch"


def _crawl(url, mode, egress="hwd"):
    body = json.dumps({"url": url, "egress": egress, "mode": mode,
                       "format": "html"}).encode()
    req = urllib.request.Request(CRAWLMD, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def http_check(url):
    """Homepage reachability via crawlmd (hwd egress), direct fallback."""
    try:
        d = _crawl(url, "auto")
        if d.get("ok") and d.get("status"):
            return d["status"], d.get("ms"), "hwd"
        d = _crawl(url, "render")
        if d.get("status"):
            return d["status"], d.get("ms"), "render"
    except Exception:
        pass
    try:
        t0 = time.time()
        req = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 (airportwatch/1.0)"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, round((time.time() - t0) * 1000), "direct"
    except urllib.error.HTTPError as e:
        return e.code, None, "direct"
    except Exception:
        return None, None, "direct"


def dc_latency(host, port=443):
    """Latency from domestic (hwd) egress via tcp-probe; local fallback."""
    import ssl
    try:
        tok = open(os.path.join(DATA_DIR, "probe_token")).read().strip()
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        body = json.dumps({"host": host, "port": port, "tries": 4}).encode()
        req = urllib.request.Request(
            "https://139.9.100.221/tcp-probe/", data=body,
            headers={"Authorization": "Bearer " + tok,
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
            d = json.loads(r.read().decode())
        return d.get("ms"), d.get("ip", ""), d.get("loss")
    except Exception:
        ms, ip = tcp_ms(host)
        return ms, ip, None


def home_latency_all(targets):
    """Home-broadband latency via the user's ping sync API (one call)."""
    cfg_path = os.path.join(DATA_DIR, "home_probe.json")
    if not os.path.exists(cfg_path):
        return {}
    try:
        base_url = json.load(open(cfg_path))["base"].rstrip("/")
    except Exception:
        return {}

    def call(mode, tgts):
        body = json.dumps({"targets": tgts, "mode": mode, "count": 4,
                           "workers": 10, "tcp_port": 443}).encode()
        for attempt in range(2):
            try:
                req = urllib.request.Request(
                    base_url + "/api/test-sync", data=body,
                    headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=120) as r:
                    return json.loads(r.read()).get("results", [])
            except urllib.error.HTTPError as e:
                if e.code == 409 and attempt == 0:
                    time.sleep(20)
                    continue
                return []
            except Exception:
                return []
        return []

    out = {}
    for r in call("ping", targets):
        if r.get("avg_ms") is not None:
            out[r["target"]] = (round(r["avg_ms"]), round(r.get("loss_pct") or 0))
    failed = [x for x in targets if x not in out]
    if failed:
        for r in call("tcp", failed):
            if r.get("avg_ms") is not None:
                out[r["target"]] = (round(r["avg_ms"]), round(r.get("loss_pct") or 0))
    return out


def ascii_host(host):
    """IDN (e.g. 中文域名) -> Punycode ASCII form for URLs.
    urllib does not IDNA-encode the URL itself (UnicodeEncodeError),
    so convert before building the https:// URL."""
    try:
        return host.encode("idna").decode("ascii")
    except Exception:
        return host


def geo_of(ip):
    if not ip:
        return "", "", ""
    try:
        with urllib.request.urlopen(
                f"http://ip-api.com/json/{ip}?fields=status,country,city,as,org",
                timeout=10) as r:
            d = json.loads(r.read())
        geo = f"{d.get('country', '')} {d.get('city', '')}".strip()
        asn = (d.get("as") or "").split(" ")[0]
        return geo, asn, d.get("org") or ""
    except Exception:
        return "", "", ""


def globalping(target):
    """Median ping + loss from Globalping probes located in CN."""
    try:
        body = json.dumps({"type": "ping", "target": target,
                           "locations": [{"country": "CN"}], "limit": 3,
                           "measurementOptions": {"packets": 4}}).encode()
        req = urllib.request.Request("https://api.globalping.io/v1/measurements",
                                     data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            mid = json.loads(r.read())["id"]
        for _ in range(12):
            time.sleep(3)
            with urllib.request.urlopen(
                    f"https://api.globalping.io/v1/measurements/{mid}",
                    timeout=20) as r:
                d = json.loads(r.read())
            if d.get("status") == "finished":
                avgs, losses = [], []
                for res in d.get("results", []):
                    st = (res.get("result") or {}).get("stats") or {}
                    if st.get("avg") is not None:
                        avgs.append(st["avg"])
                    if st.get("loss") is not None:
                        losses.append(st["loss"])
                if avgs:
                    return round(statistics.median(avgs)), round(statistics.median(losses))
                return None, 100
    except Exception:
        pass
    return None, None


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB)
    conn.execute("""CREATE TABLE IF NOT EXISTS probes(
        day TEXT, pid TEXT, ok INTEGER, tcp_ms INTEGER, http_ms INTEGER,
        http_status INTEGER, egress TEXT, ip TEXT,
        PRIMARY KEY(day, pid))""")
    cols = [r[1] for r in conn.execute("PRAGMA table_info(probes)")]
    for col, typ in (("loss", "INTEGER"), ("gp_ms", "INTEGER"),
                     ("gp_loss", "INTEGER"), ("geo", "TEXT"), ("asn", "TEXT"),
                     ("org", "TEXT"), ("evening_ms", "INTEGER"),
                     ("home_ms", "INTEGER"), ("home_loss", "INTEGER"),
                     ("home_evening_ms", "INTEGER")):
        if col not in cols:
            conn.execute(f"ALTER TABLE probes ADD COLUMN {col} {typ}")
    today = date.today().isoformat()
    evening = 20 <= (datetime.now(timezone.utc) + timedelta(hours=8)).hour <= 23
    home = home_latency_all([ascii_host((p.get("host") or "").strip())
                             for p in CATALOG if (p.get("host") or "").strip()])
    for p in CATALOG:
        host = (p.get("host") or "").strip()
        if not host:
            print(p["id"], "skip: no host (域名未核实)")
            continue
        ahost = ascii_host(host)
        tms, ip, loss = dc_latency(ahost)
        gp_ms, gp_loss = globalping(ahost)
        home_ms, home_loss = home.get(ahost, (None, None))
        geo, asn, org = geo_of(ip)
        status, hms, egress = http_check("https://" + ascii_host(host) + "/")
        ok = 1 if (status and status < 500) else 0
        if evening:
            conn.execute(
                "INSERT INTO probes(day,pid,ok,tcp_ms,http_ms,http_status,egress,ip,loss,gp_ms,gp_loss,geo,asn,org,evening_ms,home_evening_ms)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(day,pid) DO UPDATE SET evening_ms=excluded.evening_ms,"
                " home_evening_ms=excluded.home_evening_ms,"
                " asn=excluded.asn, org=excluded.org, geo=excluded.geo, ip=excluded.ip,"
                " tcp_ms=CASE WHEN excluded.tcp_ms IS NULL THEN NULL ELSE tcp_ms END",
                (today, p["id"], ok, tms, hms, status, egress, ip, loss,
                 gp_ms, gp_loss, geo, asn, org, tms, home_ms))
        else:
            conn.execute(
                "INSERT INTO probes(day,pid,ok,tcp_ms,http_ms,http_status,egress,ip,loss,gp_ms,gp_loss,geo,asn,org,home_ms,home_loss)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(day,pid) DO UPDATE SET ok=excluded.ok, tcp_ms=excluded.tcp_ms,"
                " http_ms=excluded.http_ms, http_status=excluded.http_status, egress=excluded.egress,"
                " ip=excluded.ip, loss=excluded.loss, gp_ms=excluded.gp_ms, gp_loss=excluded.gp_loss,"
                " geo=excluded.geo, asn=excluded.asn, org=excluded.org,"
                " home_ms=excluded.home_ms, home_loss=excluded.home_loss",
                (today, p["id"], ok, tms, hms, status, egress, ip, loss,
                 gp_ms, gp_loss, geo, asn, org, home_ms, home_loss))
        print(p["id"], ok, tms, gp_ms, geo, status, egress)
    conn.commit()
    conn.close()


if __name__ == "__main__":
    main()
