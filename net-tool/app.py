#!/usr/bin/env python3
"""Serve the local network tools in a browser, using only the standard library."""

from __future__ import annotations

import argparse
import json
import mimetypes
import socket
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from clash_health import api, monitor_web, multisource
from clash_health.core import HealthError, _redact_error


ROOT = Path(__file__).resolve().parent
WEB = ROOT / "clash_health" / "web"
STATIC_FILES = {"/": WEB / "index.html", "/clash_health/": WEB / "index.html",
                "/clash_health/monitor.css": WEB / "monitor.css",
                "/clash_health/app.js": WEB / "app.js", "/clash_health/style.css": WEB / "style.css"}
MAX_REQUEST_SIZE = 1024 * 1024


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Handler(BaseHTTPRequestHandler):
    manager = api.JobManager()
    monitor = monitor_web.Service()
    sources = multisource.Service()
    start_lock = threading.Lock()

    def log_message(self, format, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def send_body(self, status, body, content_type, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, status, value):
        self.send_body(status, json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                       "application/json; charset=utf-8")

    def local_request(self):
        allowed = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        origin = self.headers.get("Origin")
        if (self.headers.get("Host") not in allowed
                or (origin is not None and origin not in {"http://" + host for host in allowed})
                or self.headers.get("Sec-Fetch-Site") == "cross-site"):
            self.send_json(403, {"error": "仅允许本机页面访问。"})
            return False
        return True

    def do_GET(self):
        if not self.local_request():
            return
        route = urlsplit(self.path)
        try:
            if route.path == "/api/defaults":
                self.send_json(200, api.defaults())
                return
            parts = route.path.strip("/").split("/")
            if route.path == "/api/sources":
                self.send_json(200, self.sources.status())
                return
            if route.path == "/api/monitor":
                self.send_json(200, monitor_web.status())
                return
            if parts[0] == "monitor":
                self.send_body(200, monitor_web.page(parts).encode("utf-8"), "text/html; charset=utf-8")
                return
            if len(parts) in (3, 4) and parts[:2] == ["api", "jobs"]:
                if len(parts) == 3:
                    self.send_json(200, self.manager.snapshot(parts[2]))
                    return
                if parts[3] == "report":
                    fmt = parse_qs(route.query).get("format", ["json"])[0]
                    body, content_type, filename = self.manager.export(parts[2], fmt)
                    self.send_body(200, body, content_type, filename)
                    return
            if route.path == "/clash_health":
                self.send_response(308)
                self.send_header("Location", "/clash_health/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            path = STATIC_FILES.get(route.path)
            if path is None or not path.is_file():
                self.send_json(404, {"error": "未找到资源。"})
                return
            content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            self.send_body(200, path.read_bytes(), content_type + "; charset=utf-8")
        except api.JobNotFound:
            self.send_json(404, {"error": "任务不存在或已过期，请重新开始测试。"})
        except api.BusyError as error:
            self.send_json(409, {"error": str(error)})
        except (ValueError, HealthError, OSError) as error:
            self.send_json(400, {"error": _redact_error(error)})

    def do_POST(self):
        if not self.local_request():
            return
        route = urlsplit(self.path).path
        parts = route.strip("/").split("/")
        cancel = len(parts) == 4 and parts[:2] == ["api", "jobs"] and parts[3] == "cancel"
        if route not in ("/api/start", "/api/inspect", "/api/monitor/start", "/api/monitor/stop",
                         "/api/sources/start", "/api/sources/stop") and not cancel:
            self.send_json(404, {"error": "未找到接口。"})
            return
        if self.headers.get_content_type() != "application/json":
            self.send_json(415, {"error": "请求格式必须为 JSON。"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_REQUEST_SIZE or self.headers.get("Transfer-Encoding"):
                self.send_json(413, {"error": "请求体不能为空且不能超过 1 MB；YAML 文件上限 256 KB。"})
                return
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise api.ValidationError("请求参数必须为 JSON 对象。")
            if route == "/api/sources/stop":
                value = self.sources.cancel(payload.get("task"))
            elif route == "/api/monitor/stop":
                value = self.monitor.cancel(payload.get("id"))
            elif cancel:
                value = self.manager.cancel(parts[2])
            elif route == "/api/inspect":
                value = api.inspect(payload)
            else:
                with self.start_lock:
                    if self.sources.status()["running"]:
                        raise api.BusyError("多源对照正在运行，请稍后再试。")
                    if route == "/api/sources/start":
                        if self.manager.busy():
                            raise api.BusyError("请先等待当前测试结束。")
                        value = self.sources.start(payload)
                    elif route == "/api/monitor/start":
                        value = self.monitor.start(payload)
                    else:
                        value = self.manager.start(payload)
            self.send_json(200, value)
        except api.JobNotFound:
            self.send_json(404, {"error": "任务不存在或已过期，请重新开始测试。"})
        except api.BusyError as error:
            self.send_json(409, {"error": str(error)})
        except (ValueError, HealthError, OSError) as error:
            self.send_json(400, {"error": _redact_error(error)})


def main():
    parser = argparse.ArgumentParser(description="启动本地网络检测 Web 页面，参数在浏览器中填写。")
    parser.add_argument("--port", type=int, default=8766, help="首选端口，默认 8766；占用时尝试后续端口")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口必须为 1 到 65535。")
    server = None
    for port in range(args.port, min(args.port + 20, 65536)):
        try:
            server = LocalServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        parser.error("无法绑定本地端口，请用 --port 指定其他端口。")
    url = f"http://127.0.0.1:{server.server_port}"
    print(f"Net Tool 已启动：{url}\n参数在页面填写；关闭窗口或按 Ctrl+C 停止服务。", flush=True)
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        Handler.sources.close()
        Handler.monitor.close()
        Handler.manager.close()
        server.server_close()


if __name__ == "__main__":
    main()
