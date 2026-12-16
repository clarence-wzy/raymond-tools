"""Core logic for local Clash/Mihomo health checks.

The module uses only the Python standard library. It never changes the selected
Clash node; node-delay checks use the read-only controller API and HTTP checks
use an explicitly supplied local mixed port.
"""

from __future__ import annotations

import ast
import csv
import http.client
import json
import math
import os
import re
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote, urlsplit


DEFAULT_URLS = (
    "https://www.gstatic.com/generate_204",
    "https://www.cloudflare.com/cdn-cgi/trace",
    "https://www.apple.com/library/test/success.html",
    "https://detectportal.firefox.com/success.txt",
)
DEFAULT_EXPECTED_TEXTS = {
    DEFAULT_URLS[1]: "ip=",
    DEFAULT_URLS[2]: "Success",
    DEFAULT_URLS[3]: "success",
}
def config_candidates(platform=None):
    platform = platform or sys.platform
    if platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")
    elif platform == "darwin":
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    candidates = [base / app / filename
                  for app in ("io.github.clash-verge-rev.clash-verge-rev", "clash-verge", "mihomo", "clash")
                  for filename in ("clash-verge.yaml", "config.yaml")]
    override = os.environ.get("CLASH_CONFIG_PATH")
    return ([Path(override).expanduser()] if override else []) + candidates


CONFIG_CANDIDATES = tuple(config_candidates())


class HealthError(RuntimeError):
    """Expected user-facing error from this tool."""


def _strip_inline_comment(raw: str) -> str:
    """Strip a YAML-style comment while preserving ``#`` inside quotes."""

    quote: str | None = None
    escaped = False
    for index, char in enumerate(raw):
        if quote == '"' and escaped:
            escaped = False
            continue
        if quote == '"' and char == "\\":
            escaped = True
            continue
        if quote and char == quote:
            quote = None
        elif not quote and char in {"'", '"'}:
            quote = char
        elif not quote and char == "#" and (index == 0 or raw[index - 1].isspace()):
            return raw[:index].rstrip()
    return raw.strip()


def _parse_scalar(raw: str) -> Any:
    value = _strip_inline_comment(raw)
    if value in {"", "null", "Null", "NULL", "~"}:
        return None
    if value.lower() in {"true", "false"}:
        return value.lower() == "true"
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        try:
            parsed = ast.literal_eval(value)
            return None if parsed == "" else parsed
        except (SyntaxError, ValueError):
            return value[1:-1]
    if value.startswith("\\"):
        return value
    try:
        return int(value)
    except ValueError:
        return value


def _normalize_pipe_path(value: str) -> str:
    """Return the canonical Windows named-pipe spelling.

    Config files may contain a path copied with doubled or tripled
    backslashes.  Collapse separator runs, then restore the required two
    leading backslashes in ``\\\\.\\pipe\\...``.
    """

    collapsed = re.sub(r"\\+", r"\\", value.strip())
    if collapsed.lower().startswith(r"\.\pipe"):
        return "\\" + collapsed
    return value.strip()


def read_runtime_config(path: Path) -> dict[str, Any]:
    """Read only the top-level runtime fields needed by the tool."""

    fields = {"mixed-port", "external-controller", "external-controller-pipe", "external-controller-unix", "secret"}
    values: dict[str, Any] = {}
    pattern = re.compile(r"^(mixed-port|external-controller|external-controller-pipe|external-controller-unix|secret):\s*(.*?)\s*$")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise HealthError(f"无法读取 Clash 配置：{path}；{error}") from error
    for line in text.splitlines():
        match = pattern.match(line)
        if match and match.group(1) in fields:
            key = match.group(1)
            parsed = _parse_scalar(match.group(2))
            if key == "external-controller-pipe" and isinstance(parsed, str):
                parsed = _normalize_pipe_path(parsed)
            values[key] = parsed
    values["config_path"] = str(path)
    return values


def discover_config(path: str | None = None) -> Path | None:
    if path:
        candidate = Path(path).expanduser().resolve()
        return candidate if candidate.is_file() else None
    for candidate in CONFIG_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def resolve_proxy(explicit: str | None = None, config_path: str | Path | None = None) -> str:
    """Resolve the local mixed-port proxy without enabling system proxying."""

    if explicit:
        return explicit
    configured = discover_config(str(config_path) if config_path else None)
    if config_path and not configured:
        raise HealthError(f"找不到指定的 Clash 配置：{config_path}")
    if configured:
        values = read_runtime_config(configured)
        mixed_port = values.get("mixed-port")
        if isinstance(mixed_port, int) and mixed_port > 0:
            return f"http://127.0.0.1:{mixed_port}"
    return "http://127.0.0.1:7897"


