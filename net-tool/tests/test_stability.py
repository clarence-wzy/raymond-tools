"""Proxy-only transport and outage statistics; no external requests are sent."""

from __future__ import annotations

import os
import socket
import socketserver
import ssl
import threading
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import patch

from clash_health import stability
from clash_health.core import HealthError, ProbeResult


class _PlainTLS:
    """Exercise real CONNECT sockets while replacing TLS with a local test shim."""

    def __init__(self, sock):
        self.sock = sock

    def __getattr__(self, name):
        return getattr(self.sock, name)

    def do_handshake(self):
        pass


class _TLSContext:
    def __init__(self):
        self.server_names = []

    def wrap_socket(self, sock, *, server_hostname, do_handshake_on_connect):
        self.server_names.append(server_hostname)
        return _PlainTLS(sock)


@contextmanager
def _proxy_response(status=204, body=b"", delay=0, drip=False, incomplete=False):
    requests = []

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                connect = self.rfile.readline().decode("ascii").strip()
                while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                    pass
                requests.append(connect)
                self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                request = self.rfile.readline().decode("ascii").strip()
                while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                    pass
                requests.append(request)
                if delay:
                    time.sleep(delay)
                declared = len(body) + (20 if incomplete else 0)
                headers = (f"HTTP/1.1 {status} Test\r\nContent-Length: {declared}\r\n"
                           "Location: https://elsewhere.invalid/\r\nConnection: close\r\n\r\n").encode()
                if drip:
                    for char in headers:
                        self.wfile.write(bytes([char]))
                        time.sleep(.02)
                else:
                    self.wfile.write(headers + body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True

    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


class StrictTransportTests(unittest.TestCase):
    def test_no_proxy_environment_cannot_bypass_connect_or_target_dns(self):
        context = _TLSContext()
        original = socket.create_connection
        with _proxy_response() as (proxy, requests), patch.dict(os.environ, {
                "NO_PROXY": "*", "no_proxy": "*", "HTTPS_PROXY": "http://elsewhere.invalid:99"}), \
                patch.object(stability.ssl, "create_default_context", return_value=context), \
                patch.object(socket, "create_connection", wraps=original) as connections:
            result = stability.strict_probe("https://target.invalid/check?q=1", proxy, 2)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.status, 204)
        self.assertEqual(requests, ["CONNECT target.invalid:443 HTTP/1.1", "GET /check?q=1 HTTP/1.1"])
        self.assertEqual(context.server_names, ["target.invalid"])
        self.assertEqual(set(result.phase_ms), {"proxy_connect", "tls", "response_headers", "response_body"})
        self.assertTrue(all(value >= 0 for value in result.phase_ms.values()))
        self.assertEqual(connections.call_count, 1)
        self.assertEqual(connections.call_args.args[0], ("127.0.0.1", int(proxy.rsplit(":", 1)[1])))

    def test_missing_nonlocal_and_credentialed_proxy_never_connect(self):
        for proxy in (None, "", "http://example.test:7890", "http://192.168.1.1:7890",
                      "http://user:secret@127.0.0.1:7890", "socks5://127.0.0.1:7890"):
            with self.subTest(proxy=proxy), patch.object(socket, "create_connection") as connect:
                result = stability.strict_probe("https://target.invalid", proxy, 1)
                self.assertFalse(result.ok)
                self.assertIn("[config]", result.error)
                connect.assert_not_called()

    def test_invalid_https_url_never_connects(self):
        for url in ("http://target.invalid", "https://a:0", "https://user:secret@a", "https://a/#fragment", "https://a/\r\nGET"):
            with self.subTest(url=url), patch.object(socket, "create_connection") as connect:
                self.assertFalse(stability.strict_probe(url, "http://127.0.0.1:7890", 1).ok)
                connect.assert_not_called()

    def test_dead_proxy_does_not_fall_back_to_target(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            closed_port = listener.getsockname()[1]
        with patch.object(socket, "create_connection", side_effect=ConnectionRefusedError) as connections:
            result = stability.strict_probe("https://target.invalid", f"http://127.0.0.1:{closed_port}", .2)
        self.assertFalse(result.ok)
        self.assertIn("[proxy_connect]", result.error)
        self.assertEqual(result.error_category, "proxy_connect")
        self.assertEqual(connections.call_count, 1)
        self.assertEqual(connections.call_args.args[0], ("127.0.0.1", closed_port))

    def test_redirect_is_failure_and_is_not_followed(self):
        with _proxy_response(status=302) as (proxy, requests), \
                patch.object(stability.ssl, "create_default_context", return_value=_TLSContext()):
            result = stability.strict_probe("https://target.invalid", proxy, 1)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, 302)
        self.assertIn("[http]", result.error)
        self.assertEqual(len(requests), 2)

    def test_exit_ip_formats_use_same_transport(self):
        for body, expected in ((b'{"ip":"203.0.113.4"}', "203.0.113.4"),
                               (b"fl=123\nip=203.0.113.4\n", "203.0.113.4"),
                               (b"2001:db8::4\n", "2001:db8::4")):
            with self.subTest(body=body), _proxy_response(status=200, body=body) as (proxy, requests), \
                    patch.object(stability.ssl, "create_default_context", return_value=_TLSContext()):
                actual = stability.request_exit_ip(proxy, "https://exit.invalid", 1)
            self.assertEqual(actual, expected)
            self.assertEqual(requests[0], "CONNECT exit.invalid:443 HTTP/1.1")
        for body in (b"invalid", b'{"ip":true}', b'{"ip":123}', b'{"ip":null}'):
            with self.subTest(body=body), patch.object(stability, "_request", return_value=(200, body)):
                with self.assertRaises(HealthError):
                    stability.request_exit_ip("http://127.0.0.1:7890", "https://exit.invalid", 1)

    def test_total_deadline_interrupts_slow_headers(self):
        with _proxy_response(status=200, body=b"ok", drip=True) as (proxy, _), \
                patch.object(stability.ssl, "create_default_context", return_value=_TLSContext()):
            started = time.monotonic()
            result = stability.strict_probe("https://target.invalid", proxy, .15)
            elapsed = time.monotonic() - started
        self.assertFalse(result.ok)
        self.assertIn("[timeout]", result.error)
        self.assertLess(elapsed, .8)

    def test_tls_errors_are_sanitized(self):
        context = _TLSContext()
        with _proxy_response() as (proxy, _), \
                patch.object(stability.ssl, "create_default_context", return_value=context), \
                patch.object(context, "wrap_socket", side_effect=ssl.SSLError("secret-token")):
            result = stability.strict_probe("https://target.invalid", proxy, 1)
        self.assertFalse(result.ok)
        self.assertIn("[tls]", result.error)
        self.assertNotIn("secret-token", result.error)

    def test_incomplete_body_fails_and_response_limit_is_bounded(self):
        with _proxy_response(status=200, body=b"a", incomplete=True) as (proxy, _), \
                patch.object(stability.ssl, "create_default_context", return_value=_TLSContext()):
            result = stability.strict_probe("https://target.invalid", proxy, 1)
        self.assertFalse(result.ok)
        self.assertIn("[read]", result.error)
        self.assertEqual(result.bytes_read, 1)
        with _proxy_response(status=200, body=b"a" * (stability.MAX_RESPONSE_BYTES + 1)) as (proxy, _), \
                patch.object(stability.ssl, "create_default_context", return_value=_TLSContext()):
            result = stability.strict_probe("https://target.invalid", proxy, 1)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.bytes_read, stability.MAX_RESPONSE_BYTES)

    def test_optional_response_content_validation_is_strict_and_redacted(self):
        with _proxy_response(status=200, body=b"success") as (proxy, _), \
                patch.object(stability.ssl, "create_default_context", return_value=_TLSContext()):
            result = stability.strict_probe("https://target.invalid", proxy, 1, "success")
        self.assertTrue(result.ok, result.error)
        with _proxy_response(status=200, body=b"other") as (proxy, _), \
                patch.object(stability.ssl, "create_default_context", return_value=_TLSContext()):
            result = stability.strict_probe("https://target.invalid", proxy, 1, "private-secret")
        self.assertFalse(result.ok)
        self.assertEqual(result.error_category, "content")
        self.assertNotIn("private-secret", result.error)


