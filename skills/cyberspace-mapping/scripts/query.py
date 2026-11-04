#!/usr/bin/env python3
"""Agent-facing read API over the world graph. All output is JSON.

Subcommands:
  new-domains  domains first seen within --hours
  neighbors    graph neighbors of a node (edges in both directions)
  history      fact timeline for a node (--predicate to filter)
  facts        recent facts across all nodes (--predicate / --hours)
  budget       burn ledger for a period (default today)
  stats        graph + inbox backlog counts
"""
import argparse
import json
import os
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
    period = args.period or time.strftime("%Y-%m-%d")
    rows = db.execute(
        "SELECT source, unit, spent FROM budget WHERE period=? ORDER BY source",
        (period,)).fetchall()
    spec = {r[0]: r[1] for r in rows}
    out = {"period": period, "rows": [
        {"source": r[0], "unit": r[1], "spent": r[2],
         "cap": (maplib.budget_spec(cfg, r[0]) or {}).get("cap")}
        for r in rows]}
    # surface configured-but-unused budgets too (they are spendable today)
    for source, bspec in (cfg.get("budget") or {}).items():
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
    _, inbox, _ = maplib.data_dirs(cfg)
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
    db = maplib.connect(cfg)
    try:
        args.fn(db, cfg, args)
    finally:
        db.close()


if __name__ == "__main__":
    main()
