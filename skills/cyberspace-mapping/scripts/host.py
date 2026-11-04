#!/usr/bin/env python3
"""Host bootstrap, diagnostics, bounded pipeline and scheduler artifacts (stdlib)."""
import argparse
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid

import maplib
from maplib import emit, write_json

SCRIPTS = Path(__file__).resolve().parent
TABLES = {"nodes", "edges", "facts", "budget", "processed_files", "refresh_state"}


def initialize(path, domains):
    path = Path(path).expanduser().absolute()
    created = not path.exists()
    if created:
        cfg = json.loads((SCRIPTS.parent / "assets/config.example.json").read_text())
        seeds = sorted(set(filter(None, (maplib.norm_domain(d) for d in domains))))
        if len(seeds) != len(set(domains)):
            # Normalized duplicates are fine; invalid inputs are not.
            if any(not maplib.norm_domain(d) for d in domains):
                raise ValueError("invalid seed domain")
        cfg["pipeline"]["domains"] = seeds
        import hashlib
        cfg["sentinel"]["worker_name"] = "awh-map-" + hashlib.sha256(str(path).encode()).hexdigest()[:10]
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
            fh.write("\n")
    cfg = maplib.load_config(str(path))
    db = maplib.connect(cfg)
    db.close()
    return {"initialized": True, "created_config": created,
            "existing_config_preserved": not created,
            "config": str(path), "database": maplib.db_path(cfg),
            "seed_count": len(cfg.get("pipeline", {}).get("domains", [])),
            "next": "doctor, then run; set pipeline.domains before live collection"}


def doctor(path):
    """Read-only: missing configuration/database must not silently initialize."""
    checks = {"python": sys.version_info >= (3, 9),
              "sqlite": sqlite3.sqlite_version_info >= (3, 24)}
    notes = []
    try:
        cfg = maplib.load_config(path)
        checks["config"] = True
    except (OSError, ValueError, TypeError):
        return {"ok": False, "checks": dict(checks, config=False),
                "next": "host.py init --config PATH"}
    p = cfg.get("pipeline", {})
    domains = p.get("domains", [])
    checks["pipeline"] = (isinstance(domains, list)
        and all(isinstance(d, str) and maplib.norm_domain(d) == d for d in domains)
        and all(isinstance(p.get(k), int) and not isinstance(p[k], bool) and p[k] > 0
                for k in ("max_domains", "max_ips", "refresh_hours", "stage_timeout_seconds")))
    if not domains:
        notes.append("pipeline.domains is empty; only existing inbox/sentinel can run")
    checks["data_directory"] = Path(cfg["data_root"]).is_dir()
    checks["data_writable"] = os.access(cfg["data_root"], os.W_OK)
    checks["database"] = False
    database = Path(maplib.db_path(cfg))
    if database.is_file():
        try:
            with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                checks["database"] = TABLES <= tables and db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        except sqlite3.Error:
            pass
    pending = len(list((Path(cfg["data_root"]) / "inbox").glob("*.pending")))
    if pending:
        notes.append("incomplete inbox batches retained; inspect only after writers stop")
    s = cfg.get("sentinel", {})
    sentinel = {"enabled": bool(s.get("enabled")),
                "configured": all(s.get(k) and "REPLACE" not in s[k]
                                  for k in ("account_id", "targets_namespace_id", "results_namespace_id", "worker_url"))}
    # Report names/presence only. Never print environment values or full config.
    sentinel["environment"] = {n: bool(os.environ.get(n)) for n in
        (s.get("api_token_env", "CF_API_TOKEN"), s.get("drive_key_env", "AWH_DRIVE_KEY"))}
    sentinel["pull_ready"] = bool(s.get("account_id") and s.get("results_namespace_id")
        and sentinel["environment"][s.get("api_token_env", "CF_API_TOKEN")])
    sentinel["drive_ready"] = bool(s.get("worker_url")
        and sentinel["environment"][s.get("drive_key_env", "AWH_DRIVE_KEY")])
    base_ok = all(checks.values())
    if s.get("enabled"):
        checks["sentinel"] = sentinel["pull_ready"] and (
            not s.get("drive_runs_per_cycle", 0) or sentinel["drive_ready"])
    return {"ok": all(checks.values()), "base_ok": base_ok, "checks": checks, "notes": notes,
            "pending_batches": pending, "sentinel": sentinel,
            "scheduler_tools": {x: bool(shutil.which(x)) for x in ("systemctl", "launchctl", "schtasks")}}


