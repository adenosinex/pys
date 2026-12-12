import json


def _tls(p, sni_key="sni"):
    t = {"enabled": True}
    sni = p.get(sni_key) or p.get("servername")
    if sni:
        t["server_name"] = sni
    if p.get("skip-cert-verify"):
        t["insecure"] = True
    return t


def _transport(p):
    net = (p.get("network") or "").lower()
    if net == "ws":
        opts = p.get("ws-opts") or {}
        path = p.get("ws-path") or opts.get("path") or "/"
        h = p.get("ws-headers") or opts.get("headers") or {}
        headers = {}
        if isinstance(h, dict):
            headers = {k: v for k, v in h.items() if k.lower() == "host"}
        tr = {"type": "ws", "path": path}
        if headers:
            tr["headers"] = headers
        return tr
    if net == "grpc":
        opts = p.get("grpc-opts") or {}
        return {"type": "grpc", "service_name": opts.get("grpc-service-name", "")}
    return None


def _convert(p):
    t = (p.get("type") or "").lower()
    base = {"tag": p.get("name"), "server": p.get("server"),
            "server_port": int(p.get("port"))}
    if t == "ss":
        return {"type": "shadowsocks", **base, "method": p.get("cipher"),
                "password": p.get("password")}
    if t == "vmess":
        o = {"type": "vmess", **base, "uuid": p.get("uuid"),
             "security": p.get("cipher") or "auto",
             "alter_id": int(p.get("alterId") or 0)}
        if p.get("tls"):
            o["tls"] = _tls(p)
        tr = _transport(p)
        if tr:
            o["transport"] = tr
        return o
    if t == "vless":
        o = {"type": "vless", **base, "uuid": p.get("uuid")}
        if p.get("flow"):
            o["flow"] = p["flow"]
        ro = p.get("reality-opts") or {}
        if ro:
            o["tls"] = {
                "enabled": True,
                "server_name": p.get("servername"),
                "reality": {"enabled": True,
                            "public_key": ro.get("public-key"),
                            "short_id": ro.get("short-id")},
                "utls": {"enabled": True,
                         "fingerprint": p.get("client-fingerprint") or "chrome"},
            }
        elif p.get("tls"):
            o["tls"] = _tls(p, "servername")
        tr = _transport(p)
        if tr:
            o["transport"] = tr
        return o
    if t == "trojan":
        o = {"type": "trojan", **base, "password": p.get("password"),
             "tls": _tls(p)}
        tr = _transport(p)
        if tr:
            o["transport"] = tr
        return o
    if t == "hysteria2":
        o = {"type": "hysteria2", **base, "password": p.get("password"),
             "tls": _tls(p)}
        if p.get("obfs"):
            o["obfs"] = {"type": p["obfs"], "password": p.get("obfs-password")}
        return o
    if t == "anytls":
        return {"type": "anytls", **base, "password": p.get("password"),
                "tls": _tls(p)}
    if t == "tuic":
        o = {"type": "tuic", **base, "uuid": p.get("uuid"),
             "password": p.get("password"),
             "tls": {**_tls(p), "alpn": ["h3"]}}
        if p.get("congestion-controller"):
            o["congestion_control"] = p["congestion-controller"]
        return o
    if t == "http":
        o = {"type": "http", **base}
        if p.get("username"):
            o["username"] = p["username"]
        if p.get("password"):
            o["password"] = p["password"]
        return o
    return None


def singbox_json(doc, direct_domains=None):
    outbounds = []
    tags = []
    seen = set()
    for p in doc.get("proxies", []) or []:
        try:
            o = _convert(p)
        except Exception:
            o = None
        if not o or not o.get("tag") or o["tag"] in seen:
            continue
        seen.add(o["tag"])
        tags.append(o["tag"])
        outbounds.append(o)
    if not tags:
        return None
    direct_domains = list(direct_domains or [])
    for d in ("zin7.de", "su7.dpdns.org"):
        if d not in direct_domains:
            direct_domains.append(d)
    cfg = {
        "log": {"level": "warn", "timestamp": True},
        "dns": {
            "servers": [
                {"type": "https", "tag": "remote", "server": "8.8.8.8",
                 "detour": "节点选择"},
                {"type": "udp", "tag": "local", "server": "223.5.5.5"},
            ],
            "rules": [{"rule_set": ["geosite-cn"], "server": "local"}],
            "final": "remote",
            "strategy": "prefer_ipv4",
        },
        "inbounds": [
            {"type": "tun", "tag": "tun-in", "address": ["172.19.0.1/30"],
             "auto_route": True, "strict_route": True, "stack": "mixed"},
            {"type": "mixed", "tag": "mixed-in", "listen": "127.0.0.1",
             "listen_port": 2080},
        ],
        "outbounds": [
            {"type": "selector", "tag": "节点选择",
             "outbounds": ["自动选择"] + tags, "default": tags[0]},
            {"type": "urltest", "tag": "自动选择", "outbounds": tags,
             "url": "https://www.gstatic.com/generate_204",
             "interval": "10m", "tolerance": 50},
        ] + outbounds + [
            {"type": "direct", "tag": "direct"},
            {"type": "block", "tag": "block"},
        ],
        "route": {
            "rules": [
                {"action": "sniff"},
                {"protocol": "dns", "action": "hijack-dns"},
                {"ip_is_private": True, "outbound": "direct"},
                {"domain_suffix": direct_domains, "outbound": "direct"},
                {"rule_set": ["geosite-cn"], "outbound": "direct"},
                {"rule_set": ["geoip-cn"], "outbound": "direct"},
            ],
            "rule_set": [
                {"type": "remote", "tag": "geosite-cn", "format": "binary",
                 "url": "https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set/geosite-cn.srs",
                 "download_detour": "节点选择"},
                {"type": "remote", "tag": "geoip-cn", "format": "binary",
                 "url": "https://raw.githubusercontent.com/SagerNet/sing-geoip/rule-set/geoip-cn.srs",
                 "download_detour": "节点选择"},
            ],
            "final": "节点选择",
            "auto_detect_interface": True,
            "default_domain_resolver": "local",
        },
        "experimental": {"cache_file": {"enabled": True}},
    }
    return json.dumps(cfg, ensure_ascii=False, indent=2)