def _pipe_path(value: str | None) -> str | None:
    if not value:
        return None
    value = _normalize_pipe_path(value)
    return value if value.startswith("\\\\.\\pipe\\") else None


class _PipeFile:
    """File wrapper whose close/flush are safe for HTTPResponse lifecycle."""

    def __init__(self, raw):
        self.raw = raw

    def close(self) -> None:
        # The owning HTTP connection closes the raw pipe after the response.
        pass

    def flush(self) -> None:
        pass

    def __getattr__(self, name):
        return getattr(self.raw, name)


class _PipeSocket:
    def __init__(self, path: str):
        self.file = open(path, "r+b", buffering=0)
        self.http_file = _PipeFile(self.file)

    def sendall(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            count = self.file.write(view)
            if not count:
                raise ConnectionError("命名管道写入失败")
            view = view[count:]

    def makefile(self, _mode: str, *_args: Any) -> Any:
        return self.http_file

    def close(self) -> None:
        # HTTPConnection closes the socket before HTTPResponse has read it.
        pass


class _PipeHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("clash-pipe", timeout=timeout)
        self.pipe_path = path
        self.pipe_socket: _PipeSocket | None = None

    def connect(self) -> None:
        self.pipe_socket = _PipeSocket(self.pipe_path)
        self.sock = self.pipe_socket

    def close(self) -> None:
        # HTTPConnection may call close() from getresponse() when the server
        # advertises ``Connection: close``.  Keep the raw pipe alive until
        # HTTPResponse has consumed its body; Controller.get() calls
        # close_pipe() in its finally block.
        super().close()

    def close_pipe(self) -> None:
        if self.pipe_socket is not None:
            self.pipe_socket.file.close()
            self.pipe_socket = None


class Controller:
    """Small HTTP client for a Mihomo external controller."""

    def __init__(self, endpoint: str, secret: str | None = None, timeout: float = 5.0):
        self.endpoint = endpoint
        self.secret = secret or ""
        self.timeout = timeout
        parsed = urlsplit(endpoint if "://" in endpoint else f"http://{endpoint}")
        self.scheme = parsed.scheme
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or 9090

    def _connection(self) -> http.client.HTTPConnection:
        if self.scheme == "pipe":
            pipe_path = _pipe_path(self.endpoint.removeprefix("pipe://"))
            if not pipe_path:
                raise HealthError(f"无效的 Clash 命名管道地址：{self.endpoint}")
            return _PipeHTTPConnection(pipe_path, self.timeout)
        return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)

    def get(self, path: str) -> Any:
        connection = self._connection()
        headers = {"Connection": "close"}
        if self.secret:
            headers["Authorization"] = f"Bearer {self.secret}"
        try:
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            body = response.read()
            response.close()
            if response.status != 200:
                detail = body.decode("utf-8", "replace")[:300]
                raise HealthError(f"Clash 控制接口返回 HTTP {response.status}：{detail}")
            try:
                return json.loads(body.decode("utf-8"))
            except json.JSONDecodeError as error:
                raise HealthError(f"Clash 控制接口返回了非 JSON 内容：{path}") from error
        except (OSError, http.client.HTTPException) as error:
            raise HealthError(f"无法连接 Clash 控制接口：{self.endpoint}；{error}") from error
        finally:
            connection.close()
            if isinstance(connection, _PipeHTTPConnection):
                connection.close_pipe()

    def status(self) -> dict[str, Any]:
        config = self.get("/configs")
        proxies = self.get("/proxies").get("proxies", {})
        groups = []
        for name, value in proxies.items():
            if value.get("all") is not None:
                groups.append({"name": name, "type": value.get("type"), "selected": value.get("now"), "members": value.get("all", [])})
        return {
            "version": self.get("/version"),
            "mode": config.get("mode"),
            "tun_enabled": bool(config.get("tun", {}).get("enable")),
            "groups": groups,
        }

    def group_nodes(self, group: str) -> list[str]:
        proxies = self.get("/proxies").get("proxies", {})
        value = proxies.get(group)
        if not value or value.get("all") is None:
            raise HealthError(f"找不到代理组或该对象不是代理组：{group}")
        return [name for name in value.get("all", []) if name not in {"DIRECT", "REJECT"}]

    def node_delay(self, node: str, url: str, timeout_ms: int) -> dict[str, Any]:
        path = f"/proxies/{quote(node, safe='')}" f"/delay?url={quote(url, safe='')}&timeout={timeout_ms}"
        value = self.get(path)
        return {"node": node, "url": url, "delay_ms": value.get("delay"), "ok": isinstance(value.get("delay"), (int, float))}


@dataclass
class ProbeResult:
    timestamp: str
    url: str
    via: str
    ok: bool
    status: int | None
    elapsed_ms: float | None
    bytes_read: int
    error: str | None = None
    error_category: str | None = None
    phase_ms: dict[str, float] | None = None


