#!/usr/bin/env python3
"""Shared library for the cyberspace-mapping skill.

Implements the awh.map.v1 ingest protocol: every observation is a JSON
envelope appended to data/inbox/*.jsonl. Collectors are dumb and cheap; all
normalization happens in clean.py. Raw lines are kept (moved to
data/processed/) so the DB can always be rebuilt when the protocol improves.

Zero third-party dependencies: stdlib only.
"""
import ipaddress
import json
import os
import random
import sqlite3
import time
import urllib.error
import urllib.request

SCHEMA = "awh.map.v1"
UA = "awh-map/0.1 (personal mapping research; polite)"

# Politeness-capped free sources get code defaults; credit/point sources must
# be configured in config.json so a human decides what "affordable" means.
DEFAULT_BUDGETS = {
    "crtsh": {"unit": "request", "period": "day", "cap": 500},
    "internetdb": {"unit": "request", "period": "day", "cap": 10000},
    "dns": {"unit": "lookup", "period": "day", "cap": 20000},
}


def load_config(path=None):
    path = path or os.environ.get("AWH_MAP_CONFIG", "config.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return {}


def data_dirs(cfg):
    root = cfg.get("data_root", "data")
    inbox = os.path.join(root, "inbox")
    proc = os.path.join(root, "processed")
    os.makedirs(inbox, exist_ok=True)
    os.makedirs(proc, exist_ok=True)
    return root, inbox, proc


def db_path(cfg):
    return os.path.join(cfg.get("data_root", "data"), "worldgraph.db")


def connect(cfg):
    db = sqlite3.connect(db_path(cfg))
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    init_db(db)
    return db


def init_db(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS nodes(
      id INTEGER PRIMARY KEY,
      type TEXT NOT NULL,
      value TEXT NOT NULL,
      first_seen TEXT NOT NULL,
      last_seen TEXT NOT NULL,
      UNIQUE(type, value)
    );
    CREATE TABLE IF NOT EXISTS edges(
      src INTEGER NOT NULL REFERENCES nodes(id),
      dst INTEGER NOT NULL REFERENCES nodes(id),
      predicate TEXT NOT NULL,
      first_seen TEXT NOT NULL,
      last_seen TEXT NOT NULL,
      last_source TEXT NOT NULL,
      PRIMARY KEY(src, dst, predicate)
    );
    CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst, predicate);
    CREATE TABLE IF NOT EXISTS facts(
      id INTEGER PRIMARY KEY,
      node_id INTEGER NOT NULL REFERENCES nodes(id),
      predicate TEXT NOT NULL,
      value TEXT,
      source TEXT NOT NULL,
      observed_at TEXT NOT NULL,
      confidence REAL DEFAULT 1.0
    );
    CREATE INDEX IF NOT EXISTS idx_facts_node ON facts(node_id, predicate);
    CREATE INDEX IF NOT EXISTS idx_facts_time ON facts(observed_at);
    CREATE TABLE IF NOT EXISTS budget(
      period TEXT NOT NULL,
      source TEXT NOT NULL,
      unit TEXT NOT NULL,
      spent INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY(period, source)
    );
    CREATE TABLE IF NOT EXISTS processed_files(
      name TEXT PRIMARY KEY,
      processed_at TEXT NOT NULL
    );
    """)


def iso_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def budget_spec(cfg, source):
    spec = cfg.get("budget", {}).get(source)
    if spec is None:
        spec = DEFAULT_BUDGETS.get(source)
    if spec is None:
        return None
    spec = dict(spec)
    spec.setdefault("unit", "request")
    spec.setdefault("period", "day")
    return spec


def budget_check(db, cfg, source, units=1):
    """Record spend and enforce the cap. Returns True if the call may proceed.

    Engine credits/points are the scarcest resource in L0 (Censys ~100
    credits/month, FOFA/ZoomEye points). Every paid call passes through here
    so the burn ledger stays honest — this table is the cost side of the
    bootstrapping account.
    """
    spec = budget_spec(cfg, source)
    if spec is None:
        print("[budget] no budget configured for '%s'; refusing "
              "(add it to config.json)" % source)
        return False
    if spec["period"] == "month":
        period = time.strftime("%Y-%m")
    else:
        period = time.strftime("%Y-%m-%d")
    row = db.execute(
        "SELECT spent FROM budget WHERE period=? AND source=?", (period, source)
    ).fetchone()
    spent = row[0] if row else 0
    cap = spec.get("cap")
    if cap is not None and spent + units > cap:
        print("[budget] %s: %s/%s %s used this %s; stopping"
              % (source, spent, cap, spec["unit"], spec["period"]))
        return False
    db.execute(
        "INSERT INTO budget(period, source, unit, spent) VALUES(?,?,?,?) "
        "ON CONFLICT(period, source) DO UPDATE SET spent = spent + ?",
        (period, source, spec["unit"], units, units),
    )
    db.commit()
    return True


def event(source, subject_type, subject_value, claims, cost=None,
          observed_at=None):
    ev = {
        "schema": SCHEMA,
        "source": source,
        "observed_at": observed_at or iso_now(),
        "subject": {"type": subject_type, "value": subject_value},
        "claims": claims or [],
    }
    if cost:
        ev["fetch_cost"] = cost
    return ev


class InboxWriter:
    """Append-only writer; one inbox file per collector run."""

    def __init__(self, cfg, source):
        _, inbox, _ = data_dirs(cfg)
        self.path = os.path.join(
            inbox, "%s-%s-%d.jsonl" % (source, time.strftime("%Y%m%dT%H%M%S"),
                                       os.getpid())
        )
        self._fh = open(self.path, "a", encoding="utf-8")

    def write(self, ev):
        self._fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
        self._fh.flush()

    def close(self):
        self._fh.close()


def http_json(url, headers=None, timeout=20, retries=3, backoff=2.0):
    """GET with retry/backoff on transient errors. Returns parsed JSON."""
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers=dict({"User-Agent": UA}, **(headers or {}))
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as err:
            last_err = err
            if err.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(backoff ** attempt + random.random())
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
            last_err = err
            if attempt < retries - 1:
                time.sleep(backoff ** attempt + random.random())
                continue
            raise
    raise last_err


def norm_domain(name):
    """Lowercase, strip trailing dot and wildcard labels, punycode.

    Returns None for anything that is not a bare domain.
    """
    if not name or not isinstance(name, str):
        return None
    n = name.strip().lower().rstrip(".")
    while n.startswith("*."):
        n = n[2:]
    if not n or "*" in n or "/" in n or " " in n or ":" in n:
        return None
    try:
        return n.encode("idna").decode("ascii")
    except Exception:
        return None


def norm_ip(value):
    if not value or not isinstance(value, str):
        return None
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None
