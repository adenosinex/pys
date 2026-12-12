
import re, collections, glob, gzip, json, os, subprocess, sys, urllib.request
from datetime import datetime, timedelta, timezone
CST = timezone(timedelta(hours=8))
HOST = sys.argv[1]
URL = sys.argv[2]
TOKEN = open('/etc/logwatch/token').read().strip()
def read(p):
    try:
        return gzip.open(p,'rt',errors='replace').read() if p.endswith('.gz') else open(p,errors='replace').read()
    except Exception:
        return ''
logs = ''.join(read(p) for p in sorted(glob.glob('/var/log/auth.log*')))
fails=[]; acc=[]
for line in logs.splitlines():
    m = re.match(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)?)', line)
    if not m: continue
    try: t = datetime.fromisoformat(m.group(1).replace('Z','+00:00')).astimezone(CST)
    except Exception: continue
    fm = re.search(r'Failed password for (?:invalid user )?(\S+) from (\S+)', line)
    if fm: fails.append((t, fm.group(1), fm.group(2)))
    am = re.search(r'Accepted (\S+) for (\S+) from (\S+)', line)
    if am: acc.append({'time': t.strftime('%m-%d %H:%M'), 'method': am.group(1), 'user': am.group(2), 'ip': am.group(3)})
hourly = collections.Counter(t.hour for t,_,_ in fails)
series = collections.Counter(t.strftime('%Y-%m-%dT%H') for t,_,_ in fails)
paths=collections.Counter(); status=collections.Counter(); total=0
for p in glob.glob('/var/log/nginx/*access*.log*'):
    for line in read(p).splitlines():
        total += 1
        m = re.search(r'"\w+ ([^ ]+) [^"]*" (\d{3})', line)
        if m:
            status[m.group(2)] += 1
            if re.search(r'(\.env|wp-|phpmyadmin|xmlrpc|\.git|admin|login|shell|config|\.php)', m.group(1), re.I):
                paths[m.group(1)[:80]] += 1

hp_users=collections.Counter(); hp_pass=collections.Counter(); hp_cmds=collections.Counter(); hp_ips=set(); hp_attempts=0
try:
    for line in open('/srv/honeypot/log/cowrie.json', errors='replace'):
        try: ev=json.loads(line)
        except Exception: continue
        eid=ev.get('eventid','')
        if eid in ('cowrie.login.failed','cowrie.login.success'):
            hp_attempts+=1
            if ev.get('username'): hp_users[str(ev['username'])[:40]]+=1
            if ev.get('password') is not None: hp_pass[str(ev['password'])[:60]]+=1
            if ev.get('src_ip'): hp_ips.add(ev['src_ip'])
        elif eid=='cowrie.command.input':
            if ev.get('input'): hp_cmds[str(ev['input'])[:80]]+=1
except Exception:
    pass
payload = {
 'host': HOST,
 'generated_at': datetime.now(CST).strftime('%Y-%m-%d %H:%M'),
 'ssh': {
   'failed_total': len(fails), 'uniq_ip': len(set(i for _,_,i in fails)),
   'top_ips': collections.Counter(i for _,_,i in fails).most_common(8),
   'top_users': collections.Counter(u for _,u,_ in fails).most_common(8),
   'hourly': [hourly[h] for h in range(24)],
   'hourly_series': dict(sorted(series.items())[-168:]),
   'accepted': acc[-8:][::-1],
 },
 'web': {'total': total, 'status': status.most_common(5), 'top_paths': paths.most_common(8)},
 'honeypot': {'attempts': hp_attempts, 'uniq_ip': len(hp_ips), 'top_usernames': hp_users.most_common(10), 'top_passwords': hp_pass.most_common(10), 'top_commands': hp_cmds.most_common(10)},
}
req = urllib.request.Request(URL, data=json.dumps(payload).encode(), headers={'Authorization':'Bearer '+TOKEN,'Content-Type':'application/json'})
print(urllib.request.urlopen(req, timeout=30).read().decode())
