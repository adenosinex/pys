# blocklist sync (streaming version, 2026-12-11; signal fix 2026-12-12)
# Was: read(p) loaded whole auth.log* files into memory, then .splitlines()
# (same pattern as collect.py; seen at 146MB RSS on debi). Now streams.
# 2026-12-12: SSH key-only since 2026-12-01, "Failed password" no longer
# occurs; signal extended to Invalid user + closed/disconnected
# authenticating-user lines (same as collect.py; "Connection closed by
# invalid user" is the same connection's teardown, not counted again).
# nft drop rule now carries a counter so dropped packets are observable;
# a pre-existing counter-less rule is replaced in place by handle.
import collections, glob, gzip, ipaddress, json, re, subprocess, sys, urllib.request
from datetime import datetime, timedelta, timezone
HOST = sys.argv[1]; REPORT_URL = sys.argv[2]; LIST_URL = sys.argv[3]
TOKEN = open('/etc/logwatch/token').read().strip()
OWN = {'208.123.119.252','192.227.187.220','139.9.100.221'}
ATTACK_RES = [
    re.compile(r'Failed password for (?:invalid user )?\S+ from (\S+)'),
    re.compile(r'Invalid user \S+ from (\S+)'),
    re.compile(r'(?:Connection closed by|Disconnected from) authenticating user \S+ (\S+) port'),
]
def iter_lines(p):
    try:
        f = gzip.open(p,'rt',errors='replace') if p.endswith('.gz') else open(p,errors='replace')
    except Exception:
        return
    with f:
        yield from f
cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
counts = collections.Counter()
for p in sorted(glob.glob('/var/log/auth.log*')):
    for line in iter_lines(p):
        m = re.match(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)?)', line)
        if not m: continue
        fm = None
        for r in ATTACK_RES:
            fm = r.search(line)
            if fm: break
        if not fm: continue
        try: t = datetime.fromisoformat(m.group(1).replace('Z','+00:00'))
        except Exception: continue
        if t >= cutoff: counts[fm.group(1)] += 1
ips = []
for ip, n in counts.items():
    if n < 10 or ip in OWN: continue
    try:
        a = ipaddress.ip_address(ip)
    except Exception:
        continue
    if a.version == 4 and a.is_global:
        ips.append({'ip': ip, 'count': n, 'source': 'sshd'})
hp = collections.Counter()
try:
    for line in open('/srv/honeypot/log/cowrie.json', errors='replace'):
        try: ev = json.loads(line)
        except Exception: continue
        if ev.get('eventid') in ('cowrie.login.failed','cowrie.login.success') and ev.get('src_ip'):
            hp[ev['src_ip']] += 1
except Exception: pass
ips += [{'ip': ip, 'count': n, 'source': 'cowrie'} for ip, n in hp.items()]
req = urllib.request.Request(REPORT_URL, data=json.dumps({'host': HOST, 'ips': ips}).encode(), headers={'Authorization':'Bearer '+TOKEN,'Content-Type':'application/json'})
print('report', urllib.request.urlopen(req, timeout=30).read().decode())
req = urllib.request.Request(LIST_URL, headers={'Authorization':'Bearer '+TOKEN})
lst = urllib.request.urlopen(req, timeout=30).read().decode().split()
valid = []
for ip in lst:
    try:
        a = ipaddress.ip_address(ip)
        if a.version == 4 and a.is_global and ip not in OWN: valid.append(ip)
    except Exception: pass
def nft(args):
    return subprocess.run(['nft']+args, capture_output=True, text=True)
nft(['add','table','inet','filter'])
nft(['add','set','inet','filter','blocklist','{','type','ipv4_addr',';','flags','timeout',';','}'])
nft(['add','chain','inet','filter','input','{','type','filter','hook','input','priority','-10',';','policy','accept',';','}'])
rules = nft(['-a','list','chain','inet','filter','input']).stdout
bl_rules = [ln for ln in rules.splitlines() if '@blocklist' in ln]
if not bl_rules:
    nft(['add','rule','inet','filter','input','ip','saddr','@blocklist','counter','drop'])
elif not any('counter' in ln for ln in bl_rules):
    for ln in bl_rules:
        hm = re.search(r'# handle (\d+)', ln)
        if hm:
            nft(['delete','rule','inet','filter','input','handle',hm.group(1)])
    nft(['add','rule','inet','filter','input','ip','saddr','@blocklist','counter','drop'])
if valid:
    elems = ', '.join(f'{ip} timeout 7d' for ip in valid)
    r = nft(['add','element','inet','filter','blocklist','{',elems,'}'])
    print('nft add', r.returncode, r.stderr.strip()[:200])
print('blocklist size', len(valid))
