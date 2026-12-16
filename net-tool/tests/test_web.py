"""HTTP and job regressions for isolated YAML proxy stability tests.

All Mihomo processes and Internet probes are mocked.  The HTTP server used by
these tests listens only on an ephemeral loopback port.
"""

from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock, patch

import app
from clash_health import api, core
from clash_health.core import HealthError, ProbeResult


SECRET = "00000000-0000-0000-0000-000000000079"
PUBLIC_KEY = "fixture-public-key-private-to-upload"
YAML = f"""
mixed-port: 7890
mode: rule
proxies:
  - name: TOKYO
    type: vless
    server: 8.8.8.8
    port: 8443
    uuid: {SECRET}
    network: tcp
    tls: true
    flow: xtls-rprx-vision
    servername: www.microsoft.com
    reality-opts:
      public-key: {PUBLIC_KEY}
      short-id: fixture-short-id
rules:
  - MATCH,DIRECT
"""
EXPECTED_IP = "8.8.4.4"


def payload(**overrides):
    return {"kind": "stability", "yaml": YAML, "node": "TOKYO",
            "expected_ip": EXPECTED_IP, "urls": ["https://example.test/check"],
            "duration_minutes": 1, "interval": 1, "timeout": 1,
            "exit_interval": 60, **overrides}


def fake_probe(url, proxy, timeout):
    return ProbeResult(api._timestamp(), url, proxy, True, 204, 12.5, 0)


