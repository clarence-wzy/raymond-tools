"""Strict, isolated Mihomo runtime for testing a single supplied proxy node.

The uploaded configuration is parsed for one node only.  A separate temporary
configuration is generated with loopback-only ports and a single ``MATCH``
rule, so the user's source YAML and the running Clash instance are untouched.
"""

from __future__ import annotations

import atexit
import copy
import ipaddress
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import math
import uuid
from pathlib import Path
from typing import Any

import yaml

from .core import Controller, HealthError


MAX_YAML_BYTES = 256 * 1024
MAX_DEPTH = 20
MAX_NODES = 10_000
SUPPORTED_TYPES = {"vless", "vmess", "ss", "trojan", "hysteria2", "tuic", "socks5", "http"}
FORBIDDEN_NODE_KEYS = {
    "dialer-proxy", "proxy", "proxy-groups", "proxy-providers", "interface-name",
    "routing-mark", "tun", "listeners", "script", "smux", "underlying-proxy",
}
COMMON_NODE_KEYS = {
    "name", "type", "server", "port", "udp", "tls", "servername", "skip-cert-verify",
    "client-fingerprint", "network", "flow", "packet-encoding", "uuid", "password",
    "username",
    "cipher", "alterId", "alter-id", "plugin", "plugin-opts", "reality-opts", "ws-opts",
    "grpc-opts", "h2-opts", "http-opts", "headers", "sni", "alpn", "fingerprint",
    "ip-version", "tfo", "obfs", "obfs-password", "up", "down", "auth", "auth-str",
    "protocol", "insecure", "congestion-controller", "disable-sni", "recv-window-conn",
    "recv-window", "hop-interval", "fast-open", "version", "private-key", "public-key",
    "short-id", "client-id", "server-name", "obfs-password", "obfs-protocol",
}
NESTED_NODE_KEYS = {
    "reality-opts": {"public-key", "short-id", "spider-x", "support-auto-switch"},
    "ws-opts": {"path", "headers", "max-early-data", "early-data-header-name", "v2ray-http-upgrade"},
    "grpc-opts": {"grpc-service-name", "grpc-mode"},
    "h2-opts": {"host", "path"},
    "http-opts": {"method", "path", "headers"},
    "plugin-opts": {"mode", "host", "path", "tls", "mux", "headers", "obfs", "obfs-host", "obfs-uri"},
}


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys."""

    def __init__(self, stream):
        super().__init__(stream)
        self._depth = 0
        self._node_count = 0

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ValueError("YAML 别名不受支持。")
        self._node_count += 1
        self._depth += 1
        try:
            if self._depth > MAX_DEPTH or self._node_count > MAX_NODES:
                raise ValueError("YAML 结构超出限制。")
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1


def _construct_mapping(loader: _StrictLoader, node: yaml.MappingNode, deep: bool = False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, (str, int, float, bool, type(None))):
            raise ValueError("YAML 键类型不受支持。")
        if key in mapping:
            raise ValueError("YAML 包含重复键。")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def _walk(value: Any, depth: int = 0, count: list[int] | None = None) -> None:
    count = count or [0]
    count[0] += 1
    if count[0] > MAX_NODES:
        raise ValueError("YAML 内容过大。")
    if depth > MAX_DEPTH:
        raise ValueError("YAML 嵌套层级过深。")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("YAML 配置键必须是文本。")
            _walk(item, depth + 1, count)
    elif isinstance(value, list):
        for item in value:
            _walk(item, depth + 1, count)
    elif type(value) not in (str, int, float, bool, type(None)) or (type(value) is float and not math.isfinite(value)):
        raise ValueError("YAML 包含不支持的值。")


def _load_yaml(text: str) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("YAML 内容不能为空。")
    if len(text.encode("utf-8")) > MAX_YAML_BYTES:
        raise ValueError("YAML 内容不能超过 256 KiB。")
    try:
        documents = list(yaml.load_all(text, Loader=_StrictLoader))
    except (yaml.YAMLError, ValueError, TypeError, RecursionError) as error:
        raise ValueError("YAML 格式无效或包含不支持的结构。") from error
    if len(documents) != 1 or not isinstance(documents[0], dict):
        raise ValueError("YAML 必须是单个对象。")
    value = documents[0]
    _walk(value)
    return value


def _node_entries(document: dict[str, Any]) -> list[dict[str, Any]]:
    proxies = document.get("proxies")
    if not isinstance(proxies, list) or not proxies:
        raise ValueError("YAML 中没有 proxies 节点列表。")
    result = []
    names = set()
    for item in proxies:
        if not isinstance(item, dict):
            raise ValueError("proxies 中的节点必须是对象。")
        name = item.get("name")
        node_type = item.get("type")
        if not isinstance(name, str) or not name.strip() or len(name) > 256:
            raise ValueError("节点名称无效。")
        if name in names:
            raise ValueError("节点名称不能重复。")
        names.add(name)
        if not isinstance(node_type, str) or node_type.lower() not in SUPPORTED_TYPES:
            raise ValueError("节点类型不受支持。")
        if any(key in item for key in FORBIDDEN_NODE_KEYS):
            raise ValueError("节点包含不允许的链路设置。")
        server = item.get("server")
        port = item.get("port")
        if not isinstance(server, str) or not server.strip():
            raise ValueError("节点缺少 server。")
        try:
            address = ipaddress.ip_address(server.strip())
        except ValueError as error:
            raise ValueError("节点 server 必须是 IP 地址，以避免本机 DNS 查询。") from error
        if address.version != 4 or not address.is_global:
            raise ValueError("节点 server 必须是公网 IPv4 地址。")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("节点端口无效。")
        result.append(item)
    return result


def inspect_yaml(text: str) -> list[dict[str, Any]]:
    """Return non-secret node metadata for the Web selector."""

    document = _load_yaml(text)
    return [{"name": item["name"], "type": str(item["type"]).lower(),
             "server": item["server"], "port": item["port"]} for item in _node_entries(document)]


def _copy_node(item: dict[str, Any]) -> dict[str, Any]:
    copied: dict[str, Any] = {}
    for key, value in item.items():
        if key not in COMMON_NODE_KEYS:
            continue
        if key in NESTED_NODE_KEYS:
            if not isinstance(value, dict):
                raise ValueError(f"节点的 {key} 必须是对象。")
            value = {nested_key: copy.deepcopy(nested_value)
                     for nested_key, nested_value in value.items()
                     if nested_key in NESTED_NODE_KEYS[key]}
        copied[key] = copy.deepcopy(value)
    return copied


def parse_selected_node(text: str, node_name: str = "") -> dict[str, Any]:
    document = _load_yaml(text)
    items = _node_entries(document)
    selected = node_name.strip() if isinstance(node_name, str) else ""
    if selected:
        matches = [item for item in items if item["name"] == selected]
        if not matches:
            raise ValueError("找不到指定节点。")
        item = matches[0]
    elif len(items) == 1:
        item = items[0]
    else:
        raise ValueError("YAML 包含多个节点，请选择一个节点。")
    node = _copy_node(item)
    node_type = str(node.get("type", "")).lower()
    node["type"] = node_type
    node["name"] = item["name"]
    if node_type in {"vless", "vmess", "tuic"}:
        try:
            uuid.UUID(node.get("uuid", ""))
        except (ValueError, TypeError, AttributeError) as error:
            raise ValueError("节点 uuid 无效，请填写实际 UUID，不能保留模板占位符。") from error
    if node_type in {"ss", "trojan", "hysteria2"} and not isinstance(node.get("password"), str):
        raise ValueError("节点缺少 password。")
    return node


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as stream:
        stream.bind(("127.0.0.1", 0))
        return int(stream.getsockname()[1])


def _owns_port(port: int, pid: int) -> bool:
    """Verify the proxy listener belongs to our child, not an existing process."""

    if not 1 <= port <= 65535 or pid <= 0:
        return False
    if sys.platform == "darwin":
        # macOS has no procfs. AND the PID, IPv4 port and LISTEN filters so
        # another process or an established connection cannot satisfy the check.
        try:
            result = subprocess.run(
                ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid),
                 f"-i4TCP:{port}", "-sTCP:LISTEN", "-Fpn"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", timeout=2, shell=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        if result.returncode != 0:
            return False
        owner_matches = False
        for line in result.stdout.splitlines():
            if line.startswith("p"):
                owner_matches = line[1:] == str(pid)
            elif owner_matches and line in {f"n127.0.0.1:{port}", f"n*:{port}"}:
                return True
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Row(ctypes.Structure):
            _fields_ = [(name, wintypes.DWORD) for name in
                        ("state", "local_address", "local_port", "remote_address", "remote_port", "pid")]

        length = wintypes.DWORD(0)
        function = ctypes.windll.iphlpapi.GetExtendedTcpTable
        function(None, ctypes.byref(length), False, socket.AF_INET, 5, 0)
        buffer = ctypes.create_string_buffer(length.value)
        if function(buffer, ctypes.byref(length), False, socket.AF_INET, 5, 0) != 0:
            return False
        count = ctypes.cast(buffer, ctypes.POINTER(wintypes.DWORD)).contents.value
        offset = ctypes.sizeof(wintypes.DWORD)
        for index in range(count):
            row = Row.from_buffer_copy(buffer, offset + index * ctypes.sizeof(Row))
            if row.state == 2 and row.pid == pid and socket.ntohs(row.local_port & 0xFFFF) == port:
                return True
        return False
    # Linux procfs provides the same listener -> socket inode -> process proof.
    if not sys.platform.startswith("linux"):
        return False
    process_fds = Path(f"/proc/{pid}/fd")
    if process_fds.is_dir():
        sockets = set()
        try:
            for descriptor in process_fds.iterdir():
                try:
                    link = descriptor.readlink().as_posix()
                except OSError:
                    continue
                if link.startswith("socket:["):
                    sockets.add(link[8:-1])
            rows = Path(f"/proc/{pid}/net/tcp").read_text().splitlines()[1:]
            return any(line.split()[3] == "0A" and int(line.split()[1].split(":")[1], 16) == port
                       and line.split()[9] in sockets for line in rows)
        except (OSError, ValueError, IndexError):
            return False
    return False


def find_mihomo(explicit: str = "") -> Path | None:
    candidates: list[Path] = []
    if explicit:
        candidate = Path(explicit).expanduser().resolve()
        return candidate if candidate.is_file() else None
    env = os.environ.get("MIHOMO_PATH")
    if env:
        candidate = Path(env).expanduser().resolve()
        if candidate.is_file():
            return candidate
    root = Path(__file__).resolve().parents[1]
    native_names = ("mihomo", "verge-mihomo", "clash-meta")
    names = (("mihomo.exe", "verge-mihomo.exe", "clash-meta.exe", *native_names)
             if os.name == "nt" else native_names)
    candidates += [root / "bin" / name for name in names]
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        candidates += [Path("D:/tool/Clash Verge/verge-mihomo.exe"),
                       Path("C:/Program Files/Clash Verge/verge-mihomo.exe"),
                       Path("C:/Program Files (x86)/Clash Verge/verge-mihomo.exe"),
                       local / "Programs" / "Clash Verge" / "verge-mihomo.exe",
                       local / "clash-verge" / "verge-mihomo.exe"]
    for name in names:
        located = shutil.which(name)
        if located:
            candidates.append(Path(located))
    if sys.platform == "darwin":
        # Finder-launched terminals may have a different PATH from the shell.
        candidates += [Path(prefix) / name for prefix in ("/opt/homebrew/bin", "/usr/local/bin")
                       for name in native_names]
        for applications in (Path("/Applications"), Path.home() / "Applications"):
            for directory in ("MacOS", "Resources"):
                for name in native_names:
                    # Include one category folder, e.g. /Applications/工具/.
                    for prefix in ("", "*/"):
                        candidates += sorted(applications.glob(f"{prefix}Clash*.app/Contents/{directory}/{name}"))
    elif sys.platform.startswith("linux"):
        for prefix in (Path("/usr/local/bin"), Path("/usr/bin"), Path.home() / ".local/bin", Path("/opt/mihomo/bin")):
            candidates += [prefix / name for name in native_names]
    if os.name == "nt" and not any(candidate.is_file() for candidate in candidates):
        # Query only ExecutablePath; command lines may contain credentials.
        try:
            located = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "Get-CimInstance Win32_Process | Where-Object { $_.Name -in @('verge-mihomo.exe','mihomo.exe','clash-meta.exe') } | Select-Object -ExpandProperty ExecutablePath"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), shell=False,
            )
            candidates += [Path(line.strip()) for line in located.stdout.splitlines() if line.strip()]
        except (OSError, subprocess.TimeoutExpired):
            pass
    seen = set()
    for candidate in candidates:
        try:
            candidate = candidate.resolve()
        except OSError:
            continue
        if candidate in seen:
            continue
        seen.add(candidate)
        if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
            return candidate
    return None


class IsolatedMihomo:
    """Run one selected node in a temporary, loopback-only Mihomo process."""

    def __init__(self, node: dict[str, Any], executable: str = "", *, enable_ipv6: bool = False):
        if not isinstance(node, dict) or not node.get("name"):
            raise ValueError("节点对象无效。")
        self.node = parse_selected_node(yaml.safe_dump({"proxies": [node]}, sort_keys=False))
        self.node_name = str(self.node["name"])
        if type(enable_ipv6) is not bool:
            raise ValueError("IPv6 开关必须为布尔值。")
        self.enable_ipv6 = enable_ipv6
        self.executable = find_mihomo(executable)
        self.port: int | None = None
        self.proxy: str | None = None
        self._controller_endpoint: str | None = None
        self._secret: str | None = None
        self._process: subprocess.Popen | None = None
        self._tempdir: Path | None = None
        self._config_path: Path | None = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._closed = False
        self.started = False
        self.version: str | None = None
        atexit.register(self.close)

    def _config(self, port: int, controller_port: int, secret: str) -> dict[str, Any]:
        node = copy.deepcopy(self.node)
        # Rule/DNS policy names are generated internally, not interpolated from YAML.
        node["name"] = "HEALTH-NODE"
        return {
            "mixed-port": port, "allow-lan": False, "bind-address": "127.0.0.1",
            "mode": "rule", "log-level": "silent", "ipv6": self.enable_ipv6,
            "external-controller": f"127.0.0.1:{controller_port}", "secret": secret,
            "find-process-mode": "off", "geo-auto-update": False,
            "tun": {"enable": False}, "profile": {"store-selected": False, "store-fake-ip": False},
            "dns": {"enable": True, "ipv6": self.enable_ipv6, "enhanced-mode": "redir-host",
                    "use-hosts": False, "use-system-hosts": False,
                    "nameserver": ["https://1.1.1.1/dns-query#HEALTH-NODE"],
                    "proxy-server-nameserver": ["https://1.1.1.1/dns-query#HEALTH-NODE"],
                    "default-nameserver": ["https://1.1.1.1/dns-query#HEALTH-NODE"]},
            "proxies": [node], "proxy-groups": [],
            "rules": ["MATCH,HEALTH-NODE"],
        }

    def _cleanup_process(self):
        process = self._process
        self._process = None
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=2)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            except OSError:
                pass

    def _cancelled(self, stop_event=None):
        return self._stop.is_set() or (stop_event is not None and stop_event.is_set())

    def _check_configuration(self, stop_event=None):
        """Validate with a tracked child so stop/close can interrupt promptly."""

        self._process = subprocess.Popen(
            [str(self.executable), "-t", "-d", str(self._tempdir), "-f", str(self._config_path)],
            cwd=str(self._tempdir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        deadline = time.monotonic() + 15
        while self._process.poll() is None:
            if self._cancelled(stop_event):
                raise HealthError("已取消启动 Mihomo。")
            if time.monotonic() >= deadline:
                raise HealthError("Mihomo 配置检查超时。")
            self._stop.wait(0.05)
        result = self._process.returncode
        self._process = None
        if result != 0:
            raise HealthError("Mihomo 拒绝了节点配置，请检查节点参数。")

    def start(self, stop_event=None):
        with self._lock:
            if self._closed:
                raise HealthError("隔离 Mihomo 已关闭，请重新创建测试。")
            return self._start_locked(stop_event)

    def _start_locked(self, stop_event=None):
        if self.started:
            self.ensure_alive()
            return self
        if self.executable is None:
            raise HealthError("未找到 Mihomo 核心，请设置 MIHOMO_PATH 或传入核心路径。")
        self._tempdir = Path(tempfile.mkdtemp(prefix="clash-health-"))
        try:
            self._tempdir.chmod(0o700)
        except OSError:
            pass
        try:
            for _attempt in range(3):
                if self._cancelled(stop_event):
                    raise HealthError("已取消启动 Mihomo。")
                self.port = _free_port()
                controller_port = _free_port()
                while controller_port == self.port:
                    controller_port = _free_port()
                self._secret = secrets.token_urlsafe(32)
                config = self._config(self.port, controller_port, self._secret)
                self._config_path = self._tempdir / "config.yaml"
                self._config_path.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
                try:
                    self._config_path.chmod(0o600)
                except OSError:
                    pass
                self._check_configuration(stop_event)
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                self._process = subprocess.Popen([str(self.executable), "-d", str(self._tempdir), "-f", str(self._config_path)],
                                                 cwd=str(self._tempdir), stdin=subprocess.DEVNULL,
                                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                                 shell=False, creationflags=creationflags)
                self._controller_endpoint = f"http://127.0.0.1:{controller_port}"
                self.proxy = f"http://127.0.0.1:{self.port}"
                controller = Controller(self._controller_endpoint, secret=self._secret, timeout=1)
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if self._cancelled(stop_event):
                        raise HealthError("已取消启动 Mihomo。")
                    if self._process.poll() is not None:
                        break
                    try:
                        version = controller.get("/version")
                        if isinstance(version, dict) and version.get("version"):
                            settings = controller.get("/configs")
                            if settings.get("mixed-port") == self.port:
                                if not _owns_port(self.port, self._process.pid):
                                    self._stop.wait(0.2)
                                    continue
                                with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                                    pass
                                self.started = True
                                self.version = str(version["version"])
                                return self
                    except (HealthError, OSError):
                        self._stop.wait(0.2)
                self._cleanup_process()
            raise HealthError("Mihomo 启动超时，无法确认控制接口和代理端口归属。")
        except Exception as error:
            self.close()
            if isinstance(error, (ValueError, HealthError)):
                raise
            raise HealthError("无法启动隔离 Mihomo，请检查核心路径及系统权限。") from error

    def ensure_alive(self):
        with self._lock:
            if self._closed or not self.started or self._process is None or self._process.poll() is not None:
                raise HealthError("隔离 Mihomo 已退出。")
            if not _owns_port(self.port or 0, self._process.pid):
                raise HealthError("隔离代理端口不属于当前 Mihomo，测试已停止。")
            return True

    def close(self):
        # Set outside the lifecycle lock so an in-flight startup notices promptly.
        self._stop.set()
        with self._lock:
            atexit.unregister(self.close)
            self._closed = True
            self.started = False
            self._cleanup_process()
            self.port = None
            self.proxy = None
            self._controller_endpoint = None
            self._secret = None
            self.node.clear()
            if self._tempdir is not None:
                shutil.rmtree(self._tempdir, ignore_errors=True)
                self._tempdir = None
            self._config_path = None
