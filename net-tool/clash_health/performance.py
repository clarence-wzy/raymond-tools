"""Bounded, repeatable proxy performance checks, separate from baseline probes."""

import socket
import time
from concurrent.futures import ThreadPoolExecutor

from . import diagnostics as protocol
from .core import DEFAULT_URLS, _percentile
from .diagnostics_udp import probe_udp
from .stability import strict_probe


DEFAULT_SETTINGS = {"repeats": 3, "download_mib": 32, "sample_seconds": 10,
                    "upload_mib": 4, "connection_seconds": 30, "udp_samples": 10,
                    "udp_interval": 60, "load_concurrency": 4}
LIMITS = {"repeats": (2, 5), "download_mib": (1, 128), "sample_seconds": (3, 30),
          "upload_mib": (1, 32), "connection_seconds": (5, 120), "udp_samples": (3, 30),
          "udp_interval": (30, 3600), "load_concurrency": (2, 8)}
UPLOAD_URL = "https://speed.cloudflare.com/__up"


def _transfer(proxy, timeout, stop, settings, upload=False, *, body_ready=None):
    limit = settings["upload_mib" if upload else "download_mib"] * 1024 * 1024
    seconds = settings["sample_seconds"]
    endpoint = UPLOAD_URL if upload else f"https://speed.cloudflare.com/__down?bytes={limit}"
    started = time.monotonic()
    count = 0
    with protocol._transport(proxy, endpoint, timeout + seconds, stop) as (connection, _, _, path):
        response = None
        try:
            if upload:
                connection.putrequest("POST", path)
                connection.putheader("Content-Length", str(limit))
                connection.putheader("Content-Type", "application/octet-stream")
                connection.putheader("Connection", "close")
                connection.endheaders()
                block = b"\x00" * 65536
                while count < limit:
                    if protocol._stopped(stop):
                        raise protocol._Cancelled
                    connection.sock.settimeout(connection.remaining())
                    size = min(len(block), limit - count)
                    connection.send(block[:size])
                    count += size
                response = connection.getresponse()
                if not 200 <= response.status < 300:
                    raise protocol._HTTPStatus(response.status)
                # A successful final HTTP response acknowledges the full upload.
                reason = "byte_cap"
            else:
                connection.request("GET", path, headers={"Accept-Encoding": "identity", "Connection": "close"})
                response = connection.getresponse()
                if response.status != 200:
                    raise protocol._HTTPStatus(response.status)
                if response.getheader("Content-Encoding", "identity").lower() != "identity":
                    raise protocol._InvalidResponse
                body_started = time.monotonic()
                reason = "byte_cap"
                while count < limit:
                    if protocol._stopped(stop):
                        raise protocol._Cancelled
                    left = seconds - (time.monotonic() - body_started)
                    if left <= 0:
                        reason = "time_cap"
                        break
                    connection.transport.settimeout(min(connection.remaining(), left))
                    try:
                        chunk = response.read1(min(65536, limit - count))
                    except socket.timeout:
                        if count and time.monotonic() - body_started >= seconds:
                            reason = "time_cap"
                            break
                        raise
                    if not chunk:
                        if count != limit:
                            raise protocol._InvalidResponse
                        break
                    count += len(chunk)
                    if body_ready is not None:
                        body_ready.set()
            elapsed = time.monotonic() - started
            if not count or elapsed <= 0:
                raise protocol._InvalidResponse
            return {"status": "passed", "bytes": count, "elapsed_seconds": round(elapsed, 4),
                    "mbps": round(count * 8 / elapsed / 1e6, 3), "ended_by": reason,
                    "short_sample": elapsed < 3}
        finally:
            if body_ready is not None:
                body_ready.clear()
            if response is not None:
                response.close()


def _repeated_transfer(name, proxy, timeout, stop, settings):
    started = time.monotonic()
    samples = []
    for _ in range(settings["repeats"]):
        if protocol._stopped(stop):
            break
        try:
            samples.append(_transfer(proxy, timeout, stop, settings, name == "upload"))
        except protocol._Cancelled:
            break
        except protocol._HTTPStatus as error:
            samples.append({"status": "failed", "http_status": error.status, "error": str(error)})
        except Exception:
            samples.append({"status": "failed", "error": "传输失败或超时；未回退直连。"})
    rates = [row["mbps"] for row in samples if row["status"] == "passed"]
    complete = len(samples) == settings["repeats"]
    return {"name": name, "status": "skipped" if not complete else "passed" if len(rates) == len(samples) else "failed",
            "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
            "endpoint": UPLOAD_URL if name == "upload" else "https://speed.cloudflare.com/__down",
            "error": None if complete and len(rates) == len(samples) else "有失败样本或测试未完成。",
            "metrics": {"samples": samples, "median_mbps": _percentile(rates, .5),
                        "min_mbps": min(rates) if rates else None, "max_mbps": max(rates) if rates else None,
                        "bytes_total": sum(row.get("bytes", 0) for row in samples)},
            "limitations": "单连接、多次有界传输；速率包含建链、TLS 与响应等待，短样本不代表持续或峰值带宽。"}