def _proxy_label(proxy: str | None) -> str:
    """Return a report-safe proxy label without embedded credentials."""

    if not proxy:
        return "direct"
    try:
        parsed = urlsplit(proxy)
        if parsed.scheme and parsed.hostname:
            host = parsed.hostname
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            port = f":{parsed.port}" if parsed.port else ""
            return f"{parsed.scheme}://{host}{port}"
    except ValueError:
        pass
    return "proxy"


def _redact_error(error: Exception) -> str:
    """Remove URI userinfo from exception text before it enters a report."""

    message = str(error)
    return re.sub(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@", r"\1***@", message)[:300]


def probe_once(url: str, proxy: str | None, timeout: float, max_bytes: int = 256 * 1024) -> ProbeResult:
    # Keep the legacy CLI on the same strict transport as Web stability jobs.
    # A missing proxy must fail closed, never consult system/network defaults.
    from .stability import strict_probe
    expected_text = DEFAULT_EXPECTED_TEXTS.get(url)
    return (strict_probe(url, proxy, timeout, expected_text) if expected_text is not None
            else strict_probe(url, proxy, timeout))


def run_probes(urls: Iterable[str], proxy: str | None, rounds: int, interval: float, timeout: float,
               include_baseline: bool = False, progress=None, stop_event=None) -> list[ProbeResult]:
    if include_baseline:
        raise HealthError("已禁用直连基线；所有测试必须使用显式代理。")
    if not proxy:
        raise HealthError("必须指定代理；禁止直连测试。")
    if rounds < 1:
        raise HealthError("rounds 必须至少为 1。")
    if interval < 0 or timeout <= 0:
        raise HealthError("interval 不能为负数，timeout 必须为正数。")
    targets = list(dict.fromkeys(urls))
    if not targets:
        raise HealthError("至少需要一个测试 URL。")
    results: list[ProbeResult] = []
    for index in range(rounds):
        if stop_event is not None and stop_event.is_set():
            break
        for url in targets:
            if stop_event is not None and stop_event.is_set():
                break
            result = probe_once(url, proxy, timeout)
            results.append(result)
            if progress:
                progress(index + 1, rounds, result)
        if index + 1 < rounds and interval:
            if stop_event is not None:
                stop_event.wait(interval)
            else:
                time.sleep(interval)
    return results


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * q
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return round(ordered[lower], 1)
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower), 1)


def summarize(results: Iterable[ProbeResult]) -> dict[str, Any]:
    items_all = list(results)
    rows = [asdict(item) for item in items_all]
    summaries = []
    for key in sorted({(item.via, item.url) for item in items_all}):
        via, url = key
        items = [item for item in items_all if item.via == via and item.url == url]
        times = [float(item.elapsed_ms) for item in items if item.ok and item.elapsed_ms is not None]
        failures = Counter(item.error_category for item in items if not item.ok and item.error_category)
        phase_values = {
            phase: [float(item.phase_ms[phase]) for item in items
                    if item.ok and isinstance(item.phase_ms, dict)
                    and isinstance(item.phase_ms.get(phase), (int, float))
                    and math.isfinite(float(item.phase_ms[phase]))]
            for phase in ("proxy_connect", "tls", "response_headers", "response_body")
        }
        summaries.append({
            "via": via,
            "url": url,
            "count": len(items),
            "success": sum(item.ok for item in items),
            "success_rate": round(sum(item.ok for item in items) / len(items), 4) if items else 0,
            "avg_ms": round(sum(times) / len(times), 1) if times else None,
            "p50_ms": _percentile(times, 0.50),
            "p95_ms": _percentile(times, 0.95),
            "min_ms": min(times) if times else None,
            "max_ms": max(times) if times else None,
            "failure_categories": dict(sorted(failures.items())),
            "phase_p95_ms": {phase: _percentile(values, .95) for phase, values in phase_values.items()},
        })
    return {"summary": summaries, "results": rows}


def write_report(report: dict[str, Any], path: Path, fmt: str = "json") -> None:
    if path.exists():
        raise HealthError(f"输出文件已经存在，请指定新路径：{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "json":
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    elif fmt == "csv":
        with path.open("x", encoding="utf-8-sig", newline="") as stream:
            rows = report.get("results", [])
            fields = ["timestamp", "url", "via", "ok", "status", "elapsed_ms", "bytes_read", "error",
                      "error_category", "phase_ms"]
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows({key: json.dumps(row.get(key), ensure_ascii=False, sort_keys=True)
                              if key == "phase_ms" and isinstance(row.get(key), dict) else row.get(key)
                              for key in fields} for row in rows)
    else:
        raise HealthError(f"不支持的报告格式：{fmt}")