class ManagerFixture:
    def setUp(self):
        self.manager = api.JobManager()
        self.find_patch = patch.object(api, "find_mihomo", return_value=Path("fixture-mihomo.exe"))
        self.find_patch.start()

    def tearDown(self):
        self.manager.close()
        self.find_patch.stop()

    def short_options(self, **changes):
        return {**api._validate(payload()), "duration_seconds": .045, "interval": .01,
                "timeout": .03, "exit_interval": 300, **changes}

    @contextmanager
    def environment(self, *, options=None, probe=fake_probe, exit_ip=EXPECTED_IP):
        runtime = Mock()
        runtime.proxy = "http://127.0.0.1:54321"
        runtime.start.return_value = runtime
        options = options or self.short_options()
        with patch.object(api, "_validate", side_effect=lambda _: copy.deepcopy(options)), \
                patch.object(api, "IsolatedMihomo", return_value=runtime), \
                patch.object(api, "strict_probe", side_effect=probe) as probes, \
                patch.object(api, "request_exit_ip", side_effect=exit_ip if isinstance(exit_ip, list)
                             else lambda *_: exit_ip) as exits:
            yield runtime, probes, exits

    def wait_for_terminal(self, job_id, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            snapshot = self.manager.snapshot(job_id)
            if snapshot["state"] in {"completed", "cancelled", "failed"}:
                return snapshot
            time.sleep(.003)
        self.fail("stability job did not terminate")

    def assert_no_uploaded_secrets(self, value):
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        for secret in (SECRET, PUBLIC_KEY, "fixture-short-id", "MATCH,DIRECT"):
            self.assertNotIn(secret, text)


class StabilityValidationTests(ManagerFixture, unittest.TestCase):
    def test_defaults_and_valid_parameters_without_running_a_process(self):
        defaults = api.defaults()
        self.assertEqual(defaults["defaults"]["duration_minutes"], 30)
        self.assertEqual(defaults["defaults"]["exit_interval"], 300)
        self.assertIn("mihomo_path", defaults)
        self.assertIn("exit_url", defaults)
        options = api._validate(payload(duration_minutes=1440, interval=300, timeout=60, exit_interval=3600))
        self.assertEqual(options["duration_seconds"], 86400)
        self.assertEqual(options["expected_ip"], EXPECTED_IP)
        self.assertEqual(options["node"]["name"], "TOKYO")

    def test_numeric_types_limits_and_missing_expected_ip(self):
        for field, value in (
            ("duration_minutes", True), ("duration_minutes", 0), ("duration_minutes", 1441),
            ("duration_minutes", float("nan")), ("interval", 0), ("interval", 301),
            ("interval", float("inf")), ("timeout", 0), ("timeout", 61),
            ("exit_interval", 0), ("exit_interval", 3601), ("expected_ip", ""),
            ("expected_ip", "127.0.0.1"), ("expected_ip", "not-an-ip"),
            ("expected_ip", "203.0.113.1"), ("node", "UNKNOWN"),
        ):
            with self.subTest(field=field, value=value), self.assertRaises((api.ValidationError, ValueError)):
                api._validate(payload(**{field: value}))

    def test_legacy_modes_and_direct_baseline_are_rejected(self):
        for kind in ("test", "nodes", "", None):
            with self.subTest(kind=kind), self.assertRaises(api.ValidationError):
                api._validate(payload(kind=kind))
        with self.assertRaises(api.ValidationError):
            api._validate(payload(baseline=True))
        # A false old field cannot introduce a direct request.
        self.assertNotIn("baseline", api._validate(payload(baseline=False)))

    def test_public_https_targets_yaml_and_runtime_are_required(self):
        for urls in ([], "https://example.test", ["https://a.test"] * 11,
                     ["http://example.test"], ["https://user:password@example.test"],
                     ["https://localhost"], ["https://foo.local"], ["https://127.0.0.1"],
                     ["https://10.0.0.1"], ["https://[::1]"], ["https://example.test/#fragment"]):
            with self.subTest(urls=urls), self.assertRaises(api.ValidationError):
                api._validate(payload(urls=urls))
        for text in (None, "", "x" * (api.MAX_YAML_BYTES + 1), "proxies: []"):
            with self.subTest(yaml_type=type(text)), self.assertRaises((api.ValidationError, ValueError)):
                api._validate(payload(yaml=text))
        with patch.object(api, "find_mihomo", return_value=None), self.assertRaises(api.ValidationError):
            api._validate(payload())
        checked = api._validate(payload(expected_texts={"https://example.test/check": "ok"}))
        self.assertEqual(checked["expected_texts"], {"https://example.test/check": "ok"})
        for expected in (
                {"https://other.test/check": "ok"},
                {"https://example.test/check": ""},
                {"https://example.test/check": "x" * 513},
                [],
        ):
            with self.subTest(expected=expected), self.assertRaises(api.ValidationError):
                api._validate(payload(expected_texts=expected))

    def test_inspect_returns_only_nonsecret_node_metadata(self):
        value = api.inspect({"yaml": YAML})
        self.assertEqual(value["nodes"], [{"name": "TOKYO", "type": "vless", "server": "8.8.8.8", "port": 8443}])
        self.assert_no_uploaded_secrets(value)


class StabilityJobTests(ManagerFixture, unittest.TestCase):
    def test_matching_exit_completes_and_reports_are_credential_free(self):
        with self.environment() as (runtime, probes, exits):
            job = self.manager.start(payload())
            result = self.wait_for_terminal(job["id"])
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["phase"], "finished")
        self.assertGreater(result["completed"], 0)
        self.assertTrue(result["report"]["path"]["trusted"])
        self.assertEqual(result["report"]["path"]["verified_ip"], EXPECTED_IP)
        self.assertGreaterEqual(result["report"]["stability"]["sample_count"], 1)
        runtime.start.assert_called_once()
        runtime.close.assert_called_once()
        exits.assert_called_once()
        self.assertTrue(all(call.args[1] == runtime.proxy for call in probes.call_args_list))
        self.assert_no_uploaded_secrets(result)
        for fmt in ("json", "csv"):
            body, content_type, filename = self.manager.export(job["id"], fmt)
            self.assertIn(fmt, filename)
            self.assertIn("charset=utf-8", content_type)
            self.assert_no_uploaded_secrets(body.decode("utf-8-sig"))
        self.assertIsNone(self.manager._jobs[job["id"]]["runtime"])

    def test_initial_exit_mismatch_never_starts_probes(self):
        with self.environment(exit_ip="1.1.1.1") as (runtime, probes, _):
            result = self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertEqual(result["state"], "failed")
        self.assertFalse(result["report"]["path"]["trusted"])
        self.assertIn("预期不符", result["error"])
        probes.assert_not_called()
        runtime.close.assert_called_once()

    def test_initial_exit_failure_never_starts_probes(self):
        with self.environment(exit_ip=[HealthError("test-network-failure")]) as (runtime, probes, _):
            result = self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["completed"], 0)
        self.assertFalse(result["report"]["path"]["trusted"])
        self.assertEqual(result["report"]["path"]["checks"][0]["ip"], None)
        probes.assert_not_called()
        runtime.close.assert_called_once()

    def test_periodic_exit_change_stops_before_another_round(self):
        options = self.short_options(duration_seconds=.15, interval=.025, exit_interval=.015)
        with self.environment(options=options, exit_ip=[EXPECTED_IP, "1.1.1.1"]) as (runtime, probes, exits):
            result = self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertEqual(result["state"], "failed")
        self.assertEqual(exits.call_count, 2)
        self.assertEqual(probes.call_count, 1)
        self.assertFalse(result["report"]["path"]["trusted"])
        self.assertEqual(result["report"]["path"]["checks"][-1]["ip"], "1.1.1.1")
        runtime.close.assert_called_once()

    def test_periodic_exit_network_failure_continues_without_trust(self):
        options = self.short_options(duration_seconds=.09, interval=.02, exit_interval=.015)
        with self.environment(options=options, exit_ip=[EXPECTED_IP] + [HealthError("exit unavailable")] * 10) as (_, probes, exits):
            result = self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertEqual(result["state"], "completed")
        self.assertGreater(probes.call_count, 1)
        self.assertGreater(exits.call_count, 1)
        self.assertFalse(result["report"]["path"]["trusted"])
        self.assertTrue(all(not row["ok"] for row in result["report"]["path"]["checks"][1:]))

    def test_cancel_rejects_parallel_job_and_active_export(self):
        entered, release = threading.Event(), threading.Event()

        def blocking_probe(url, proxy, timeout):
            entered.set()
            release.wait(2)
            return fake_probe(url, proxy, timeout)

        options = self.short_options(duration_seconds=2)
        with self.environment(options=options, probe=blocking_probe) as (runtime, _, _):
            job = self.manager.start(payload())
            self.assertTrue(entered.wait(1))
            try:
                with self.assertRaises(api.BusyError):
                    self.manager.start(payload())
                with self.assertRaises(api.BusyError):
                    self.manager.export(job["id"], "json")
                stopped = self.manager.cancel(job["id"])
                self.assertEqual(stopped["state"], "stopping")
            finally:
                release.set()
            result = self.wait_for_terminal(job["id"])
        self.assertEqual(result["state"], "cancelled")
        self.assertLessEqual(result["completed"], 1)
        runtime.close.assert_called_once()

    def test_runtime_start_and_liveness_failures_cleanup_and_sanitize(self):
        for stage in ("start", "ensure_alive"):
            with self.subTest(stage=stage), self.environment() as (runtime, probes, _):
                getattr(runtime, stage).side_effect = RuntimeError(SECRET)
                result = self.wait_for_terminal(self.manager.start(payload())["id"])
                self.assertEqual(result["state"], "failed")
                self.assert_no_uploaded_secrets(result)
                probes.assert_not_called()
                runtime.close.assert_called_once()

    def test_history_is_limited_to_five_and_closed_manager_rejects_start(self):
        ids = []
        with self.environment(options=self.short_options(duration_seconds=.005, interval=.01)):
            for _ in range(7):
                job = self.manager.start(payload())
                ids.append(job["id"])
                self.wait_for_terminal(job["id"])
            with self.assertRaises(api.JobNotFound):
                self.manager.snapshot(ids[0])
            self.assertEqual(len(self.manager._jobs), 5)
            self.assertEqual(self.manager.snapshot(ids[-1])["state"], "completed")
            self.manager.close()
            with self.assertRaises(api.BusyError):
                self.manager.start(payload())

    def test_cleanup_failure_still_finalizes_and_drops_sensitive_options(self):
        with self.environment() as (runtime, _, _):
            runtime.close.side_effect = RuntimeError(SECRET)
            result = self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertIn(result["state"], {"completed", "failed"})
        self.assertEqual(result["phase"], "finished")
        self.assertIsNotNone(result["report"]["meta"]["ended_at"])
        self.assert_no_uploaded_secrets(result)


