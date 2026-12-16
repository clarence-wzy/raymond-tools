import tempfile
import unittest
from pathlib import Path

from clash_health.core import (
    ProbeResult,
    _percentile,
    _pipe_path,
    _proxy_label,
    _redact_error,
    discover_config,
    read_runtime_config,
    summarize,
)


class CoreTests(unittest.TestCase):
    def test_read_runtime_config_and_pipe_normalization(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "clash-verge.yaml"
            path.write_text(
                "mixed-port: 7897\n"
                "external-controller: ''\n"
                "external-controller-pipe: \\\\\\.\\\\pipe\\\\mihomo-test\n"
                "secret: demo # local controller secret\n",
                encoding="utf-8",
            )
            value = read_runtime_config(path)
            self.assertEqual(value["mixed-port"], 7897)
            self.assertIsNone(value["external-controller"])
            self.assertEqual(value["external-controller-pipe"], r"\\.\pipe\mihomo-test")
            self.assertEqual(value["secret"], "demo")

            commented = Path(folder) / "commented.yaml"
            commented.write_text("mixed-port: 7898 # custom port\nsecret: 'a#b'\n", encoding="utf-8")
            commented_value = read_runtime_config(commented)
            self.assertEqual(commented_value["mixed-port"], 7898)
            self.assertEqual(commented_value["secret"], "a#b")

    def test_percentile(self):
        self.assertEqual(_percentile([10, 20, 30, 40], 0.5), 25.0)
        self.assertIsNone(_percentile([], 0.95))

    def test_pipe_path_and_proxy_label_are_normalized_safely(self):
        self.assertEqual(_pipe_path(r"\\\\.\\pipe\\mihomo-test"), r"\\.\pipe\mihomo-test")
        self.assertEqual(_proxy_label("http://user:password@127.0.0.1:7897"), "http://127.0.0.1:7897")
        self.assertEqual(_proxy_label(None), "direct")
        self.assertEqual(_redact_error(ValueError("bad http://user:password@example.test/path")),
                         "bad http://***@example.test/path")

    def test_summary(self):
        values = [
            ProbeResult("2026-01-01T00:00:00+08:00", "https://a", "proxy", True, 200, 100.0, 12),
            ProbeResult("2026-01-01T00:00:05+08:00", "https://a", "proxy", False, None, 150.0, 0, "timeout"),
            ProbeResult("2026-01-01T00:00:10+08:00", "https://a", "proxy", True, 204, 200.0, 0),
        ]
        row = summarize(values)["summary"][0]
        self.assertEqual(row["success"], 2)
        self.assertEqual(row["count"], 3)
        self.assertAlmostEqual(row["success_rate"], 2 / 3, places=4)
        self.assertEqual(row["p50_ms"], 150.0)
        self.assertEqual(summarize(iter(values))["summary"][0]["count"], 3)

    def test_discover_explicit_missing_config(self):
        self.assertIsNone(discover_config("C:/path/that/does/not/exist.yaml"))


if __name__ == "__main__":
    unittest.main()
