#!/usr/bin/env python3
"""Provision the optional CF sentinel using stdlib; no CLI/global installs."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import uuid

import maplib
from sentinel_pull import cf_request


def multipart(metadata, code):
    boundary = "awh-" + uuid.uuid4().hex
    parts = []
    for name, filename, content_type, payload in (
        ("metadata", None, "application/json", json.dumps(metadata).encode()),
        ("sentinel_worker.js", "sentinel_worker.js", "application/javascript+module", code),
    ):
        disposition = 'Content-Disposition: form-data; name="' + name + '"'
        if filename:
            disposition += '; filename="' + filename + '"'
        parts.append(("--" + boundary + "\r\n" + disposition + "\r\nContent-Type: " +
                      content_type + "\r\n\r\n").encode() + payload + b"\r\n")
    return b"".join(parts) + ("--" + boundary + "--\r\n").encode(), "multipart/form-data; boundary=" + boundary


def deploy(path, account_id=None):
    path = Path(path).expanduser().absolute()
    if path.is_symlink() or path.stat().st_nlink != 1:
        raise ValueError("review linked configuration before deployment")
    cfg = maplib.load_config(str(path))
    s = cfg.setdefault("sentinel", {})
    account = account_id or s.get("account_id") or os.environ.get("CF_ACCOUNT_ID")
    if not account or not re.fullmatch(r"[a-fA-F0-9]{32}", account):
        raise ValueError("set CF_ACCOUNT_ID or --account-id")
    api_env = s.get("api_token_env", "CF_API_TOKEN")
    key_env = s.get("drive_key_env", "AWH_DRIVE_KEY")
    if not os.environ.get(api_env) or not os.environ.get(key_env):
        raise ValueError("required environment: " + api_env + ", " + key_env)
    if s.get("account_id") and s["account_id"] != account:
        raise ValueError("use a separate config for another account")
    s["account_id"] = account
    name = s.get("worker_name") or "awh-map-" + hashlib.sha256(str(path).encode()).hexdigest()[:10]
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name):
        raise ValueError("invalid worker_name")
    s["worker_name"] = name
    base = "/accounts/" + account
    with maplib.instance_lock(cfg, "sentinel-setup"):
        # Fail before mutation if account onboarding is incomplete.
        subdomain = cf_request(cfg, base + "/workers/subdomain")["result"]["subdomain"]
        if not subdomain:
            raise ValueError("register the account workers.dev subdomain first")
        scripts = cf_request(cfg, base + "/workers/scripts")["result"]
        if any(row.get("id") == name for row in scripts) and s.get("managed_worker") != name:
            raise ValueError("worker name already exists; choose another worker_name")
        backup = path.parent / "backups" / ("sentinel-setup-" + uuid.uuid4().hex)
        backup.mkdir(parents=True)
        shutil.copy2(path, backup / path.name)
        namespaces = []
        page = 1
        while True:
            result = cf_request(cfg, base + "/storage/kv/namespaces?per_page=100&page=" + str(page))
            rows = result["result"]
            namespaces.extend(rows)
            if len(rows) < 100:
                break
            page += 1
        for which in ("targets", "results"):
            field = which + "_namespace_id"
            if s.get(field):
                if not any(row["id"] == s[field] for row in namespaces):
                    raise ValueError("configured namespace missing from account")
                continue
            title = name + "-" + which
            matches = [row for row in namespaces if row.get("title") == title]
            if len(matches) > 1:
                raise ValueError("ambiguous KV title; configure namespace id")
            row = matches[0] if matches else cf_request(cfg, base + "/storage/kv/namespaces",
                                                       method="POST", body={"title": title})["result"]
            s[field] = row["id"]
            maplib.write_json(path, cfg)  # persist each durable resource for retries
        metadata = {
            "main_module": "sentinel_worker.js", "compatibility_date": "2026-10-01",
            "bindings": [
                {"type": "kv_namespace", "name": "TARGETS", "namespace_id": s["targets_namespace_id"]},
                {"type": "kv_namespace", "name": "RESULTS", "namespace_id": s["results_namespace_id"]},
                {"type": "secret_text", "name": "DRIVE_KEY", "text": os.environ[key_env]},
            ],
        }
        body, content_type = multipart(metadata, (Path(__file__).resolve().parent / "sentinel_worker.js").read_bytes())
        script = base + "/workers/scripts/" + name
        # Persist ownership intent before upload: an interrupted upload may have succeeded.
        s["managed_worker"] = name
        maplib.write_json(path, cfg)
        cf_request(cfg, script, method="PUT", raw_body=body, content_type=content_type)
        cf_request(cfg, script + "/subdomain", method="POST",
                   body={"enabled": True, "previews_enabled": False})
        cf_request(cfg, script + "/schedules", method="PUT", body=[{"cron": "*/10 * * * *"}])
        s["worker_url"] = "https://" + name + "." + subdomain + ".workers.dev"
        s["enabled"] = True
        maplib.write_json(path, cfg)
        return {"deployed": True, "worker_url": s["worker_url"],
                "config": str(path), "next": "push your targets, drive 1, pull, clean, query"}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=os.environ.get("AWH_MAP_CONFIG", "config.json"))
    ap.add_argument("--account-id")
    args = ap.parse_args()
    try:
        maplib.emit(deploy(args.config, args.account_id))
        return 0
    except Exception as err:
        maplib.emit({"deployed": False, "error_type": type(err).__name__,
                   "next": "check CF_ACCOUNT_ID, CF_API_TOKEN, AWH_DRIVE_KEY, worker name and permissions; rerun with same config"})
        return 1


if __name__ == "__main__":
    sys.exit(main())
