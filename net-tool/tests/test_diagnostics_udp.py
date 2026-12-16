"""Offline SOCKS5 UDP Associate diagnostics."""

from __future__ import annotations

import socket
import struct
import threading
import time
import unittest

from clash_health.diagnostics_udp import TARGET_IP, TARGET_PORT, probe_udp


def _read(sock, size):
    value = bytearray()
    while len(value) < size:
        chunk = sock.recv(size - len(value))
        if not chunk:
            raise OSError
        value.extend(chunk)
    return bytes(value)


class FakeSocks:
    def __init__(self, mode="good"):
        self.mode = mode
        self.tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp.bind(("127.0.0.1", 0))
        self.tcp.listen(4)
        self.port = self.tcp.getsockname()[1]
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind(("127.0.0.1", 0))
        self.udp_address = self.udp.getsockname()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.error = None
        self.events = []

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        for sock in (self.tcp, self.udp):
            try:
                sock.close()
            except OSError:
                pass
        self.thread.join(timeout=1)

    def _serve(self):
        try:
            self.tcp.settimeout(.2)
            client, _ = self.tcp.accept()
        except (OSError, socket.timeout):
            return
        try:
            client.settimeout(1)
            greeting = _read(client, 3)
            self.events.append(("greeting", greeting))
            if self.mode == "bad_method":
                client.sendall(b"\x05\xff")
                return
            self.assert_bytes(greeting, b"\x05\x01\x00")
            client.sendall(b"\x05\x00")
            request = _read(client, 10)
            self.events.append(("request", request))
            if request[:4] != b"\x05\x03\x00\x01":
                return
            if self.mode == "relay_mismatch":
                relay_ip = socket.inet_aton("127.0.0.2")
            elif self.mode == "relay_wildcard":
                relay_ip = socket.inet_aton("0.0.0.0")
            else:
                relay_ip = socket.inet_aton("127.0.0.1")
            client.sendall(b"\x05\x00\x00\x01" + relay_ip + struct.pack("!H", self.udp_address[1]))
            if self.mode == "timeout":
                self.stop.wait(2)
                return
            self.udp.settimeout(1)
            packet, client_addr = self.udp.recvfrom(65535)
            self.events.append(("udp", len(packet), client_addr))
            if self.mode == "bad_dns":
                # Wrong DNS ID and then no valid answer: the client must ignore it.
                bad = packet[10:]
                self.udp.sendto(b"\x00\x00\x00\x01" + socket.inet_aton(TARGET_IP) + struct.pack("!H", TARGET_PORT) + bad,
                                client_addr)
                self.stop.wait(2)
                return
            query = packet[10:]
            identifier = query[:2]
            question = query[12:]
            flags = b"\x81\x80" if self.mode != "truncated" else b"\x83\x80"
            rdata = b"\x00\x03\x01\x02\x03" if self.mode == "bad_answer" else b"\x00\x04" + socket.inet_aton("1.1.1.1")
            response = (identifier + flags + b"\x00\x01\x00\x01\x00\x00\x00\x00" + question +
                        b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x3c" + rdata)
            envelope = b"\x00\x00\x00\x01" + socket.inet_aton(TARGET_IP) + struct.pack("!H", TARGET_PORT) + response
            self.udp.sendto(envelope, client_addr)
            self.events.append(("sent", len(envelope)))
        except (OSError, AssertionError) as error:
            self.error = error
            pass
        finally:
            try:
                client.close()
            except OSError:
                pass

    @staticmethod
    def assert_bytes(actual, expected):
        if actual != expected:
            raise AssertionError((actual, expected))


class UdpDiagnosticTests(unittest.TestCase):
    def proxy(self, server):
        return f"http://127.0.0.1:{server.port}"

    def test_successful_noauth_udp_associate_and_dns_answer(self):
        with FakeSocks() as server:
            result = probe_udp(self.proxy(server), 1)
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(result["name"], "udp")
        self.assertEqual(result["metrics"]["answers"], 1)
        self.assertIn("rtt_ms", result["metrics"])
        with FakeSocks("relay_wildcard") as server:
            result = probe_udp(self.proxy(server), 1)
        self.assertEqual(result["status"], "passed", result)

    def test_proxy_and_relay_must_be_numeric_same_loopback(self):
        for proxy in ("http://localhost:1234", "http://example.test:1234", "http://192.168.1.1:1234",
                      "https://127.0.0.1:1234", "socks5://127.0.0.1:1234"):
            with self.subTest(proxy=proxy):
                result = probe_udp(proxy, .2)
                self.assertEqual(result["status"], "failed")
        with FakeSocks("relay_mismatch") as server:
            result = probe_udp(self.proxy(server), .5)
        self.assertEqual(result["status"], "failed")

    def test_noauth_failure_and_malformed_dns_are_failures(self):
        with FakeSocks("bad_method") as server:
            result = probe_udp(self.proxy(server), .5)
        self.assertEqual(result["status"], "failed")
        for mode in ("bad_dns", "bad_answer", "truncated"):
            with self.subTest(mode=mode), FakeSocks(mode) as server:
                result = probe_udp(self.proxy(server), .15)
            self.assertEqual(result["status"], "failed")
            self.assertNotIn("example.com", result["error"] or "")

    def test_timeout_and_cancellation_close_without_direct_fallback(self):
        with FakeSocks("timeout") as server:
            started = time.monotonic()
            result = probe_udp(self.proxy(server), .12)
        self.assertEqual(result["status"], "failed")
        self.assertLess(time.monotonic() - started, .8)
        with FakeSocks("timeout") as server:
            cancelled = threading.Event()
            holder = {}
            thread = threading.Thread(target=lambda: holder.setdefault("result", probe_udp(self.proxy(server), 2, cancelled)))
            thread.start()
            time.sleep(.03)
            cancelled.set()
            thread.join(timeout=.5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(holder["result"]["status"], "skipped")


if __name__ == "__main__":
    unittest.main()
