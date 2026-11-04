#!/usr/bin/env python3
"""Agent-facing read API over the world graph. All output is JSON.

Subcommands:
  new-domains  domains first seen within --hours
  domains      scoped domain evidence, latest DNS outcome and freshness
  neighbors    graph neighbors of a node (edges in both directions)
  history      fact timeline for a node (--predicate to filter)
  facts        recent facts across all nodes (--predicate / --hours)
  budget       burn ledger for a period (default today)
  stats        graph + inbox backlog counts
"""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import time

import maplib


def since_iso(hours):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ",
                         time.gmtime(time.time() - hours * 3600))


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def node_id(db, ntype, value):
    row = db.execute("SELECT id FROM nodes WHERE type=? AND value=?",
                     (ntype, value)).fetchone()
    return row[0] if row else None


def cmd_new_domains(db, cfg, args):
    cut = since_iso(args.hours)
    rows = db.execute(
        "SELECT value, first_seen FROM nodes "
        "WHERE type='domain' AND first_seen>=? ORDER BY first_seen",
        (cut,)).fetchall()
    emit([{"domain": r[0], "first_seen": r[1]} for r in rows])


def cmd_domains(db, cfg, args):
    domain = maplib.norm_domain(args.domain)
    if not domain or args.hours <= 0 or args.limit < 1 or args.offset < 0:
        raise ValueError("valid domain, positive hours/limit and nonnegative offset required")
    suffix = "." + domain
    rows = db.execute(
        "SELECT id,value FROM nodes WHERE type='domain' AND "
        "(value=? OR substr(value, -?)=?) UNION ALL "
        "SELECT NULL,? WHERE NOT EXISTS "
        "(SELECT 1 FROM nodes WHERE type='domain' AND value=?) "
        "ORDER BY value LIMIT ? OFFSET ?",
        (domain, len(suffix), suffix, domain, domain, args.limit + 1, args.offset)).fetchall()
    cutoff = since_iso(args.hours)
    output = []
    for nid, name in rows[:args.limit]:
        item = {"domain": name, "ct": [], "dns": [], "dns_status": "no_observation"}
        for predicate, key in (("ct_seen", "ct"), ("dns_result", "dns")):
            facts = db.execute(
                "SELECT id,value,source,observed_at FROM facts "
                "WHERE node_id=? AND predicate=? ORDER BY observed_at DESC,id DESC",
                (nid, predicate))
            seen = set()
            for fid, raw, source, observed_at in facts:
                value = json.loads(raw)
                resolver = value.get("resolver", "unspecified") if isinstance(value, dict) else "unspecified"
                identity = (source, resolver) if key == "dns" else (source,)
                if identity in seen:
                    continue
                seen.add(identity)
                evidence = {"fact_id": fid, "value": value, "source": source, "observed_at": observed_at}
                if key == "dns":
                    evidence["status"] = value.get("status", "unknown") if isinstance(value, dict) else "unknown"
                    evidence["freshness"] = "stale" if observed_at < cutoff else "recent"
                    item["dns_status"] = "observed"
                item[key].append(evidence)
        output.append(item)
    emit({"scope": domain, "queried_at": maplib.iso_now(), "freshness_hours": args.hours,
          "offset": args.offset, "has_more": len(rows) > args.limit, "domains": output})


def cmd_neighbors(db, cfg, args):
    nid = node_id(db, args.type, args.value)
    if nid is None:
        emit({"error": "node not found", "type": args.type,
              "value": args.value})
        return
    rows = db.execute("""
        SELECT e.predicate, 'out' AS direction,
               n2.type, n2.value, e.first_seen, e.last_seen
        FROM edges e JOIN nodes n2 ON e.dst=n2.id WHERE e.src=?
        UNION ALL
        SELECT e.predicate, 'in', n1.type, n1.value, e.first_seen, e.last_seen
        FROM edges e JOIN nodes n1 ON e.src=n1.id WHERE e.dst=?
    """, (nid, nid)).fetchall()
    emit([{"predicate": r[0], "direction": r[1], "type": r[2],
           "value": r[3], "first_seen": r[4], "last_seen": r[5]}
          for r in rows])


def cmd_history(db, cfg, args):
    nid = node_id(db, args.type, args.value)
    if nid is None:
        emit({"error": "node not found", "type": args.type,
              "value": args.value})
        return
    q = ("SELECT predicate, value, source, observed_at FROM facts "
         "WHERE node_id=?")
    params = [nid]
    if args.predicate:
        q += " AND predicate=?"
        params.append(args.predicate)
    q += " ORDER BY observed_at DESC, id DESC LIMIT ?"
    params.append(args.limit)
    rows = db.execute(q, params).fetchall()
    emit([{"predicate": r[0], "value": json.loads(r[1] or "null"),
           "source": r[2], "observed_at": r[3]} for r in rows])


