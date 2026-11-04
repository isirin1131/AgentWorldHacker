#!/usr/bin/env python3
"""Offline integration tests; test workspaces move to the OS trash, never delete."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import clean
import collect
import host
import maplib
import query
import sentinel_pull
import sentinel_setup


class HostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workspace = Path(tempfile.mkdtemp(prefix="awh-mapping-test-"))

    @classmethod
    def tearDownClass(cls):
        trash = Path.home() / (".Trash" if sys.platform == "darwin" else ".local/share/Trash/files")
        trash.mkdir(parents=True, exist_ok=True)
        shutil.move(str(cls.workspace), str(trash / cls.workspace.name))

    def setUp(self):
        self.root = self.workspace / self._testMethodName
        self.path = self.root / "instance space" / "config.json"
        host.initialize(self.path, ["example.com"])
        self.cfg = maplib.load_config(str(self.path))

    def save(self):
        host.write_json(self.path, self.cfg)

    def event(self, when="2026-11-01T01:00:00Z"):
        return maplib.event("dns", "domain", "www.example.com", [
            {"predicate": "resolves_to", "value": {"ip": "8.8.8.8"}},
            {"predicate": "test_fact", "value": 1}], observed_at=when)

    def test_init_idempotent_paths_and_readonly_doctor(self):
        before = self.path.read_bytes()
        result = host.initialize(self.path, ["ignored.example"])
        self.assertFalse(result["created_config"])
        self.assertEqual(self.path.read_bytes(), before)
        command = [sys.executable, "-B", str(host.SCRIPTS / "host.py"), "doctor", "--config", str(self.path)]
        result = subprocess.run(command, cwd=self.workspace, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue(json.loads(result.stdout)["ok"])
        missing = self.root / "missing.json"
        self.assertFalse(host.doctor(str(missing))["ok"])
        self.assertFalse(missing.exists())
        self.assertFalse((self.workspace / "data").exists())

    def test_atomic_inbox_crash_recovery_and_observation_time(self):
        w = maplib.InboxWriter(self.cfg, "test")
        w.write(self.event())
        self.assertEqual(clean.clean_all(self.cfg), {})
        w.close()
        clean.clean_all(self.cfg)
        # Simulate commit succeeded but archival move was interrupted.
        path = Path(w.path)
        processed = path.parent.parent / "processed" / path.name
        shutil.move(str(processed), str(path))
        self.assertEqual(clean.clean_all(self.cfg)["already_processed"], 1)
        w = maplib.InboxWriter(self.cfg, "test")
        w.write(self.event("2020-01-01T00:00:00Z"))
        w.write([])
        w.write(dict(self.event(), subject={"type": "url", "value": [1]}))
        w.close()
        stats = clean.clean_all(self.cfg)
        self.assertEqual(stats["bad_schema"], 1)
        self.assertEqual(stats["bad_event"], 1)
        db = maplib.connect(self.cfg)
        self.assertEqual(db.execute("SELECT count(*) FROM facts").fetchone()[0], 2)
        first, last = db.execute("SELECT first_seen,last_seen FROM nodes WHERE value='www.example.com'").fetchone()
        self.assertEqual(first, "2020-01-01T00:00:00Z")
        self.assertEqual(last, "2026-11-01T01:00:00Z")
        db.close()

    def test_budget_atomic_and_pipeline_lock(self):
        self.cfg["budget"]["dns"]["cap"] = 1
        def spend(_):
            db = maplib.connect(self.cfg)
            try:
                return maplib.budget_check(db, self.cfg, "dns")
            finally:
                db.close()
        with redirect_stderr(io.StringIO()), ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(spend, range(2))), 1)
        with maplib.instance_lock(self.cfg):
            with self.assertRaises(OSError):
                with maplib.instance_lock(self.cfg):
                    self.fail("overlapping lock acquired")

    def fake_stage(self, path, script, args, timeout):
        cfg = maplib.load_config(str(path))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            if script == "clean.py":
                clean.clean_all(cfg)
                code = 0
            elif args[0] == "ct":
                code = collect.cmd_ct(cfg, argparse.Namespace(domains=[args[1]], sleep=0, no_sleep="--no-sleep" in args))
            elif args[0] == "dns":
                code = collect.cmd_dns(cfg, argparse.Namespace(domain=[args[2]], file=None, no_sleep="--no-sleep" in args))
            elif args[0] == "internetdb":
                code = collect.cmd_internetdb(cfg, argparse.Namespace(ip=[args[2]], file=None, no_sleep="--no-sleep" in args))
            else:
                self.fail("unexpected stage")
        return {"status": "ok" if code == 0 else "failed", "exit_code": code}

    def fake_http(self, url, **kwargs):
        if url.startswith("https://crt.sh"):
            return [{"name_value": "www.example.com\noutside.test", "not_before": "2026-01-01"}]
        if url.startswith("https://internetdb.shodan.io"):
            return {"ports": [443], "hostnames": ["www.example.com"]}
        self.fail("unexpected network destination")

    def test_end_to_end_free_pipeline_and_refresh(self):
        with patch.object(host, "stage", side_effect=self.fake_stage), \
             patch.object(maplib, "http_json", side_effect=self.fake_http), \
             patch.object(socket, "getaddrinfo", return_value=[(2, 1, 6, '', ('8.8.8.8', 0))]), \
             patch("time.sleep"):
            result = host.run_once(self.path)
            self.assertTrue(result["ok"], result)
            self.assertGreater(result["counts"]["edges"], 0)
            second = host.run_once(self.path)
            self.assertTrue(second["ok"])
            self.assertEqual(result["counts"], second["counts"])
            self.assertFalse(any(s["stage"] in ("ct", "dns", "internetdb") for s in second["stages"]))
        command = [sys.executable, "-B", str(host.SCRIPTS / "query.py"), "--config", str(self.path),
                   "history", "--type", "ip", "--value", "8.8.8.8"]
        result = subprocess.run(command, cwd=self.workspace, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ports_open", result.stdout)
        db = maplib.connect(self.cfg)
        self.assertEqual({r[0] for r in db.execute("SELECT source FROM budget")}, {"crtsh", "dns", "internetdb"})
        db.close()

    def test_failure_is_reported_and_raw_is_preserved(self):
        with patch.object(host, "stage", side_effect=self.fake_stage), \
             patch.object(maplib, "http_json", side_effect=TimeoutError), \
             patch.object(socket, "getaddrinfo", side_effect=socket.gaierror(socket.EAI_AGAIN, "temporary")), \
             patch("time.sleep"):
            result = host.run_once(self.path)
        self.assertFalse(result["ok"])
        self.assertIn("failed", [s["status"] for s in result["stages"]])
        self.assertEqual(len(list((Path(self.cfg["data_root"]) / "runs").glob("*.json"))), 1)

    def test_dns_records_negative_errors_and_filtered_addresses(self):
        cases = [
            ("ok.example.com", [(2, 1, 6, '', ('8.8.8.8', 0))], "resolved", 0),
            ("empty.example.com", [], "no_address", 0),
            ("noname.example.com", socket.gaierror(socket.EAI_NONAME, "not authoritative NXDOMAIN"), "no_address", 0),
            ("retry.example.com", socket.gaierror(socket.EAI_AGAIN, "temporary"), "temporary_error", 2),
            ("error.example.com", socket.gaierror(socket.EAI_FAIL, "failed"), "error", 2),
            ("private.example.com", [(2, 1, 6, '', ('10.0.0.1', 0))], "resolved", 0),
        ]
        for domain, answer, status, code in cases:
            kwargs = {"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer}
            with patch.object(socket, "getaddrinfo", **kwargs), patch("time.sleep"), redirect_stdout(io.StringIO()):
                self.assertEqual(collect.cmd_dns(self.cfg, argparse.Namespace(domain=[domain], file=None)), code)
            clean.clean_all(self.cfg)
        db = maplib.connect(self.cfg)
        facts = {name: json.loads(value) for name, value in db.execute(
            "SELECT n.value,f.value FROM facts f JOIN nodes n ON f.node_id=n.id WHERE predicate='dns_result'")}
        for domain, _, status, _ in cases:
            self.assertEqual(facts[domain]["status"], status)
        self.assertEqual(facts["private.example.com"]["addresses"], [])
        self.assertEqual(facts["private.example.com"]["filtered_addresses"], 1)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM edges").fetchone()[0], 1)
        db.close()

    def test_domain_evidence_keeps_history_separate_from_latest_outcome(self):
        w = maplib.InboxWriter(self.cfg, "test")
        for name in ("old.example.com", "missing.example.com", "stale.example.com", "example.com.attacker.test"):
            w.write(maplib.event("ct-crtsh", "domain", name, [{"predicate": "ct_seen", "value": {
                "not_after": "2018-01-01T00:00:00", "crtsh_id": 1}}]))
        def dns(name, status, addresses, when=None):
            w.write(maplib.event("dns", "domain", name,
                [{"predicate": "dns_result", "value": {"status": status, "addresses": addresses}}] +
                [{"predicate": "resolves_to", "value": {"ip": ip}} for ip in addresses], observed_at=when))
        dns("old.example.com", "resolved", ["8.8.8.8"], "2020-01-01T00:00:00Z")
        dns("old.example.com", "no_address", [])
        dns("stale.example.com", "resolved", ["1.1.1.1"], "2020-01-01T00:00:00Z")
        w.close()
        clean.clean_all(self.cfg)
        db = maplib.connect(self.cfg)
        output = io.StringIO()
        with redirect_stdout(output):
            query.cmd_domains(db, self.cfg, argparse.Namespace(domain="example.com", hours=24, limit=100, offset=0))
        items = {i["domain"]: i for i in json.loads(output.getvalue())["domains"]}
        self.assertEqual(set(items), {"example.com", "old.example.com", "missing.example.com", "stale.example.com"})
        self.assertEqual(items["example.com"]["dns_status"], "no_observation")
        self.assertEqual(items["old.example.com"]["dns"][0]["status"], "no_address")
        self.assertEqual(items["old.example.com"]["ct"][0]["value"]["not_after"], "2018-01-01T00:00:00")
        self.assertEqual(items["missing.example.com"]["dns_status"], "no_observation")
        self.assertEqual(items["stale.example.com"]["dns"][0]["freshness"], "stale")
        self.assertEqual(db.execute("SELECT COUNT(*) FROM edges").fetchone()[0], 2)
        db.close()
        # CLI works without changing the database; offset makes truncation explicit.
        result = subprocess.run([sys.executable, "-B", str(host.SCRIPTS / "query.py"), "domains",
            "--domain", "example.com", "--config", str(self.path), "--limit", "1", "--offset", "1"],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["has_more"])

    def test_unobserved_root_is_explicit_without_creating_nodes(self):
        db = maplib.connect(self.cfg)
        output = io.StringIO()
        with redirect_stdout(output):
            query.cmd_domains(db, self.cfg, argparse.Namespace(domain="example.com", hours=24, limit=100, offset=0))
        result = json.loads(output.getvalue())
        self.assertEqual(result["domains"], [{"domain": "example.com", "ct": [], "dns": [], "dns_status": "no_observation"}])
        self.assertEqual(db.execute("SELECT COUNT(*) FROM nodes").fetchone()[0], 0)
        db.close()

    def test_new_negative_dns_does_not_enrich_historical_ip(self):
        self.cfg["pipeline"].update(ct_enabled=False)
        self.save()
        w = maplib.InboxWriter(self.cfg, "test")
        w.write(maplib.event("dns", "domain", "example.com", [
            {"predicate": "resolves_to", "value": {"ip": "8.8.8.8"}},
            {"predicate": "dns_result", "value": {"status": "resolved", "addresses": ["8.8.8.8"]}}]))
        w.close()
        clean.clean_all(self.cfg)
        with patch.object(host, "stage", side_effect=self.fake_stage), \
             patch.object(socket, "getaddrinfo", side_effect=socket.gaierror(socket.EAI_NONAME, "no address")), \
             patch.object(maplib, "http_json") as http, patch("time.sleep"):
            result = host.run_once(self.path)
        self.assertTrue(result["ok"], result)
        http.assert_not_called()
        db = maplib.connect(self.cfg)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM edges").fetchone()[0], 1)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM facts WHERE predicate='dns_result'").fetchone()[0], 2)
        db.close()

    def test_optional_sentinel_does_not_block_base_pipeline(self):
        self.cfg["sentinel"]["enabled"] = True
        self.save()
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(host, "stage", side_effect=self.fake_stage), \
             patch.object(maplib, "http_json", side_effect=self.fake_http), \
             patch.object(socket, "getaddrinfo", return_value=[(2, 1, 6, '', ('8.8.8.8', 0))]), \
             patch("time.sleep") as sleep:
            diagnosis = host.doctor(str(self.path))
            self.assertTrue(diagnosis["base_ok"])
            self.assertFalse(diagnosis["ok"])
            result = host.run_once(self.path)
        self.assertFalse(result["ok"])
        self.assertGreater(result["counts"]["facts"], 0)
        self.assertTrue(any(s["stage"] == "sentinel-pull" and s["status"] == "blocked" for s in result["stages"]))
        # Two DNS targets have one scheduler-owned delay, with none inside the collectors.
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.2])

    def test_pull_only_does_not_require_drive_configuration(self):
        self.cfg["pipeline"]["domains"] = []
        self.cfg["sentinel"].update(enabled=True, account_id="a"*32, results_namespace_id="b"*32)
        self.save()
        with patch.dict(os.environ, {"CF_API_TOKEN": "fixture"}, clear=True), \
             patch.object(host, "stage", return_value={"status": "ok", "exit_code": 0}) as stage:
            self.assertTrue(host.doctor(str(self.path))["ok"])
            self.assertTrue(host.run_once(self.path)["ok"])
        self.assertTrue(any(c.args[1] == "sentinel_pull.py" and c.args[2] == ["--pull"] for c in stage.call_args_list))

    def test_internetdb_errors_still_obey_standalone_interval(self):
        with patch.object(maplib, "http_json", side_effect=TimeoutError), \
             patch("time.sleep") as sleep, redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(collect.cmd_internetdb(self.cfg,
                argparse.Namespace(ip=["8.8.8.8", "1.1.1.1"], file=None)), 2)
        sleep.assert_called_once_with(1.2)

    def test_domain_query_keeps_sources_and_resolvers_separate(self):
        w = maplib.InboxWriter(self.cfg, "test")
        for source in ("ct-crtsh", "another-ct"):
            w.write(maplib.event(source, "domain", "example.com", [{"predicate": "ct_seen", "value": {"id": source}}]))
        for source, resolver, status, when in [
            ("dns", "system", "resolved", "2020-01-01T00:00:00Z"),
            ("dns", "system", "no_address", None),
            ("dns", "other-resolver", "resolved", None),
            ("passive-dns", "third-vantage", "resolved", None)]:
            w.write(maplib.event(source, "domain", "example.com", [{"predicate": "dns_result",
                "value": {"resolver": resolver, "status": status, "addresses": []}}], observed_at=when))
        w.close(); clean.clean_all(self.cfg)
        db = maplib.connect(self.cfg); output = io.StringIO()
        with redirect_stdout(output):
            query.cmd_domains(db, self.cfg, argparse.Namespace(domain="example.com", hours=24, limit=100, offset=0))
        db.close()
        item = json.loads(output.getvalue())["domains"][0]
        self.assertEqual(len(item["ct"]), 2)
        self.assertEqual(len(item["dns"]), 3)
        system = next(e for e in item["dns"] if e["value"]["resolver"] == "system")
        self.assertEqual(system["status"], "no_address")

    def enable_requests(self, source, cap=10):
        self.cfg["budget"][source] = {"unit": "request", "period": "day", "cap": cap}

    def test_request_budget_blocks_legacy_units_exhaustion_and_unit_relabel(self):
        self.cfg["budget"]["fofa"] = {"unit": "point", "period": "day", "cap": 100}
        with patch.object(maplib, "http_json") as http:
            with self.assertRaises(ValueError):
                collect.request_json(self.cfg, "fofa", "https://unused.test")
            http.assert_not_called()
        self.enable_requests("fofa", 1)
        with patch.object(maplib, "http_json", return_value={}) as http, redirect_stderr(io.StringIO()):
            collect.request_json(self.cfg, "fofa", "https://unused.test")
            with self.assertRaises(ValueError):
                collect.request_json(self.cfg, "fofa", "https://unused.test")
            self.assertEqual(http.call_count, 1)
            self.assertEqual(http.call_args.kwargs["retries"], 1)
        self.cfg["budget"]["fofa"]["unit"] = "point"
        db = maplib.connect(self.cfg)
        with self.assertRaises(ValueError):
            maplib.budget_check(db, self.cfg, "fofa")
        self.assertEqual(db.execute("SELECT unit,spent FROM budget WHERE source='fofa'").fetchone(), ("request", 1))
        db.close()

    def test_zoomeye_v2_rows_empty_and_schema_error(self):
        self.enable_requests("zoomeye")
        args = argparse.Namespace(query="domain=example.com", size=1, page=1)
        response = {"code": 60000, "total": 2, "data": [{"ip": "8.8.8.8", "port": 443,
            "domain": "a.example.com", "url": "https://a.example.com/", "title": ["Site A"],
            "protocol": "tcp", "update_time": "2025-01-01T00:00:00"}]}
        with patch.dict(os.environ, {"ZOOMEYE_API_KEY": "fixture"}), redirect_stdout(io.StringIO()), \
             patch.object(maplib, "http_json", return_value=response) as http:
            collect.cmd_zoomeye(self.cfg, args)
            self.assertEqual(http.call_args.kwargs["body"]["pagesize"], 1)
            self.assertIn("update_time", http.call_args.kwargs["body"]["fields"])
        self.assertEqual(clean.clean_all(self.cfg)["events"], 1)
        db = maplib.connect(self.cfg)
        value = json.loads(db.execute("SELECT value FROM facts WHERE predicate='service_observation'").fetchone()[0])
        self.assertEqual(value["title"], ["Site A"])
        self.assertEqual(value["source_observed_at"], "2025-01-01T00:00:00")
        db.close()
        with patch.dict(os.environ, {"ZOOMEYE_API_KEY": "fixture"}), redirect_stdout(io.StringIO()), \
             patch.object(maplib, "http_json", return_value={"code": 60000, "data": [], "total": 0}):
            collect.cmd_zoomeye(self.cfg, args)
        with patch.dict(os.environ, {"ZOOMEYE_API_KEY": "fixture"}), \
             patch.object(maplib, "http_json", return_value={"code": 60000, "matches": []}):
            with self.assertRaises(ValueError):
                collect.cmd_zoomeye(self.cfg, args)

    def test_fofa_shared_ip_keeps_distinct_website_titles(self):
        self.enable_requests("fofa")
        response = {"error": False, "results": [
            ["8.8.8.8", "443", "https://a.example.com/", "Site A"],
            ["8.8.8.8", "8443", "https://b.example.com:8443/", "Site B"]]}
        with patch.dict(os.environ, {"FOFA_KEY": "fixture"}), redirect_stdout(io.StringIO()), \
             patch.object(maplib, "http_json", return_value=response):
            collect.cmd_fofa(self.cfg, argparse.Namespace(query="fixture", size=2))
        clean.clean_all(self.cfg)
        db = maplib.connect(self.cfg)
        rows = db.execute("SELECT n.type,n.value,f.value FROM facts f JOIN nodes n ON f.node_id=n.id").fetchall()
        self.assertEqual({(t, url, json.loads(v)["title"], json.loads(v)["port"]) for t, url, v in rows}, {
            ("url", "https://a.example.com/", "Site A", 443),
            ("url", "https://b.example.com:8443/", "Site B", 8443)})
        db.close()

    def test_urlscan_search_cursor_and_result_projection(self):
        self.enable_requests("urlscan")
        scan_id = "00000000-0000-4000-8000-000000000001"
        row = {"task": {"uuid": scan_id, "url": "https://example.com/?fixture=omit", "time": "2025-01-01T00:00:00Z"},
               "page": {"url": "https://www.example.com/", "title": "Example", "ip": "8.8.8.8"},
               "sort": [123, scan_id], "lists": {"domains": ["cdn.example.com"], "ips": ["8.8.8.8"],
               "urls": ["https://cdn.example.com/file.js?fixture=omit"]}, "data": {"cookies": ["fixture-cookie"]}}
        args = argparse.Namespace(query="page.domain:example.com", result=None, size=1, search_after="1,previous")
        output = io.StringIO()
        with patch.object(maplib, "http_json", return_value={"results": [row], "total": 4, "has_more": False}) as http, redirect_stdout(output):
            collect.cmd_urlscan(self.cfg, args)
        summary = json.loads(output.getvalue())
        self.assertTrue(summary["possibly_more"])
        self.assertEqual(summary["next_search_after"], "123," + scan_id)
        self.assertIn("search_after=1%2Cprevious", http.call_args.args[0])
        with patch.object(maplib, "http_json", return_value=row) as http, redirect_stdout(io.StringIO()):
            collect.cmd_urlscan(self.cfg, argparse.Namespace(result=scan_id))
            self.assertTrue(http.call_args.args[0].endswith("/result/" + scan_id + "/"))
        clean.clean_all(self.cfg)
        db = maplib.connect(self.cfg)
        values = [r[0] for r in db.execute("SELECT value FROM facts")]
        db.close()
        self.assertEqual(len(values), 2)
        self.assertTrue(all("fixture-cookie" not in v and "fixture=omit" not in v for v in values))
        self.assertEqual(json.loads(values[0])["contacted_domains"], ["cdn.example.com"])

    def test_ripestat_and_censys_lookup_keep_association_and_time(self):
        self.enable_requests("ripestat"); self.enable_requests("censys")
        with patch.object(maplib, "http_json", return_value={"status": "ok", "time": "2025-01-01T00:00:00Z",
                "data": {"asns": [15169], "prefix": "8.8.8.0/24"}}), redirect_stdout(io.StringIO()):
            collect.cmd_ripestat(self.cfg, argparse.Namespace(ip="8.8.8.8"))
        samples = [
            ("host", "8.8.8.8", {"ip": "8.8.8.8", "services": [{"port": 443, "protocol": "HTTP", "scan_time": "2025-01-01T00:00:00Z"}]}),
            ("webproperty", "example.com:8443", {"scan_time": "2025-01-01T00:00:00Z", "endpoints": [
                {"ip": "8.8.8.8", "path": "/", "http": {"status_code": 200, "html_title": "Example", "body": "omit"}}]}),
            ("certificate", "a"*64, {"fingerprint_sha256": "a"*64, "names": ["example.com"],
                "modified_at": "2025-01-01T00:00:00Z", "parsed": {"validity_period": {"not_after": "2026-01-01"}}})]
        for kind, asset, resource in samples:
            with patch.dict(os.environ, {"CENSYS_PAT": "fixture"}), redirect_stdout(io.StringIO()), \
                 patch.object(maplib, "http_json", return_value={"result": {"resource": resource}}) as http:
                collect.cmd_censys(self.cfg, argparse.Namespace(type=kind, value=asset))
                self.assertIn("/asset/" + kind + "/", http.call_args.args[0])
        clean.clean_all(self.cfg)
        db = maplib.connect(self.cfg)
        rows = {v["asset_type"]: v for r in db.execute("SELECT value FROM facts WHERE predicate='asset_lookup'")
                for v in [json.loads(r[0])]}
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows["host"]["services"][0]["scan_time"], "2025-01-01T00:00:00Z")
        self.assertEqual(rows["webproperty"]["asset_id"], "example.com:8443")
        self.assertEqual(rows["webproperty"]["source_observed_at"], "2025-01-01T00:00:00Z")
        self.assertEqual(rows["webproperty"]["endpoints"][0]["ip"], "8.8.8.8")
        self.assertEqual(rows["webproperty"]["endpoints"][0]["http"]["status_code"], 200)
        self.assertNotIn("body", rows["webproperty"]["endpoints"][0]["http"])
        self.assertEqual(rows["certificate"]["certificate"]["names"], ["example.com"])
        self.assertEqual(rows["certificate"]["certificate"]["validity_period"]["not_after"], "2026-01-01")
        self.assertEqual(rows["certificate"]["certificate"]["modified_at"], "2025-01-01T00:00:00Z")
        self.assertIsNone(rows["certificate"]["source_observed_at"])
        db.close()

    def test_ip_urls_and_webproperties_do_not_create_domain_nodes(self):
        event = collect.service_event("fofa", {"ip": "1.1.1.1", "host": "https://1.1.1.1:443", "port": 443})
        self.assertIsNone(event["claims"][0]["value"]["domain"])
        collect.write_events(self.cfg, "fofa", [event])
        self.enable_requests("censys")
        with patch.dict(os.environ, {"CENSYS_PAT": "fixture"}), redirect_stdout(io.StringIO()), \
             patch.object(maplib, "http_json", return_value={"result": {"resource": {"hostname": "1.1.1.1", "port": 443}}}):
            collect.cmd_censys(self.cfg, argparse.Namespace(type="webproperty", value="1.1.1.1:443"))
        clean.clean_all(self.cfg)
        db = maplib.connect(self.cfg)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM nodes WHERE type='domain'").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT n.type,n.value FROM edges e JOIN nodes n ON n.id=e.dst").fetchone(), ("ip", "1.1.1.1"))
        db.close()

    def test_http_json_post_serializes_body_once(self):
        with patch("urllib.request.urlopen") as opener:
            opener.return_value.__enter__.return_value.read.return_value = b'{"code":60000,"data":[]}'
            maplib.http_json("https://api.example.test", body={"pagesize": 1}, retries=1)
            request = opener.call_args.args[0]
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(json.loads(request.data), {"pagesize": 1})

    def test_sentinel_pull_retains_remote_and_deduplicates(self):
        self.cfg["sentinel"].update(account_id="a"*32, results_namespace_id="b"*32)
        def api(cfg, path, **kwargs):
            self.assertNotIn("method", kwargs)
            if "/keys?" in path:
                return {"result": [{"name": "sentinel/batch/one"}], "result_info": {}}
            return [self.event()]
        with patch.object(sentinel_pull, "cf_request", side_effect=api), redirect_stdout(io.StringIO()):
            sentinel_pull.pull(self.cfg)
            sentinel_pull.pull(self.cfg)
            clean.clean_all(self.cfg)
            sentinel_pull.pull(self.cfg)
        db = maplib.connect(self.cfg)
        self.assertEqual(db.execute("SELECT count(*) FROM facts").fetchone()[0], 1)
        db.close()

    def test_launchd_schedule_uses_absolute_paths(self):
        result = host.scheduler(self.path, "launchd", 3600)
        with open(result["files"][0], "rb") as fh:
            job = plistlib.load(fh)
        self.assertEqual(job["ProgramArguments"][-1], str(self.path))
        self.assertEqual(job["ProgramArguments"][2], str(host.SCRIPTS / "host.py"))
        self.assertFalse(result["installed"])

    def test_windows_schedule_quotes_shell_metacharacters(self):
        path = self.root / "A&B" / "config.json"
        host.initialize(path, [])
        result = host.scheduler(path, "windows", 3600)
        self.assertIn('"' + str(path) + '"', Path(result["files"][0]).read_text())

    def test_budgeted_http_has_one_attempt(self):
        seen = []
        def failing(url, **kwargs):
            seen.append(kwargs["retries"])
            raise TimeoutError
        with patch.object(maplib, "http_json", side_effect=failing), redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(collect.cmd_ct(self.cfg, argparse.Namespace(domains=["example.com"], sleep=0)), 2)
            self.assertEqual(collect.cmd_internetdb(self.cfg, argparse.Namespace(ip=["8.8.8.8"], file=None)), 2)
        self.assertEqual(seen, [1, 1])

    def test_budget_query_uses_utc_in_any_host_timezone(self):
        db = maplib.connect(self.cfg)
        self.assertTrue(maplib.budget_check(db, self.cfg, "dns"))
        db.close()
        command = [sys.executable, "-B", str(host.SCRIPTS / "query.py"), "--config", str(self.path), "budget"]
        for timezone in ("Pacific/Kiritimati", "Etc/GMT+12"):
            result = subprocess.run(command, env=dict(os.environ, TZ=timezone), capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            row = next(r for r in json.loads(result.stdout)["rows"] if r["source"] == "dns")
            self.assertEqual(row["spent"], 1)

    def test_deploy_resumes_and_never_persists_secrets(self):
        state = {"namespaces": [], "script": False, "fail_schedule": True, "creates": 0}
        def api(cfg, path, method="GET", body=None, **kwargs):
            if path.endswith("/workers/subdomain"):
                return {"result": {"subdomain": "fixture"}}
            if path.endswith("/workers/scripts"):
                return {"result": [{"id": cfg["sentinel"]["worker_name"]}] if state["script"] else []}
            if "/storage/kv/namespaces" in path:
                if method == "POST":
                    row = {"id": str(len(state["namespaces"]) + 1) * 32, "title": body["title"]}
                    state["namespaces"].append(row)
                    state["creates"] += 1
                    return {"result": row}
                return {"result": state["namespaces"]}
            if path.endswith("/schedules"):
                if state["fail_schedule"]:
                    state["fail_schedule"] = False
                    raise RuntimeError("fixture interruption")
            elif "/workers/scripts/" in path and not path.endswith("/subdomain"):
                self.assertIn(b'application/javascript+module', kwargs["raw_body"])
                state["script"] = True
            return {"success": True, "result": {}}
        with patch.dict(os.environ, {"CF_API_TOKEN": "fixture-token", "AWH_DRIVE_KEY": "fixture-drive"}), \
             patch.object(sentinel_setup, "cf_request", side_effect=api):
            with self.assertRaises(RuntimeError):
                sentinel_setup.deploy(self.path, "a"*32)
            result = sentinel_setup.deploy(self.path, "a"*32)
        self.assertTrue(result["deployed"])
        self.assertEqual(state["creates"], 2)
        self.assertNotIn("fixture-token", self.path.read_text())
        self.assertNotIn("fixture-drive", self.path.read_text())


if __name__ == "__main__":
    unittest.main()
