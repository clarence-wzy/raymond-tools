"""Optional protocol checks; all sockets connect only to the isolated proxy.

Results stay separate from stability samples. Third-party service failures are
observations, not proof of a proxy fault or a system-level privacy test.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import socket
import struct
import threading
import time
from contextlib import contextmanager

from . import stability

DOWNLOAD_BYTES = 1024 * 1024
STREAM_BYTES = 64
STREAM_MIN_SECONDS = 4.0
ENDPOINTS = {
    "websocket": "https://echo.websocket.org/",
    "throughput": f"https://speed.cloudflare.com/__down?bytes={DOWNLOAD_BYTES}",
    "stream": f"https://httpbin.org/drip?duration=5&numbytes={STREAM_BYTES}&delay=0",
    "ipv6": "https://ipv6.icanhazip.com/",
}
LIMITATIONS = {
    "websocket": "一次 WSS 升级和短消息回显，不代表长时 WebSocket 稳定性。",
    "throughput": "最多 1 MiB 下载样本，受测试站点影响，不代表持续带宽。",
    "stream": "一次约 5 秒 HTTP 分段响应，不代表任意长连接协议。",
    "ipv6": "IPv6-only 目标经代理返回的 IPv6 地址，不代表系统 IPv6/DNS/WebRTC 泄漏检测，也未与预期 IPv6 出口比对。",
}


class _Cancelled(Exception):
    pass


class _InvalidResponse(Exception):
    pass


class _HTTPStatus(_InvalidResponse):
    def __init__(self, status):
        self.status = status
        super().__init__(f"测试站返回 HTTP {status}")


def _stopped(stop_event):
    return stop_event is not None and stop_event.is_set()


def _row(name, status, started, *, metrics=None, error=None):
    return {"name": name, "status": status,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
            "endpoint": ENDPOINTS[name], "error": error,
            "metrics": dict(metrics or {}), "limitations": LIMITATIONS[name]}


@contextmanager
def _transport(proxy, endpoint, timeout, stop_event):
    host, port, target, target_port, path = stability._endpoints(endpoint, proxy, timeout)
    deadline = time.monotonic() + timeout
    connection = stability._DeadlineHTTPSConnection(host, port, timeout, deadline)
    connection.set_tunnel(target, target_port)
    done = threading.Event()

    def watch():
        while not done.wait(min(0.05, max(0.001, deadline - time.monotonic()))):
            if _stopped(stop_event) or time.monotonic() >= deadline:
                connection.abort()
                return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        if _stopped(stop_event):
            raise _Cancelled
        yield connection, target, target_port, path
    except Exception:
        if _stopped(stop_event):
            raise _Cancelled from None
        if connection.expired.is_set() or time.monotonic() >= deadline:
            raise TimeoutError from None
        raise
    finally:
        done.set()
        connection.close()
        watcher.join(timeout=0.1)


class _Reader:
    """Bounded reads preserve bytes coalesced with the upgrade response."""

    def __init__(self, connection, stop_event):
        self.connection = connection
        self.stop_event = stop_event
        self.buffer = bytearray()

    def more(self):
        if _stopped(self.stop_event):
            raise _Cancelled
        sock = self.connection.sock
        sock.settimeout(self.connection.remaining())
        chunk = sock.recv(4096)
        if not chunk:
            raise _InvalidResponse
        self.buffer.extend(chunk)

    def read(self, count):
        if count > 16384:
            raise _InvalidResponse
        while len(self.buffer) < count:
            self.more()
        value = bytes(self.buffer[:count])
        del self.buffer[:count]
        return value

    def headers(self):
        while b"\r\n\r\n" not in self.buffer:
            if len(self.buffer) >= 16384:
                raise _InvalidResponse
            self.more()
        end = self.buffer.index(b"\r\n\r\n")
        if end > 16380:
            raise _InvalidResponse
        raw = self.read(end + 4)
        lines = raw[:-4].decode("iso-8859-1").split("\r\n")
        status = lines[0].split()
        if len(status) < 2 or status[0] != "HTTP/1.1" or status[1] != "101":
            raise _InvalidResponse
        headers = {}
        for line in lines[1:]:
            key, separator, value = line.partition(":")
            if not separator:
                raise _InvalidResponse
            key = key.strip().lower()
            headers[key] = headers.get(key, "") + ("," if key in headers else "") + value.strip()
        return headers


def _send_frame(connection, payload, opcode=1):
    if len(payload) > 125:
        raise _InvalidResponse
    mask = os.urandom(4)
    body = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
    connection.sock.settimeout(connection.remaining())
    connection.sock.sendall(bytes([0x80 | opcode, 0x80 | len(payload)]) + mask + body)


def _echo(connection, reader, payload):
    fragmented = None
    for _ in range(32):
        head = reader.read(2)
        final, opcode = bool(head[0] & 0x80), head[0] & 0x0f
        if head[0] & 0x70 or head[1] & 0x80:
            raise _InvalidResponse
        size = head[1] & 0x7f
        if opcode >= 8 and (not final or size > 125):
            raise _InvalidResponse
        if size == 126:
            size = struct.unpack("!H", reader.read(2))[0]
        elif size == 127:
            size = struct.unpack("!Q", reader.read(8))[0]
        if size > 4096:
            raise _InvalidResponse
        data = reader.read(size)
        if opcode == 8:
            raise _InvalidResponse
        if opcode == 9:
            _send_frame(connection, data, 10)
            continue
        if opcode == 10:
            continue
        if opcode == 1:
            if fragmented is not None:
                raise _InvalidResponse
            if not final:
                fragmented = bytearray(data)
                continue
        elif opcode == 0 and fragmented is not None:
            fragmented.extend(data)
            if len(fragmented) > 4096:
                raise _InvalidResponse
            if not final:
                continue
            data, fragmented = bytes(fragmented), None
        else:
            raise _InvalidResponse
        data.decode("utf-8")
        if data == payload:
            return len(data)
        # Public echo servers can send a greeting before the exact echo.
    raise _InvalidResponse


def _websocket(proxy, timeout, stop_event, hold_seconds=0):
    with _transport(proxy, ENDPOINTS["websocket"], timeout, stop_event) as (connection, target, port, path):
        connection.connect()
        authority = target if port == 443 else f"{target}:{port}"
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (f"GET {path} HTTP/1.1\r\nHost: {authority}\r\n"
                   "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                   "User-Agent: clash-health/diagnostics\r\n\r\n").encode("ascii")
        connection.sock.settimeout(connection.remaining())
        connection.sock.sendall(request)
        reader = _Reader(connection, stop_event)
        headers = reader.headers()
        accept = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()).decode("ascii")
        if (headers.get("upgrade", "").lower() != "websocket"
                or "upgrade" not in [item.strip().lower() for item in headers.get("connection", "").split(",")]
                or headers.get("sec-websocket-accept") != accept
                or "sec-websocket-extensions" in headers or "sec-websocket-protocol" in headers):
            raise _InvalidResponse
        payload = b"health-" + os.urandom(8).hex().encode("ascii")
        _send_frame(connection, payload)
        echo_bytes = _echo(connection, reader, payload)
        started = time.monotonic()
        echoes = 1
        while time.monotonic() - started < hold_seconds:
            wait = min(2, hold_seconds - (time.monotonic() - started))
            if stop_event is not None:
                if stop_event.wait(max(0, wait)):
                    raise _Cancelled
            else:
                time.sleep(max(0, wait))
            payload = b"health-" + os.urandom(8).hex().encode("ascii")
            _send_frame(connection, payload)
            _echo(connection, reader, payload)
            echoes += 1
        return {"http_status": 101, "echo_bytes": echo_bytes, "echo_count": echoes,
                "session_seconds": round(time.monotonic() - started, 3)}


def _http_check(name, proxy, timeout, stop_event, stream_seconds=5):
    limit = DOWNLOAD_BYTES if name == "throughput" else STREAM_BYTES if name == "stream" else 1024
    endpoint = (f"https://httpbin.org/drip?duration={stream_seconds}&numbytes={STREAM_BYTES}&delay=0"
                if name == "stream" else ENDPOINTS[name])
    with _transport(proxy, endpoint, timeout, stop_event) as (connection, _target, _port, path):
        response = None
        try:
            connection.request("GET", path, headers={"User-Agent": "clash-health/diagnostics",
                               "Connection": "close", "Accept-Encoding": "identity"})
            connection.sock.settimeout(connection.remaining())
            response = connection.getresponse()
            if response.status != 200:
                raise _HTTPStatus(response.status)
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise _InvalidResponse
            body = bytearray()
            chunks = 0
            first_byte = last_byte = None
            body_started = time.monotonic()
            while len(body) < limit + 1:
                if _stopped(stop_event):
                    raise _Cancelled
                connection.transport.settimeout(connection.remaining())
                chunk = response.read1(min(8192, limit + 1 - len(body)))
                connection.remaining()
                if not chunk:
                    if response.length not in (None, 0):
                        raise _InvalidResponse
                    break
                chunks += 1
                last_byte = time.monotonic()
                if first_byte is None:
                    first_byte = last_byte
                body.extend(chunk)
                if response.isclosed() or response.length == 0:
                    break
            body_seconds = time.monotonic() - body_started
            if not body or len(body) > limit:
                raise _InvalidResponse
            metrics = {"http_status": response.status, "bytes_read": len(body),
                       "body_ms": round(body_seconds * 1000, 1)}
            if name == "throughput":
                if len(body) != DOWNLOAD_BYTES:
                    raise _InvalidResponse
                metrics["download_mbps"] = round(len(body) * 8 / max(body_seconds, .000001) / 1e6, 3)
            elif name == "stream":
                span = (last_byte - first_byte) if first_byte is not None else 0
                minimum_span = STREAM_MIN_SECONDS if stream_seconds == 5 else stream_seconds * .8
                if len(body) != STREAM_BYTES or chunks < 2 or span < minimum_span:
                    raise _InvalidResponse
                metrics.update({"receive_chunks": chunks, "stream_seconds": round(span, 3)})
            else:
                address = ipaddress.ip_address(bytes(body).decode("ascii").strip())
                if address.version != 6 or not address.is_global:
                    raise _InvalidResponse
                metrics["exit_ip"] = str(address)
            return metrics
        finally:
            if response is not None:
                response.close()


def run_diagnostics(proxy, timeout, options, stop_event=None):
    """Run a bounded check once per enabled option, retaining completed rows."""
    results = []
    for name in ("udp", "websocket", "throughput", "stream", "ipv6"):
        if not options.get(name):
            continue
        if name == "udp":
            from .diagnostics_udp import probe_udp
            results.append(probe_udp(proxy, timeout, stop_event))
            continue
        started = time.monotonic()
        try:
            if _stopped(stop_event):
                raise _Cancelled
            if name == "stream" and timeout < 6:
                results.append(_row(name, "skipped", started, error="约 5 秒分段响应需要至少 6 秒请求超时。"))
                continue
            metrics = (_websocket(proxy, timeout, stop_event) if name == "websocket" else
                       _http_check(name, proxy, timeout, stop_event))
            results.append(_row(name, "passed", started, metrics=metrics))
        except _Cancelled:
            results.append(_row(name, "skipped", started, error="测试已取消。"))
        except (TimeoutError, socket.timeout):
            results.append(_row(name, "failed", started, error="专项请求超过总超时。"))
        except Exception:
            results.append(_row(name, "failed", started, error="专项协议或响应校验失败；目标服务不可用也会导致失败。"))
    return results
