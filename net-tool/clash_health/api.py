"""Isolated, proxy-only stability jobs for the local Web interface."""

from __future__ import annotations

import copy
import csv
import io
import ipaddress
import json
import math
import platform
import sys
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from urllib.parse import urlsplit

from .core import DEFAULT_EXPECTED_TEXTS, DEFAULT_URLS, HealthError, ProbeResult
from .assessment import assess
from . import latency, performance
from .performance import DEFAULT_SETTINGS, LIMITS
from .runtime import IsolatedMihomo, find_mihomo, inspect_yaml, parse_selected_node
from .stability import MAX_EXPECTED_TEXT, request_exit_ip, strict_probe, summarize_rounds, summarize_stability


EXIT_URL = "https://www.cloudflare.com/cdn-cgi/trace"
MAX_YAML_BYTES = 256 * 1024
PROFILES = {
    "quick": {"label": "快速检查", "duration_minutes": 10, "interval": 10, "timeout": 10, "exit_interval": 300},
    "standard": {"label": "标准稳定性", "duration_minutes": 30, "interval": 10, "timeout": 10, "exit_interval": 300},
    "long": {"label": "长时观察", "duration_minutes": 120, "interval": 10, "timeout": 10, "exit_interval": 300},
}
DEFAULT_DIAGNOSTICS = dict.fromkeys(("udp", "websocket", "throughput", "upload", "stream", "ipv6", "load", "tcp", "reuse", "loaded"), False)
DIAGNOSTIC_LABELS = {"tcp": "节点 TCP 建连", "reuse": "连接复用", "loaded": "下载负载延迟",
                     "udp": "UDP 往返", "websocket": "WebSocket",
                     "throughput": "多次下载", "upload": "多次上传", "load": "并发访问",
                     "stream": "持续读取", "ipv6": "IPv6 可达性"}


def run_diagnostics(proxy, timeout, options, stop_event, settings=None):
    """Import optional protocol probes only when a job requests diagnostics."""
    from .performance import run
    return run(proxy, timeout, options, stop_event, settings or DEFAULT_SETTINGS)


def next_slot(due, finished, interval):
    """Skip overdue slots instead of overlapping rounds or issuing a burst."""
    following = due + interval
    missed = max(0, math.ceil((finished - following) / interval - 1e-9))
    return following + missed * interval, missed


def slot_count(start, end, interval):
    return max(0, math.ceil((end - start) / interval - 1e-9))


class ValidationError(ValueError):
    """Invalid form parameters, safe for display."""


class BusyError(RuntimeError):
    """A stability test is already running."""


class JobNotFound(KeyError):
    """The job is unknown or expired."""


def _timestamp(epoch=None):
    return datetime.fromtimestamp(time.time() if epoch is None else epoch).astimezone().isoformat(timespec="milliseconds")


def _string(payload, key, default="", limit=4096):
    value = payload.get(key, default)
    if not isinstance(value, str) or len(value) > limit:
        raise ValidationError(f"{key} 必须是长度不超过 {limit} 的文本。")
    return value.strip()


def _number(payload, key, default, minimum, maximum):
    value = payload.get(key, default)
    if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
        raise ValidationError(f"{key} 必须是有效数字。")
    if not minimum <= value <= maximum:
        raise ValidationError(f"{key} 必须在 {minimum} 到 {maximum} 之间。")
    return value


def _https_url(value):
    if not isinstance(value, str) or len(value) > 4096 or any(c.isspace() for c in value):
        raise ValidationError("测试地址必须是有效的 HTTPS URL。")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.fragment or parsed.port == 0):
            raise ValueError
        host = parsed.hostname.lower().rstrip(".")
        if host == "localhost" or host.endswith((".localhost", ".local", ".lan")):
            raise ValueError
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise ValueError
    except ValueError as error:
        raise ValidationError("测试地址必须是公网 HTTPS URL，不能包含账号、密码、片段或本地地址。") from error
    return value


def _yaml(payload):
    text = payload.get("yaml")
    if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > MAX_YAML_BYTES:
        raise ValidationError("请上传或粘贴不超过 256 KB 的 YAML 节点配置。")
    return text


def inspect(payload):
    if not isinstance(payload, dict):
        raise ValidationError("请求参数必须为 JSON 对象。")
    return {"nodes": inspect_yaml(_yaml(payload))}


