#!/usr/bin/env python3
"""L0 collectors for the cyberspace-mapping skill (awh.map.v1).

Subcommands:
  ct          crt.sh CT harvest for domains (subdomain discovery; free)
  internetdb  enrich IPs via Shodan InternetDB (free, no key)
  dns         resolve candidate domains (system resolver)
  fofa        FOFA search (point-budgeted; needs FOFA_KEY)
  zoomeye     ZoomEye search via optional `zoomeyeai` SDK (ZOOMEYE_API_KEY)

All output lands in data/inbox/*.jsonl as envelopes; run clean.py afterwards.
Run from the workspace root (config.json lives there; or set
AWH_MAP_CONFIG). Stdlib only, except the optional ZoomEye SDK.
"""
import argparse
import base64
import json
import os
import socket
import sys
import time
import urllib.parse

import maplib


def cmd_ct(cfg, args):
    db = maplib.connect(cfg)
    for i, domain in enumerate(args.domains):
        if i:
            time.sleep(args.sleep)
        if not maplib.budget_check(db, cfg, "crtsh", 1):
            break
        url = ("https://crt.sh/?q="
               + urllib.parse.quote("%." + domain)
               + "&output=json")
        try:
            rows = maplib.http_json(url, timeout=90, retries=2)
        except Exception as err:
            print("[ct] %s: %s" % (domain, err), file=sys.stderr)
            continue
        if not isinstance(rows, list):
            print("[ct] %s: unexpected crt.sh payload" % domain,
                  file=sys.stderr)
            continue
        best = {}
        for row in rows:
            names = set()
            for nv in str(row.get("name_value") or "").split("\n"):
                d = maplib.norm_domain(nv)
                if d and (d == domain or d.endswith("." + domain)):
                    names.add(d)
            cn = maplib.norm_domain(row.get("common_name") or "")
            if cn and (cn == domain or cn.endswith("." + domain)):
                names.add(cn)
            if not names:
                continue
            info = {
                "issuer": row.get("issuer_name"),
                "not_before": row.get("not_before"),
                "not_after": row.get("not_after"),
                "crtsh_id": row.get("id"),
            }
            nb = row.get("not_before") or ""
            for d in names:
                cur = best.get(d)
                if cur is None or nb > cur[0]:
                    best[d] = (nb, info)
        if not best:
            continue
        writer = maplib.InboxWriter(cfg, "ct-crtsh")
        for d, (_, info) in best.items():
            writer.write(maplib.event(
                "ct-crtsh", "domain", d,
                [{"predicate": "ct_seen", "value": info}],
                cost={"unit": "request", "amount": 1},
            ))
        writer.close()
        print(json.dumps({"source": "ct-crtsh", "domain": domain,
                          "domains_found": len(best)}))


def cmd_internetdb(cfg, args):
    db = maplib.connect(cfg)
    ips = []
    if args.ip:
        ips.extend(args.ip)
    if args.file:
        with open(args.file, encoding="utf-8") as fh:
            ips.extend(line.strip() for line in fh if line.strip())
    if not ips:
        sys.exit("no IPs given (--ip and/or --file)")
    writer = None
    done = 0
    for ip in ips:
        nip = maplib.norm_ip(ip)
        if not nip:
            continue
        if not maplib.budget_check(db, cfg, "internetdb", 1):
            break
        try:
            data = maplib.http_json("https://internetdb.shodan.io/" + nip,
                                    timeout=20, retries=3)
        except Exception as err:
            print("[internetdb] %s: %s" % (nip, err), file=sys.stderr)
            continue
        claims = []
        if data.get("ports"):
            claims.append({"predicate": "ports_open", "value": data["ports"]})
        if data.get("hostnames"):
            claims.append({"predicate": "hostnames",
                           "value": data["hostnames"]})
        if data.get("tags"):
            claims.append({"predicate": "tags", "value": data["tags"]})
        if data.get("vulns"):
            claims.append({"predicate": "vulns", "value": data["vulns"]})
        if data.get("cpes"):
            claims.append({"predicate": "cpes", "value": data["cpes"]})
        if writer is None:
            writer = maplib.InboxWriter(cfg, "internetdb")
        writer.write(maplib.event("internetdb", "ip", nip, claims,
                                  cost={"unit": "request", "amount": 1}))
        done += 1
        time.sleep(cfg.get("internetdb", {}).get("sleep_seconds", 1.2))
    if writer is not None:
        writer.close()
    print(json.dumps({"source": "internetdb", "ips_enriched": done}))


def cmd_dns(cfg, args):
    db = maplib.connect(cfg)
    domains = []
    if args.domain:
        domains.extend(args.domain)
    if args.file:
        with open(args.file, encoding="utf-8") as fh:
            domains.extend(line.strip() for line in fh if line.strip())
    if not domains:
        sys.exit("no domains given (--domain and/or --file)")
    writer = None
    resolved = 0
    for name in domains:
        d = maplib.norm_domain(name)
        if not d:
            continue
        if not maplib.budget_check(db, cfg, "dns", 1):
            break
        try:
            infos = socket.getaddrinfo(d, None)
        except socket.gaierror:
            continue
        addrs = sorted({info[4][0] for info in infos})
        if not addrs:
            continue
        if writer is None:
            writer = maplib.InboxWriter(cfg, "dns")
        writer.write(maplib.event(
            "dns", "domain", d,
            [{"predicate": "resolves_to", "value": {"ip": a}} for a in addrs],
            cost={"unit": "lookup", "amount": 1},
        ))
        resolved += 1
        time.sleep(cfg.get("dns", {}).get("sleep_seconds", 0.2))
    if writer is not None:
        writer.close()
    print(json.dumps({"source": "dns", "domains_resolved": resolved}))


