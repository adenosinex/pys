#!/usr/bin/env python3
"""Proxy traffic audit collector: sample established connections of proxy
processes (s-ui / sing-box / xray) via ss, aggregate into sqlite.
Lightweight: one ss snapshot per run, no packet capture."""
import base64, ipaddress, json, os, re, socket, sqlite3, subprocess, time, urllib.request

HOST = os.environ.get('PROXY_HOST', 'shoc')
DB = os.environ.get('PROXY_DB',
                    '/srv/apphub/data/projects/logwatch/proxy_audit.db')
PUSH_URL = os.environ.get('PROXY_PUSH_URL', '')
PROCS = ('s-ui', 'sing-box', 'xray', 'x-ui')
NOW = int(time.time())

def run(args):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return ''

def parse_addr(s):
    # 1.2.3.4:443 / [::1]:443 / *:443 / 127.0.0.53%lo:53
    s = s.strip()
    if s.startswith('['):
        m = re.match(r'\[(.+)\]:(\d+)$', s)
        return (m.group(1), int(m.group(2))) if m else (s, 0)
    if ':' in s:
        a, p = s.rsplit(':', 1)
        return a.split('%')[0], int(p) if p.isdigit() else 0
    return s, 0

def listen_ports():
    # TCP listeners only, bound to a non-loopback address.
    # Two traps killed the old version (it also read `ss -ulnp`):
    #  - outbound UDP dial sockets are UNCONN, 0.0.0.0:<ephemeral>,
    #    peer 0.0.0.0:* -- they pass the wildcard-peer filter, so every
    #    ephemeral UDP port looked like a listener;
    #  - s-ui/sing-box open internal 127.0.0.1:<ephemeral> TCP LISTEN
    #    sockets, and port-only matching then mislabels a public-IP flow
    #    that happens to share the port number (TCP/UDP port namespaces
    #    are separate, so a TCP flow and a UDP socket can share a number).
    # UDP has no LISTEN state and this collector has zero UDP 'in' rows,
    # so dropping the UDP arm loses nothing. A flow is 'in' only when its
    # local port is a real, non-loopback TCP listener of the same process.
    ports = {}
    for line in run(['ss', '-tlnp']).splitlines()[1:]:
        m = re.search(r'users:\(\("([^"]+)"', line)
        if not m or not any(m.group(1).startswith(x) for x in PROCS):
            continue
        parts = line.split()
        if len(parts) < 5:
            continue
        peer, _pp = parse_addr(parts[4])
        if peer not in ('0.0.0.0', '[::]', '::', '*'):
            continue
        la, port = parse_addr(parts[3])
        if la in ('127.0.0.1', '::1') or la.startswith('127.'):
            continue
        ports.setdefault(m.group(1), set()).add(port)
    return ports

def flows(proto, listen):
    out = []
    args = ['ss', '-tinp', 'state', 'established'] if proto == 'tcp' else ['ss', '-unp', 'state', 'established']
    lines = run(args).splitlines()
    cur = None
    for line in lines[1:]:
        if line and not line[0].isspace():
            if cur:
                out.append(cur)
            cur = None
            m = re.search(r'users:\(\("([^"]+)"', line)
            if not m or not any(m.group(1).startswith(p) for p in PROCS):
                continue
            parts = line.split()
            if len(parts) < 5:
                continue
            la, lp = parse_addr(parts[2])
            pa, pp = parse_addr(parts[3])
            if la.lower().startswith('::ffff:'):
                la = la[7:]
            if pa.lower().startswith('::ffff:'):
                pa = pa[7:]
            if pa in ('127.0.0.1', '::1') or pa.startswith('127.'):
                continue
            direction = 'in' if lp in listen.get(m.group(1), set()) else 'out'
            cur = [proto, m.group(1), direction, la, lp, pa, pp, 0, 0, 0.0, 0, 0]
        elif cur is not None:
            ms = re.search(r'bytes_sent:(\d+)', line)
            mr = re.search(r'bytes_received:(\d+)', line)
            if ms:
                cur[7] = int(ms.group(1))
            if mr:
                cur[8] = int(mr.group(1))
            mrt = re.search(r'\brtt:([0-9.]+)/', line)
            if mrt:
                cur[9] = float(mrt.group(1))
            mrx = re.search(r'\bretrans:(\d+)/(\d+)', line)
            if mrx:
                cur[10] = int(mrx.group(2))
            mbr = re.search(r'bytes_retrans:(\d+)', line)
            if mbr:
                cur[11] = int(mbr.group(1))
    if cur:
        out.append(cur)
    return out