def defaults():
    executable = find_mihomo()
    return {"urls": list(DEFAULT_URLS), "exit_url": EXIT_URL,
            "expected_texts": dict(DEFAULT_EXPECTED_TEXTS), "profiles": copy.deepcopy(PROFILES),
            "diagnostics": dict(DEFAULT_DIAGNOSTICS), "profile": "standard",
            "diagnostic_labels": dict(DIAGNOSTIC_LABELS),
            "diagnostic_settings": dict(DEFAULT_SETTINGS),
            "mihomo_path": str(executable) if executable else "",
            "defaults": {"duration_minutes": 30, "interval": 10, "timeout": 10, "exit_interval": 300}}


def _validate(payload):
    if not isinstance(payload, dict):
        raise ValidationError("请求参数必须为 JSON 对象。")
    if payload.get("kind", "stability") != "stability":
        raise ValidationError("请使用 YAML 独立节点稳定性测试。")
    if payload.get("baseline"):
        raise ValidationError("稳定性测试禁止直连基线。")
    profile = payload.get("profile", "standard")
    if not isinstance(profile, str) or profile not in PROFILES:
        raise ValidationError("测试档位只支持 quick、standard 和 long。")
    preset = PROFILES[profile]
    node = parse_selected_node(_yaml(payload), _string(payload, "node", limit=256))
    expected = _string(payload, "expected_ip", limit=64)
    try:
        address = ipaddress.ip_address(expected)
        if not address.is_global:
            raise ValueError
    except ValueError as error:
        raise ValidationError("请填写该节点预期的公网出口 IP。") from error
    urls = payload.get("urls", list(DEFAULT_URLS))
    if not isinstance(urls, list) or not 1 <= len(urls) <= 10:
        raise ValidationError("请提供 1 到 10 个 HTTPS 测试地址。")
    urls = list(dict.fromkeys(_https_url(value) for value in urls))
    expected_texts = payload.get("expected_texts", {})
    if expected_texts is None:
        expected_texts = {}
    if not isinstance(expected_texts, dict) or len(expected_texts) > len(urls):
        raise ValidationError("响应内容校验必须按测试地址提供文本。")
    normalized_expected = {url: DEFAULT_EXPECTED_TEXTS[url] for url in urls if url in DEFAULT_EXPECTED_TEXTS}
    for target, expected_text in expected_texts.items():
        if target not in urls:
            raise ValidationError("响应内容校验地址必须来自测试地址。")
        if expected_text is None:
            normalized_expected.pop(target, None)
            continue
        if not isinstance(expected_text, str) or not expected_text.strip():
            raise ValidationError("响应内容校验地址必须来自测试地址，文本不能为空。")
        if len(expected_text) > MAX_EXPECTED_TEXT or any(ord(char) < 32 and char not in "\r\n\t" for char in expected_text):
            raise ValidationError("响应内容校验文本不能超过 512 个字符。")
        normalized_expected[target] = expected_text
    diagnostics = payload.get("diagnostics", {})
    if (not isinstance(diagnostics, dict) or set(diagnostics) - set(DEFAULT_DIAGNOSTICS)
            or any(type(value) is not bool for value in diagnostics.values())):
        raise ValidationError("专项检测必须使用已知的布尔选项。")
    diagnostics = {**DEFAULT_DIAGNOSTICS, **diagnostics}
    settings = payload.get("diagnostic_settings", {})
    if not isinstance(settings, dict) or set(settings) - set(DEFAULT_SETTINGS):
        raise ValidationError("专项参数包含未知字段。")
    settings = {**DEFAULT_SETTINGS, **settings}
    for key, (minimum, maximum) in LIMITS.items():
        if type(settings[key]) is not int or not minimum <= settings[key] <= maximum:
            raise ValidationError(f"专项参数 {key} 必须是 {minimum} 到 {maximum} 的整数。")
    executable = find_mihomo(_string(payload, "mihomo_path"))
    if executable is None:
        raise ValidationError("未找到 Mihomo，请在高级设置中指定核心可执行文件的完整路径（macOS 使用 mihomo 或 verge-mihomo）。")
    return {"node": node, "executable": str(executable), "expected_ip": str(address), "urls": urls,
            "expected_texts": normalized_expected, "profile": profile, "diagnostics": diagnostics,
            "diagnostic_settings": settings,
            "exit_url": _https_url(payload.get("exit_url", EXIT_URL)),
            "duration_seconds": _number(payload, "duration_minutes", preset["duration_minutes"], 1, 1440) * 60,
            "interval": _number(payload, "interval", preset["interval"], 1, 300),
            "timeout": _number(payload, "timeout", preset["timeout"], 1, 60),
            "exit_interval": _number(payload, "exit_interval", preset["exit_interval"], 60, 3600)}


