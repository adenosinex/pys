# logwatch overview collector (streaming version, 2026-12-11; signal fix 2026-12-12;
# web hourly series 2026-12-13: suspicious-path counts per CST hour from
# nginx access logs + caddy JSON access log, trailing 30d, backfilled from
# retained raw logs; series_start = earliest retained web log hour)
# Was: read whole /var/log/auth.log* + nginx logs into one string, splitlines(),
# kept every failed-login line as a tuple -> ~500MB anon RSS, OOM-killed
# repeatedly (2026-12-10 20:18, 2026-12-11 06:45/07:17/07:32/07:45 UTC).
# Now: stream line by line, aggregate with Counters only. Same payload shape.
# 2026-12-12: SSH key-only since 2026-12-01, sshd no longer emits
# "Failed password"; attack signal extended to Invalid user +
# closed/disconnected authenticating-user lines. "Connection closed by
# invalid user" is the teardown of the same connection as "Invalid user"
# (verified: 3116/3116 pids overlap on shoc) and is NOT counted again.
# Own/tailnet/private sources excluded. hourly_series is trailing 168h
# ending now, zero-filled; ssh.hourly is trailing-24h by hour-of-day;
# ssh.recent carries 24h/7d windows. failed_total/top_* stay cumulative.
import re, collections, glob, gzip, ipaddress, json, os, subprocess, sys, urllib.request
from datetime import datetime, timedelta, timezone
CST = timezone(timedelta(hours=8))
HOST = sys.argv[1]
URL = sys.argv[2]
TOKEN = open('/etc/logwatch/token').read().strip()
OWN = {'208.123.119.252', '192.227.187.220', '139.9.100.221'}
_global_cache = {}
def is_attacker(ip):
    if ip in OWN:
        return False
    v = _global_cache.get(ip)
    if v is None:
        try:
            v = ipaddress.ip_address(ip).is_global
        except Exception:
            v = False
        _global_cache[ip] = v
    return v

def iter_lines(p):
    try:
        f = gzip.open(p, 'rt', errors='replace') if p.endswith('.gz') else open(p, errors='replace')
    except Exception:
        return
    with f:
        yield from f

TS_RE = re.compile(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)?)')
ATTACK_RES = [
    re.compile(r'Failed password for (?:invalid user )?(\S+) from (\S+)'),
    re.compile(r'Invalid user (\S+) from (\S+)'),
    re.compile(r'(?:Connection closed by|Disconnected from) authenticating user (\S+) (\S+) port'),
]
ACC_RE = re.compile(r'Accepted (\S+) for (\S+) from (\S+)')

now = datetime.now(CST)
cut24 = now - timedelta(hours=24)
cut7d = now - timedelta(days=7)
fail_ips = collections.Counter()
fail_users = collections.Counter()
uniq_ips = set()
hourly24 = collections.Counter()
series = collections.Counter()
failed_total = 0
w24_total = 0
w24_ips = collections.Counter()
w24_users = collections.Counter()
w7_total = 0
w7_ips = collections.Counter()
w7_users = collections.Counter()
acc = collections.deque(maxlen=8)
for p in sorted(glob.glob('/var/log/auth.log*')):
    for line in iter_lines(p):
        m = TS_RE.match(line)
        if not m:
            continue
        try:
            t = datetime.fromisoformat(m.group(1).replace('Z', '+00:00')).astimezone(CST)
        except Exception:
            continue
        fm = None
        for r in ATTACK_RES:
            fm = r.search(line)
            if fm:
                break
        if fm:
            user, ip = fm.group(1), fm.group(2)
            if not is_attacker(ip):
                continue
            failed_total += 1
            fail_users[user] += 1
            fail_ips[ip] += 1
            uniq_ips.add(ip)
            series[t.strftime('%Y-%m-%dT%H')] += 1
            if t >= cut7d:
                w7_total += 1
                w7_ips[ip] += 1
                w7_users[user] += 1
                if t >= cut24:
                    w24_total += 1
                    w24_ips[ip] += 1
                    w24_users[user] += 1
                    hourly24[t.hour] += 1
            continue
        am = ACC_RE.search(line)
        if am:
            acc.append({'time': t.strftime('%m-%d %H:%M'), 'method': am.group(1), 'user': am.group(2), 'ip': am.group(3)})

# trailing 168 hours ending at the current hour, zero-filled
hourly_series = {}
base = now.replace(minute=0, second=0, microsecond=0)
for i in range(167, -1, -1):
    k = (base - timedelta(hours=i)).strftime('%Y-%m-%dT%H')
    hourly_series[k] = series.get(k, 0)

paths = collections.Counter()
status = collections.Counter()
total = 0
PATH_RE = re.compile(r'"\w+ ([^ ]+) [^"]*" (\d{3})')
SUS_RE = re.compile(r'(\.env|wp-|phpmyadmin|xmlrpc|\.git|admin|login|shell|config|\.php)', re.I)
NGINX_TS_RE = re.compile(r'\[(\d{2}/[A-Za-z]{3}/\d{4}:\d{2}:\d{2}:\d{2}) ([+-]\d{4})\]')
ISO_TS_RE = re.compile(r'\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[+-]\d{2}:\d{2}|Z)?)\]')
web_series = collections.Counter()
web_spans = []
_file_first = None
_file_last = None
web_first = None
web_cut = now - timedelta(days=31)
def web_hit(t, path, code):
    global total, web_first, _file_first, _file_last
    total += 1
    if code:
        status[str(code)] += 1
    if t is not None and (web_first is None or t < web_first):
        web_first = t
    if t is not None:
        if _file_first is None or t < _file_first:
            _file_first = t
        if _file_last is None or t > _file_last:
            _file_last = t
    if path and SUS_RE.search(path):
        paths[path[:80]] += 1
        if t is not None and t >= web_cut:
            web_series[t.strftime('%Y-%m-%dT%H')] += 1
