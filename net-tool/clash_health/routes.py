"""Read the actual route of just our own HTTPS tunnels on a local client."""

import argparse
import http.client
import ipaddress
import os
from pathlib import Path
import socket
import time
from urllib.parse import urlsplit

from . import core, diagnostics
from .api import _https_url


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(self.path)
            self.sock = sock
        except Exception:
            sock.close()
            raise


class _UnixController(core.Controller):
    def _connection(self):
        return _UnixConnection(self.endpoint, timeout=self.timeout)


def client(path):
    config = core.read_runtime_config(path)
    endpoint = config.get("external-controller")
    secret = config.get("secret")
    unix = config.get("external-controller-unix")
    if unix and hasattr(socket, "AF_UNIX"):
        if not Path(unix).is_socket() and hasattr(os, "getuid") and Path(unix).name == "verge-mihomo.sock":
            unix = f"/var/run/clash-verge-service/users/{os.getuid()}/verge-mihomo.sock"
        controller = _UnixController(unix, secret)
    elif config.get("external-controller-pipe"):
        controller = core.Controller("pipe://" + config["external-controller-pipe"], secret)
    elif endpoint:
        controller = core.Controller(endpoint, secret)
        if not ipaddress.ip_address(controller.host).is_loopback:
            raise ValueError("仅支持本机控制接口")
    else:
        raise ValueError("无本机控制接口")
    settings = controller.get("/configs")
    port = settings.get("mixed-port")
    if not port or port != config.get("mixed-port"):
        raise ValueError("控制接口与代理端口不一致")
    return controller, f"http://127.0.0.1:{port}"


def match(connections, source_port, host):
    for row in connections or []:
        meta = row.get("metadata", {})
        if (str(meta.get("sourcePort")) == str(source_port)
                and meta.get("sourceIP") in ("127.0.0.1", "::ffff:127.0.0.1")
                and meta.get("host", "").lower() == host.lower()):
            return {"rule": row.get("rule"), "chains": row.get("chains", [])}
    return None


def observe(controller, proxy, url):
    started = time.monotonic()
    with diagnostics._transport(proxy, url, 8, None) as (conn, host, _, _):
        conn.connect()
        elapsed = round((time.monotonic() - started) * 1000, 1)
        port = conn.sock.getsockname()[1]
        route = match(controller.get("/connections").get("connections"), port, host)
        return elapsed, route


def main():
    parser = argparse.ArgumentParser(description="通过已运行客户端建立 HTTPS 隧道，读取本次连接命中的规则和路径。可能依据客户端规则直连。")
    parser.add_argument("--config")
    parser.add_argument("urls", nargs="*", default=list(core.DEFAULT_URLS))
    args = parser.parse_args()
    try:
        controller, proxy = client(core.discover_config(args.config))
    except Exception:
        parser.error("无法核对本机客户端与控制接口，请检查运行配置、端口和权限。")
    for url in args.urls:
        try:
            host = urlsplit(_https_url(url)).hostname
            ms, route = observe(controller, proxy, url)
            label = "未匹配本次连接" if not route else f"{route['rule']}  " + " → ".join(reversed(route["chains"]))
            print(host, ms, "ms", label)
        except Exception:
            print("目标无效、连接失败或控制接口不可用")


if __name__ == "__main__":
    main()
