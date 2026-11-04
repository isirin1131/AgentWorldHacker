#!/usr/bin/env python3
"""L0 collectors for the cyberspace-mapping skill (awh.map.v1).

Subcommands:
  ct          crt.sh CT harvest for domains (subdomain discovery; free)
  internetdb  enrich IPs via Shodan InternetDB (free, no key)
  dns         resolve candidate domains (system resolver)
  fofa        FOFA search (request-capped; needs FOFA_KEY)
  zoomeye     ZoomEye v2 search (ZOOMEYE_API_KEY)
  urlscan     existing scan search/result (optional URLSCAN_API_KEY)
  ripestat    IP routing prefix and announcing ASNs
  censys      single asset lookup (CENSYS_PAT)

All output lands in data/inbox/*.jsonl as envelopes; run clean.py afterwards.
Run from the workspace root (config.json lives there; or set
AWH_MAP_CONFIG). Stdlib only.
"""
import argparse
import base64
from collections import Counter
import ipaddress
import json
import os
import re
import uuid
import socket
import urllib.error
import sys
import time
import urllib.parse

import maplib


def cmd_ct(cfg, args):
    db = maplib.connect(cfg)
    failed = False
    for i, domain in enumerate(args.domains):
        domain = maplib.norm_domain(domain)
        if not domain:
            failed = True
            continue
        if i and not getattr(args, "no_sleep", False):
            time.sleep(args.sleep)
        if not maplib.budget_check(db, cfg, "crtsh", 1):
            failed = True
            break
        url = ("https://crt.sh/?q="
               + urllib.parse.quote("%." + domain)
               + "&output=json")
        try:
            rows = maplib.http_json(url, timeout=90, retries=1)
        except Exception as err:
            failed = True
            print("[ct] request failed: " + type(err).__name__, file=sys.stderr)
            continue
        if not isinstance(rows, list):
            failed = True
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

    db.close()
    return 2 if failed else 0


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
    failed = False
    for index, ip in enumerate(ips):
        nip = maplib.norm_ip(ip)
        if not nip:
            continue
        if not maplib.budget_check(db, cfg, "internetdb", 1):
            failed = True
            break
        if index and not getattr(args, "no_sleep", False):
            time.sleep(cfg.get("internetdb", {}).get("sleep_seconds", 1.2))
        try:
            data = maplib.http_json("https://internetdb.shodan.io/" + nip,
                                    timeout=20, retries=1)
        except Exception as err:
            if isinstance(err, urllib.error.HTTPError) and err.code == 404:
                data = {}
            else:
                failed = True
                print("[internetdb] request failed: " + type(err).__name__, file=sys.stderr)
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
    if writer is not None:
        writer.close()
    print(json.dumps({"source": "internetdb", "ips_enriched": done}))

    db.close()
    return 2 if failed else 0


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
    outcomes = Counter()
    failed = False
    try:
        for index, name in enumerate(domains):
            d = maplib.norm_domain(name)
            if not d:
                continue
            if not maplib.budget_check(db, cfg, "dns", 1):
                failed = True
                break
            if index and not getattr(args, "no_sleep", False):
                time.sleep(cfg.get("dns", {}).get("sleep_seconds", 0.2))
            result = {"resolver": "system", "addresses": [],
                      "address_scope": "public" if cfg.get("drop_bogons", True) else "all"}
            try:
                infos = socket.getaddrinfo(d, None)
                addrs = sorted({a for info in infos
                                if (a := maplib.norm_ip(info[4][0]))})
                result["status"] = "resolved" if addrs else "no_address"
                result["addresses"] = [a for a in addrs if
                    not cfg.get("drop_bogons", True) or ipaddress.ip_address(a).is_global]
                result["filtered_addresses"] = len(addrs) - len(result["addresses"])
            except socket.gaierror as err:
                no_address = {socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)}
                result["status"] = ("no_address" if err.errno in no_address else
                                    "temporary_error" if err.errno == socket.EAI_AGAIN else "error")
                result["error_code"] = err.errno
            except (TimeoutError, OSError) as err:
                result["status"] = "temporary_error" if isinstance(err, TimeoutError) else "error"
                result["error_type"] = type(err).__name__
            failed |= result["status"] in ("temporary_error", "error")
            outcomes[result["status"]] += 1
            if writer is None:
                writer = maplib.InboxWriter(cfg, "dns")
            writer.write(maplib.event(
                "dns", "domain", d,
                [{"predicate": "dns_result", "value": result}] +
                [{"predicate": "resolves_to", "value": {"ip": a}}
                 for a in result["addresses"]],
                cost={"unit": "lookup", "amount": 1},
            ))
    finally:
        if writer is not None:
            writer.close()
        db.close()
    print(json.dumps({"source": "dns", "domains_resolved": outcomes["resolved"],
                      "outcomes": dict(outcomes)}))
    return 2 if failed else 0


