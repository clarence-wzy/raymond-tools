import ctypes
import os
import socket
import sys
import unittest
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from clash_health import core, runtime


class PlatformTests(unittest.TestCase):
    def test_current_process_listener_is_owned_offline(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as stream:
            stream.bind(("127.0.0.1", 0))
            stream.listen(1)
            port = stream.getsockname()[1]
            self.assertTrue(runtime._owns_port(port, os.getpid()))

    def test_configuration_paths_follow_platform_and_overrides(self):
        with patch.dict(os.environ, {"APPDATA": "/mock/roaming", "XDG_CONFIG_HOME": "/mock/xdg"}, clear=True):
            self.assertTrue(str(core.config_candidates("win32")[0]).startswith(str(Path("/mock/roaming"))))
            self.assertTrue(str(core.config_candidates("linux")[0]).startswith(str(Path("/mock/xdg"))))
            self.assertIn("Library", str(core.config_candidates("darwin")[0]))
        with patch.dict(os.environ, {"CLASH_CONFIG_PATH": "~/custom.yaml"}):
            self.assertEqual(core.config_candidates("linux")[0], Path.home() / "custom.yaml")

    def test_linux_procfs_requires_matching_socket_inode_and_listener(self):
        descriptor = Mock()
        descriptor.readlink.return_value.as_posix.return_value = "socket:[555]"
        fds = Mock()
        fds.is_dir.return_value = True
        fds.iterdir.return_value = [descriptor]
        tcp = Mock()
        paths = {"/proc/123/fd": fds, "/proc/123/net/tcp": tcp}
        for inode, state, expected in ((555, "0A", True), (999, "0A", False), (555, "01", False)):
            tcp.read_text.return_value = f"header\n0: 0100007F:C351 00000000:0000 {state} 0:0 0:0 0 501 0 {inode} 1\n"
            with self.subTest(inode=inode, state=state), patch.object(runtime.sys, "platform", "linux"), \
                 patch.object(runtime.os, "name", "posix"), patch.object(runtime, "Path", side_effect=paths.__getitem__):
                self.assertEqual(runtime._owns_port(50001, 123), expected)

    def test_windows_table_requires_pid_port_and_listening_state(self):
        class Row(ctypes.Structure):
            _fields_ = [(name, wintypes.DWORD) for name in ("state", "local", "port", "remote", "remote_port", "pid")]

        for pid, state, port, expected in ((123, 2, 50001, True), (456, 2, 50001, False),
                                           (123, 5, 50001, False), (123, 2, 50002, False)):
            table = bytes(wintypes.DWORD(1)) + bytes(Row(state, 0, socket.htons(port), 0, 0, pid))

            def query(buffer, size, *_):
                ctypes.cast(size, ctypes.POINTER(wintypes.DWORD)).contents.value = len(table)
                if buffer is not None:
                    ctypes.memmove(buffer, table, len(table))
                return 0

            dll = SimpleNamespace(iphlpapi=SimpleNamespace(GetExtendedTcpTable=query))
            with self.subTest(pid=pid, state=state, port=port), patch.object(runtime.sys, "platform", "win32"), \
                 patch.object(runtime.os, "name", "nt"), patch.object(ctypes, "windll", dll, create=True):
                self.assertEqual(runtime._owns_port(50001, 123), expected)


if __name__ == "__main__":
    unittest.main()
