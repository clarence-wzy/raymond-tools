"""macOS compatibility regressions using simulated lsof and binary locations."""

import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from clash_health import runtime


class MacPortOwnershipTests(unittest.TestCase):
    def _check(self, output, returncode=0):
        result = subprocess.CompletedProcess([], returncode, stdout=output)
        with patch.object(runtime.sys, "platform", "darwin"), \
             patch.object(runtime.subprocess, "run", return_value=result) as run:
            owned = runtime._owns_port(50001, 123)
        # The filters must be intersected, and only listening IPv4 TCP sockets
        # count. Omitting -a would let an unrelated listener satisfy the query.
        args = run.call_args.args[0]
        self.assertIn("-a", args)
        self.assertEqual(args[args.index("-p") + 1], "123")
        self.assertIn("-i4TCP:50001", args)
        self.assertIn("-sTCP:LISTEN", args)
        self.assertFalse(run.call_args.kwargs["shell"])
        return owned

    def test_listener_must_match_pid_and_port(self):
        self.assertTrue(self._check("p123\nn127.0.0.1:50001\n"))
        self.assertTrue(self._check("p123\nn*:50001\n"))
        for output in (
                "p456\nn127.0.0.1:50001\n",
                "p123\nn127.0.0.1:50002\n",
                "n127.0.0.1:50001\n",
                "p123\nn127.0.0.1:50002\np456\nn127.0.0.1:50001\n",
                "p123\nn127.0.0.1:50001->1.1.1.1:443\n",
                "",
        ):
            with self.subTest(output=output):
                self.assertFalse(self._check(output))

    def test_failed_query_cannot_accept_partial_output(self):
        self.assertFalse(self._check("p123\nn127.0.0.1:50001\n", returncode=1))

    def test_missing_or_blocked_lsof_fails_closed(self):
        for error in (FileNotFoundError(), PermissionError(), subprocess.TimeoutExpired("lsof", 2)):
            with self.subTest(error=type(error).__name__), \
                 patch.object(runtime.sys, "platform", "darwin"), \
                 patch.object(runtime.subprocess, "run", side_effect=error):
                self.assertFalse(runtime._owns_port(50001, 123))

    def test_invalid_pid_or_port_never_queries_lsof(self):
        with patch.object(runtime.sys, "platform", "darwin"), \
             patch.object(runtime.subprocess, "run") as run:
            for port, pid in ((0, 123), (65536, 123), (50001, 0), (50001, -1)):
                self.assertFalse(runtime._owns_port(port, pid))
            run.assert_not_called()


@unittest.skipIf(runtime.os.name == "nt", "macOS discovery paths use POSIX path semantics")
class MacMihomoDiscoveryTests(unittest.TestCase):
    def _find(self, target, *, executable=True, bundle=False, environment=None):
        target = target.resolve()
        with patch.object(runtime.sys, "platform", "darwin"), \
             patch.dict(runtime.os.environ, environment or {}, clear=True), \
             patch.object(runtime.shutil, "which", return_value=None), \
             patch.object(runtime.Path, "is_file", autospec=True, side_effect=lambda path: path == target), \
             patch.object(runtime.Path, "glob", autospec=True,
                          side_effect=lambda root, pattern: [target]
                          if bundle and target.match(str(root / pattern)) else []), \
             patch.object(runtime.os, "access", return_value=executable):
            return runtime.find_mihomo()

    def test_homebrew_binary_is_found_without_path(self):
        for prefix in ("/opt/homebrew/bin", "/usr/local/bin"):
            with self.subTest(prefix=prefix):
                target = Path(prefix) / "mihomo"
                self.assertEqual(self._find(target), target.resolve())

    def test_clash_app_core_is_found_without_path(self):
        for applications in (Path("/Applications"), Path("/Applications/工具"), Path.home() / "Applications/工具"):
            for directory in ("MacOS", "Resources"):
                with self.subTest(applications=str(applications), directory=directory):
                    target = applications / "Clash Verge.app" / "Contents" / directory / "verge-mihomo"
                    self.assertEqual(self._find(target, bundle=True), target.resolve())

    def test_auto_discovery_ignores_non_executable_binary(self):
        self.assertIsNone(self._find(Path("/opt/homebrew/bin/mihomo"), executable=False))

    def test_environment_can_point_to_versioned_core(self):
        target = Path("/custom/mihomo-darwin-arm64-custom")
        self.assertEqual(self._find(target, environment={"MIHOMO_PATH": str(target)}), target.resolve())


if __name__ == "__main__":
    unittest.main()