def udp_series(proxy, timeout, stop, count):
    started = time.monotonic()
    samples = []
    for _ in range(count):
        if protocol._stopped(stop):
            break
        samples.append(probe_udp(proxy, timeout, stop))
    rates = [row["metrics"]["rtt_ms"] for row in samples if row["status"] == "passed"]
    complete = len(samples) == count and not any(row["status"] == "skipped" for row in samples)
    return {"name": "udp", "status": "skipped" if not complete else "passed" if len(rates) == count else "failed",
            "elapsed_ms": round((time.monotonic() - started) * 1000, 1), "endpoint": "socks5-udp://1.1.1.1:53",
            "error": None if complete and len(rates) == count else "部分 UDP 查询失败或未完成。",
            "metrics": {"timeouts": sum(row.get("error_category") == "timeout" for row in samples),
                        "queries": len(samples), "success": len(rates),
                        "query_failure_rate": (len(samples) - len(rates)) / len(samples) if samples else None,
                        "rtt_median_ms": _percentile(rates, .5), "rtt_p95_ms": _percentile(rates, .95)},
            "limitations": "SOCKS5 UDP DNS 查询成功率与往返耗时；不是通用 UDP 丢包率、游戏延迟或系统泄漏测试。"}


def _load(proxy, timeout, stop, settings):
    started = time.monotonic()
    workers = settings["load_concurrency"]
    # A fixed batch is bounded even on a very fast proxy.
    def probe(_):
        if protocol._stopped(stop):
            return None
        return strict_probe(DEFAULT_URLS[0], proxy, timeout)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        rows = [row for row in pool.map(probe, range(workers * 5)) if row is not None]
    timings = [row.elapsed_ms for row in rows if row.ok]
    return {"name": "load", "status": "skipped" if len(rows) < workers * 5 else "passed" if all(row.ok for row in rows) else "failed",
            "elapsed_ms": round((time.monotonic() - started) * 1000, 1), "endpoint": DEFAULT_URLS[0], "error": None,
            "metrics": {"concurrency": workers, "requests": len(rows), "success": len(timings),
                        "success_rate": len(timings) / len(rows) if rows else None, "p95_ms": _percentile(timings, .95)},
            "limitations": "小请求并发批次，独立于基础成功率；不是最大并发容量或满带宽下延迟测试。"}


def run(proxy, timeout, options, stop, settings):
    results = []
    for name in ("udp", "websocket", "throughput", "upload", "stream", "ipv6", "load"):
        if not options.get(name):
            continue
        if protocol._stopped(stop):
            break
        if name in {"throughput", "upload"}:
            row = _repeated_transfer(name, proxy, timeout, stop, settings)
        elif name == "udp":
            row = udp_series(proxy, timeout, stop, settings["udp_samples"])
        elif name == "load":
            row = _load(proxy, timeout, stop, settings)
        else:
            started = time.monotonic()
            try:
                seconds = settings["connection_seconds"]
                if name == "stream":
                    # httpbin rejects longer durations with HTTP 400.
                    seconds = min(seconds, 10)
                metrics = (protocol._websocket(proxy, timeout + seconds, stop, seconds) if name == "websocket" else
                           protocol._http_check(name, proxy, timeout + seconds if name == "stream" else timeout,
                                                stop, seconds))
                row = protocol._row(name, "passed", started, metrics=metrics)
            except protocol._Cancelled:
                row = protocol._row(name, "skipped", started, error="测试已取消。")
            except protocol._HTTPStatus as error:
                row = protocol._row(name, "failed", started, error=str(error), metrics={"http_status": error.status})
            except Exception:
                row = protocol._row(name, "failed", started, error="专项检测失败或超时；目标服务故障也会导致失败。")
            if name in {"websocket", "stream"}:
                row["limitations"] = f"本次目标观察 {seconds} 秒，不代表数小时连接或任意流式协议。"
            if name == "stream":
                row["limitations"] = f"本次观察 {seconds} 秒，受测试站 10 秒上限约束。"
                row["endpoint"] = f"https://httpbin.org/drip?duration={seconds}&numbytes={protocol.STREAM_BYTES}&delay=0"
        results.append(row)
    return results