class WebServerTests(ManagerFixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = app.LocalServer(("127.0.0.1", 0), app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        super().setUp()
        self.previous_manager = app.Handler.manager
        app.Handler.manager = self.manager

    def tearDown(self):
        super().tearDown()
        app.Handler.manager = self.previous_manager

    def request(self, method, route, value=None, *, headers=None, raw=None):
        headers = dict(headers or {})
        body = raw
        if value is not None:
            body = json.dumps(value, ensure_ascii=False).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        if body is not None:
            headers.setdefault("Content-Length", str(len(body)))
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request(method, route, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_static_allowlist_default_page_resources_and_source_guards(self):
        for route in app.STATIC_FILES:
            with self.subTest(route=route):
                status, _, body = self.request("GET", route)
                self.assertEqual(status, 200)
                self.assertTrue(body)
        html = self.request("GET", "/")[2].decode("utf-8")
        resources = re.findall(r'(?:src|href)="(/clash_health/[^"]+)"', html)
        self.assertTrue(resources)
        for resource in resources:
            self.assertEqual(self.request("GET", resource)[0], 200)
        for route in ("/app.py", "/clash_health/core.py", "/clash_health/../runtime.py", "/api/unknown"):
            self.assertEqual(self.request("GET", route)[0], 404)
        self.assertEqual(self.request("GET", "/", headers={"Host": "foreign.example"})[0], 403)
        self.assertEqual(self.request("GET", "/", headers={"Origin": "null"})[0], 403)
        self.assertEqual(self.request("POST", "/api/inspect", {"yaml": YAML}, headers={"Origin": "https://foreign.example"})[0], 403)
        self.assertEqual(self.request("GET", "/", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)

    def test_defaults_inspect_and_rejected_legacy_endpoint(self):
        status, headers, body = self.request("GET", "/api/defaults")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers["Content-Type"])
        defaults = json.loads(body)
        self.assertEqual(defaults["defaults"]["duration_minutes"], 30)
        status, _, body = self.request("POST", "/api/inspect", {"yaml": YAML})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["nodes"][0]["name"], "TOKYO")
        self.assert_no_uploaded_secrets(body.decode())
        self.assertEqual(self.request("POST", "/api/status", {})[0], 404)

    def test_body_limits_json_and_yaml_validation(self):
        for raw in (b"[]", b"null", b"{"):
            self.assertEqual(self.request("POST", "/api/inspect", raw=raw, headers={"Content-Type": "application/json"})[0], 400)
        self.assertEqual(self.request("POST", "/api/start", payload(kind="test"))[0], 400)
        self.assertEqual(self.request("POST", "/api/start", payload(baseline=True))[0], 400)
        self.assertEqual(self.request("POST", "/api/inspect", {"yaml": YAML}, headers={"Content-Type": "text/plain"})[0], 415)
        # Send only oversized framing; the server rejects before reading bytes.
        self.assertEqual(self.request("POST", "/api/inspect", raw=b"", headers={
            "Content-Type": "application/json", "Content-Length": str(app.MAX_REQUEST_SIZE + 1)})[0], 413)
        self.assertEqual(self.request("POST", "/api/inspect", {"yaml": "x" * (api.MAX_YAML_BYTES + 1)})[0], 400)
        self.assertEqual(self.request("POST", "/api/inspect", raw=b"", headers={"Content-Type": "application/json"})[0], 413)

    def test_http_start_snapshot_download_unknown_and_cancel(self):
        with self.environment() as (_, _, _):
            status, _, body = self.request("POST", "/api/start", payload())
            self.assertEqual(status, 200)
            job_id = json.loads(body)["id"]
            self.wait_for_terminal(job_id)
        status, _, body = self.request("GET", "/api/jobs/" + job_id)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["state"], "completed")
        self.assert_no_uploaded_secrets(body.decode())
        for fmt in ("json", "csv"):
            status, headers, body = self.request("GET", f"/api/jobs/{job_id}/report?format={fmt}")
            self.assertEqual(status, 200)
            self.assertIn("attachment", headers["Content-Disposition"])
            self.assertTrue(body)
        self.assertEqual(self.request("GET", f"/api/jobs/{job_id}/report?format=xml")[0], 400)
        self.assertEqual(self.request("POST", f"/api/jobs/{job_id}/cancel", {})[0], 200)
        self.assertEqual(self.request("GET", "/api/jobs/missing")[0], 404)
        self.assertEqual(self.request("GET", "/api/jobs/missing/report")[0], 404)
        self.assertEqual(self.request("POST", "/api/jobs/missing/cancel", {})[0], 404)


class EntryPointTests(unittest.TestCase):
    def test_legacy_core_rejects_direct_and_uses_strict_transport(self):
        with patch("clash_health.stability.strict_probe", return_value=Mock()) as strict:
            core.probe_once("https://example.test", "http://127.0.0.1:7890", 1)
            strict.assert_called_once_with("https://example.test", "http://127.0.0.1:7890", 1)
        for proxy, baseline in ((None, False), ("http://127.0.0.1:7890", True)):
            with self.subTest(proxy=proxy, baseline=baseline), patch.object(core, "probe_once") as probe:
                with self.assertRaises(HealthError):
                    core.run_probes(["https://example.test"], proxy, 1, 0, 1, include_baseline=baseline)
                probe.assert_not_called()

    def test_server_help_from_another_directory_and_existing_cli(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, "-B", str(root / "app.py"), "--help"],
                                    cwd=directory, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"--port", result.stdout)
        cli = subprocess.run([sys.executable, "-B", "-m", "clash_health", "--help"],
                             cwd=root, capture_output=True, timeout=10)
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertIn(b"test", cli.stdout)


if __name__ == "__main__":
    unittest.main()
