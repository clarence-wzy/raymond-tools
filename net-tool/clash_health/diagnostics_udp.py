"""A small, fail-closed SOCKS5 UDP Associate diagnostic.

The diagnostic never resolves a proxy or target name and never opens a socket
to the DNS server.  The only sockets are a TCP control connection and a UDP
socket connected to the loopback relay returned by the local SOCKS5 proxy.
"""

from __future__ import annotations

import errno
import ipaddress
import os
import select
import socket
import struct
import time
from urllib.parse import urlsplit

from . import stability


TARGET_IP = "1.1.1.1"
TARGET_PORT = 53
QNAME = b"\x07example\x03com\x00"
LIMITATION = "一次 SOCKS5 UDP Associate 的 DNS A 查询；不代表持续 UDP 稳定性或其他 UDP 目标。"


def _row(started, status, endpoint=None, error=None, metrics=None):
    return {"name": "udp", "status": status,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
            "endpoint": endpoint, "error": error, "metrics": dict(metrics or {}),
            "limitations": LIMITATION}


def _cancelled(stop_event):
    return stop_event is not None and stop_event.is_set()


def _remaining(deadline, stop_event):
    if _cancelled(stop_event):
        raise InterruptedError
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return min(remaining, 0.05)


def _wait(sock, readable, deadline, stop_event):
    while True:
        timeout = _remaining(deadline, stop_event)
        selected = select.select([sock] if readable else [], [] if readable else [sock], [], timeout)
        ready = selected[0] if readable else selected[1]
        if ready:
            return


def _connect(host, port, deadline, stop_event):
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setblocking(False)
    try:
        result = sock.connect_ex((host, port))
        if result not in (0, errno.EISCONN, errno.EINPROGRESS, errno.EWOULDBLOCK,
                           errno.EALREADY, errno.WSAEWOULDBLOCK if hasattr(errno, "WSAEWOULDBLOCK") else -1):
            raise OSError
        if result != 0:
            while True:
                _wait(sock, False, deadline, stop_event)
                error = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if error == 0:
                    break
                if error in (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY):
                    continue
                raise OSError
        return sock
    except Exception:
        sock.close()
        raise


def _send(sock, data, deadline, stop_event):
    view = memoryview(data)
    while view:
        _wait(sock, False, deadline, stop_event)
        sent = sock.send(view)
        if sent <= 0:
            raise OSError
        view = view[sent:]


def _recv(sock, size, deadline, stop_event):
    data = bytearray()
    while len(data) < size:
        _wait(sock, True, deadline, stop_event)
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise OSError
        data.extend(chunk)
    return bytes(data)


def _validate_proxy(proxy, timeout):
    # Reuse the strict proxy URL parser with a fixed HTTPS dummy target.  The
    # additional check rejects localhost hostnames: this diagnostic requires a
    # numeric loopback address so no DNS lookup can occur.
    host, port, _, _, _ = stability._endpoints("https://udp-diagnostic.invalid/", proxy, timeout)
    parsed = urlsplit(proxy)
    raw_host = parsed.hostname or ""
    if raw_host.lower() == "localhost" or raw_host != host:
        raise ValueError
    address = ipaddress.ip_address(host)
    if not address.is_loopback or not 1 <= int(port) <= 65535:
        raise ValueError
    return host, int(port), address.version


def _socks_address(raw, offset):
    if len(raw) <= offset:
        raise ValueError
    atyp = raw[offset]
    offset += 1
    if atyp == 1:
        size = 4
        if len(raw) < offset + size + 2:
            raise ValueError
        host = str(ipaddress.ip_address(raw[offset:offset + size]))
        offset += size
    elif atyp == 4:
        size = 16
        if len(raw) < offset + size + 2:
            raise ValueError
        host = str(ipaddress.ip_address(raw[offset:offset + size]))
        offset += size
    else:
        # Domain relay addresses would require a resolver and are rejected.
        raise ValueError
    port = struct.unpack("!H", raw[offset:offset + 2])[0]
    return host, port, offset + 2


def _recv_relay_address(sock, head, deadline, stop_event):
    if len(head) != 4:
        raise ValueError
    atyp = head[3]
    if atyp == 1:
        tail = _recv(sock, 6, deadline, stop_event)
    elif atyp == 4:
        tail = _recv(sock, 18, deadline, stop_event)
    else:
        # A domain BND.ADDR would require name resolution and is intentionally
        # unsupported for a fail-closed local diagnostic.
        raise ValueError
    return _socks_address(head + tail, 3)


def _udp_packet(query):
    return b"\x00\x00\x00\x01" + socket.inet_aton(TARGET_IP) + struct.pack("!H", TARGET_PORT) + query