def cmd_facts(db, cfg, args):
    cut = since_iso(args.hours)
    q = ("SELECT n.type, n.value, f.predicate, f.value, f.source, "
         "f.observed_at FROM facts f JOIN nodes n ON f.node_id=n.id "
         "WHERE f.observed_at>=?")
    params = [cut]
    if args.predicate:
        q += " AND f.predicate=?"
        params.append(args.predicate)
    q += " ORDER BY f.observed_at DESC, f.id DESC LIMIT ?"
    params.append(args.limit)
    rows = db.execute(q, params).fetchall()
    emit([{"node": r[0] + ":" + r[1], "predicate": r[2],
           "value": json.loads(r[3] or "null"), "source": r[4],
           "observed_at": r[5]} for r in rows])


def cmd_budget(db, cfg, args):
    period = args.period or time.strftime("%Y-%m-%d", time.gmtime())
    rows = db.execute(
        "SELECT source, unit, spent FROM budget WHERE period=? ORDER BY source",
        (period,)).fetchall()
    spec = {r[0]: r[1] for r in rows}
    out = {"period": period, "rows": [
        {"source": r[0], "unit": r[1], "spent": r[2],
         "cap": (maplib.budget_spec(cfg, r[0]) or {}).get("cap")}
        for r in rows]}
    # surface configured-but-unused budgets too (they are spendable today)
    for source in sorted(set(maplib.DEFAULT_BUDGETS) | set(cfg.get("budget", {}))):
        bspec = maplib.budget_spec(cfg, source)
        if (len(period) == 7) != (bspec.get("period") == "month"):
            continue
        if source not in spec:
            out["rows"].append({"source": source, "unit": bspec.get("unit"),
                                "spent": 0, "cap": bspec.get("cap")})
    emit(out)


def cmd_stats(db, cfg, args):
    out = {
        "nodes": db.execute("SELECT COUNT(*) FROM nodes").fetchone()[0],
        "edges": db.execute("SELECT COUNT(*) FROM edges").fetchone()[0],
        "facts": db.execute("SELECT COUNT(*) FROM facts").fetchone()[0],
    }
    out["nodes_by_type"] = {
        r[0]: r[1] for r in db.execute(
            "SELECT type, COUNT(*) FROM nodes GROUP BY type").fetchall()}
    inbox = os.path.join(cfg["data_root"], "inbox")
    if os.path.isdir(inbox):
        out["inbox_backlog"] = len([f for f in os.listdir(inbox)
                                    if f.endswith(".jsonl")])
    else:
        out["inbox_backlog"] = 0
    emit(out)


def main():
    ap = argparse.ArgumentParser(description="World-graph read API (JSON out)")
    ap.add_argument("--config", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("new-domains")
    p.add_argument("--hours", type=int, default=24)
    p.set_defaults(fn=cmd_new_domains)

    p = sub.add_parser("domains", help="CT candidates and latest DNS evidence; includes root domain")
    p.add_argument("--domain", required=True)
    p.add_argument("--hours", type=float, default=24, help="DNS freshness threshold, not inventory filter")
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--offset", type=int, default=0)
    p.set_defaults(fn=cmd_domains)

    p = sub.add_parser("neighbors")
    p.add_argument("--type", required=True,
                   choices=["ip", "domain", "url", "cert"])
    p.add_argument("--value", required=True)
    p.set_defaults(fn=cmd_neighbors)

    p = sub.add_parser("history")
    p.add_argument("--type", required=True,
                   choices=["ip", "domain", "url", "cert"])
    p.add_argument("--value", required=True)
    p.add_argument("--predicate", default=None)
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(fn=cmd_history)

    p = sub.add_parser("facts")
    p.add_argument("--predicate", default=None)
    p.add_argument("--hours", type=int, default=24)
    p.add_argument("--limit", type=int, default=100)
    p.set_defaults(fn=cmd_facts)

    p = sub.add_parser("budget")
    p.add_argument("--period", default=None,
                   help="YYYY-MM-DD or YYYY-MM; default today")
    p.set_defaults(fn=cmd_budget)

    p = sub.add_parser("stats")
    p.set_defaults(fn=cmd_stats)

    # accept --config both before and after the subcommand (SUPPRESS keeps
    # the main parser's value when the flag is absent)
    for p in sub.choices.values():
        p.add_argument("--config", default=argparse.SUPPRESS)

    args = ap.parse_args()
    cfg = maplib.load_config(args.config)
    db = sqlite3.connect(Path(maplib.db_path(cfg)).as_uri() + "?mode=ro", uri=True)
    try:
        args.fn(db, cfg, args)
    finally:
        db.close()


if __name__ == "__main__":
    main()
