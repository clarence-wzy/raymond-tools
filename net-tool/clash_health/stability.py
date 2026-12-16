"""Strict proxy-only HTTPS probes and observations of long-running stability.

The transport opens sockets only to an explicit loopback HTTP proxy.  Target
hostnames go into CONNECT and TLS SNI; they are never resolved by this client.
There is no proxy bypass, direct fallback, or automatic redirect handling.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import socket
import ssl
import threading
import time
from datetime import datetime
from typing import Iterable
from urllib.parse import quote, urlsplit

from .core import HealthError, ProbeResult, _percentile, _proxy_label, summarize


MAX_RESPONSE_BYTES = 64 * 1024
MAX_EXPECTED_TEXT = 512


class _ProbeFailure(HealthError):
    def __init__(self, category, message, status=None, bytes_read=0, phase_ms=None):
        super().__init__(f"[{category}] {message}")
        self.category = category
        self.status = status
        self.bytes_read = bytes_read
        self.phase_ms = dict(phase_ms or {})


def _endpoints(url, proxy, timeout):
    if (type(timeout) not in (int, float) or (type(timeout) is float and not math.isfinite(timeout))
            or not 0 < timeout <= 3600):
        raise _ProbeFailure("config", "请求超时必须是正数。")
    if not isinstance(proxy, str) or not proxy or not isinstance(url, str):
        raise _ProbeFailure("config", "必须指定本机 HTTP 代理和 HTTPS 地址。")
    try:
        parsed_proxy = urlsplit(proxy)
        host = parsed_proxy.hostname or ""
        if host.lower() == "localhost":
            host = "127.0.0.1"  # Do not invoke local DNS even for the proxy.
        if (parsed_proxy.scheme != "http" or not ipaddress.ip_address(host).is_loopback
                or parsed_proxy.username is not None or parsed_proxy.password is not None
                or parsed_proxy.path not in ("", "/") or parsed_proxy.query or parsed_proxy.fragment
                or not parsed_proxy.port):
            raise ValueError
        target = urlsplit(url)
        target_port = 443 if target.port is None else target.port
        if (target.scheme != "https" or not target.hostname or target_port <= 0
                or target.username is not None or target.password is not None or target.fragment
                or any(char.isspace() or ord(char) < 32 for char in url)):
            raise ValueError
        target_host = target.hostname.encode("idna").decode("ascii")
        path = quote(target.path or "/", safe="/%:@!$&'()*+,;=-._~")
        if target.query:
            path += "?" + quote(target.query, safe="/%?:@!$&'()*+,;=-._~")
        return host, parsed_proxy.port, target_host, target_port, path
    except (ValueError, UnicodeError):
        raise _ProbeFailure("config", "只允许显式本机 HTTP 代理和有效 HTTPS 目标。") from None


class _DeadlineHTTPSConnection(http.client.HTTPSConnection):
    """CONNECT transport with one overall deadline, including slow headers/body."""

    def __init__(self, host, port, timeout, deadline):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self.deadline = deadline
        self.phase = "proxy_connect"
        self.transport = None
        self.expired = threading.Event()
        self.phase_ms: dict[str, float] = {}
        self._http_ready_at: float | None = None

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or self.expired.is_set():
            raise TimeoutError("request deadline")
        return remaining

    def connect(self):
        # HTTPConnection connects only to self.host, the verified loopback IP,
        # then sends CONNECT for the target.  It never resolves the target.
        started = time.monotonic()
        self.timeout = self.remaining()
        # Retain the raw socket before _tunnel(): CONNECT headers can also
        # drip forever unless the watchdog can shut this transport down.
        self.sock = self._create_connection(
            (self.host, self.port), self.timeout, self.source_address)
        self.transport = self.sock
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        if self._tunnel_host:
            self._tunnel()
        self.phase_ms["proxy_connect"] = round((time.monotonic() - started) * 1000, 1)
        self.transport = self.sock
        self.phase = "tls"
        started = time.monotonic()
        self.sock.settimeout(self.remaining())
        self.sock = self._context.wrap_socket(
            self.sock, server_hostname=self._tunnel_host, do_handshake_on_connect=False)
        self.transport = self.sock
        self.sock.settimeout(self.remaining())
        self.sock.do_handshake()
        self.phase_ms["tls"] = round((time.monotonic() - started) * 1000, 1)
        self.phase = "http"
        self._http_ready_at = time.monotonic()

    def abort(self):
        self.expired.set()
        # HTTPResponse may own a makefile after HTTPConnection has set sock to
        # None, so retain the transport for deadline shutdown during body reads.
        transport = self.transport or self.sock
        if transport is not None:
            try:
                transport.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _request(url, proxy, timeout, expected_text=None):
    if expected_text is not None and (not isinstance(expected_text, str)
                                       or not expected_text or len(expected_text) > MAX_EXPECTED_TEXT
                                       or any(ord(char) < 32 and char not in "\r\n\t" for char in expected_text)):
        raise _ProbeFailure("config", "响应内容校验文本无效。")
    host, port, target, target_port, path = _endpoints(url, proxy, timeout)
    deadline = time.monotonic() + timeout
    connection = _DeadlineHTTPSConnection(host, port, timeout, deadline)
    connection.set_tunnel(target, target_port)
    watchdog = threading.Timer(max(0, deadline - time.monotonic()), connection.abort)
    watchdog.daemon = True
    status = None
    body = bytearray()
    response = None
    watchdog.start()
    try:
        connection.request("GET", path, headers={
            "User-Agent": "clash-health/stability", "Connection": "close", "Accept-Encoding": "identity"})
        if connection.sock is not None:
            connection.sock.settimeout(connection.remaining())
        headers_started = connection._http_ready_at or time.monotonic()
        response = connection.getresponse()
        connection.phase_ms["response_headers"] = round((time.monotonic() - headers_started) * 1000, 1)
        status = response.status
        if not 200 <= status < 300:
            # Redirects intentionally fail; no other host can be contacted.
            raise _ProbeFailure("http", f"HTTP {status}。", status)
        connection.phase = "read"
        body_started = time.monotonic()
        while len(body) < MAX_RESPONSE_BYTES:
            remaining = connection.remaining()
            transport = connection.transport or connection.sock
            if transport is not None:
                transport.settimeout(remaining)
            chunk = response.read1(min(8192, MAX_RESPONSE_BYTES - len(body)))
            connection.remaining()
            if not chunk:
                if response.length not in (None, 0):
                    raise _ProbeFailure("read", "响应在声明的长度之前中断。", status, len(body))
                break
            body.extend(chunk)
            if response.isclosed() or response.length == 0:
                break
        connection.phase_ms["response_body"] = round((time.monotonic() - body_started) * 1000, 1)
        if expected_text is not None:
            try:
                decoded = bytes(body).decode("utf-8", errors="replace")
            except Exception:
                decoded = ""
            if expected_text not in decoded:
                raise _ProbeFailure("content", "响应内容未包含预期文本。", status, len(body), connection.phase_ms)
        return status, bytes(body), dict(connection.phase_ms)
    except _ProbeFailure as error:
        if not error.phase_ms:
            error.phase_ms = dict(connection.phase_ms)
        raise
    except Exception as error:
        if isinstance(error, (TimeoutError, socket.timeout)) or connection.expired.is_set() or time.monotonic() >= deadline:
            category, message = "timeout", "请求超过总超时限制。"
        elif isinstance(error, ssl.SSLError) or connection.phase == "tls":
            category, message = "tls", "TLS 证书校验或握手失败。"
        elif connection.phase == "proxy_connect":
            category, message = "proxy_connect", "无法通过本机代理建立 CONNECT 隧道。"
        else:
            category, message = connection.phase, "代理请求或响应读取失败。"
        # Exception text can contain credentials or endpoint-supplied data.
        raise _ProbeFailure(category, message, status, len(body), connection.phase_ms) from None
    finally:
        watchdog.cancel()
        if response is not None:
            response.close()
        connection.close()


def strict_probe(url: str, proxy: str, timeout: float, expected_text: str | None = None) -> ProbeResult:
    """Probe once through a required local proxy; return failures without fallback."""

    started = time.monotonic()
    timestamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
    via = _proxy_label(proxy) if isinstance(proxy, str) and proxy else "proxy-required"
    try:
        response = _request(url, proxy, timeout, expected_text)
        status, body = response[:2]
        phase_ms = response[2] if len(response) > 2 else {}
        return ProbeResult(timestamp, url, via, True, status,
                           round((time.monotonic() - started) * 1000, 1), len(body),
                           None, None, dict(phase_ms))
    except Exception as error:
        failure = error if isinstance(error, _ProbeFailure) else _ProbeFailure("request", "代理请求失败。")
        return ProbeResult(timestamp, url, via, False, failure.status,
                           round((time.monotonic() - started) * 1000, 1), failure.bytes_read, str(failure),
                           failure.category, dict(failure.phase_ms))


def request_exit_ip(proxy: str, url: str, timeout: float) -> str:
    """Read an exit IP through the identical strict CONNECT transport."""

    response = _request(url, proxy, timeout)
    _, body = response[:2]
    try:
        text = body.decode("utf-8").strip()
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            value = None
        candidate = value.get("ip") if isinstance(value, dict) else None
        if candidate is None:
            candidate = next((line[3:].strip() for line in text.splitlines() if line.startswith("ip=")), text)
        if not isinstance(candidate, str):
            raise ValueError
        return str(ipaddress.ip_address(candidate))
    except (ValueError, TypeError, UnicodeError):
        raise HealthError("[exit_ip] 无法从出口检测响应中读取有效 IP。") from None


def _timestamp(value):
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OverflowError):
        raise ValueError("样本时间必须是有效的 ISO 时间。") from None


def _metrics(samples, started_at, now, ended, scope):
    """Outage intervals are observation windows, not inferred root causes."""

    samples = sorted(samples, key=lambda item: _timestamp(item["timestamp"]))
    end = max(float(started_at), float(now))
    failures = 0
    longest_streak = 0
    opened = None
    outages = []
    timings = []
    successes = 0
    for sample in samples:
        stamp = _timestamp(sample["timestamp"])
        if sample["ok"]:
            successes += 1
            elapsed = sample.get("elapsed_ms")
            if type(elapsed) in (float, int) and math.isfinite(elapsed) and elapsed >= 0:
                timings.append(float(elapsed))
            failures = 0
            if opened is not None:
                outages.append({"started_at": opened[1], "recovered_at": sample["timestamp"],
                                "duration_seconds": round(max(0, stamp - opened[0]), 3), "open": False})
                opened = None
        else:
            failures += 1
            longest_streak = max(longest_streak, failures)
            if opened is None:
                opened = (stamp, sample["timestamp"])
    if opened is not None:
        outages.append({"started_at": opened[1], "recovered_at": None,
                        "duration_seconds": round(max(0, end - opened[0]), 3), "open": True})
    count = len(samples)
    return {
        "sample_count": count, "success_count": successes,
        "failure_count": count - successes,
        "timeout_count": sum(sample.get("error_category") == "timeout" for sample in samples),
        "not_successful_within_1500ms": sum(not sample["ok"] or (sample.get("elapsed_ms") or 0) > 1500 for sample in samples),
        "success_rate": round(successes / count, 4) if count else None,
        "max_consecutive_failures": longest_streak, "outage_count": len(outages),
        "ongoing_outage": opened is not None, "observation_ended": bool(ended),
        "total_outage_seconds": round(sum(item["duration_seconds"] for item in outages), 3),
        "longest_outage_seconds": max((item["duration_seconds"] for item in outages), default=0),
        "avg_ms": round(sum(timings) / len(timings), 1) if timings else None,
        "p50_ms": _percentile(timings, .5), "p95_ms": _percentile(timings, .95),
        "p99_ms": _percentile(timings, .99),
        "elapsed_seconds": round(max(0, end - float(started_at)), 3),
        "outages": outages, "observation_scope": scope,
    }


def summarize_rounds(rounds: list[dict], started_at: float, now: float, ended: bool = False) -> dict:
    """Summarize all-target-failed rounds, avoiding single-site outage attribution.

    A round is available when at least one target succeeded.  Its latency must
    describe successful probes, not the sum of serial request durations.
    """

    samples = [dict(item, ok=item.get("success", int(bool(item.get("ok")))) > 0) for item in rounds]
    metrics = _metrics(samples, started_at, now, ended, "round_all_targets_failed")
    metrics["partial_failure_rounds"] = sum(
        0 < item.get("success", 0) < item.get("count", 0) for item in rounds)
    return metrics


def summarize_stability(results: Iterable[ProbeResult], started_at: float, now: float,
                        ended: bool = False) -> dict:
    """Return request and per-target metrics; use summarize_rounds for overall health."""

    items = list(results)
    report = summarize(items)
    for summary in report["summary"]:
        times = [item.elapsed_ms for item in items if item.ok and item.elapsed_ms is not None
                 and item.url == summary["url"] and item.via == summary["via"]]
        summary["p99_ms"] = _percentile(times, .99)
    report["stability"] = _metrics(report["results"], started_at, now, ended, "request_observations")
    report["per_target"] = [dict(url=url, **_metrics(
        [row for row in report["results"] if row["url"] == url], started_at, now, ended, "target"))
        for url in sorted({item.url for item in items})]
    return report