def _dns_query():
    identifier = struct.unpack("!H", os.urandom(2))[0]
    header = struct.pack("!HHHHHH", identifier, 0x0100, 1, 0, 0, 0)
    return identifier, header + QNAME + struct.pack("!HH", 1, 1)


def _skip_name(payload, offset):
    while True:
        if offset >= len(payload):
            raise ValueError
        length = payload[offset]
        if length & 0xC0 == 0xC0:
            if offset + 2 > len(payload):
                raise ValueError
            return offset + 2
        if length == 0:
            return offset + 1
        if length > 63 or offset + 1 + length > len(payload):
            raise ValueError
        offset += length + 1


def _valid_dns(payload, identifier):
    if len(payload) < 12 or struct.unpack("!H", payload[:2])[0] != identifier:
        raise ValueError
    flags, questions, answers = struct.unpack("!H", payload[2:4])[0], struct.unpack("!H", payload[4:6])[0], struct.unpack("!H", payload[6:8])[0]
    if (not flags & 0x8000 or flags & 0x0200 or flags & 0x7800
            or (flags & 0x000F) != 0 or questions != 1 or answers < 1):
        raise ValueError
    question = QNAME + struct.pack("!HH", 1, 1)
    if payload[12:12 + len(question)] != question:
        raise ValueError
    offset = 12 + len(question)
    valid_answers = 0
    for _ in range(answers):
        offset = _skip_name(payload, offset)
        if offset + 10 > len(payload):
            raise ValueError
        _rtype, _rclass, _ttl, rdlength = struct.unpack("!HHIH", payload[offset:offset + 10])
        offset += 10
        if offset + rdlength > len(payload):
            raise ValueError
        if _rtype == 1 and _rclass == 1 and rdlength == 4:
            # Require actual IPv4 RDATA bytes, rather than accepting ANCOUNT alone.
            ipaddress.ip_address(payload[offset:offset + rdlength])
            valid_answers += 1
        offset += rdlength
    if valid_answers < 1:
        raise ValueError
    return answers


def probe_udp(proxy, timeout, stop_event=None):
    """Perform one SOCKS5 UDP DNS query and return a redacted diagnostic row."""
    started = time.monotonic()
    endpoint = None
    tcp = None
    udp = None
    try:
        if type(timeout) not in (int, float) or timeout <= 0:
            raise ValueError
        host, port, version = _validate_proxy(proxy, timeout)
        endpoint = f"socks5-udp://{host}:{port}"
        deadline = time.monotonic() + float(timeout)
        tcp = _connect(host, port, deadline, stop_event)
        _send(tcp, b"\x05\x01\x00", deadline, stop_event)
        greeting = _recv(tcp, 2, deadline, stop_event)
        if greeting != b"\x05\x00":
            raise ValueError
        _send(tcp, b"\x05\x03\x00\x01\x00\x00\x00\x00\x00\x00", deadline, stop_event)
        head = _recv(tcp, 4, deadline, stop_event)
        if head[:3] != b"\x05\x00\x00":
            raise ValueError
        relay_host, relay_port, _ = _recv_relay_address(tcp, head, deadline, stop_event)
        relay = ipaddress.ip_address(relay_host)
        proxy_addr = ipaddress.ip_address(host)
        if relay.is_unspecified:
            relay_host = host
            relay = proxy_addr
        if not relay.is_loopback or relay != proxy_addr or not 1 <= relay_port <= 65535:
            raise ValueError
        family = socket.AF_INET6 if version == 6 else socket.AF_INET
        udp = socket.socket(family, socket.SOCK_DGRAM)
        udp.setblocking(False)
        udp.connect((relay_host, relay_port))
        identifier, query = _dns_query()
        _send(udp, _udp_packet(query), deadline, stop_event)
        sent_at = time.monotonic()
        while True:
            _wait(udp, True, deadline, stop_event)
            packet = udp.recv(65535)
            if len(packet) < 4 or packet[:2] != b"\x00\x00" or packet[2] != 0:
                continue
            try:
                response_host, response_port, offset = _socks_address(packet, 3)
                if response_host != TARGET_IP or response_port != TARGET_PORT:
                    continue
                answers = _valid_dns(packet[offset:], identifier)
            except (ValueError, struct.error):
                continue
            return _row(started, "passed", endpoint, metrics={"rtt_ms": round((time.monotonic() - sent_at) * 1000, 1),
                         "answers": answers, "target": f"{TARGET_IP}:{TARGET_PORT}"})
    except InterruptedError:
        return _row(started, "skipped", endpoint, "测试已取消。")
    except TimeoutError:
        return _row(started, "failed", endpoint, "SOCKS5 UDP 专项超过请求超时。") | {"error_category": "timeout"}
    except Exception:
        return _row(started, "failed", endpoint, "SOCKS5 UDP Associate 或 DNS 往返失败。")
    finally:
        for sock in (udp, tcp):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
