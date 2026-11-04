#!/usr/bin/env python3
"""Home-side sentinel ops (CF API, stdlib only).

  --pull               copy sentinel/batch/* into durable local inbox files;
                       retain cloud batches and skip already imported keys
  --push-targets FILE  upload a target list (JSON array) to the TARGETS
                       namespace key "targets"
  --drive N            fire N authenticated /probe invocations, each probing
                       up to 50 targets; locally budget-checked against the
                       sentinel-drive cap and the KV-safe run ceiling

Requires CF_API_TOKEN (Workers KV edit permission) plus the sentinel section
in config.json. See references/sentinel.md for the capacity math.
"""
import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path
import uuid
import urllib.error
import urllib.parse
import urllib.request

import maplib

CF_BASE = "https://api.cloudflare.com/client/v4"


def _token(cfg):
    env_name = cfg.get("sentinel", {}).get("api_token_env", "CF_API_TOKEN")
    tok = os.environ.get(env_name, "")
    if not tok:
        sys.exit("%s not set (CF API token with Workers KV edit)" % env_name)
    return tok


def cf_request(cfg, path, method="GET", body=None, raw_body=None, content_type=None):
    """CF API call. JSON envelopes by default; raw_body for KV value puts.

    Note: GET on a KV /values/<key> endpoint returns the raw stored value
    (not an envelope), so callers handle both shapes.
    """
    headers = {"Authorization": "Bearer " + _token(cfg)}
    data = None
    if raw_body is not None:
        data = raw_body.encode() if isinstance(raw_body, str) else raw_body
        headers["Content-Type"] = content_type or "application/json"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(CF_BASE + path, method=method,
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, data=data, timeout=60) as resp:
            result = json.loads(resp.read().decode("utf-8", "replace"))
            if isinstance(result, dict) and result.get("success") is False:
                raise RuntimeError("CF API reported failure")
            return result
    except urllib.error.HTTPError as err:
        raise RuntimeError("CF API HTTP %s" % err.code) from None


def kv_ns_path(cfg, which):
    s = cfg["sentinel"]
    return ("/accounts/%s/storage/kv/namespaces/%s"
            % (s["account_id"], s[which + "_namespace_id"]))


def pull(cfg):
    with maplib.instance_lock(cfg, "sentinel-pull"):
        return pull_batches(cfg)


def pull_batches(cfg):
    base = kv_ns_path(cfg, "results")
    _, inbox, processed = maplib.data_dirs(cfg)
    pulled = consumed = 0
    cursor = None
    while True:
        q = "?limit=1000&prefix=sentinel%2Fbatch%2F"
        if cursor:
            q += "&cursor=" + urllib.parse.quote(cursor)
        page = cf_request(cfg, base + "/keys" + q)
        keys = page.get("result") or []
        for k in keys:
            name = k.get("name", "")
            if not name.startswith("sentinel/batch/"):
                continue
            identity = cfg["sentinel"]["account_id"] + "/" + cfg["sentinel"]["results_namespace_id"] + "/" + name
            filename = "sentinel-cf-" + hashlib.sha256(identity.encode()).hexdigest() + ".jsonl"
            dest = Path(inbox) / filename
            if dest.exists() or (Path(processed) / filename).exists():
                continue
            value = cf_request(
                cfg, base + "/values/" + urllib.parse.quote(name, safe=""))
            # GET /values returns the raw stored value (an events array);
            # be tolerant in case the API ever wraps it.
            if isinstance(value, dict):
                value = value.get("result")
            if isinstance(value, dict):
                value = [value]
            events = value if isinstance(value, list) else [value]
            if not all(isinstance(ev, dict) and ev.get("schema") == maplib.SCHEMA for ev in events):
                raise ValueError("invalid sentinel batch; cloud source retained")
            pending = dest.with_name(dest.name + "." + uuid.uuid4().hex + ".pending")
            with pending.open("x", encoding="utf-8") as fh:
                for ev in events:
                    fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.rename(pending, dest)
            pulled += len(events)
            consumed += 1
        cursor = (page.get("result_info") or {}).get("cursor")
        if not cursor or not keys:
            break
    print(json.dumps({"pulled_events": pulled, "copied_batches": consumed, "remote_retained": True}))


