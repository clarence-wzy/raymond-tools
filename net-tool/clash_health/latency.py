"""Paired timings on the selected node. No direct HTTP requests."""

import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import diagnostics as protocol
from .core import DEFAULT_URLS, _percentile

TARGET = DEFAULT_URLS[0]


def distribution(samples):
    good = [v for v in samples if v is not None]
    return {"ms": samples, "success": len(good), "attempts": len(samples),
            "p50_ms": _percentile(good, .5), "p95_ms": _percentile(good, .95),
            "max_ms": max(good, default=None)}


def _result(name, start, stop, ok, endpoint, metrics, limitations):
    status = "skipped" if stop.is_set() else "passed" if ok else "failed"
    return {"name": name, "elapsed_ms": round((time.monotonic() - start) * 1000, 1),
            "status": status, "endpoint": endpoint, "metrics": metrics, "limitations": limitations,
            "error": None if status == "passed" else "已停止" if status == "skipped" else "存在失败或有效样本不足"}


def tcp(node, timeout, stop):
    """Only the public IPv4 and port already validated and used by the runtime."""
    start = time.monotonic()
    samples = []
    for index in range(15):
        if stop.is_set() or (index and stop.wait(.25)):
            break
        then = time.monotonic()
        try:
            with socket.create_connection((node["server"].strip(), node["port"]), min(timeout, 3)):
                samples.append(round((time.monotonic() - then) * 1000, 1))
        except OSError:
            samples.append(None)
    metrics = distribution(samples)
    changes = [abs(a - b) for a, b in zip(samples, samples[1:]) if a is not None and b is not None]
    metrics["median_change_ms"] = _percentile(changes, .5)
    return _result("tcp", start, stop, metrics["success"] == 15, "节点 TCP 端口", metrics,
                   "仅建连后关闭，不含协议认证、目标站或 ICMP；波动取相邻成功样本绝对差的中位数。")


def _request(conn, path, timeout, stop, reuse):
    if stop.is_set():
        raise protocol._Cancelled
    previous = conn.sock
    if reuse:
        if previous is None:
            raise protocol._InvalidResponse
        previous.settimeout(timeout)
    then = time.monotonic()
    # The session watchdog also enforces the whole session bound.
    timer = threading.Timer(timeout, conn.abort)
    timer.start()
    try:
        conn.request("GET", path, headers={"Accept-Encoding": "identity"})
        with conn.getresponse() as response:
            if response.status != 204 or response.read(1) or (reuse and conn.transport is not previous):
                raise protocol._InvalidResponse
        elapsed = time.monotonic() - then
        if elapsed >= timeout or conn.expired.is_set():
            raise TimeoutError
        return round(elapsed * 1000, 1)
    finally:
        timer.cancel()
        timer.join()


def reuse(proxy, timeout, stop):
    start = time.monotonic()
    cold, warm = [], []
    for _ in range(10):
        if stop.is_set():
            break
        first = second = None
        try:
            with protocol._transport(proxy, TARGET, 2 * timeout, stop) as (conn, _, _, path):
                first = _request(conn, path, timeout, stop, False)
                second = _request(conn, path, timeout, stop, True)
        except Exception:
            pass
        cold.append(first)
        warm.append(second)
    paired = [a - b for a, b in zip(cold, warm) if a is not None and b is not None]
    return _result("reuse", start, stop, len(paired) == 10, TARGET,
                   {"cold": distribution(cold), "warm": distribution(warm),
                    "saved_ms": _percentile(paired, .5), "pairs": len(paired)},
                   "同一 HTTPS 目标连续两次 GET，第二次须复用原连接。节省值为配对差中位数。")


def _trial(proxy, timeout, stop, settings, transfer, trial):
    ready = threading.Event()
    idle, loaded, recovery = trial["idle"], trial["loaded"], trial["recovery"]
    duration = 10 * timeout + settings["sample_seconds"] + 8
    with protocol._transport(proxy, TARGET, duration, stop) as (conn, _, _, path):
        def probe():
            return _request(conn, path, timeout, stop, True)

        _request(conn, path, timeout, stop, False)
        for _ in range(5):
            idle.append(probe())
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(transfer, proxy, timeout, stop, settings, body_ready=ready)
            try:
                while not ready.wait(.05):
                    if future.done() or stop.is_set():
                        break
                # Only include requests completed inside the body transfer window.
                while ready.is_set() and not future.done() and not stop.wait(.12):
                    if not ready.is_set():
                        break
                    value = probe()
                    if ready.is_set():
                        loaded.append(value)
                    else:
                        trial["boundary_ms"] = value
            finally:
                trial["download"] = future.result()
        if not stop.wait(.6):
            for _ in range(3):
                recovery.append(probe())


def loaded(proxy, timeout, stop, settings, transfer):
    start = time.monotonic()
    trials = []
    for _ in range(settings["repeats"]):
        if stop.is_set():
            break
        trial = {"idle": [], "loaded": [], "recovery": [], "status": "failed"}
        trials.append(trial)
        try:
            _trial(proxy, timeout, stop, settings, transfer, trial)
        except protocol._HTTPStatus as error:
            trial["error"] = str(error)
            continue
        except Exception:
            trial["error"] = "请求、复用或下载失败"
            continue
        if len(trial["loaded"]) >= 3 and len(trial["recovery"]) == 3:
            trial["status"] = "passed"
            trial["extra_ms"] = round(_percentile(trial["loaded"], .5) - _percentile(trial["idle"], .5), 1)
        else:
            trial["error"] = "下载窗口内样本不足"
    good = [t for t in trials if t["status"] == "passed"]
    metrics = {key: distribution([v for t in good for v in t[key]]) for key in ("idle", "loaded", "recovery")}
    metrics.update(trials=trials, valid=len(good), extra_ms=_percentile([t["extra_ms"] for t in good], .5))
    return _result("loaded", start, stop, len(good) == settings["repeats"], TARGET, metrics,
                   "同一连接在 Cloudflare 下载前、中、后采样。增量取各有效轮中位差的中位数。单连接下载不保证跑满带宽。")