class JobManager:
    """One isolated process per job; only redacted measurements survive completion."""

    def __init__(self):
        self._lock = threading.RLock()
        self._jobs = OrderedDict()
        self._closed = False

    def busy(self):
        with self._lock:
            return any(job["state"] in ("running", "stopping") for job in self._jobs.values())

    def start(self, payload):
        options = _validate(payload)
        with self._lock:
            if self._closed:
                raise BusyError("服务正在停止。")
            if self.busy():
                raise BusyError("已有测试正在运行，请先停止或等待完成。")
            while len(self._jobs) >= 5:
                self._jobs.popitem(last=False)
            job_id = uuid.uuid4().hex
            job = {"id": job_id, "kind": "stability", "state": "running", "phase": "starting",
                   "error": None, "stop": threading.Event(), "rows": [], "rounds": [],
                   "started": None, "ended": None, "created": time.time(),
                   "duration_seconds": options["duration_seconds"], "interval": options["interval"],
                   "profile": options["profile"], "targets": list(options["urls"]),
                   "content_checks": [{"url": url, "enabled": url in options["expected_texts"]}
                                      for url in options["urls"]],
                   "diagnostic_options": dict(options["diagnostics"]), "diagnostics": [],
                   "diagnostic_settings": dict(options["diagnostic_settings"]),
                   "scheduling": {"mode": "parallel_fixed_start", "missed_slots": 0,
                                  "scheduled_slots": slot_count(0, options["duration_seconds"], options["interval"]),
                                  "long_gaps": 0, "max_round_gap_seconds": 0},
                   "runtime_events": [], "monotonic_started": None, "observed_seconds": 0,
                   "core_version": None,
                   "timeout": options["timeout"], "node": {key: options["node"][key] for key in ("name", "type")},
                   "path": {"expected_ip": options["expected_ip"], "verified_ip": None,
                            "verified_at": None, "checks": [], "trusted": False}, "runtime": None}
            self._jobs[job_id] = job
            thread = threading.Thread(target=self._run, args=(job, options), daemon=True)
            job["thread"] = thread
            thread.start()
            return self._snapshot(job)

    def _get(self, job_id):
        job = self._jobs.get(job_id)
        if job is None:
            raise JobNotFound("任务不存在或已过期，请重新开始测试。")
        return job

    def _snapshot(self, job):
        now = job["ended"] or time.time()
        started = job["started"] or now
        report = summarize_stability(job["rows"], started, now, ended=job["ended"] is not None)
        report["request_metrics"] = report["stability"]
        report["round_metrics"] = summarize_rounds(job["rounds"], started, now, ended=job["ended"] is not None)
        report["stability"] = {**report["round_metrics"],
                               **{key: report["request_metrics"][key] for key in ("avg_ms", "p50_ms", "p95_ms", "p99_ms")},
                               "latency_scope": "successful_requests"}
        content_checks = []
        for rule in job["content_checks"]:
            rows = [row for row in job["rows"] if row.url == rule["url"]]
            passed = sum(row.ok for row in rows) if rule["enabled"] else 0
            failed = sum(row.error_category == "content" for row in rows) if rule["enabled"] else 0
            unverified = len(rows) - passed - failed if rule["enabled"] else 0
            status = ("disabled" if not rule["enabled"] else "failed" if failed else
                      "partial" if passed and unverified else "passed" if passed else
                      "unverified" if rows else "not_run")
            content_checks.append({**rule, "status": status, "passed": passed, "failed": failed,
                                   "unverified": unverified})
        elapsed = (job["observed_seconds"] if job["ended"] is not None else
                   max(0, time.monotonic() - job["monotonic_started"]) if job["monotonic_started"] is not None else 0)
        report.update({"rounds": copy.deepcopy(job["rounds"]), "path": copy.deepcopy(job["path"]),
                       "scheduling": dict(job["scheduling"]), "runtime_events": copy.deepcopy(job["runtime_events"]),
                       "diagnostics": copy.deepcopy(job["diagnostics"]), "content_checks": content_checks,
                       "node": dict(job["node"]),
                       "meta": {"duration_seconds": job["duration_seconds"], "interval": job["interval"],
                                "timeout": job["timeout"], "started_at": _timestamp(job["started"]) if job["started"] else None,
                                "ended_at": _timestamp(job["ended"]) if job["ended"] else None, "phase": job["phase"],
                                "profile": job["profile"], "targets": list(job["targets"]),
                                "content_checks": copy.deepcopy(job["content_checks"]),
                                "diagnostics": dict(job["diagnostic_options"]),
                                "diagnostic_settings": dict(job["diagnostic_settings"]), "observed_seconds": round(elapsed, 3),
                                "schema_version": 2, "platform": sys.platform, "architecture": platform.machine(),
                                "python_version": platform.python_version(), "core_version": job["core_version"],
                                "latency_scope": "successful_requests", "sampling_mode": "parallel_fixed_start",
                                "limitations": "基础为并行 HTTPS 小请求；请求成功率不是时间可用率，故障时长为采样估计。轮次不重叠，超时或周期专项造成的漏调度单独记录。专项与基础分开，未测系统泄漏、游戏或多地区路径，不能单独归因于节点；系统已有 TUN/VPN 可能影响底层路径。"}})
        report["assessment"] = assess(report, job["state"])
        return {key: job[key] for key in ("id", "kind", "state", "phase", "error", "duration_seconds")} | {
            "completed": len(job["rows"]), "total": 0, "elapsed_seconds": round(elapsed, 1), "report": report}

    def snapshot(self, job_id):
        with self._lock:
            return self._snapshot(self._get(job_id))

    def cancel(self, job_id):
        with self._lock:
            job = self._get(job_id)
            if job["state"] in ("running", "stopping"):
                job["stop"].set()
                job["state"] = "stopping"
                job["phase"] = "stopping"
            return self._snapshot(job)

    def _verify(self, job, runtime, options, initial=False):
        runtime.ensure_alive()
        timestamp = _timestamp()
        try:
            value = str(ipaddress.ip_address(request_exit_ip(runtime.proxy, options["exit_url"], options["timeout"])))
        except (HealthError, ValueError, OSError):
            with self._lock:
                job["path"]["trusted"] = False
                job["path"]["checks"].append({"timestamp": timestamp, "ok": False, "ip": None,
                                               "error": "出口校验请求失败；未使用直连重试。"})
            if initial:
                raise HealthError("初始出口校验失败，未开始稳定性测试。请检查节点、校验地址和预期 IP。")
            return
        runtime.ensure_alive()
        matches = value == options["expected_ip"]
        with self._lock:
            job["path"]["trusted"] = matches
            job["path"]["checks"].append({"timestamp": timestamp, "ok": matches, "ip": value,
                                           "error": None if matches else "出口 IP 与预期不符，立即停止。"})
            if matches:
                job["path"]["verified_ip"] = value
                job["path"]["verified_at"] = timestamp
        if not matches:
            raise HealthError("出口 IP 与预期不符，已停止测试；本次路径不可信。")

    def _wait(self, job, runtime, seconds):
        until = time.monotonic() + max(0, seconds)
        while not job["stop"].is_set():
            runtime.ensure_alive()
            remaining = until - time.monotonic()
            if remaining <= 0:
                return
            job["stop"].wait(min(remaining, 1))

    def _round(self, job, runtime, options, pool, wall, mono):
        runtime.ensure_alive()
        round_started = wall + time.monotonic() - mono

        def probe(url):
            stamp = wall + time.monotonic() - mono
            try:
                expected = options["expected_texts"].get(url)
                result = (strict_probe(url, runtime.proxy, options["timeout"], expected) if expected is not None
                          else strict_probe(url, runtime.proxy, options["timeout"]))
                return replace(result, timestamp=_timestamp(stamp))
            except Exception:
                return ProbeResult(_timestamp(stamp), url, runtime.proxy, False, None, 0, 0,
                                   "[request] 探测发生内部异常。", "request")

        futures = [pool.submit(probe, url) for url in options["urls"]]
        measured = []
        for future in futures:
            result = future.result()
            measured.append(result)
            # Persist observations before a liveness check can abort the job.
            with self._lock:
                job["rows"].append(result)
        timings = [row.elapsed_ms for row in measured if row.ok and row.elapsed_ms is not None]
        with self._lock:
            job["rounds"].append({"timestamp": _timestamp(round_started), "ok": any(row.ok for row in measured),
                                  "count": len(measured), "success": sum(row.ok for row in measured),
                                  "elapsed_ms": round(sum(timings) / len(timings), 1) if timings else None})
        runtime.ensure_alive()

    @contextmanager
    def _periodic_udp(self, job, runtime, options, deadline):
        if not options["diagnostics"]["udp"]:
            yield
            return
        done = threading.Event()
        settings = options["diagnostic_settings"]

        def monitor():
            while not done.wait(settings["udp_interval"]):
                if job["stop"].is_set() or time.monotonic() >= deadline:
                    return
                runtime.ensure_alive()
                stamp = _timestamp()
                row = performance.udp_series(runtime.proxy, options["timeout"], done,
                                             min(3, settings["udp_samples"]))
                with self._lock:
                    job["diagnostics"].append(dict(row, phase="periodic", timestamp=stamp))

        with ThreadPoolExecutor(max_workers=1) as worker:
            task = worker.submit(monitor)
            try:
                yield
            finally:
                done.set()
            task.result()

    def _run(self, job, options):
        runtime = None
        try:
            runtime_options = {"enable_ipv6": True} if options["diagnostics"]["ipv6"] else {}
            runtime = IsolatedMihomo(options["node"], options["executable"], **runtime_options)
            with self._lock:
                job["runtime"] = runtime
            runtime.start(job["stop"])
            version = getattr(runtime, "version", None)
            if isinstance(version, str):
                job["core_version"] = version
            if job["stop"].is_set():
                return
            with self._lock:
                job["phase"] = "verifying"
            self._verify(job, runtime, options, initial=True)
            if job["stop"].is_set():
                return
            if any(options["diagnostics"].values()):
                with self._lock:
                    job["phase"] = "diagnostics"
                for key in ("tcp", "reuse", "loaded"):
                    if not options["diagnostics"].get(key) or job["stop"].is_set():
                        continue
                    runtime.ensure_alive()
                    args = (options["timeout"], job["stop"])
                    if key == "tcp":
                        row = latency.tcp(options["node"], *args)
                    elif key == "reuse":
                        row = latency.reuse(runtime.proxy, *args)
                    else:
                        row = latency.loaded(runtime.proxy, *args, options["diagnostic_settings"], performance._transfer)
                    with self._lock:
                        job["diagnostics"].append(dict(row, phase="initial"))
                runtime.ensure_alive()
                diagnostics = run_diagnostics(runtime.proxy, options["timeout"],
                                              options["diagnostics"], job["stop"], options["diagnostic_settings"])
                for row in diagnostics:
                    row["phase"] = "initial"
                with self._lock:
                    job["diagnostics"].extend(diagnostics)
                runtime.ensure_alive()
                if job["stop"].is_set():
                    return
                self._verify(job, runtime, options, initial=True)
            with self._lock:
                job["started"] = time.time()
                job["monotonic_started"] = time.monotonic()
                job["phase"] = "testing"
            mono, wall = job["monotonic_started"], job["started"]
            deadline = mono + options["duration_seconds"]
            next_verify = time.monotonic() + options["exit_interval"]
            due = mono
            previous_wall = None
            with (ThreadPoolExecutor(max_workers=len(options["urls"])) as pool,
                  self._periodic_udp(job, runtime, options, deadline)):
                while not job["stop"].is_set() and due < deadline:
                    self._wait(job, runtime, max(0, due - time.monotonic()))
                    if job["stop"].is_set() or time.monotonic() >= deadline:
                        if not job["stop"].is_set():
                            with self._lock:
                                job["scheduling"]["missed_slots"] += slot_count(due, deadline, options["interval"])
                        break
                    if time.monotonic() >= next_verify:
                        self._verify(job, runtime, options)
                        next_verify = time.monotonic() + options["exit_interval"]
                    if job["stop"].is_set() or time.monotonic() >= deadline:
                        if not job["stop"].is_set():
                            with self._lock:
                                job["scheduling"]["missed_slots"] += slot_count(due, deadline, options["interval"])
                        break
                    current_wall = time.time()
                    with self._lock:
                        if previous_wall is not None:
                            gap = max(0, current_wall - previous_wall)
                            job["scheduling"]["max_round_gap_seconds"] = max(job["scheduling"]["max_round_gap_seconds"], round(gap, 3))
                            if gap > options["interval"] * 3:
                                job["scheduling"]["long_gaps"] += 1
                    previous_wall = current_wall
                    self._round(job, runtime, options, pool, wall, mono)
                    following, missed = next_slot(due, time.monotonic(), options["interval"])
                    with self._lock:
                        # Do not count slots after the observation deadline.
                        job["scheduling"]["missed_slots"] += min(missed, slot_count(due + options["interval"], deadline, options["interval"]))
                    due = following
                if not job["stop"].is_set() and time.monotonic() < deadline:
                    self._wait(job, runtime, deadline - time.monotonic())
        except HealthError as error:
            if not job["stop"].is_set():
                with self._lock:
                    job["state"] = "failed"
                    job["error"] = str(error)
                    job["runtime_events"].append({"timestamp": _timestamp(), "kind": "runtime_or_path", "error": str(error)})
        except Exception:
            if not job["stop"].is_set():
                with self._lock:
                    job["state"] = "failed"
                    job["error"] = "测试遇到内部错误，已停止独立实例；未回退直连。"
                    job["runtime_events"].append({"timestamp": _timestamp(), "kind": "internal", "error": job["error"]})
        finally:
            try:
                if runtime is not None:
                    runtime.close()
            except Exception:
                with self._lock:
                    job["state"] = "failed"
                    job["error"] = "清理隔离实例失败，请关闭启动窗口并检查残留 Mihomo 进程。"
            options.clear()
            with self._lock:
                job["runtime"] = None
                job["ended"] = time.time()
                if job["monotonic_started"] is not None:
                    job["observed_seconds"] = max(0, time.monotonic() - job["monotonic_started"])
                job["phase"] = "finished"
                if job["state"] != "failed":
                    job["state"] = "cancelled" if job["stop"].is_set() else "completed"

    def export(self, job_id, fmt):
        if fmt not in ("json", "csv"):
            raise ValidationError("报告格式只支持 json 和 csv。")
        value = self.snapshot(job_id)
        if value["state"] in ("running", "stopping"):
            raise BusyError("测试尚未结束，请完成或停止后下载报告。")
        report = value["report"] | {"state": value["state"], "error": value["error"]}
        filename = f"clash-stability-{job_id[:8]}.{fmt}"
        if fmt == "json":
            body = (json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
            return body, "application/json; charset=utf-8", filename
        stream = io.StringIO(newline="")
        fields = ["record_type", "timestamp", "url", "via", "ok", "status", "elapsed_ms", "bytes_read", "error", "error_category", "phase_ms",
                  "proxy_connect_ms", "tls_ms", "response_headers_ms", "response_body_ms",
                  "diagnostic", "diagnostic_result", "enabled", "passed", "failed", "unverified",
                  "ip", "expected_ip", "started_at", "recovered_at", "duration_seconds", "open",
                  "assessment", "request_metrics", "round_metrics", "scheduling", "phase"]
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()

        def write(row):
            writer.writerow({key: (json.dumps(item, ensure_ascii=False, sort_keys=True) if isinstance(item, (dict, list))
                                   else "'" + item if isinstance(item, str) and item.lstrip().startswith(("=", "+", "-", "@")) else item)
                             for key, item in row.items() if key in fields})

        write({"record_type": "job", "timestamp": report["meta"]["ended_at"], "status": value["state"], "error": value["error"],
               "expected_ip": report["path"]["expected_ip"]})
        write({"record_type": "assessment", "assessment": report["assessment"]})
        write({"record_type": "metrics", "request_metrics": report["request_metrics"],
               "round_metrics": report["round_metrics"], "scheduling": report["scheduling"]})
        for event in report["runtime_events"]:
            write({"record_type": "runtime_event", **event})
        for row in report["results"]:
            phases = row.get("phase_ms") or {}
            write({"record_type": "probe", **row,
                   **{phase + "_ms": phases.get(phase) for phase in
                      ("proxy_connect", "tls", "response_headers", "response_body")}})
        for row in report["content_checks"]:
            write({"record_type": "content_check", **row})
        for row in report["diagnostics"]:
            write({"record_type": "diagnostic", **row, "diagnostic_result": row,
                   "diagnostic": row.get("name", row.get("kind", row.get("id")))})
        for row in report["path"]["checks"]:
            write({"record_type": "exit_check", "expected_ip": report["path"]["expected_ip"], **row})
        for row in report["stability"]["outages"]:
            write({"record_type": "outage", **row})
        return stream.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8", filename

    def close(self):
        with self._lock:
            self._closed = True
            jobs = list(self._jobs.values())
            for job in jobs:
                job["stop"].set()
        for job in jobs:
            job["thread"].join(timeout=2)
            runtime = job["runtime"]
            if runtime is not None:
                runtime.close()
