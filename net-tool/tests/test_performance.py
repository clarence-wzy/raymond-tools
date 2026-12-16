import re
import socket
import threading
import time
import unittest
from unittest.mock import patch

from clash_health import diagnostics, performance
from tests import test_diagnostics as fixtures
from tests.test_diagnostics import _headers, _read_frame, _frame


class TransferTests(fixtures.DiagnosticsFixture):
    def test_download_uses_full_elapsed_time_and_enforces_byte_cap(self):
        settings = {**performance.DEFAULT_SETTINGS, "download_mib": 1}
        with self.local_endpoint("throughput", fixtures.HTTPDiagnosticsTests.http_script(b"x" * 1048576)) as (proxy, _):
            row = performance._transfer(proxy, 1, None, settings)
        self.assertEqual(row["bytes"], 1048576)
        self.assertEqual(row["ended_by"], "byte_cap")
        self.assertTrue(row["short_sample"])
        self.assertGreater(row["mbps"], 0)

    def test_short_or_bad_http_responses_are_rejected(self):
        for body, status in ((b"short", 200), (b"x" * 1048576, 302)):
            with self.subTest(status=status), self.local_endpoint("throughput", fixtures.HTTPDiagnosticsTests.http_script(body, status)) as (proxy, _):
                with self.assertRaises(Exception):
                    performance._transfer(proxy, 1, None, {**performance.DEFAULT_SETTINGS, "download_mib": 1})

    def test_download_stops_at_time_cap_and_retains_partial_goodput(self):
        def script(sock):
            _headers(sock)
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1048576\r\nConnection: close\r\n\r\n")
            for _ in range(128):
                sock.sendall(b"x" * 8192)
                time.sleep(.01)
        with self.local_endpoint("throughput", script) as (proxy, _):
            row = performance._transfer(proxy, 1, None, {**performance.DEFAULT_SETTINGS, "download_mib": 1, "sample_seconds": .03})
        self.assertEqual(row["ended_by"], "time_cap")
        self.assertGreater(row["bytes"], 0)
        self.assertLess(row["bytes"], 1048576)

    def test_concurrent_batch_is_bounded_and_reports_failures(self):
        from clash_health.core import ProbeResult
        barrier = threading.Barrier(2, timeout=1)

        def probe(url, proxy, timeout):
            barrier.wait()
            return ProbeResult("2026-10-29T00:00:00+08:00", url, proxy, False, None, 10, 0, "timeout", "timeout")

        with patch.object(performance, "strict_probe", side_effect=probe):
            row = performance._load("proxy", 1, None, {**performance.DEFAULT_SETTINGS, "load_concurrency": 2})
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["metrics"]["requests"], 10)
        self.assertEqual(row["metrics"]["success_rate"], 0)

    def test_upload_sends_full_payload_and_waits_for_success_response(self):
        received = []

        def script(sock):
            header, _, extra = _headers(sock).partition(b"\r\n\r\n")
            self.assertTrue(header.startswith(b"POST "))
            length = int(re.search(rb"Content-Length:\s*(\d+)", header, re.I).group(1))
            count = len(extra)
            while count < length:
                chunk = sock.recv(min(65536, length - count))
                if not chunk:
                    break
                count += len(chunk)
            received.append(count)
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

        with self.local_endpoint("throughput", script) as (proxy, _):
            row = performance._transfer(proxy, 1, None, {**performance.DEFAULT_SETTINGS, "upload_mib": 1}, True)
        self.assertEqual(received, [1048576])
        self.assertEqual(row["bytes"], 1048576)

    def test_repeats_preserve_failures_without_secret_exception_text(self):
        sample = {"status": "passed", "mbps": 20, "bytes": 100, "elapsed_seconds": 2}
        with patch.object(performance, "_transfer", side_effect=[sample, RuntimeError("PRIVATE_SECRET"), {**sample, "mbps": 40}]):
            row = performance._repeated_transfer("throughput", "proxy", 1, None, performance.DEFAULT_SETTINGS)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["metrics"]["median_mbps"], 30)
        self.assertEqual(len(row["metrics"]["samples"]), 3)
        self.assertNotIn("PRIVATE_SECRET", str(row))

    def test_cancel_keeps_completed_transfer_samples(self):
        stop = threading.Event()

        def sample(*_):
            stop.set()
            return {"status": "passed", "mbps": 10, "bytes": 10}

        with patch.object(performance, "_transfer", side_effect=sample):
            row = performance._repeated_transfer("upload", "proxy", 1, stop, performance.DEFAULT_SETTINGS)
        self.assertEqual(row["status"], "skipped")
        self.assertEqual(len(row["metrics"]["samples"]), 1)

    def test_udp_query_failures_are_not_reported_as_general_packet_loss(self):
        passed = {"status": "passed", "metrics": {"rtt_ms": 10}}
        with patch.object(performance, "probe_udp", side_effect=[passed, {"status": "failed"}, passed]):
            row = performance.udp_series("proxy", 1, None, 3)
        self.assertEqual(row["status"], "failed")
        self.assertAlmostEqual(row["metrics"]["query_failure_rate"], 1 / 3)
        self.assertNotIn("packet_loss", row["metrics"])

    def test_websocket_heartbeats_share_one_connection(self):
        import base64
        import hashlib

        def script(sock):
            request = _headers(sock).decode("ascii")
            key = re.search(r"Sec-WebSocket-Key:\s*(.+)\r", request).group(1)
            accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            sock.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
            for _ in range(2):
                sock.sendall(_frame(_read_frame(sock)))

        with self.local_endpoint("websocket", script) as (proxy, requests):
            row = diagnostics._websocket(proxy, 1, None, .03)
        self.assertEqual(len(requests), 1)
        self.assertGreaterEqual(row["echo_count"], 2)
        self.assertGreaterEqual(row["session_seconds"], .03)


if __name__ == "__main__":
    unittest.main()
