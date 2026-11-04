#!/usr/bin/env python3
"""Clean: data/inbox/*.jsonl -> data/worldgraph.db (awh.map.v1).

Design notes:
- Collectors stay dumb; this is the single place where normalization,
  edge derivation and hygiene live.
- Facts are append-only (history is the product); edges/nodes upsert.
- Files are MOVED to data/processed/ only after being fully consumed, so a
  crash mid-file never double-applies on the next run. Nothing is deleted.
"""
import argparse
import ipaddress
import json
import os
from collections import Counter
from urllib.parse import urlsplit

import maplib


def upsert_node(db, ntype, value, now):
    db.execute(
        "INSERT INTO nodes(type, value, first_seen, last_seen) VALUES(?,?,?,?) "
        "ON CONFLICT(type, value) DO UPDATE SET "
        "first_seen=MIN(nodes.first_seen,excluded.first_seen), "
        "last_seen=MAX(nodes.last_seen,excluded.last_seen)",
        (ntype, value, now, now),
    )
    return db.execute(
        "SELECT id FROM nodes WHERE type=? AND value=?", (ntype, value)
    ).fetchone()[0]


def upsert_edge(db, src, dst, predicate, source, now):
    db.execute(
        "INSERT INTO edges(src, dst, predicate, first_seen, last_seen, "
        "last_source) VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(src, dst, predicate) DO UPDATE SET "
        "first_seen=MIN(edges.first_seen,excluded.first_seen), "
        "last_seen=MAX(edges.last_seen,excluded.last_seen), "
        "last_source=CASE WHEN excluded.last_seen>=edges.last_seen "
        "THEN excluded.last_source ELSE edges.last_source END",
        (src, dst, predicate, now, now, source),
    )


def ip_allowed(cfg, ip):
    if not cfg.get("drop_bogons", True):
        return True
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def norm_subject(cfg, subject):
    """Return (type, value) normalized, or None to skip the whole event."""
    t = subject.get("type")
    v = subject.get("value")
    if t == "ip":
        ip = maplib.norm_ip(v)
        if not ip or not ip_allowed(cfg, ip):
            return None
        return ("ip", ip)
    if t == "domain":
        d = maplib.norm_domain(v)
        return ("domain", d) if d else None
    if t == "url":
        u = (v or "").strip()
        if not u.startswith(("http://", "https://")):
            return None
        return ("url", u)
    if t == "cert":
        c = (v or "").strip().lower()
        return ("cert", c) if c else None
    if t and v:
        return (t, str(v))
    return None


def apply_claim(db, cfg, sid, claim, ev):
    predicate = claim.get("predicate")
    value = claim.get("value")
    source = ev.get("source", "?")
    observed_at = ev.get("observed_at", maplib.iso_now())

    def edge_to(dst_type, dst_value, epred):
        if dst_value is None:
            return
        did = upsert_node(db, dst_type, dst_value, observed_at)
        upsert_edge(db, sid, did, epred, source, observed_at)

    if predicate == "resolves_to":
        ip = value.get("ip") if isinstance(value, dict) else value
        ip = maplib.norm_ip(ip) if ip else None
        if ip and ip_allowed(cfg, ip):
            edge_to("ip", ip, "resolves_to")
    elif predicate == "hostnames" and isinstance(value, list):
        for h in value:
            d = maplib.norm_domain(h)
            if d:
                edge_to("domain", d, "hostname")
    elif predicate == "san_includes" and isinstance(value, list):
        for h in value:
            d = maplib.norm_domain(h)
            if d:
                edge_to("domain", d, "san_includes")
    else:
        db.execute(
            "INSERT INTO facts(node_id, predicate, value, source, "
            "observed_at, confidence) VALUES(?,?,?,?,?,?)",
            (sid, predicate, json.dumps(value, ensure_ascii=False), source,
             observed_at, claim.get("confidence", 1.0)),
        )


def clean_file(db, cfg, path, stats):
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                stats["bad_json"] += 1
                continue
            if not isinstance(ev, dict) or ev.get("schema") != maplib.SCHEMA:
                stats["bad_schema"] += 1
                continue
            if (not isinstance(ev.get("subject"), dict)
                    or not isinstance(ev.get("claims"), list)
                    or not isinstance(ev.get("observed_at"), str)
                    or not isinstance(ev.get("source"), str)):
                stats["bad_event"] += 1
                continue
            try:
                from datetime import datetime, timezone
                observed = datetime.fromisoformat(ev["observed_at"].replace("Z", "+00:00"))
                if observed.tzinfo is None:
                    raise ValueError("timezone required")
                ev["observed_at"] = observed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                norm = norm_subject(cfg, ev["subject"])
            except (ValueError, TypeError, AttributeError):
                stats["bad_event"] += 1
                continue
            if not norm:
                stats["skipped_subject"] += 1
                continue
            stype, svalue = norm
            sid = upsert_node(db, stype, svalue, ev["observed_at"])
            stats["nodes_touched"] += 1
            if stype == "url":
                host = urlsplit(svalue).hostname or ""
                ip = maplib.norm_ip(host)
                d = maplib.norm_domain(host) if not ip else None
                target = ("ip", ip) if ip and ip_allowed(cfg, ip) else ("domain", d) if d else None
                if target:
                    did = upsert_node(db, target[0], target[1], ev["observed_at"])
                    upsert_edge(db, sid, did, "belongs_to",
                                ev.get("source", "?"), ev["observed_at"])
            for claim in ev.get("claims") or []:
                if (not isinstance(claim, dict)
                        or not isinstance(claim.get("predicate"), str)
                        or not claim["predicate"]):
                    stats["bad_claim"] += 1
                    continue
                apply_claim(db, cfg, sid, claim, ev)
            stats["events"] += 1


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=None)
    ap.add_argument("--dry-run", action="store_true",
                    help="parse and count, do not touch the DB")
    args = ap.parse_args()
    cfg = maplib.load_config(args.config)
    with maplib.instance_lock(cfg, "clean"):
        print(json.dumps(clean_all(cfg, args.dry_run), ensure_ascii=False, indent=2))


def clean_all(cfg, dry_run=False):
    _, inbox, proc = maplib.data_dirs(cfg)
    db = None if dry_run else maplib.connect(cfg)
    stats = Counter()
    try:
        for fname in sorted(os.listdir(inbox)):
            if not fname.endswith(".jsonl"):
                continue
            path = os.path.join(inbox, fname)
            if dry_run:
                # dry run: still parse to validate, but no writes
                with open(path, encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                            stats["events" if isinstance(ev, dict) and ev.get("schema") == maplib.SCHEMA
                                   else "bad_schema"] += 1
                        except json.JSONDecodeError:
                            stats["bad_json"] += 1
                stats["files"] += 1
                continue
            # Crash-safety: the filename is recorded in the same
            # transaction as its facts, so a crash between commit and the
            # move below can never double-apply on the next run.
            seen = db.execute(
                "SELECT 1 FROM processed_files WHERE name=?",
                (fname,)).fetchone()
            if seen:
                os.replace(path, os.path.join(proc, fname))
                stats["already_processed"] += 1
                continue
            clean_file(db, cfg, path, stats)
            db.execute(
                "INSERT OR IGNORE INTO processed_files(name, processed_at) "
                "VALUES(?,?)", (fname, maplib.iso_now()))
            db.commit()
            # Move, never delete (raw is the replayable source of truth).
            os.replace(path, os.path.join(proc, fname))
            stats["files"] += 1
    finally:
        if db is not None:
            db.close()
    return dict(stats)


if __name__ == "__main__":
    main()
