import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from clash_health import api, compare, latency, routes
from tests.test_diagnostics import DiagnosticsFixture, _headers
from tests.test_web import ManagerFixture, payload


class LatencyTests(DiagnosticsFixture):
    def test_reuse_counts_only_same_socket(self):
        def script(sock):
            for _ in range(2):
                _headers(sock)
                sock.sendall(b"HTTP/1.1 204 No Content\r\n\r\n")

        with self.local_endpoint("throughput", script) as (proxy, requests):
            result = latency.reuse(proxy, 1, threading.Event())
        self.assertEqual(len(requests), 10)
        self.assertEqual(result["metrics"]["pairs"], 10)
        self.assertEqual(result["status"], "passed")

    def test_no_silent_reconnect(self):
        def script(sock):
            _headers(sock)
            sock.sendall(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")

        with self.local_endpoint("throughput", script) as (proxy, requests):
            row = latency.reuse(proxy, 1, threading.Event())
        self.assertEqual(len(requests), 10)
        self.assertEqual(row["metrics"]["warm"]["success"], 0)
        self.assertEqual(row["status"], "failed")

    def test_download_window(self):
        def script(sock):
            while _headers(sock):
                sock.sendall(b"HTTP/1.1 204 No Content\r\n\r\n")

        def transfer(*args, body_ready):
            body_ready.set()
            time.sleep(.75)
            body_ready.clear()
            return {"mbps": 10}

        with self.local_endpoint("throughput", script) as (proxy, requests):
            row = latency.loaded(proxy, 1, threading.Event(), {"repeats": 1, "sample_seconds": 5}, transfer)
        self.assertEqual(len(requests), 1)
        self.assertEqual(row["status"], "passed")
        self.assertEqual(row["metrics"]["idle"]["success"], 5)
        self.assertGreaterEqual(row["metrics"]["loaded"]["success"], 3)
        self.assertEqual(row["metrics"]["recovery"]["success"], 3)

    def test_short_trial_and_failed_trial_excluded(self):
        def trial(*args):
            record = args[-1]
            record.update(idle=[20]*5, loaded=[50]*2, recovery=[21]*3)
            if trial.calls:
                raise RuntimeError("sensitive")
            trial.calls += 1
        trial.calls = 0
        with patch.object(latency, "_trial", side_effect=trial):
            row = latency.loaded("proxy", 1, threading.Event(), {"repeats": 2}, None)
        self.assertNotIn("sensitive", str(row))
        self.assertEqual(row["status"], "failed")
        self.assertIsNone(row["metrics"]["extra_ms"])

    def test_tcp_stop_preserves_errors(self):
        stop = MagicMock()
        stop.is_set.side_effect = [False, False, True, True]
        stop.wait.return_value = False
        with patch.object(latency.socket, "create_connection", side_effect=[MagicMock(), TimeoutError]):
            row = latency.tcp({"server": "1.1.1.1", "port": 443}, 1, stop)
        self.assertEqual(row["status"], "skipped")
        self.assertEqual(row["metrics"]["success"], 1)
        self.assertIsNone(row["metrics"]["median_change_ms"])

    def test_filter_only_own_connection(self):
        row = {"metadata": {"sourcePort": "3456", "sourceIP": "127.0.0.1", "host": "a.test"},
               "chains": ["DIRECT"], "other": "hidden"}
        self.assertIsNone(routes.match([row], 123, "a.test"))
        self.assertIsNone(routes.match([row], 3456, "b.test"))
        self.assertEqual(routes.match([row], 3456, "a.test"), {"rule": None, "chains": ["DIRECT"]})

    def test_hourly_separates_targets_and_failures(self):
        sample = {"url": "https://a.test", "timestamp": "2026-12-15T11:01:01+08:00", "ok": True, "elapsed_ms": 50}
        rows = list(compare.hourly({"results": [sample, dict(sample, ok=False, elapsed_ms=9000),
                                               dict(sample, timestamp="2026-12-15T12:02:02+08:00")]}))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][2]["p95_ms"], 50)
        self.assertEqual(rows[0][2]["attempts"], 2)


class JobTests(ManagerFixture, unittest.TestCase):
    def test_new_options_and_export(self):
        opts = self.short_options(diagnostics={**api.DEFAULT_DIAGNOSTICS, "tcp": True, "reuse": True, "loaded": True})
        with self.environment(options=opts), patch.object(latency, "tcp", return_value={"name":"tcp"}), \
                patch.object(latency, "reuse", return_value={"name":"reuse"}), \
                patch.object(latency, "loaded", return_value={"name":"loaded"}):
            result = self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertEqual(result["state"], "completed")
        self.assertEqual([r["name"] for r in result["report"]["diagnostics"]], ["tcp","reuse","loaded"])
        self.assertIn(b"loaded", self.manager.export(result["id"], "csv")[0])

    def test_stream_respects_service_cap(self):
        with patch.object(api.performance.protocol, "_http_check", return_value={}) as check:
            row, = api.performance.run("proxy", 5, {"stream": True}, None, api.DEFAULT_SETTINGS)
        self.assertEqual(check.call_args.args[-1], 10)
        self.assertIn("duration=10&", row["endpoint"])

    def test_slow_periodic_udp_does_not_block_https(self):
        options = self.short_options(duration_seconds=.17, interval=.02,
                                     diagnostics={**api.DEFAULT_DIAGNOSTICS, "udp": True})
        options["diagnostic_settings"]["udp_interval"] = .01
        def slow(proxy, timeout, stop, count):
            stop.wait(.5)
            return {"name": "udp", "status": "skipped", "metrics": {}}
        with self.environment(options=options), patch.object(api, "run_diagnostics", return_value=[]), \
                patch.object(api.performance, "udp_series", side_effect=slow):
            result = self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertGreaterEqual(len(result["report"]["rounds"]), 5)
        self.assertEqual(result["report"]["diagnostics"][0]["status"], "skipped")

    def test_refused_download_retains_status_only(self):
        refused = api.performance.protocol._HTTPStatus(403)
        with patch.object(api.performance, "_transfer", side_effect=refused):
            row = api.performance._repeated_transfer("throughput", "proxy", 1, None, api.DEFAULT_SETTINGS)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["metrics"]["samples"][0]["http_status"], 403)
        self.assertIsNone(row["metrics"]["median_mbps"])