def stage(path, script, args, timeout):
    """One child per bounded stage; never persist raw HTTP/credential errors."""
    command = [sys.executable, "-B", str(SCRIPTS / script), "--config", str(path)] + args
    started = time.monotonic()
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        status = "ok" if result.returncode == 0 else "failed"
        summary = {"status": status, "exit_code": result.returncode}
    except subprocess.TimeoutExpired:
        summary = {"status": "timeout"}
    summary["seconds"] = round(time.monotonic() - started, 2)
    return summary


def due(db, source, values, hours, limit):
    last = dict(db.execute("SELECT value,attempted_at FROM refresh_state WHERE source=?", (source,)))
    cutoff = time.time() - hours * 3600
    return sorted({v for v in values if last.get(v, 0) < cutoff},
                  key=lambda v: (last.get(v, 0), v))[:limit]


def run_once(path):
    path = Path(path).expanduser().absolute()
    cfg = maplib.load_config(str(path))
    p = cfg.get("pipeline", {})
    report = {"run_id": uuid.uuid4().hex, "started_at": maplib.iso_now(), "stages": []}
    timeout = int(p.get("stage_timeout_seconds", 180))
    diagnosis = doctor(str(path))
    if not diagnosis.get("base_ok", False):
        raise ValueError("doctor failed; fix reported checks before run")
    with maplib.instance_lock(cfg):
        db = maplib.connect(cfg)
        try:
            def step(script, args, label):
                result = stage(path, script, args, timeout)
                report["stages"].append(dict(stage=label, **result))
                return result["status"] == "ok"

            def clean():
                if not step("clean.py", [], "clean"):
                    raise RuntimeError("clean stage failed; raw data retained")

            def collect(source, values, argument, limit):
                for index, value in enumerate(due(db, source, values, p["refresh_hours"], limit)):
                    if index:
                        time.sleep(5 if source == "ct" else cfg.get(source, {}).get("sleep_seconds", 1.2))
                    # Failed targets retry on a later refresh; no tight error loop.
                    db.execute("INSERT INTO refresh_state VALUES(?,?,?) ON CONFLICT(source,value) "
                               "DO UPDATE SET attempted_at=excluded.attempted_at", (source, value, time.time()))
                    db.commit()
                    args = [source] + ([argument] if argument else []) + [value, "--no-sleep"]
                    step("collect.py", args, source)

            clean()  # recover completed inbox batches from interrupted runs
            seeds = p["domains"]
            if seeds:
                if p.get("ct_enabled", True):
                    collect("ct", seeds, None, p["max_domains"])
                    clean()
                domains = [r[0] for r in db.execute("SELECT value FROM nodes WHERE type='domain'")
                           if any(r[0] == s or r[0].endswith("." + s) for s in seeds)]
                selected = sorted(set(seeds + domains))
                collect("dns", selected, "--domain", p["max_domains"])
                clean()
                # Latest DNS outcome owns current addresses; graph edges are history.
                cutoff = datetime.fromtimestamp(time.time() - p["refresh_hours"] * 3600,
                                                timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                ips = []
                for domain, value in db.execute("SELECT n.value,f.value FROM facts f "
                        "JOIN nodes n ON f.node_id=n.id WHERE n.type='domain' "
                        "AND f.predicate='dns_result' AND f.source='dns' AND f.observed_at>=? "
                        "AND f.id=(SELECT latest.id FROM facts latest WHERE latest.node_id=n.id "
                        "AND latest.predicate='dns_result' AND latest.source='dns' "
                        "ORDER BY latest.observed_at DESC,latest.id DESC LIMIT 1)", (cutoff,)):
                    if any(domain == s or domain.endswith("." + s) for s in seeds):
                        result = json.loads(value)
                        if result.get("status") == "resolved":
                            ips.extend(ip for ip in result.get("addresses", [])
                                       if ipaddress.ip_address(ip).is_global)
                collect("internetdb", ips, "--ip", p["max_ips"])
                clean()
            s = cfg.get("sentinel", {})
            if s.get("enabled"):
                def optional(mode, args):
                    if diagnosis["sentinel"][mode + "_ready"]:
                        step("sentinel_pull.py", args, "sentinel-" + mode)
                    else:
                        report["stages"].append({"stage": "sentinel-" + mode,
                            "status": "blocked", "reason": "missing configuration or environment"})
                if s.get("drive_runs_per_cycle", 0):
                    optional("drive", ["--drive", str(s["drive_runs_per_cycle"])])
                optional("pull", ["--pull"])
                clean()
            report["counts"] = {t: db.execute("SELECT COUNT(*) FROM " + t).fetchone()[0]
                                for t in ("nodes", "edges", "facts")}
        except Exception as err:
            report["error_type"] = type(err).__name__
        finally:
            db.close()
            report["finished_at"] = maplib.iso_now()
            report["ok"] = "error_type" not in report and all(s["status"] == "ok" for s in report["stages"])
            write_json(Path(cfg["data_root"]) / "runs" / (report["run_id"] + ".json"), report)
    return report


def scheduler(path, kind, interval):
    """Produce reviewable per-user service files; caller installs them explicitly."""
    if interval < 60:
        raise ValueError("interval must be at least 60 seconds")
    path = Path(path).expanduser().absolute()
    cfg = maplib.load_config(str(path))
    folder = Path(cfg["data_root"]) / "scheduler"
    folder.mkdir(parents=True, exist_ok=True)
    import hashlib
    ident = "awh-map-" + hashlib.sha256(str(path).encode()).hexdigest()[:10]
    command = [sys.executable, "-B", str(SCRIPTS / "host.py"), "run", "--config", str(path)]
    if kind == "launchd":
        dest = folder / (ident + ".plist")
        value = {"Label": ident, "ProgramArguments": command, "StartInterval": interval,
                 "RunAtLoad": True, "WorkingDirectory": str(path.parent),
                 "StandardOutPath": str(folder / "stdout.log"),
                 "StandardErrorPath": str(folder / "stderr.log")}
        with dest.open("wb") as fh:
            plistlib.dump(value, fh)
        install = ["launchctl", "bootstrap", "gui/" + str(os.getuid()), str(dest)]
        files = [str(dest)]
    elif kind == "systemd":
        # systemd has its own quoting and percent specifier syntax.
        quote = lambda s: '"' + s.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'
        service = folder / (ident + ".service")
        timer = folder / (ident + ".timer")
        service.write_text("[Unit]\nDescription=AWH mapping cycle\n[Service]\nType=oneshot\nExecStart=" +
                           " ".join(map(quote, command)) + "\n", encoding="utf-8")
        timer.write_text("[Unit]\nDescription=AWH mapping timer\n[Timer]\nOnBootSec=1min\n" +
                         "OnUnitInactiveSec=" + str(interval) + "s\nUnit=" + ident +
                         ".service\n[Install]\nWantedBy=timers.target\n", encoding="utf-8")
        files = [str(service), str(timer)]
        install = ["systemctl", "--user", "link", *files]
    else:
        dest = folder / (ident + ".cmd")
        if any(c in arg for arg in command for c in ('%', '"', '\n', '\r')):
            raise ValueError("Windows scheduler paths must not contain percent/quote/newline")
        line = " ".join('"' + arg + '"' for arg in command)
        dest.write_text('@echo off\r\n' + line + '\r\n', encoding="utf-8")
        files = [str(dest)]
        install = ["schtasks", "/Create", "/SC", "MINUTE", "/MO", str((interval + 59) // 60),
                   "/TN", ident, "/TR", '"' + str(dest) + '"']
    return {"files": files, "install_argv": install,
            "enable_argv": ["systemctl", "--user", "enable", "--now", ident + ".timer"] if kind == "systemd" else [],
            "installed": False, "note": "scheduler environment must supply enabled source credentials"}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("init", "doctor", "run", "serve", "schedule"):
        p = sub.add_parser(name)
        p.add_argument("--config", default=os.environ.get("AWH_MAP_CONFIG", "config.json"))
        if name == "init":
            p.add_argument("--domain", action="append", default=[])
        if name in ("serve", "schedule"):
            p.add_argument("--interval", type=int, default=3600)
        if name == "schedule":
            p.add_argument("--kind", choices=("launchd", "systemd", "windows"), required=True)
    args = ap.parse_args()
    try:
        if args.cmd == "init":
            result = initialize(args.config, args.domain)
        elif args.cmd == "doctor":
            result = doctor(args.config)
        elif args.cmd == "schedule":
            result = scheduler(args.config, args.kind, args.interval)
        elif args.cmd == "serve":
            if args.interval < 60:
                raise ValueError("interval must be at least 60 seconds")
            while True:
                emit(run_once(args.config))
                time.sleep(args.interval)
        else:
            result = run_once(args.config)
        emit(result)
        return 0 if result.get("ok", True) else 1
    except KeyboardInterrupt:
        return 130
    except Exception as err:
        # Exception strings can contain HTTP URLs; keep diagnostics secret-free.
        emit({"ok": False, "error_type": type(err).__name__,
              "next": "check config path, doctor output and data/runs; another run may hold the lock"})
        return 1


if __name__ == "__main__":
    sys.exit(main())
