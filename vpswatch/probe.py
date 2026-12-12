"""vpswatch producer: run by external timer, writes daily probe rows."""
import json
import os
import socket
import sqlite3
import statistics
import time
import html as htmlmod
import re
import urllib.request
from datetime import date, datetime, timedelta

from catalog import CATALOG

DATA_DIR = os.environ.get("DATA_DIR") or "/srv/apphub/data/projects/vpswatch"
DB = os.path.join(DATA_DIR, "vpswatch.db")
CRAWLMD = "http://127.0.0.1:19672/api/fetch"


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


def _crawl(url, mode, egress="hwd"):
    body = json.dumps({"url": url, "egress": egress, "mode": mode,
                       "format": "html"}).encode()
    req = urllib.request.Request(CRAWLMD, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def dc_latency(host, port=443, mode=""):
    """Datacenter latency from domestic (hwd) egress to the test target.
    mode="tcp" skips ICMP for targets whose ICMP replies are rate-limited
    (CloudCone/OVH proof hosts read ~2x the real RTT over ICMP)."""
    import ssl
    try:
        tok = open(os.path.join(DATA_DIR, "probe_token")).read().strip()
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        body = json.dumps({"host": host, "port": port, "tries": 4, "mode": mode}).encode()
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
    """Home-broadband latency via the user's ping service (sync API).

    One call for all targets (service caps at 50, single concurrent run:
    a 409 means a run is in flight, retry once). Ping first; targets with
    100% loss get one TCP-mode retry. Base URL (token-bearing) lives in
    DATA_DIR/home_probe.json, never in code.
    Returns {target: (avg_ms, loss_pct)}.
    """
    cfg_path = os.path.join(DATA_DIR, "home_probe.json")
    if not os.path.exists(cfg_path):
        return {}
    try:
        base_url = json.load(open(cfg_path))["base"].rstrip("/")
    except Exception:
        return {}

    def call(mode):
        body = json.dumps({"targets": targets, "mode": mode, "count": 4,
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
    for r in call("ping"):
        if r.get("avg_ms") is not None:
            out[r["target"]] = (round(r["avg_ms"]), round(r.get("loss_pct") or 0))
    failed = [x for x in targets if x not in out]
    if failed:
        targets_backup = targets
        targets = failed
        for r in call("tcp"):
            if r.get("avg_ms") is not None:
                out[r["target"]] = (round(r["avg_ms"]), round(r.get("loss_pct") or 0))
        targets = targets_backup
    return out


def geo_of(ip):
    if not ip:
        return "", "", ""
    try:
        with urllib.request.urlopen(
                f"http://ip-api.com/json/{ip}?fields=status,country,city,as,org", timeout=10) as r:
            d = json.loads(r.read())
        geo = f"{d.get('country','')} {d.get('city','')}".strip()
        asn = (d.get("as") or "").split(" ")[0]
        return geo, asn, d.get("org") or ""
    except Exception:
        return "", "", ""

def globalping(target):
    try:
        body = json.dumps({"type": "ping", "target": target,
                           "locations": [{"country": "CN"}], "limit": 3,
                           "measurementOptions": {"packets": 4}}).encode()
        req = urllib.request.Request("https://api.globalping.io/v1/measurements",
                                     data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            mid = json.loads(r.read())["id"]
        for _ in range(12):
            time.sleep(3)
            with urllib.request.urlopen(
                    f"https://api.globalping.io/v1/measurements/{mid}", timeout=20) as r:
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

def http_check(url):
    """Site check via crawlmd hwd egress; bot walls retry with render tier."""
    try:
        d = _crawl(url, "http")
        if d.get("status") in (403, 429):
            d2 = _crawl(url, "render", egress="shoc")
            if d2.get("status") and d2["status"] < 400:
                return d2.get("status"), d2.get("ms"), "render"
        return d.get("status"), d.get("ms"), "hwd"
    except Exception:
        pass
    try:
        t0 = time.time()
        req = urllib.request.Request(url, headers={"User-Agent": "vpswatch/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, round((time.time() - t0) * 1000), "direct"
    except Exception:
        return None, None, "direct"


HIST_SOURCES = {
    "digitalocean": ("statusgator", "https://statusgator.com/services/digitalocean/outage-history"),
    "hetzner": ("pulsapi", "https://www.pulsapi.com/services/hetzner/incidents"),
    "vultr": ("pulsapi", "https://www.pulsapi.com/services/vultr/incidents"),
    "racknerd": ("racknerd", "https://status.racknerd.com/"),
    "netcup": ("netcup", "https://www.netcup-status.de/"),
    "hostodo": ("instatus", "https://status.hostodo.com/history.rss"),
    "shockhosting": ("instatus", "https://status.shockhosting.com/history.rss"),
    "cloudcone": ("pulsapi", "https://www.pulsapi.com/services/cloudcone/incidents"),
    "ovh": ("pulsapi", "https://www.pulsapi.com/services/ovhcloud/incidents"),
    "hosthatch": ("uptimerobot", "https://status.hosthatch.com/api/getMonitorList/DW3OJFBArN"),
    "greencloud": ("uptimerobot", "https://status.green.cloud/api/getMonitorList/JPoXNIDYn"),
}
MONTHS = {m: i + 1 for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}


def _fetch_text(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return r.read().decode("utf-8", "ignore")


def _plain(txt):
    txt = re.sub(r"<script.*?</script>", " ", txt, flags=re.S)
    txt = re.sub(r"<[^>]+>", " ", txt)
    return htmlmod.unescape(re.sub(r"\s+", " ", txt))


def _parse_day(s):
    m = re.match(r"([A-Z][a-z]{2})[a-z]* (\d{1,2}), (\d{4})", s.strip())
    if not m:
        return None
    return date(int(m.group(3)), MONTHS[m.group(1)], int(m.group(2)))


def _span_days(start, end):
    out, d = [], start
    while d <= end and len(out) < 31:
        out.append(d)
        d += timedelta(days=1)
    return out


def _duration_hours(seg):
    best = None
    for m in re.finditer(r"(\d+)d\s*(\d+)h(?:\s*(\d+)m)?", seg):
        best = int(m.group(1)) * 24 + int(m.group(2)) + int(m.group(3) or 0) / 60
    if best is not None:
        return best
    for m in re.finditer(r"(\d+)h\s*(\d+)m", seg):
        best = int(m.group(1)) + int(m.group(2)) / 60
    if best is not None:
        return best
    for m in re.finditer(r"(\d+)\s*m\b", seg):
        best = int(m.group(1)) / 60
    return best if best is not None else 1.0


def _add_weight(days, start, hours, win_start, today, cap_days=7):
    remaining = max(hours, 0.0)
    d = start
    used = 0
    while remaining > 0 and used < cap_days:
        if win_start <= d <= today:
            w = min(remaining, 24.0) / 24.0
            days[d] = min(1.0, days.get(d, 0.0) + w)
        remaining -= 24.0
        d += timedelta(days=1)
        used += 1


def _relevant_event(text, pid=""):
    low = text.lower()
    title = low[:90]
    exclude = ("object storage", "kubernetes", "support portal", "billing",
               "container registry", "phishing", "cve-", "dns console",
               "api failure", "metrics", "managed databases", "spaces",
               "monitoring interruption", "incorrect instance status",
               "server operation is not affected", "existing workloads continued",
               "creation of new buckets", "console", "control panel",
               "api or control panel")
    if any(w in low for w in exclude):
        return False
    if any(w in title for w in ("urgent maintenance", "infrastructure maintenance",
                                "scheduled maintenance", "maintenance on", "maintenance of",
                                "maintenance work", "upgrades -", "storage infrastructure upgrades",
                                "limits", "replacement", "mirror", "robot", "denic",
                                "recursive dns", "dhcp", "rescue boot", "load balancers",
                                "dedicated servers", "hetzner.com", "cloud products")):
        return False
    include = ("partial outage", "outage", "fault", "network", "router",
               "vswitch", "power", "datacenter", "host node", "connectivity",
               "storage outage", "server operation", "droplet")
    if not any(w in low for w in include):
        return False
    if pid == "hetzner":
        if re.search(r"(fsn|nbg|hel|fra|frankfurt|helsinki)\d*|dc\d+", title) and not re.search(
                r"hillsboro|hil|cloud server", title):
            return False
    if pid == "ovh":
        other_dc = ("rbx", "gra", "sbg", "bhs", "vin", "sgp", "syd", "waw", "lon",
                    "fra", "bom", "roubaix", "gravelines", "strasbourg", "beauharnois",
                    "vint hill", "singapore", "sydney", "warsaw", "london", "frankfurt", "mumbai")
        if any(w in title for w in other_dc) and not any(w in title for w in ("hil", "hillsboro")):
            return False
    if pid == "vultr":
        other = ("singapore", "london", "tokyo", "sydney", "amsterdam", "frankfurt",
                 "paris", "seoul", "osaka", "mumbai", "delhi", "bangalore",
                 "johannesburg", "madrid", "manchester", "melbourne", "mexico",
                 "miami", "milan", "santiago", "seattle", "stockholm", "tel aviv",
                 "toronto", "warsaw", "atlanta", "chicago", "dallas", "new jersey")
        if any(w in title for w in other) and "los angeles" not in title:
            return False
    return True


def _hist_days_statusgator(url, win_start, today):
    days = {}
    events = []
    for page in range(1, 16):
        u = url if page == 1 else f"{url}?page={page}"
        try:
            txt = _plain(_fetch_text(u))
        except Exception:
            break
        found = re.findall(
            r"Detected by StatusGator: ([A-Z][a-z]{2} \d{1,2}, \d{4} \d{1,2}:\d{2} [AP]M).{0,80}?Outage ended: ([A-Z][a-z]{2} \d{1,2}, \d{4} \d{1,2}:\d{2} [AP]M)(.*?)(?=Detected by StatusGator:|$)",
            txt, flags=re.S)
        if not found:
            break
        oldest = None
        for ds, de, body in found:
            try:
                t0 = datetime.strptime(ds, "%b %d, %Y %I:%M %p")
                t1 = datetime.strptime(de, "%b %d, %Y %I:%M %p")
            except ValueError:
                continue
            start = t0.date()
            oldest = start if oldest is None or start < oldest else oldest
            if not _relevant_event(body):
                continue
            hours = max((t1 - t0).total_seconds() / 3600.0, 0.25)
            before = sum(days.values())
            _add_weight(days, start, hours, win_start, today)
            title = re.sub(r"\s+", " ", body).strip()[:140]
            events.append({"day": start.isoformat(), "title": title,
                           "hours": round(hours, 2), "weight": round(sum(days.values()) - before, 4)})
        if oldest and oldest < win_start:
            break
    return days, events


def _hist_days_pulsapi(url, win_start, today, pid=""):
    txt = _plain(_fetch_text(url))
    marks = list(re.finditer(r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{1,2}, 202[0-9]", txt))
    days = {}
    events = []
    for i, m in enumerate(marks):
        start = _parse_day(m.group(0))
        if not start or not (win_start <= start <= today):
            continue
        seg = txt[m.start():(marks[i + 1].start() if i + 1 < len(marks) else len(txt))]
        if not _relevant_event(seg[:600], pid):
            continue
        hours = _duration_hours(seg)
        low600 = seg[:600].lower()
        if "degraded" in low600 or "partially" in low600:
            hours = min(hours, 24.0)
        before = sum(days.values())
        _add_weight(days, start, hours, win_start, today)
        title = seg[len(m.group(0)):].strip()[:140]
        events.append({"day": start.isoformat(), "title": title,
                       "hours": round(hours, 2), "weight": round(sum(days.values()) - before, 4)})
    return days, events



def _hist_days_racknerd(url, win_start, today):
    days, events, seen = {}, [], set()
    months = {"January": 1, "February": 2, "March": 3, "April": 4, "May": 5, "June": 6,
              "July": 7, "August": 8, "September": 9, "October": 10, "November": 11, "December": 12}
    cursor = today
    while cursor >= win_start:
        txt = _plain(_fetch_text(f"{url}?start_date={cursor.isoformat()}"))
        heads = list(re.finditer(r"(\d{1,2})(?:st|nd|rd|th) (January|February|March|April|May|June|July|August|September|October|November|December) (202\d)", txt))
        for i, h in enumerate(heads):
            try:
                day = date(int(h.group(3)), months[h.group(2)], int(h.group(1)))
            except ValueError:
                continue
            if not (win_start <= day <= today):
                continue
            seg = txt[h.end():(heads[i + 1].start() if i + 1 < len(heads) else len(txt))]
            for m in re.finditer(r"Los Angeles Datacenter (OUTAGE|Outage|Partial Outage) - ([^W]{0,80}?)(?=We are aware|UPDATE:|Los Angeles Datacenter|San Jose Datacenter|New York Datacenter|Chicago Datacenter|Dallas Datacenter|Seattle Datacenter|Dublin Datacenter|Frankfurt Datacenter|Toronto Datacenter|Ashburn Datacenter|$)", seg):
                title = m.group(2).strip()
                key = (day.isoformat(), title)
                if key in seen or "shared" in title.lower() or "fiber" in title.lower():
                    continue
                seen.add(key)
                dc_wide = ("location" in title.lower() or "datacenter" in title.lower()
                           or "network" in title.lower())
                weight = 0.25 if dc_wide else 0.01
                events.append({"day": day.isoformat(), "title": f"Los Angeles OUTAGE - {title}",
                               "hours": 6.0, "weight": weight})
                days[day] = min(0.25 if not dc_wide else 1.0,
                                days.get(day, 0) + weight)
        cursor -= timedelta(days=7)
    return days, events


def _hist_days_netcup(url, win_start, today):
    txt = _plain(_fetch_text(url))
    days, events = {}, []
    for m in re.finditer(r"(\d{2})\.(\d{2})\.(202\d), Kategorie: ([^S]{0,120}?)Status", txt):
        try:
            day = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            continue
        if not (win_start <= day <= today):
            continue
        seg = txt[m.start():m.start() + 500]
        low = seg.lower()
        if any(w in low for w in ("wartung", "sicherheitslücken", "webhosting", "scp", "php")):
            continue
        if not any(w in low for w in ("server", "vps", "netzwerk", "ausfall", "störung", "stoerung")):
            continue
        hours = 6.0
        tm = re.search(r"(\d{1,2}):(\d{2})\s*[–-]\s*(\d{1,2}):(\d{2})", seg)
        if tm:
            hours = max(((int(tm.group(3)) * 60 + int(tm.group(4))) - (int(tm.group(1)) * 60 + int(tm.group(2)))) / 60.0, 0.25)
        before = sum(days.values())
        _add_weight(days, day, hours, win_start, today)
        events.append({"day": day.isoformat(), "title": seg[:140],
                       "hours": round(hours, 2), "weight": round(sum(days.values()) - before, 4)})
    return days, events


def _hist_days_instatus(url, win_start, today, pid):
    import gzip as _gzip
    _req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept-Encoding": "gzip"})
    _data = urllib.request.urlopen(_req, timeout=20).read()
    if _data[:2] == b"\x1f\x8b":
        _data = _gzip.decompress(_data)
    txt = _data.decode("utf-8", "ignore")
    days, events = {}, []
    region = ("LV01", "Las Vegas") if pid == "hostodo" else ("Los Angeles",)
    for it in re.findall(r"<item>(.*?)</item>", txt, re.S):
        tm = re.search(r"<title>(.*?)</title>", it, re.S)
        dm = re.search(r"<pubDate>(.*?)</pubDate>", it, re.S)
        if not tm or not dm:
            continue
        title = htmlmod.unescape(tm.group(1)).strip()
        try:
            day = datetime.strptime(dm.group(1).strip(), "%a, %d %b %Y %H:%M:%S %z").date()
        except ValueError:
            continue
        if not (win_start <= day <= today):
            continue
        body = htmlmod.unescape(it)
        if not any(r in body for r in region):
            continue
        typem = re.search(r"Type: ([^<\n]+)", body)
        typ = typem.group(1).strip() if typem else ""
        durm = re.search(r"Duration: ([^<\n]+)", body)
        hours = 1.0
        if durm:
            d = durm.group(1)
            hours = 0.0
            for n, u in re.findall(r"(\d+)\s*(day|hour|minute)", d):
                hours += int(n) * (24 if u == "day" else 1 if u == "hour" else 1 / 60)
            hours = max(hours, 0.25)
        if typ == "Maintenance":
            hours = min(hours, 0.5)
        before = sum(days.values())
        _add_weight(days, day, hours, win_start, today)
        events.append({"day": day.isoformat(), "title": f"{typ} {title}"[:140],
                       "hours": round(hours, 2), "weight": round(sum(days.values()) - before, 4)})
    return days, events


def _hist_days_uptimerobot(url, win_start, today, pid):
    import gzip as _gzip
    _req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept-Encoding": "gzip"})
    _data = urllib.request.urlopen(_req, timeout=20).read()
    if _data[:2] == b"\x1f\x8b":
        _data = _gzip.decompress(_data)
    payload = json.loads(_data.decode("utf-8", "ignore"))
    wanted = ("Los Angeles",) if pid == "hosthatch" else ("Los Angeles", "San Jose")
    days, events = {}, []
    for mon in payload.get("data", []):
        if not any(w in mon.get("name", "") for w in wanted):
            continue
        for r in mon.get("dailyRatios") or []:
            try:
                day = date.fromisoformat(r["date"])
                ratio = float(r["ratio"])
            except (KeyError, ValueError):
                continue
            if not (win_start <= day <= today):
                continue
            weight = round(max(0.0, (100.0 - ratio)) / 100.0, 4)
            days.setdefault(day, 0.0)
            if weight > 0:
                days[day] = min(1.0, days[day] + weight)
                events.append({"day": day.isoformat(),
                               "title": f"{mon.get('name', '')} 日在线率 {ratio}%",
                               "hours": round(weight * 24, 2), "weight": weight})
    return days, events

def update_hist(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS hist_days(
        pid TEXT, day TEXT, source TEXT, PRIMARY KEY(pid, day, source))""")
    hcols = [r[1] for r in conn.execute("PRAGMA table_info(hist_days)")]
    if "weight" not in hcols:
        conn.execute("ALTER TABLE hist_days ADD COLUMN weight REAL DEFAULT 1")
    conn.execute("""CREATE TABLE IF NOT EXISTS hist_meta(
        pid TEXT PRIMARY KEY, covered_from TEXT, covered_to TEXT,
        source TEXT, updated_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS hist_events(
        pid TEXT, day TEXT, title TEXT, hours REAL, weight REAL,
        source TEXT, url TEXT)""")
    today = date.today()
    win_start = today - timedelta(days=364)
    for pid, (kind, url) in HIST_SOURCES.items():
        try:
            if kind == "statusgator":
                days, events = _hist_days_statusgator(url, win_start, today)
            elif kind == "racknerd":
                days, events = _hist_days_racknerd(url, win_start, today)
            elif kind == "uptimerobot":
                days, events = _hist_days_uptimerobot(url, win_start, today, pid)
            elif kind == "instatus":
                days, events = _hist_days_instatus(url, win_start, today, pid)
            elif kind == "netcup":
                days, events = _hist_days_netcup(url, win_start, today)
            else:
                days, events = _hist_days_pulsapi(url, win_start, today, pid)
        except Exception as e:
            print("hist", pid, "failed", type(e).__name__)
            continue
        conn.execute("DELETE FROM hist_days WHERE pid=?", (pid,))
        conn.execute("DELETE FROM hist_events WHERE pid=?", (pid,))
        conn.executemany("INSERT INTO hist_events VALUES (?,?,?,?,?,?,?)",
                         [(pid, e["day"], e["title"], e["hours"], e["weight"], kind, url)
                          for e in events])
        conn.executemany("INSERT OR IGNORE INTO hist_days VALUES (?,?,?,?)",
                         [(pid, d.isoformat(), kind, round(w, 4)) for d, w in sorted(days.items())])
        conn.execute("INSERT OR REPLACE INTO hist_meta VALUES (?,?,?,?,?)",
                     (pid, (min(days).isoformat() if kind in ("netcup", "uptimerobot") and days else win_start.isoformat()), today.isoformat(), kind, today.isoformat()))
        print("hist", pid, round(sum(days.values()), 2))


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB)
    conn.execute("""CREATE TABLE IF NOT EXISTS probes(
        day TEXT, pid TEXT, ok INTEGER, tcp_ms INTEGER, http_ms INTEGER,
        http_status INTEGER, egress TEXT, ip TEXT,
        PRIMARY KEY(day, pid))""")
    cols = [r[1] for r in conn.execute("PRAGMA table_info(probes)")]
    if "loss" not in cols:
        conn.execute("ALTER TABLE probes ADD COLUMN loss INTEGER")
    for col, typ in (("gp_ms", "INTEGER"), ("gp_loss", "INTEGER"), ("geo", "TEXT"), ("asn", "TEXT"), ("org", "TEXT"), ("evening_ms", "INTEGER"), ("home_ms", "INTEGER"), ("home_loss", "INTEGER"), ("home_evening_ms", "INTEGER")):
        if col not in cols:
            conn.execute(f"ALTER TABLE probes ADD COLUMN {col} {typ}")
    today = date.today().isoformat()
    from datetime import datetime, timezone, timedelta as _td
    evening = 20 <= (datetime.now(timezone.utc) + _td(hours=8)).hour <= 23
    home = home_latency_all([p["test"] for p in CATALOG if p.get("test")])
    for p in CATALOG:
        if p.get("test"):
            tms, ip, loss = dc_latency(p["test"], p.get("test_port", 443), p.get("test_mode", ""))
            gp_ms, gp_loss = globalping(p["test"])
        else:
            tms, ip, loss, gp_ms, gp_loss = None, "", None, None, None
        geo, asn, org = geo_of(ip)
        status, hms, egress = http_check(p["buy"])
        ok = 1 if (status and status < 500) else 0
        home_ms, home_loss = home.get(p.get("test"), (None, None))
        if evening:
            conn.execute("INSERT INTO probes(day,pid,ok,tcp_ms,http_ms,http_status,egress,ip,loss,gp_ms,gp_loss,geo,asn,org,evening_ms,home_evening_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(day,pid) DO UPDATE SET evening_ms=excluded.evening_ms, home_evening_ms=excluded.home_evening_ms, asn=excluded.asn, org=excluded.org, geo=excluded.geo, ip=excluded.ip, tcp_ms=CASE WHEN excluded.tcp_ms IS NULL THEN NULL ELSE tcp_ms END",
                         (today, p["id"], ok, tms, hms, status, egress, ip, loss, gp_ms, gp_loss, geo, asn, org, tms, home_ms))
        else:
            conn.execute("INSERT INTO probes(day,pid,ok,tcp_ms,http_ms,http_status,egress,ip,loss,gp_ms,gp_loss,geo,asn,org,home_ms,home_loss) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(day,pid) DO UPDATE SET ok=excluded.ok, tcp_ms=excluded.tcp_ms, http_ms=excluded.http_ms, http_status=excluded.http_status, egress=excluded.egress, ip=excluded.ip, loss=excluded.loss, gp_ms=excluded.gp_ms, gp_loss=excluded.gp_loss, geo=excluded.geo, asn=excluded.asn, org=excluded.org, home_ms=excluded.home_ms, home_loss=excluded.home_loss",
                         (today, p["id"], ok, tms, hms, status, egress, ip, loss, gp_ms, gp_loss, geo, asn, org, home_ms, home_loss))
        print(p["id"], ok, tms, gp_ms, geo, status, egress)
    update_hist(conn)
    conn.commit()
    conn.close()


if __name__ == "__main__":
    main()