for p in glob.glob('/var/log/nginx/*access*.log*'):
    for line in iter_lines(p):
        m = PATH_RE.search(line)
        if not m:
            total += 1
            continue
        t = None
        tm = NGINX_TS_RE.search(line)
        if tm:
            try:
                t = datetime.strptime(tm.group(1) + ' ' + tm.group(2), '%d/%b/%Y:%H:%M:%S %z').astimezone(CST)
            except Exception:
                t = None
        else:
            tm = ISO_TS_RE.search(line)
            if tm:
                try:
                    t = datetime.fromisoformat(tm.group(1).replace('Z', '+00:00')).astimezone(CST)
                except Exception:
                    t = None
        web_hit(t, m.group(1), m.group(2))
    if _file_first is not None:
        web_spans.append((_file_first, _file_last))
    _file_first = _file_last = None
for p in glob.glob('/var/log/caddy/access*.log*'):
    for line in iter_lines(p):
        try:
            ev = json.loads(line)
            t = datetime.fromtimestamp(float(ev['ts']), CST)
            uri = (ev.get('request') or {}).get('uri', '')
            web_hit(t, uri, ev.get('status'))
        except Exception:
            continue
    if _file_first is not None:
        web_spans.append((_file_first, _file_last))
    _file_first = _file_last = None
web_covered = set()
for _a, _b in web_spans:
    _cur = _a.replace(minute=0, second=0, microsecond=0)
    _end = _b.replace(minute=0, second=0, microsecond=0)
    while _cur <= _end:
        if _cur >= web_cut:
            web_covered.add(_cur.strftime('%Y-%m-%dT%H'))
        _cur += timedelta(hours=1)
# trailing 30d hourly; only hours with retained-log coverage are emitted
# (covered hour with no suspects = 0, uncovered hour = gap, not zero)
web_hourly_series = {}
if web_first is not None:
    start = max(web_first.replace(minute=0, second=0, microsecond=0), base - timedelta(hours=719))
    cur = start
    while cur <= base:
        k = cur.strftime('%Y-%m-%dT%H')
        if k in web_covered:
            web_hourly_series[k] = web_series.get(k, 0)
        cur += timedelta(hours=1)
web_series_start = min(web_hourly_series) if web_hourly_series else None
def web_wsum(hours):
    cut = (now - timedelta(hours=hours)).strftime('%Y-%m-%dT%H')
    return sum(v for k, v in web_series.items() if k > cut)

hp_users = collections.Counter()
hp_pass = collections.Counter()
hp_cmds = collections.Counter()
hp_ips = set()
hp_attempts = 0
try:
    for line in open('/srv/honeypot/log/cowrie.json', errors='replace'):
        try:
            ev = json.loads(line)
        except Exception:
            continue
        eid = ev.get('eventid', '')
        if eid in ('cowrie.login.failed', 'cowrie.login.success'):
            hp_attempts += 1
            if ev.get('username'):
                hp_users[str(ev['username'])[:40]] += 1
            if ev.get('password') is not None:
                hp_pass[str(ev['password'])[:60]] += 1
            if ev.get('src_ip'):
                hp_ips.add(ev['src_ip'])
        elif eid == 'cowrie.command.input':
            if ev.get('input'):
                hp_cmds[str(ev['input'])[:80]] += 1
except Exception:
    pass

payload = {
 'host': HOST,
 'generated_at': datetime.now(CST).strftime('%Y-%m-%d %H:%M'),
 'ssh': {
   'failed_total': failed_total, 'uniq_ip': len(uniq_ips),
   'top_ips': fail_ips.most_common(8),
   'top_users': fail_users.most_common(8),
   'hourly': [hourly24[h] for h in range(24)],
   'hourly_series': hourly_series,
   'recent': {
     '24h': {'attempts': w24_total, 'uniq_ip': len(w24_ips),
             'top_ips': w24_ips.most_common(8), 'top_users': w24_users.most_common(8)},
     '7d': {'attempts': w7_total, 'uniq_ip': len(w7_ips),
            'top_ips': w7_ips.most_common(8), 'top_users': w7_users.most_common(8)},
   },
   'accepted': list(acc)[::-1],
 },
 'web': {'total': total, 'status': status.most_common(5), 'top_paths': paths.most_common(8),
         'hourly_series': web_hourly_series, 'series_start': web_series_start,
         'recent': {'24h': web_wsum(24), '7d': web_wsum(168)}},
 'honeypot': {'attempts': hp_attempts, 'uniq_ip': len(hp_ips), 'top_usernames': hp_users.most_common(10), 'top_passwords': hp_pass.most_common(10), 'top_commands': hp_cmds.most_common(10)},
}
req = urllib.request.Request(URL, data=json.dumps(payload).encode(), headers={'Authorization': 'Bearer ' + TOKEN, 'Content-Type': 'application/json'})
print(urllib.request.urlopen(req, timeout=30).read().decode())