class StabilityMetricsTests(unittest.TestCase):
    @staticmethod
    def stamp(second):
        return datetime.fromtimestamp(second, timezone.utc).isoformat()

    def result(self, second, ok, url="https://a.test", elapsed=100):
        return ProbeResult(self.stamp(second), url, "proxy", ok, 200 if ok else None, elapsed, 0,
                           None if ok else "[timeout] timed out")

    def test_outage_windows_recovery_and_open_failure_at_end(self):
        rows = [self.result(0, True), self.result(5, False), self.result(10, False),
                self.result(15, True), self.result(20, False)]
        report = stability.summarize_stability(rows, 0, 25, ended=True)
        metrics = report["stability"]
        self.assertEqual(metrics["success_count"], 2)
        self.assertEqual(metrics["success_rate"], .4)
        self.assertEqual(metrics["max_consecutive_failures"], 2)
        self.assertEqual(metrics["outage_count"], 2)
        self.assertEqual(metrics["total_outage_seconds"], 15)
        self.assertEqual(metrics["longest_outage_seconds"], 10)
        self.assertEqual(metrics["outages"][0]["recovered_at"], self.stamp(15))
        self.assertTrue(metrics["ongoing_outage"])
        self.assertTrue(metrics["outages"][1]["open"])
        self.assertIsNone(metrics["outages"][1]["recovered_at"])

    def test_percentiles_only_include_success_and_empty_has_no_claim(self):
        rows = [self.result(0, True, elapsed=10), self.result(1, False, elapsed=10000),
                self.result(2, True, elapsed=30)]
        report = stability.summarize_stability(rows, 0, 3)
        self.assertEqual(report["stability"]["p50_ms"], 20)
        self.assertEqual(report["stability"]["p95_ms"], 29)
        self.assertEqual(report["stability"]["p99_ms"], 29.8)
        self.assertEqual(report["summary"][0]["p99_ms"], 29.8)
        empty = stability.summarize_stability([], 0, 10)["stability"]
        self.assertIsNone(empty["success_rate"])
        self.assertIsNone(empty["p95_ms"])
        self.assertEqual(empty["outage_count"], 0)

    def test_per_target_failures_do_not_make_all_target_failed_round(self):
        rows = [self.result(0, False), self.result(1, True, url="https://b.test"),
                self.result(5, False), self.result(6, True, url="https://b.test")]
        report = stability.summarize_stability(rows, 0, 10)
        a, b = report["per_target"]
        self.assertEqual(a["max_consecutive_failures"], 2)
        self.assertEqual(b["success_rate"], 1)
        overall = stability.summarize_rounds([
            {"timestamp": self.stamp(0), "ok": True, "count": 2, "success": 1, "elapsed_ms": 100},
            {"timestamp": self.stamp(5), "ok": True, "count": 2, "success": 1, "elapsed_ms": 100}], 0, 10)
        self.assertEqual(overall["outage_count"], 0)
        self.assertEqual(overall["partial_failure_rounds"], 2)
        self.assertEqual(overall["observation_scope"], "round_all_targets_failed")


if __name__ == "__main__":
    unittest.main()