def enrich_ipinfo(c):
    """Geo/ISP/ASN for client + destination IPs via ip-api batch (shoc egress).
    Cached in proxy_ipinfo; at most one batch of 100 per run."""
    c.execute("""CREATE TABLE IF NOT EXISTS proxy_ipinfo(
        ip TEXT PRIMARY KEY, country TEXT, region TEXT, city TEXT,
        isp TEXT, org TEXT, asn TEXT, status TEXT, ts INTEGER)""")
    known = {r[0] for r in c.execute('SELECT ip FROM proxy_ipinfo')}
    todo = []
    # clients first, then destinations by traffic volume
    for q in ("SELECT peer_addr, SUM(bytes_sent)+SUM(bytes_recv) b FROM proxy_flows "
              "WHERE dir='in' GROUP BY peer_addr ORDER BY b DESC",
              "SELECT peer_addr, SUM(bytes_sent)+SUM(bytes_recv) b FROM proxy_flows "
              "WHERE dir='out' GROUP BY peer_addr ORDER BY b DESC"):
        for ip, _b in c.execute(q):
            if ip not in known and ip not in todo:
                todo.append(ip)
    todo = todo[:100]
    if not todo:
        return 0
    body = json.dumps([{'query': ip} for ip in todo]).encode()
    req = urllib.request.Request(
        'http://ip-api.com/batch?fields=status,country,regionName,city,isp,org,as,query&lang=zh-CN',
        data=body, headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
    except Exception:
        return 0
    n = 0
    # batch returns in request order; store under requested form
    # (IPv6 query echo may be normalized differently)
    for ip, item in zip(todo, data):
        c.execute('INSERT OR REPLACE INTO proxy_ipinfo VALUES(?,?,?,?,?,?,?,?,?)',
                  (ip, item.get('country', ''), item.get('regionName', ''),
                   item.get('city', ''), item.get('isp', ''), item.get('org', ''),
                   item.get('as', ''), item.get('status', ''), NOW))
        n += 1
    return n


SUI_DB = '/var/lib/sk-debirock-panel/db/s-ui.db'

def sync_sui_inbound_stats(c):
    """Exact per-inbound-tag traffic from s-ui stats (5-min buckets,
    direction 0=down, 1=up; verified against clients up/down totals).
    Covers UDP protocols (Hysteria2/TUIC) that ss byte counters miss.
    Read-only; silently skipped if s-ui db unavailable."""
    c.execute("""CREATE TABLE IF NOT EXISTS proxy_inbound_stats(
        window_hours INTEGER, tag TEXT, direction INTEGER,
        traffic INTEGER, ts INTEGER, host TEXT DEFAULT 'shoc',
        PRIMARY KEY(window_hours, tag, direction, host))""")
    scols = [r[1] for r in c.execute('PRAGMA table_info(proxy_inbound_stats)')]
    if 'host' not in scols:
        c.execute("ALTER TABLE proxy_inbound_stats ADD COLUMN host TEXT DEFAULT 'shoc'")
    pk = [r[1] for r in c.execute('PRAGMA table_info(proxy_inbound_stats)') if r[5]]
    if 'host' not in pk:
        c.execute('''CREATE TABLE proxy_inbound_stats_new(
            window_hours INTEGER, tag TEXT, direction INTEGER,
            traffic INTEGER, ts INTEGER, host TEXT DEFAULT 'shoc',
            PRIMARY KEY(window_hours, tag, direction, host))''')
        c.execute('INSERT OR REPLACE INTO proxy_inbound_stats_new '
                  'SELECT window_hours,tag,direction,traffic,ts,host '
                  'FROM proxy_inbound_stats')
        c.execute('DROP TABLE proxy_inbound_stats')
        c.execute('ALTER TABLE proxy_inbound_stats_new RENAME TO proxy_inbound_stats')
    try:
        s = sqlite3.connect('file:%s?mode=ro' % SUI_DB, uri=True, timeout=5)
        rows = []
        for wh in (24, 168):
            for tag, direction, traffic in s.execute(
                    "SELECT tag,direction,SUM(traffic) FROM stats "
                    "WHERE resource='inbound' AND date_time>=? "
                    "GROUP BY tag,direction", (NOW - wh * 3600,)):
                rows.append((wh, tag, direction, traffic or 0, NOW, HOST))
        s.close()
    except Exception:
        return
    c.execute('DELETE FROM proxy_inbound_stats WHERE host=?', (HOST,))
    c.executemany('INSERT INTO proxy_inbound_stats VALUES(?,?,?,?,?,?)', rows)

def rollup_and_retain(c):
    """Retention (weak box): raw flows 14d -> daily aggregate 180d.
    Bytes are cumulative per connection, attributed to last_seen day.
    PTR/ipinfo caches pruned when IP unseen in raw+daily for 90d."""
    c.execute("""CREATE TABLE IF NOT EXISTS proxy_daily(
        day TEXT, dir TEXT, proto TEXT, proc TEXT, peer_addr TEXT,
        peer_port INTEGER, flows INTEGER, bytes_sent INTEGER,
        bytes_recv INTEGER, first_seen INTEGER, last_seen INTEGER,
        PRIMARY KEY(day,dir,proto,proc,peer_addr,peer_port))""")
    cutoff = NOW - 14 * 86400
    c.execute("""INSERT INTO proxy_daily
        SELECT date(last_seen,'unixepoch'),dir,proto,proc,peer_addr,peer_port,
               COUNT(*),SUM(bytes_sent),SUM(bytes_recv),
               MIN(first_seen),MAX(last_seen)
        FROM proxy_flows WHERE last_seen < ?
        GROUP BY 1,2,3,4,5,6
        ON CONFLICT(day,dir,proto,proc,peer_addr,peer_port) DO UPDATE SET
          flows=flows+excluded.flows,
          bytes_sent=bytes_sent+excluded.bytes_sent,
          bytes_recv=bytes_recv+excluded.bytes_recv,
          first_seen=MIN(first_seen,excluded.first_seen),
          last_seen=MAX(last_seen,excluded.last_seen)""", (cutoff,))
    c.execute('DELETE FROM proxy_flows WHERE last_seen < ?', (cutoff,))
    c.execute("DELETE FROM proxy_daily WHERE day < date(?,'unixepoch')",
              (NOW - 180 * 86400,))
    c.execute("""DELETE FROM proxy_ptr WHERE ts < ? AND ip NOT IN
        (SELECT peer_addr FROM proxy_flows)
        AND ip NOT IN (SELECT peer_addr FROM proxy_daily)""",
              (NOW - 90 * 86400,))
    try:
        c.execute("""DELETE FROM proxy_ipinfo WHERE ts < ? AND ip NOT IN
            (SELECT peer_addr FROM proxy_flows)
            AND ip NOT IN (SELECT peer_addr FROM proxy_daily)""",
                  (NOW - 90 * 86400,))
    except Exception:
        pass

def client_class(ip):
    ip = (ip or '').strip()
    if ip.lower().startswith('::ffff:'):
        ip = ip[7:]
    try:
        a = ipaddress.ip_address(ip)
        if a.version == 6:
            return str(ipaddress.ip_network(ip + '/64', strict=False))
    except Exception:
        pass
    return ip

def sync_sni(c):
    """SNI host from sing-box clash_api (sniff route action). Retention 14d.
    Also per-connection observation (host/upload/download/start) for
    domain-level gateway analytics; raw conn obs retained 7d."""
    c.execute("""CREATE TABLE IF NOT EXISTS proxy_sni(
        ip TEXT, host_name TEXT, box TEXT, first_seen INTEGER,
        last_seen INTEGER, hits INTEGER DEFAULT 1,
        PRIMARY KEY(ip,host_name,box))""")
    c.execute("""CREATE TABLE IF NOT EXISTS proxy_conn_obs(
        conn_id TEXT, box TEXT, host TEXT, dest_ip TEXT, src_class TEXT,
        upload INTEGER, download INTEGER, start_ts INTEGER, last_seen INTEGER,
        PRIMARY KEY(conn_id,box))""")
    for port in (19090, 19091):
        try:
            with urllib.request.urlopen(
                    'http://127.0.0.1:%d/connections' % port, timeout=3) as r:
                data = json.loads(r.read().decode())
        except Exception:
            continue
        for cn in data.get('connections') or []:
            m = cn.get('metadata') or {}
            host_name = (m.get('host') or '').strip().rstrip('.').lower()
            ip = (m.get('destinationIP') or '').strip()
            if ip.lower().startswith('::ffff:'):
                ip = ip[7:]
            if not host_name or not ip or host_name == ip:
                continue
            try:
                socket.inet_pton(socket.AF_INET, host_name); continue
            except Exception:
                pass
            cur = c.execute(
                "UPDATE proxy_sni SET last_seen=?,hits=hits+1 "
                "WHERE ip=? AND host_name=? AND box=?", (NOW, ip, host_name, HOST))
            if cur.rowcount == 0:
                c.execute('INSERT INTO proxy_sni VALUES(?,?,?,?,?,1)',
                          (ip, host_name, HOST, NOW, NOW))
            cid = str(cn.get('id') or '')[:64]
            if cid:
                start_ts = NOW
                st = str(cn.get('start') or '')
                try:
                    import datetime
                    start_ts = int(datetime.datetime.fromisoformat(
                        st.replace('Z', '+00:00')).timestamp())
                except Exception:
                    pass
                c.execute(
                    "INSERT INTO proxy_conn_obs VALUES(?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(conn_id,box) DO UPDATE SET "
                    "upload=MAX(upload,excluded.upload),"
                    "download=MAX(download,excluded.download),"
                    "last_seen=excluded.last_seen",
                    (cid, HOST, host_name, ip,
                     client_class(m.get('sourceIP') or ''),
                     int(cn.get('upload') or 0), int(cn.get('download') or 0),
                     start_ts, NOW))
    c.execute('DELETE FROM proxy_sni WHERE last_seen<?', (NOW-14*86400,))
    c.execute('DELETE FROM proxy_conn_obs WHERE last_seen<?', (NOW-7*86400,))


DNS_QUERYLOG = os.environ.get('DNS_QUERYLOG',
                              '/opt/dohrelay/data/data/querylog.json')

def _dns_answers(raw):
    """Extract A/AAAA addresses from a DNS wire-format response."""
    out = []
    try:
        if len(raw) < 12:
            return out
        qd, an = int.from_bytes(raw[4:6], 'big'), int.from_bytes(raw[6:8], 'big')
        pos = 12
        def skip_name(pos):
            while pos < len(raw):
                ln = raw[pos]
                if ln == 0:
                    return pos + 1
                if ln & 0xC0 == 0xC0:
                    return pos + 2
                pos += 1 + ln
            return pos
        for _ in range(qd):
            pos = skip_name(pos) + 4
        for _ in range(an):
            pos = skip_name(pos)
            if pos + 10 > len(raw):
                break
            rtype = int.from_bytes(raw[pos:pos+2], 'big')
            rdlen = int.from_bytes(raw[pos+8:pos+10], 'big')
            rdata = raw[pos+10:pos+10+rdlen]
            if rtype == 1 and rdlen == 4:
                out.append(socket.inet_ntoa(rdata))
            elif rtype == 28 and rdlen == 16:
                out.append(socket.inet_ntop(socket.AF_INET6, rdata))
            pos += 10 + rdlen
    except Exception:
        pass
    return out

def sync_dns(c):
    """AdGuardHome querylog -> hourly aggregate only (no raw retention).
    Incremental by byte offset; first run tails at most 16MB to bound
    weak-box cost. Answer IPs kept 7d as ECH/SNI-missing fallback."""
    if HOST != 'shoc' or not os.path.exists(DNS_QUERYLOG):
        return 0
    c.execute("""CREATE TABLE IF NOT EXISTS proxy_dns_hourly(
        hour INTEGER, qname TEXT, client_class TEXT, queries INTEGER,
        elapsed_us_sum INTEGER, cached INTEGER,
        PRIMARY KEY(hour,qname,client_class))""")
    c.execute("""CREATE TABLE IF NOT EXISTS proxy_dns_answers(
        ip TEXT, domain TEXT, last_seen INTEGER, PRIMARY KEY(ip,domain))""")
    c.execute("""CREATE TABLE IF NOT EXISTS proxy_dns_state(
        k TEXT PRIMARY KEY, v TEXT)""")
    st = dict(c.execute('SELECT k,v FROM proxy_dns_state'))
    try:
        size = os.path.getsize(DNS_QUERYLOG)
        ino = str(os.stat(DNS_QUERYLOG).st_ino)
    except Exception:
        return 0
    offset = int(st.get('offset') or 0)
    if st.get('ino') != ino or offset > size:
        offset = max(0, size - 16 * 1024 * 1024)
    if offset == 0 and size > 16 * 1024 * 1024:
        offset = size - 16 * 1024 * 1024
    if offset >= size:
        return 0
    import datetime
    n = 0
    with open(DNS_QUERYLOG, 'rb') as fh:
        fh.seek(offset)
        data = fh.read(min(size - offset, 32 * 1024 * 1024))
    # only consume complete lines
    cut = data.rfind(b'\n')
    if cut < 0:
        return 0
    data = data[:cut + 1]
    for line in data.splitlines():
        try:
            r = json.loads(line)
            qname = str(r.get('QH') or '').strip().rstrip('.').lower()
            if not qname or '.' not in qname:
                continue
            ts = int(datetime.datetime.fromisoformat(
                str(r.get('T') or '').replace('Z', '+00:00')).timestamp())
        except Exception:
            continue
        hour = ts - ts % 3600
        cc = client_class(str(r.get('IP') or ''))
        c.execute(
            "INSERT INTO proxy_dns_hourly VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(hour,qname,client_class) DO UPDATE SET "
            "queries=queries+1, elapsed_us_sum=elapsed_us_sum+excluded.elapsed_us_sum, "
            "cached=cached+excluded.cached",
            (hour, qname, cc, 1, int(r.get('Elapsed') or 0),
             1 if r.get('Cached') else 0))
        ans = r.get('Answer') or ''
        if ans:
            try:
                for ip in _dns_answers(base64.b64decode(ans)):
                    c.execute(
                        "INSERT INTO proxy_dns_answers VALUES(?,?,?) "
                        "ON CONFLICT(ip,domain) DO UPDATE SET "
                        "last_seen=MAX(last_seen,excluded.last_seen)",
                        (ip, qname, ts))
            except Exception:
                pass
        n += 1
    c.execute("INSERT OR REPLACE INTO proxy_dns_state VALUES('offset',?)",
              (str(offset + len(data)),))
    c.execute("INSERT OR REPLACE INTO proxy_dns_state VALUES('ino',?)", (ino,))
    c.execute('DELETE FROM proxy_dns_hourly WHERE hour<?', (NOW - 180*86400,))
    c.execute('DELETE FROM proxy_dns_answers WHERE last_seen<?', (NOW - 7*86400,))
    return n

def sync_quality(c, rows):
    """Per-minute TCP quality from ss -tin (RTT/retrans). No packet
    capture; connection-failure rate is not observable from established
    sockets and is not fabricated."""
    c.execute("""CREATE TABLE IF NOT EXISTS proxy_quality(
        minute INTEGER, box TEXT, tcp_conns INTEGER, rtt_n INTEGER,
        rtt_sum_ms REAL, rtt_max_ms REAL, retrans INTEGER,
        bytes_retrans INTEGER, PRIMARY KEY(minute,box))""")
    tcp = [r for r in rows if r[0] == 'tcp' and r[2] == 'out']
    rtts = [r[9] for r in tcp if len(r) > 9 and r[9]]
    c.execute("INSERT OR REPLACE INTO proxy_quality VALUES(?,?,?,?,?,?,?,?)",
              (NOW - NOW % 60, HOST, len(tcp), len(rtts), sum(rtts),
               max(rtts) if rtts else 0,
               sum(r[10] for r in tcp if len(r) > 10),
               sum(r[11] for r in tcp if len(r) > 11)))
    c.execute('DELETE FROM proxy_quality WHERE minute<?', (NOW - 30*86400,))

def check_alerts(c):
    """Security alerts (shoc only): non-resident client ASN/org, night
    high-concurrency+volume. Idempotent via proxy_alerts primary key;
    sends via local alert-relay using the established subs mail config
    (token read from its credentials file, never logged)."""
    if HOST != 'shoc':
        return
    c.execute("""CREATE TABLE IF NOT EXISTS proxy_alerts(
        id TEXT PRIMARY KEY, kind TEXT, ts INTEGER, detail TEXT,
        sent INTEGER DEFAULT 0)""")
    cfg = {}
    try:
        cfg = json.load(open('/srv/apphub/code/python/logwatch/'
                             'domain_categories.json', encoding='utf-8')
                        ).get('alerts', {})
    except Exception:
        pass
    min_bytes = int(cfg.get('new_client_min_bytes', 1048576))
    min_flows = int(cfg.get('new_client_min_flows', 20))
    resident_days = int(cfg.get('resident_min_days', 2))
    # client classes by CST day
    days = {}
    recent = {}
    for ip, first, last, bs, br, lport in c.execute(
            "SELECT peer_addr,first_seen,last_seen,bytes_sent,bytes_recv,"
            "local_port FROM proxy_flows WHERE dir='in' AND last_seen>=?",
            (NOW - 7*86400,)):
        cc = client_class(ip)
        day = time.strftime('%Y-%m-%d', time.gmtime(last + 8*3600))
        days.setdefault(cc, set()).add(day)
        if last >= NOW - 86400:
            e = recent.setdefault(cc, {'flows': 0, 'bytes': 0, 'max': 0,
                                       'ip': ip})
            e['flows'] += 1
            e['bytes'] += (bs or 0) + (br or 0)
            e['max'] = max(e['max'], (bs or 0) + (br or 0))
    resident_asn = set()
    info = {}
    try:
        for ip, asn, org, loc in c.execute(
                "SELECT ip,asn,org,country||' '||region||' '||city "
                "FROM proxy_ipinfo WHERE status='success'"):
            info[client_class(ip)] = (asn or '', org or '', loc or '')
            info[ip] = (asn or '', org or '', loc or '')
    except Exception:
        pass
    for cc, ds in days.items():
        if len(ds) >= resident_days:
            a = info.get(cc, ('', '', ''))[0]
            if a:
                resident_asn.add(a)
    alerts = []
    for cc, e in recent.items():
        if len(days.get(cc, ())) >= resident_days:
            continue
        if e['max'] < 10 * 1024:  # scanner/noise
            continue
        if e['bytes'] < min_bytes and e['flows'] < min_flows:
            continue
        if e['flows'] < 2:
            # single-flow 'clients' are sampling artefacts (one mislabelled
            # flow once fired a 4.6 MB new-client alert); a real new client
            # shows at least 2 flows in 24h
            continue
        asn, org, loc = info.get(cc) or info.get(e['ip'], ('', '', ''))
        if asn and asn in resident_asn:
            continue
        day = time.strftime('%Y-%m-%d', time.gmtime(NOW + 8*3600))
        alerts.append(('new-client:%s:%s' % (cc, day), 'new_client',
                       '非常驻客户端出现：%s（%s %s），24h %d 连接 / %d 字节'
                       % (cc, loc, org or asn, e['flows'], e['bytes'])))
    # night high concurrency + volume, per CST hour
    nh0 = int(cfg.get('night_start_hour_cst', 1))
    nh1 = int(cfg.get('night_end_hour_cst', 5))
    for hour_ts, flows_n, byt in c.execute(
            "SELECT first_seen - first_seen % 3600, COUNT(*), "
            "SUM(bytes_sent+bytes_recv) FROM proxy_flows WHERE dir='in' "
            "AND first_seen>=? GROUP BY 1", (NOW - 86400,)):
        hod = int(time.strftime('%H', time.gmtime(hour_ts + 8*3600)))
        if nh0 <= hod < nh1 and flows_n >= int(cfg.get('night_min_flows_per_hour', 50)) \
                and (byt or 0) >= int(cfg.get('night_min_bytes_per_hour', 104857600)):
            alerts.append(('night:%d' % hour_ts, 'night_burst',
                           '凌晨时段高并发大流量：%s CST，%d 连接 / %d 字节'
                           % (time.strftime('%Y-%m-%d %H:00',
                                            time.gmtime(hour_ts + 8*3600)),
                              flows_n, byt or 0)))
    fresh = []
    for aid, kind, detail in alerts:
        cur = c.execute('INSERT OR IGNORE INTO proxy_alerts VALUES(?,?,?,?,0)',
                        (aid, kind, NOW, detail))
        if cur.rowcount:
            fresh.append(detail)
    c.execute('DELETE FROM proxy_alerts WHERE ts<?', (NOW - 90*86400,))
    if not fresh:
        return
    c.commit()
    # send via alert-relay (established subs mail config)
    try:
        creds = json.load(open('/srv/apphub/data/projects/subs/'
                               'credentials.json', encoding='utf-8'))
        token = creds.get('mailapi_token') or ''
        to = 'wq66@zin7.de'
        try:
            sdb = sqlite3.connect(
                'file:/srv/apphub/data/projects/subs/subs.db?mode=ro',
                uri=True)
            row = sdb.execute("SELECT value FROM settings WHERE "
                              "key='notify_email'").fetchone()
            if row and row[0]:
                to = row[0]
            sdb.close()
        except Exception:
            pass
        if not token:
            return
        payload = json.dumps({
            'to': to, 'from': 'noreply@zin7.de',
            'subject': '[代理网关告警] ' + fresh[0][:60],
            'text': '\n'.join(fresh)}).encode()
        req = urllib.request.Request(
            'http://127.0.0.1:18500/send', data=payload,
            headers={'Content-Type': 'application/json',
                     'Authorization': 'Bearer ' + token})
        with urllib.request.urlopen(req, timeout=15) as resp:
            ok = resp.status < 300
    except Exception:
        ok = False
    if ok:
        for aid, kind, detail in alerts:
            c.execute('UPDATE proxy_alerts SET sent=1 WHERE id=?', (aid,))


def push_to_shoc(c):
    wm_file = DB + '.push_watermark'
    try:
        wm = int(open(wm_file).read().strip())
    except Exception:
        wm = NOW - 86400
    rows = c.execute(
        "SELECT proto,proc,dir,local_addr,local_port,peer_addr,peer_port,"
        "first_seen,last_seen,bytes_sent,bytes_recv FROM proxy_flows "
        "WHERE host=? AND last_seen>? ORDER BY last_seen LIMIT 4000",
        (HOST, wm)).fetchall()
    stats = c.execute(
        "SELECT window_hours,tag,direction,traffic FROM proxy_inbound_stats "
        "WHERE host=?", (HOST,)).fetchall()
    if not rows and not stats:
        return
    token = ''
    try:
        token = open('/etc/logwatch/token').read().strip()
    except Exception:
        pass
    try:
        sni_rows = c.execute(
            "SELECT ip,host_name,first_seen,last_seen,hits FROM proxy_sni "
            "WHERE box=? AND last_seen>? ORDER BY last_seen LIMIT 4000",
            (HOST, NOW-14*86400)).fetchall()
    except Exception:
        sni_rows = []
    try:
        conn_rows = c.execute(
            "SELECT conn_id,host,dest_ip,src_class,upload,download,"
            "start_ts,last_seen FROM proxy_conn_obs WHERE box=? "
            "AND last_seen>? ORDER BY last_seen LIMIT 4000",
            (HOST, NOW-7*86400)).fetchall()
    except Exception:
        conn_rows = []
    try:
        quality_rows = c.execute(
            "SELECT minute,tcp_conns,rtt_n,rtt_sum_ms,rtt_max_ms,retrans,"
            "bytes_retrans FROM proxy_quality WHERE box=? AND minute>? "
            "ORDER BY minute LIMIT 2000", (HOST, NOW-86400)).fetchall()
    except Exception:
        quality_rows = []
    body = json.dumps({'host': HOST, 'proxy_flows': rows,
                       'inbound_stats': stats, 'sni': sni_rows,
                       'conn_obs': conn_rows,
                       'quality': quality_rows}).encode()
    req = urllib.request.Request(
        PUSH_URL, data=body,
        headers={'Authorization': 'Bearer ' + token,
                 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            ok = json.loads(resp.read().decode()).get('ok')
    except Exception:
        ok = False
    if ok and rows:
        with open(wm_file, 'w') as fh:
            fh.write(str(max(r[8] for r in rows)))

def main():
    listen = listen_ports()
    rows = flows('tcp', listen) + flows('udp', listen)
    c = sqlite3.connect(DB)
    c.execute('''CREATE TABLE IF NOT EXISTS proxy_flows(
        proto TEXT, proc TEXT, dir TEXT, local_addr TEXT, local_port INTEGER,
        peer_addr TEXT, peer_port INTEGER, first_seen INTEGER, last_seen INTEGER,
        bytes_sent INTEGER, bytes_recv INTEGER, samples INTEGER,
        host TEXT DEFAULT 'shoc',
        PRIMARY KEY(proto,proc,dir,local_addr,local_port,peer_addr,peer_port,host))''')
    cols = [r[1] for r in c.execute('PRAGMA table_info(proxy_flows)')]
    if 'host' not in cols:
        c.execute("ALTER TABLE proxy_flows ADD COLUMN host TEXT DEFAULT 'shoc'")
    c.execute('CREATE TABLE IF NOT EXISTS proxy_ptr(ip TEXT PRIMARY KEY, ptr TEXT, ts INTEGER)')
    for proto, proc, direction, la, lp, pa, pp, bs, br, *_q in rows:
        cur = c.execute(
            "UPDATE proxy_flows SET last_seen=?,"
            "bytes_sent=MAX(bytes_sent,?),bytes_recv=MAX(bytes_recv,?),"
            "samples=samples+1 WHERE host=? AND proto=? AND proc=? AND dir=? "
            "AND local_addr=? AND local_port=? AND peer_addr=? AND peer_port=?",
            (NOW, bs, br, HOST, proto, proc, direction, la, lp, pa, pp))
        if cur.rowcount == 0:
            c.execute('INSERT INTO proxy_flows VALUES(?,?,?,?,?,?,?,?,?,?,?,1,?)',
                      (proto, proc, direction, la, lp, pa, pp, NOW, NOW, bs, br, HOST))
    # PTR enrichment for new outbound destinations, capped per run
    known = {r[0] for r in c.execute('SELECT ip FROM proxy_ptr')}
    todo = []
    for r in rows:
        if r[2] == 'out' and r[5] not in known and r[5] not in todo:
            todo.append(r[5])
    socket.setdefaulttimeout(2)
    for ip in todo[:20]:
        try:
            ptr = socket.gethostbyaddr(ip)[0]
        except Exception:
            ptr = ''
        c.execute('INSERT OR REPLACE INTO proxy_ptr VALUES(?,?,?)', (ip, ptr, NOW))
    enrich_ipinfo(c)
    # stale enrichment retry: empty PTR / failed ipinfo older than 7d
    c.execute("DELETE FROM proxy_ptr WHERE ptr='' AND ts < ?", (NOW - 7 * 86400,))
    try:
        c.execute("DELETE FROM proxy_ipinfo WHERE status!='success' AND ts < ?",
                  (NOW - 7 * 86400,))
    except Exception:
        pass
    sync_sui_inbound_stats(c)
    sync_sni(c)
    try:
        sync_dns(c)
    except Exception:
        pass
    try:
        sync_quality(c, rows)
    except Exception:
        pass
    rollup_and_retain(c)
    try:
        check_alerts(c)
    except Exception:
        pass
    if PUSH_URL:
        push_to_shoc(c)
    c.commit()
    c.close()
    try:
        import pwd; u=pwd.getpwnam("apphub"); os.chown(DB, u.pw_uid, u.pw_gid)
    except Exception:
        pass
    try:
        os.chmod(DB, 0o644)
    except Exception:
        pass
    print('flows', len(rows))

if __name__ == '__main__':
    main()