class CollectionError(ValueError):
    """Safe validation messages built locally, never raw HTTP diagnostics."""


def request_json(cfg, source, url, **kwargs):
    """One reserved request, no hidden retry; vendor credits are a separate concern."""
    spec = maplib.budget_spec(cfg, source)
    if not spec or spec.get("unit") != "request":
        raise CollectionError(source + " requires an explicit request budget; recalibrate legacy point/credit config")
    db = maplib.connect(cfg)
    try:
        if not maplib.budget_check(db, cfg, source):
            raise CollectionError(source + " request budget exhausted")
    finally:
        db.close()
    return maplib.http_json(url, retries=1, **kwargs)


def require_env(name):
    value = os.environ.get(name)
    if not value:
        raise CollectionError("required environment: " + name)
    return value


def bounded_size(value, maximum):
    if not 1 <= value <= maximum:
        raise CollectionError("size outside supported range")
    return value


def public_url(value):
    """Keep URL identity without userinfo, query strings or fragments."""
    if not isinstance(value, str):
        return None
    parts = urllib.parse.urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        return None
    port = parts.port  # validate malformed ports before writing an event
    hostname = parts.hostname.lower()
    authority = "[" + hostname + "]" if ":" in hostname else hostname
    if port is not None:
        authority += ":" + str(port)
    return urllib.parse.urlunsplit((parts.scheme, authority, parts.path or "/", "", ""))


def service_event(source, row):
    """Keep a service tuple together; never attach a website title to an unqualified IP."""
    ip = maplib.norm_ip(row.get("ip"))
    location = row.get("url") or row.get("host")
    url = public_url(location)
    domain = maplib.norm_domain(row.get("domain"))
    if not domain and isinstance(location, str) and not url:
        parts = urllib.parse.urlsplit("//" + location)
        if not parts.username and not parts.password:
            domain = maplib.norm_domain(parts.hostname)
    port = row.get("port")
    if port is not None:
        port = int(port)
        if not 1 <= port <= 65535:
            raise CollectionError("invalid service port")
    if url:
        subject_type, subject = "url", url
        hostname = urllib.parse.urlsplit(url).hostname
        if maplib.norm_ip(hostname):
            ip = ip or maplib.norm_ip(hostname)
            domain = None
        else:
            domain = hostname
    elif domain and not maplib.norm_ip(domain):
        subject_type, subject = "domain", domain
    elif ip:
        subject_type, subject = "ip", ip
    else:
        raise CollectionError("service row has no usable subject")
    value = {"ip": ip, "domain": domain, "url": url, "port": port,
             "transport": row.get("protocol"), "service": row.get("service"),
             "title": row.get("title"), "source_observed_at": row.get("update_time")}
    return maplib.event(source, subject_type, subject,
        [{"predicate": "service_observation", "value": value}])


def write_events(cfg, source, events):
    if not events:
        return
    writer = maplib.InboxWriter(cfg, source)
    try:
        for event in events:
            writer.write(event)
    finally:
        writer.close()


def cmd_fofa(cfg, args):
    key = require_env("FOFA_KEY")
    size = bounded_size(args.size, 10000)
    url = "https://fofa.info/api/v1/search/all?" + urllib.parse.urlencode({
        "key": key, "qbase64": base64.b64encode(args.query.encode()).decode(),
        "fields": "ip,port,host,title", "size": size})
    data = request_json(cfg, "fofa", url, timeout=30)
    if not isinstance(data, dict) or data.get("error") or not isinstance(data.get("results"), list):
        raise CollectionError("FOFA API error or unexpected response")
    events = []
    for row in data["results"]:
        if isinstance(row, list) and len(row) == 4:
            row = dict(zip(("ip", "port", "host", "title"), row))
        if not isinstance(row, dict):
            raise CollectionError("unexpected FOFA row")
        events.append(service_event("fofa", row))
    write_events(cfg, "fofa", events)
    maplib.emit({"source": "fofa", "rows": len(events), "total": data.get("size"),
                 "possibly_truncated": len(events) >= size})