def cmd_fofa(cfg, args):
    key = os.environ.get("FOFA_KEY")
    if not key:
        sys.exit("FOFA_KEY env var not set (see references/sources.md)")
    db = maplib.connect(cfg)
    if not maplib.budget_check(db, cfg, "fofa", 1):
        sys.exit("fofa budget exhausted")
    fields = "ip,port,host,title"
    qb = base64.b64encode(args.query.encode()).decode()
    url = ("https://fofa.info/api/v1/search/all?key="
           + urllib.parse.quote(key)
           + "&qbase64=" + urllib.parse.quote(qb)
           + "&fields=" + fields
           + "&size=" + str(args.size))
    data = maplib.http_json(url, timeout=30)
    if data.get("error"):
        sys.exit("FOFA error: %s" % data.get("errmsg"))
    results = data.get("results") or []
    writer = maplib.InboxWriter(cfg, "fofa")
    kept = 0
    for row in results:
        if isinstance(row, dict):
            ip, port, host, title = (row.get("ip"), row.get("port"),
                                     row.get("host"), row.get("title"))
        elif isinstance(row, list) and len(row) >= 3:
            ip, port, host = row[0], row[1], row[2]
            title = row[3] if len(row) > 3 else None
        else:
            continue
        nip = maplib.norm_ip(str(ip)) if ip else None
        if not nip:
            continue
        claims = []
        if port is not None and str(port) != "":
            try:
                claims.append({"predicate": "port_open",
                               "value": {"port": int(port),
                                         "transport": "tcp"}})
            except (TypeError, ValueError):
                pass
        if host:
            claims.append({"predicate": "hostnames", "value": [host]})
        if title:
            claims.append({"predicate": "http_title", "value": title})
        writer.write(maplib.event("fofa", "ip", nip, claims,
                                  cost={"unit": "point", "amount": 1}))
        kept += 1
    writer.close()
    print(json.dumps({"source": "fofa", "rows": kept}))


def cmd_zoomeye(cfg, args):
    try:
        import zoomeyeai.sdk as zoomeye
    except ImportError:
        sys.exit("ZoomEye needs the optional SDK: pip install zoomeyeai "
                 "(see references/sources.md)")
    key = os.environ.get("ZOOMEYE_API_KEY")
    if not key:
        sys.exit("ZOOMEYE_API_KEY env var not set")
    db = maplib.connect(cfg)
    if not maplib.budget_check(db, cfg, "zoomeye", 1):
        sys.exit("zoomeye budget exhausted")
    zm = zoomeye.ZoomEye(api_key=key)
    data = zm.search(args.query) or {}
    matches = []
    if isinstance(data, dict):
        matches = (data.get("matches") or data.get("result")
                   or data.get("list") or [])
    writer = maplib.InboxWriter(cfg, "zoomeye")
    kept = 0
    for m in matches:
        if not isinstance(m, dict):
            continue
        ip = m.get("ip") or (m.get("ip_info") or {}).get("ip")
        portinfo = m.get("portinfo") or {}
        port = portinfo.get("port") or m.get("port")
        nip = maplib.norm_ip(str(ip)) if ip else None
        if not nip:
            continue
        claims = []
        if port is not None:
            claims.append({"predicate": "port_open",
                           "value": {"port": port, "transport": "tcp"}})
        host = portinfo.get("host") or m.get("hostname")
        if host:
            claims.append({"predicate": "hostnames", "value": [host]})
        title = portinfo.get("title")
        if title:
            claims.append({"predicate": "http_title", "value": title})
        writer.write(maplib.event("zoomeye", "ip", nip, claims,
                                  cost={"unit": "point", "amount": 1}))
        kept += 1
    writer.close()
    if kept == 0:
        print("[zoomeye] 0 rows kept — check the SDK result shape "
              "(needs calibration, see references/sources.md)",
              file=sys.stderr)
    print(json.dumps({"source": "zoomeye", "rows": kept}))


def main():
    ap = argparse.ArgumentParser(
        description="L0 collectors (awh.map.v1); output to data/inbox/")
    ap.add_argument("--config", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("ct", help="crt.sh CT harvest for domains")
    p.add_argument("domains", nargs="+")
    p.add_argument("--sleep", type=float, default=5.0)
    p.set_defaults(fn=cmd_ct)

    p = sub.add_parser("internetdb", help="enrich IPs via Shodan InternetDB")
    p.add_argument("--ip", action="append")
    p.add_argument("--file", help="file with one IP per line")
    p.set_defaults(fn=cmd_internetdb)

    p = sub.add_parser("dns", help="resolve domains")
    p.add_argument("--domain", action="append")
    p.add_argument("--file", help="file with one domain per line")
    p.set_defaults(fn=cmd_dns)

    p = sub.add_parser("fofa", help="FOFA search (point-budgeted)")
    p.add_argument("query")
    p.add_argument("--size", type=int, default=100)
    p.set_defaults(fn=cmd_fofa)

    p = sub.add_parser("zoomeye",
                       help="ZoomEye search (budgeted, optional SDK)")
    p.add_argument("query")
    p.set_defaults(fn=cmd_zoomeye)

    # accept --config both before and after the subcommand (SUPPRESS keeps
    # the main parser's value when the flag is absent)
    for p in sub.choices.values():
        p.add_argument("--config", default=argparse.SUPPRESS)

    args = ap.parse_args()
    cfg = maplib.load_config(args.config)
    args.fn(cfg, args)


if __name__ == "__main__":
    main()