def push_targets(cfg, path):
    with open(path, encoding="utf-8") as fh:
        targets = json.load(fh)
    if not isinstance(targets, list):
        sys.exit("targets file must be a JSON array")
    for t in targets:
        if not isinstance(t, dict) or not t.get("url"):
            sys.exit("every target needs at least a 'url'")
        t.setdefault("id", t["url"])
        u = urllib.parse.urlsplit(t["url"])
        if u.scheme != "https" or not u.hostname or u.username or u.password:
            sys.exit("targets must be public HTTPS URLs without credentials")
        if t.get("method", "GET") not in ("GET", "HEAD"):
            sys.exit("target method must be GET or HEAD")
        if any(k.lower() not in ("accept", "accept-language") for k in t.get("headers", {})):
            sys.exit("only Accept / Accept-Language headers are supported")
        if not isinstance(t["id"], str):
            sys.exit("target id must be a string")
    ids = [t["id"] for t in targets]
    if len(ids) != len(set(ids)):
        sys.exit("target ids must be unique (duplicates break probe rotation)")
    base = kv_ns_path(cfg, "targets")
    cf_request(cfg, base + "/values/targets", method="PUT",
               raw_body=json.dumps(targets))
    print(json.dumps({"uploaded": len(targets)}))


def drive(cfg, count):
    if count < 1:
        sys.exit("--drive N must be a positive integer")
    s = cfg["sentinel"]
    max_runs = s.get("max_drive_runs", 300)
    if count > max_runs:
        print("[drive] capping %d -> %d (KV write ceiling, see "
              "references/sentinel.md)" % (count, max_runs))
        count = max_runs
    worker = s["worker_url"].rstrip("/")
    key_env = s.get("drive_key_env", "AWH_DRIVE_KEY")
    key = os.environ.get(key_env, "")
    if not key:
        sys.exit("%s not set (same value as `wrangler secret put DRIVE_KEY`)"
                 % key_env)
    db = maplib.connect(cfg)
    cfg = dict(cfg, budget=dict(cfg.get("budget", {})))
    configured = dict(maplib.budget_spec(cfg, "sentinel-drive") or {})
    configured.update(period="day", cap=min(configured.get("cap", max_runs), max_runs))
    cfg["budget"]["sentinel-drive"] = configured
    total = 0
    attempted = 0
    early = False
    for _ in range(count):
        if not maplib.budget_check(db, cfg, "sentinel-drive", 1):
            early = True
            break
        req = urllib.request.Request(worker + "/probe",
                                     headers={"X-Drive-Key": key})
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                res = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as err:
            print("[drive] HTTP %s" % err.code, file=sys.stderr)
            early = True
            break
        attempted += 1
        total += res.get("probed", 0)
        time.sleep(s.get("drive_sleep_seconds", 2))
    print(json.dumps({"invocations": attempted, "probed": total,
                      "stopped_early": early}))
    db.close()
    if early:
        raise RuntimeError("sentinel drive stopped early")


def main():
    ap = argparse.ArgumentParser(
        description="Sentinel ops: --pull / --push-targets / --drive")
    ap.add_argument("--config", default=None)
    ap.add_argument("--pull", action="store_true")
    ap.add_argument("--push-targets", metavar="FILE")
    ap.add_argument("--drive", type=int, metavar="N")
    args = ap.parse_args()
    cfg = maplib.load_config(args.config)
    if not cfg.get("sentinel"):
        sys.exit("no 'sentinel' section in config.json "
                 "(see assets/config.example.json)")
    if args.pull:
        pull(cfg)
    if args.push_targets:
        push_targets(cfg, args.push_targets)
    if args.drive is not None:
        drive(cfg, args.drive)
    if not (args.pull or args.push_targets or args.drive):
        ap.print_help()


if __name__ == "__main__":
    main()