def cmd_zoomeye(cfg, args):
    key = require_env("ZOOMEYE_API_KEY")
    size = bounded_size(args.size, 100)
    if args.page < 1:
        raise CollectionError("page must be positive")
    data = request_json(cfg, "zoomeye", "https://api.zoomeye.ai/v2/search",
        headers={"API-KEY": key}, timeout=30, body={
            "qbase64": base64.b64encode(args.query.encode()).decode(),
            "page": args.page, "pagesize": size, "sub_type": "all",
            "fields": "ip,port,domain,url,title,protocol,service,update_time"})
    if not isinstance(data, dict) or data.get("code") != 60000 or not isinstance(data.get("data"), list):
        raise CollectionError("ZoomEye API error or unexpected response")
    events = []
    for row in data["data"]:
        if not isinstance(row, dict):
            raise CollectionError("unexpected ZoomEye row")
        events.append(service_event("zoomeye", row))
    write_events(cfg, "zoomeye", events)
    total = data.get("total")
    more = args.page * size < total if isinstance(total, int) else len(events) >= size
    maplib.emit({"source": "zoomeye", "rows": len(events), "total": total,
                 "next_page": args.page + 1 if more else None})


def urlscan_event(row):
    task, page = row.get("task"), row.get("page")
    if not isinstance(task, dict) or not isinstance(page, dict):
        raise CollectionError("unexpected urlscan result")
    url = public_url(page.get("url") or task.get("url"))
    if not url:
        raise CollectionError("urlscan result has no usable URL")
    value = {"scan_id": task.get("uuid") or row.get("_id"),
             "source_observed_at": task.get("time"), "url": url,
             "submitted_url": public_url(task.get("url")),
             "title": page.get("title"), "ip": page.get("ip"),
             "asn": page.get("asn"), "status": page.get("status")}
    # Use an allowlist: response bodies, cookies, storage and identifiers are not evidence here.
    lists = row.get("lists", {})
    if isinstance(lists, dict):
        value["contacted_domains"] = lists.get("domains", [])
        value["contacted_ips"] = lists.get("ips", [])
        value["requested_urls"] = [u for raw in lists.get("urls", []) if (u := public_url(raw))]
    return maplib.event("urlscan", "url", url, [{"predicate": "web_observation", "value": value}])


def cmd_urlscan(cfg, args):
    key = os.environ.get("URLSCAN_API_KEY")
    headers = {"API-Key": key} if key else {}
    if args.result:
        scan_id = str(uuid.UUID(args.result))
        data = request_json(cfg, "urlscan", "https://urlscan.io/api/v1/result/" + scan_id + "/",
                            headers=headers)
        if not isinstance(data, dict):
            raise CollectionError("unexpected urlscan response")
        event = urlscan_event(data)
        write_events(cfg, "urlscan", [event])
        maplib.emit({"source": "urlscan", "rows": 1, "scan_id": scan_id})
        return
    params = {"q": args.query, "size": bounded_size(args.size, 100), "datasource": "scans"}
    if args.search_after:
        params["search_after"] = args.search_after
    data = request_json(cfg, "urlscan", "https://urlscan.io/api/v1/search/?" + urllib.parse.urlencode(params),
                        headers=headers)
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise CollectionError("unexpected urlscan search response")
    rows = data["results"]
    events = [urlscan_event(row) for row in rows]
    write_events(cfg, "urlscan", events)
    cursor = rows[-1].get("sort") if rows else None
    maplib.emit({"source": "urlscan", "rows": len(events), "total": data.get("total"),
        "possibly_more": bool(data.get("has_more")) or len(rows) >= args.size,
        "next_search_after": ",".join(map(str, cursor)) if isinstance(cursor, list) else None,
        "scan_ids": [e["claims"][0]["value"]["scan_id"] for e in events],
        "search_date_limit_days": data.get("search_date_limit_days")})


def cmd_ripestat(cfg, args):
    ip = maplib.norm_ip(args.ip)
    if not ip:
        raise CollectionError("valid IP required")
    data = request_json(cfg, "ripestat", "https://stat.ripe.net/data/network-info/data.json?" +
                        urllib.parse.urlencode({"resource": ip}))
    if not isinstance(data, dict) or data.get("status") != "ok" or not isinstance(data.get("data"), dict):
        raise CollectionError("unexpected RIPEstat response")
    result = data["data"]
    if "prefix" not in result or not isinstance(result.get("asns"), list):
        raise CollectionError("unexpected RIPEstat network info")
    value = {"prefix": result["prefix"], "announcing_asns": result["asns"],
             "query_time": data.get("time"), "data_call_status": data.get("data_call_status")}
    write_events(cfg, "ripestat", [maplib.event("ripestat", "ip", ip,
                 [{"predicate": "network_info", "value": value}])])
    maplib.emit({"source": "ripestat", "rows": 1})


