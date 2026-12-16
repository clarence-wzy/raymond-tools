"""Offline tests for optional protocol diagnostics.

The fixtures are loopback HTTP CONNECT servers with a TLS shim.  No public
endpoint, user node, credential, or system proxy is used.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import re
import socket
import socketserver
import struct
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from clash_health import diagnostics, stability
from tests.test_stability import _TLSContext


def _headers(sock):
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            return bytes(data)
        data.extend(chunk)
    return bytes(data)


def _frame(payload, opcode=1, final=True, masked=False):
    first = (0x80 if final else 0) | opcode
    if len(payload) < 126:
        head = bytes([first, (0x80 if masked else 0) | len(payload)])
    else:
        head = bytes([first, (0x80 if masked else 0) | 126]) + struct.pack("!H", len(payload))
    if not masked:
        return head + payload
    mask = b"test"
    return head + mask + bytes(value ^ mask[index % 4] for index, value in enumerate(payload))


def _read_frame(sock):
    head = sock.recv(2)
    if len(head) != 2:
        raise OSError("frame header incomplete")
    size = head[1] & 0x7F
    if size == 126:
        size = struct.unpack("!H", sock.recv(2))[0]
    elif size == 127:
        size = struct.unpack("!Q", sock.recv(8))[0]
    mask = sock.recv(4) if head[1] & 0x80 else None
    body = bytearray()
    while len(body) < size:
        body.extend(sock.recv(size - len(body)))
    if mask:
        return bytes(value ^ mask[index % 4] for index, value in enumerate(body))
    return bytes(body)


@contextmanager
def _proxy(script, *, drip_connect=False):
    requests = []

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(5)
            try:
                connect = _headers(self.request)
                requests.append(connect)
                connect_response = b"HTTP/1.1 200 Connection established\r\n\r\n"
                if drip_connect:
                    for byte in connect_response:
                        self.request.sendall(bytes([byte]))
                        time.sleep(.02)
                else:
                    self.request.sendall(connect_response)
                script(self.request)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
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


class DiagnosticsFixture(unittest.TestCase):
    def endpoint(self, name):
        return f"https://{name}.invalid/check"

    @contextmanager
    def local_endpoint(self, name, script):
        endpoint = self.endpoint(name)
        with _proxy(script) as value:
            proxy, requests = value
            with patch.dict(diagnostics.ENDPOINTS, {name: endpoint}), \
                    patch.object(stability.ssl, "create_default_context", return_value=_TLSContext()):
                yield proxy, requests

    def run_one(self, name, script, timeout=1, *, stop_event=None):
        with self.local_endpoint(name, script) as (proxy, requests):
            rows = diagnostics.run_diagnostics(proxy, timeout,
                                               {name: True}, stop_event)
        self.assertEqual(len(rows), 1)
        return rows[0], requests


class WebSocketDiagnosticsTests(DiagnosticsFixture):
    def test_connect_tunnel_headers_obey_total_deadline(self):
        with _proxy(lambda sock: None, drip_connect=True) as (proxy, _):
            started = time.monotonic()
            rows = diagnostics.run_diagnostics(proxy, .15, {"websocket": True})
            elapsed = time.monotonic() - started
        self.assertEqual(rows[0]["status"], "failed")
        self.assertIn("超时", rows[0]["error"])
        self.assertLess(elapsed, .8)

    @staticmethod
    def websocket_script(*, invalid=None, fragmented=False, greeting=True,
                         masked=False, bad_echo=False, slow_connect=False):
        def script(sock):
            if slow_connect:
                return
            request = _headers(sock).decode("iso-8859-1")
            key = re.search(r"^Sec-WebSocket-Key:\s*(.+)$", request, re.MULTILINE).group(1).strip()
            accept = base64.b64encode(hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()).decode("ascii")
            upgrade = "websocket" if invalid != "upgrade" else "h2"
            connection = "Upgrade" if invalid != "connection" else "close"
            headers = ("HTTP/1.1 101 Switching Protocols\r\n"
                       f"Upgrade: {upgrade}\r\nConnection: {connection}\r\n"
                       f"Sec-WebSocket-Accept: {'wrong' if invalid == 'accept' else accept}\r\n")
            if invalid == "extension":
                headers += "Sec-WebSocket-Extensions: permessage-deflate\r\n"
            if invalid == "protocol":
                headers += "Sec-WebSocket-Protocol: chat\r\n"
            sock.sendall((headers + "\r\n").encode("ascii"))
            payload = _read_frame(sock)
            echo = b"changed" if bad_echo else payload
            frames = []
            if greeting:
                frames.append(_frame(b"welcome"))
            frames.append(_frame(b"ping", opcode=9))
            if fragmented:
                midpoint = max(1, len(echo) // 2)
                frames.extend((_frame(echo[:midpoint], final=False),
                               _frame(echo[midpoint:], opcode=0, final=True)))
            else:
                frames.append(_frame(echo, masked=masked))
            # Coalesce greeting, ping, and echo to exercise the bounded reader.
            sock.sendall(b"".join(frames))
        return script

    def test_valid_upgrade_echo_accepts_coalesced_greeting_ping_and_fragmented_echo(self):
        for fragmented in (False, True):
            with self.subTest(fragmented=fragmented):
                row, requests = self.run_one(
                    "websocket", self.websocket_script(fragmented=fragmented))
                self.assertEqual(row["status"], "passed")
                self.assertEqual(row["metrics"]["http_status"], 101)
                self.assertGreater(row["metrics"]["echo_bytes"], 0)
                self.assertIn(b"CONNECT websocket.invalid:443", requests[0])

    def test_upgrade_connection_accept_extension_and_protocol_are_strict(self):
        for invalid in ("upgrade", "connection", "accept", "extension", "protocol"):
            with self.subTest(invalid=invalid):
                row, _ = self.run_one("websocket", self.websocket_script(invalid=invalid))
                self.assertEqual(row["status"], "failed")

    def test_masked_or_wrong_echo_fails(self):
        for kwargs in ({"masked": True}, {"bad_echo": True}):
            with self.subTest(kwargs=kwargs):
                row, _ = self.run_one("websocket", self.websocket_script(**kwargs))
                self.assertEqual(row["status"], "failed")

    def test_slow_connect_headers_obey_total_deadline(self):
        def script(sock):
            response = b"HTTP/1.1 200 Connection established\r\n\r\n"
            for byte in response:
                try:
                    sock.send(bytes([byte]))
                    time.sleep(.15)
                except OSError:
                    return

        started = time.monotonic()
        row, _ = self.run_one("websocket", script, timeout=.15)
        self.assertEqual(row["status"], "failed")
        self.assertLess(time.monotonic() - started, .8)

    def test_target_hostname_is_carried_in_connect_and_never_resolved_client_side(self):
        original = socket.getaddrinfo
        calls = []

        def getaddrinfo(host, *args, **kwargs):
            calls.append(host)
            return original(host, *args, **kwargs)

        with patch.object(socket, "getaddrinfo", side_effect=getaddrinfo):
            row, requests = self.run_one("websocket", self.websocket_script())
        self.assertEqual(row["status"], "passed")
        self.assertIn(b"CONNECT websocket.invalid:443", requests[0])
        self.assertTrue(calls)
        self.assertTrue(all(host in {"127.0.0.1", "localhost"} for host in calls))

    def test_cancel_during_connect_is_prompt_and_skipped(self):
        entered = threading.Event()

        def script(sock):
            entered.set()
            time.sleep(2)

        stop = threading.Event()
        result = []
        with self.local_endpoint("websocket", script) as (proxy, _):
            thread = threading.Thread(target=lambda: result.extend(
                diagnostics.run_diagnostics(proxy, 3, {"websocket": True}, stop)))
            thread.start()
            self.assertTrue(entered.wait(1))
            stop.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result[0]["status"], "skipped")


class HTTPDiagnosticsTests(DiagnosticsFixture):
    @staticmethod
    def http_script(body=b"ok", status=200, *, chunks=None, delay=0, content_type=None):
        def script(sock):
            _headers(sock)
            payload = body if chunks is None else b"".join(chunks)
            headers = (f"HTTP/1.1 {status} Test\r\nContent-Length: {len(payload)}\r\n"
                       "Connection: close\r\n")
            if content_type:
                headers += f"Content-Encoding: {content_type}\r\n"
            sock.sendall((headers + "\r\n").encode("ascii"))
            if chunks is None:
                sock.sendall(payload)
                return
            for index, chunk in enumerate(chunks):
                sock.sendall(chunk)
                if index + 1 < len(chunks):
                    time.sleep(delay)
        return script

    def test_throughput_requires_exactly_one_mib_and_status_200(self):
        cases = (
            (b"", 200, "failed"),
            (b"x" * (diagnostics.DOWNLOAD_BYTES - 1), 200, "failed"),
            (b"x" * diagnostics.DOWNLOAD_BYTES, 200, "passed"),
            (b"x" * (diagnostics.DOWNLOAD_BYTES + 1), 200, "failed"),
            (b"x" * diagnostics.DOWNLOAD_BYTES, 204, "failed"),
            (b"x" * diagnostics.DOWNLOAD_BYTES, 302, "failed"),
        )
        for body, status, expected in cases:
            with self.subTest(size=len(body), status=status):
                row, _ = self.run_one("throughput", self.http_script(body, status))
                self.assertEqual(row["status"], expected)
                if expected == "passed":
                    self.assertEqual(row["metrics"]["bytes_read"], diagnostics.DOWNLOAD_BYTES)

    def test_ipv6_requires_global_ipv6_text(self):
        for body, expected in ((b"2001:4860:4860::8888\n", "passed"),
                               (b"2001:db8::1\n", "failed"),
                               (b"1.1.1.1\n", "failed"), (b"not-an-ip\n", "failed")):
            with self.subTest(body=body):
                row, _ = self.run_one("ipv6", self.http_script(body))
                self.assertEqual(row["status"], expected)
                if expected == "passed":
                    self.assertEqual(ipaddress.ip_address(row["metrics"]["exit_ip"]).version, 6)

    def test_stream_requires_delayed_multiple_chunks_and_timeout_threshold(self):
        chunks = (b"a" * 32, b"b" * 32)
        with patch.object(diagnostics, "STREAM_MIN_SECONDS", .02):
            row, _ = self.run_one("stream", self.http_script(chunks=chunks, delay=.03), timeout=6)
            self.assertEqual(row["status"], "passed")
            self.assertGreaterEqual(row["metrics"]["receive_chunks"], 2)
            row, _ = self.run_one("stream", self.http_script(body=b"a" * 64), timeout=6)
            self.assertEqual(row["status"], "failed")
        row, _ = self.run_one("stream", self.http_script(body=b"a" * 64), timeout=5)
        self.assertEqual(row["status"], "skipped")

    def test_slow_headers_or_body_fail_with_sanitized_error(self):
        def slow_headers(sock):
            _headers(sock)
            response = b"HTTP/1.1 200 Test\r\nContent-Length: 2\r\n\r\n"
            for byte in response:
                sock.send(bytes([byte]))
                time.sleep(.02)

        row, _ = self.run_one("throughput", slow_headers, timeout=.15)
        self.assertEqual(row["status"], "failed")
        self.assertNotIn("secret", row.get("error") or "")

        def slow_body(sock):
            _headers(sock)
            sock.sendall(f"HTTP/1.1 200 Test\r\nContent-Length: {diagnostics.DOWNLOAD_BYTES}\r\n\r\n".encode("ascii"))
            for _ in range(64):
                try:
                    sock.send(b"x")
                    time.sleep(.15)
                except OSError:
                    return

        started = time.monotonic()
        row, _ = self.run_one("throughput", slow_body, timeout=.15)
        self.assertEqual(row["status"], "failed")
        self.assertLess(time.monotonic() - started, .8)

    def test_unexpected_exception_is_redacted(self):
        with patch.object(diagnostics, "_transport", side_effect=RuntimeError("secret-token")):
            rows = diagnostics.run_diagnostics("http://127.0.0.1:1", 1,
                                               {"throughput": True}, None)
        self.assertEqual(rows[0]["status"], "failed")
        self.assertNotIn("secret-token", rows[0]["error"])

    def test_unselected_and_pre_cancelled_options_do_not_access_network(self):
        with patch.object(diagnostics, "_transport", side_effect=AssertionError("network")):
            self.assertEqual(diagnostics.run_diagnostics("http://127.0.0.1:1", 1, {}, None), [])
        stop = threading.Event()
        stop.set()
        options = {name: True for name in ("websocket", "throughput", "stream", "ipv6")}
        with patch.object(diagnostics, "_transport", side_effect=AssertionError("network")):
            rows = diagnostics.run_diagnostics("http://127.0.0.1:1", 1, options, stop)
        self.assertEqual([row["status"] for row in rows], ["skipped"] * 4)


if __name__ == "__main__":
    unittest.main()