def cmd_censys(cfg, args):
    key = require_env("CENSYS_PAT")
    asset = args.value
    if args.type == "host":
        asset = maplib.norm_ip(asset)
        subject_type, subject = "ip", asset
    elif args.type == "certificate":
        asset = asset.lower()
        if not re.fullmatch(r"[a-f0-9]{64}", asset):
            raise CollectionError("SHA-256 certificate fingerprint required")
        subject_type, subject = "cert", asset
    else:
        name, sep, port = asset.rpartition(":")
        domain = maplib.norm_domain(name)
        if not sep or not domain or not port.isdigit() or not 1 <= int(port) <= 65535:
            raise CollectionError("webproperty requires hostname:port")
        asset = domain + ":" + str(int(port))
        subject_type, subject = ("ip", maplib.norm_ip(domain)) if maplib.norm_ip(domain) else ("domain", domain)
    if not asset:
        raise CollectionError("valid asset identifier required")
    url = "https://api.platform.censys.io/v3/global/asset/" + args.type + "/" + urllib.parse.quote(asset, safe="")
    data = request_json(cfg, "censys", url, headers={"Authorization": "Bearer " + key,
        "Accept": "application/vnd.censys.api.v3." + args.type + ".v1+json"})
    result = data.get("result") if isinstance(data, dict) else None
    resource = result.get("resource") if isinstance(result, dict) else None
    if not isinstance(resource, dict) or not resource:
        raise CollectionError("unexpected Censys resource response")
    # Preserve service association and vendor timestamps, without raw banners or HTTP bodies.
    value = {"asset_type": args.type, "asset_id": asset,
             "source_observed_at": resource.get("scan_time") if args.type == "webproperty" else None}
    if args.type == "host":
        value["services"] = [{k: service[k] for k in
            ("ip", "port", "transport_protocol", "protocol", "scan_time") if k in service}
            for service in (resource.get("services") or []) if isinstance(service, dict)]
    if args.type == "webproperty":
        value["endpoints"] = []
        for endpoint in resource.get("endpoints") or []:
            if not isinstance(endpoint, dict):
                raise CollectionError("unexpected Censys endpoint")
            summary = {k: endpoint[k] for k in ("ip", "port", "path", "scan_time", "hostname") if k in endpoint}
            http = endpoint.get("http")
            if isinstance(http, dict):
                summary["http"] = {k: http[k] for k in ("status_code", "protocol", "html_title") if k in http}
            value["endpoints"].append(summary)
    cert = resource if args.type == "certificate" else resource.get("cert")
    if isinstance(cert, dict):
        value["certificate"] = {k: cert[k] for k in
            ("fingerprint_sha256", "names", "modified_at", "added_at") if k in cert}
        parsed = cert.get("parsed")
        if isinstance(parsed, dict) and "validity_period" in parsed:
            value["certificate"]["validity_period"] = parsed["validity_period"]
    write_events(cfg, "censys", [maplib.event("censys", subject_type, subject,
                 [{"predicate": "asset_lookup", "value": value}])])
    maplib.emit({"source": "censys", "rows": 1, "asset_type": args.type})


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

    p = sub.add_parser("fofa", help="FOFA search (request-capped)")
    p.add_argument("query")
    p.add_argument("--size", type=int, default=100)
    p.set_defaults(fn=cmd_fofa)

    p = sub.add_parser("zoomeye",
                       help="ZoomEye v2 search (request-capped, stdlib)")
    p.add_argument("query")
    p.add_argument("--size", type=int, default=20)
    p.add_argument("--page", type=int, default=1)
    p.set_defaults(fn=cmd_zoomeye)

    p = sub.add_parser("urlscan", help="search existing scans or retrieve one result")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--query")
    group.add_argument("--result", help="scan UUID")
    p.add_argument("--size", type=int, default=10)
    p.add_argument("--search-after")
    p.set_defaults(fn=cmd_urlscan)

    p = sub.add_parser("ripestat", help="IP routing prefix and announcing ASNs")
    p.add_argument("--ip", required=True)
    p.set_defaults(fn=cmd_ripestat)

    p = sub.add_parser("censys", help="single asset lookup, no bulk search")
    p.add_argument("--type", choices=["host", "certificate", "webproperty"], required=True)
    p.add_argument("value")
    p.set_defaults(fn=cmd_censys)

    for name in ("ct", "dns", "internetdb"):
        sub.choices[name].add_argument("--no-sleep", action="store_true", help=argparse.SUPPRESS)

    # accept --config both before and after the subcommand (SUPPRESS keeps
    # the main parser's value when the flag is absent)
    for p in sub.choices.values():
        p.add_argument("--config", default=argparse.SUPPRESS)

    args = ap.parse_args()
    cfg = maplib.load_config(args.config)
    try:
        return args.fn(cfg, args) or 0
    except Exception as err:
        result = {"ok": False, "error_type": type(err).__name__}
        if isinstance(err, (CollectionError, maplib.BudgetError)):
            result["reason"] = str(err)
        if isinstance(err, urllib.error.HTTPError):
            result["http_status"] = err.code
        print(json.dumps(result), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
