import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from clash_health import multisource as m


class ReportLocationTests(unittest.TestCase):
    def test_reports_stay_inside_net_tool(self):
        root = Path(__file__).resolve().parents[1] / "net-tool-reports"
        self.assertEqual(m.reports.ROOT, root / "monitor")
        self.assertEqual(m.ROOT, root / "multisource")


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for obj, name, path in [(m, "ROOT", self.root/"compare"), (m.reports, "ROOT", self.root/"monitor")]:
            p = patch.object(obj, name, path)
            p.start()
            self.addCleanup(p.stop)
        self.stop = threading.Event()

    def test_monitor_deadline_and_stale_rows(self):
        with m.monitor.exclusive(m.reports.ROOT):
            with self.assertRaises(m.Pause):
                m.window()
            folder = m.reports.new_folder(m.reports.ROOT, time.time())
            row = dict(epoch=1000, elapsed=10, verified=True, slot=0, events=[])
            state = dict(start=1000, end=1900, interval=300, status="运行中", rows=[row])
            def save():
                (folder/"state.json").write_text(json.dumps(state))
            save()
            for stamp in (1024, 1290, 1300):
                with patch.object(m.time, "time", return_value=stamp), self.assertRaises(m.Pause):
                    m.compare({}, "1.1.1.1", 1, self.stop)
            with patch.object(m.time, "time", return_value=1040):
                self.assertEqual(m.window(), 1255)
                row["events"].append("slow")
                save()
                with self.assertRaises(m.Pause):
                    m.window()
        self.assertIsNone(m.window())

    def test_order_redaction_and_failure_is_not_zero(self):
        called = []
        def measure(proxy, row, stop):
            called.append(row["source"])
            if len(called) == 1:
                row["error"] = "HTTP 403"
            else:
                row.update(mbps=1.23, complete=False)
        with patch.object(m.api, "IsolatedMihomo") as runtime, patch.object(m.api, "request_exit_ip", return_value="1.1.1.1") as ip, \
                patch.object(m, "guarded", measure), patch.object(self.stop, "wait"):
            data = m.compare({"password":"hidden"}, "1.1.1.1", 2, self.stop)
        self.assertEqual(ip.call_count, 2)
        self.assertEqual(called, list(m.SOURCES) + list(reversed(m.SOURCES)))
        self.assertEqual(data["summary"][called[0]], dict(valid=1, complete=0, median_mbps=1.23))
        runtime.return_value.close.assert_called_once()
        report = (m.ROOT/data["id"]/"result.json").read_text(encoding="utf-8")
        self.assertNotIn("1.1.1.1", report)
        self.assertNotIn("hidden", report)
        self.assertEqual(json.loads(report), data)

    def test_exit_or_schedule_change_blocks_all_downloads(self):
        for addr, times in [("8.8.8.8", [None, None]), ("1.1.1.1", [None, None, 1])]:
            with patch.object(m.api, "IsolatedMihomo") as runtime, patch.object(m.api, "request_exit_ip", return_value=addr), \
                    patch.object(m, "window", side_effect=times), patch.object(m, "guarded") as measure:
                result = m.compare({}, "1.1.1.1", 1, self.stop)
                self.assertFalse(result["rows"])
                measure.assert_not_called()
                runtime.return_value.close.assert_called_once()

    def test_latency_protection(self):
        cancelled = threading.Event()
        def download(proxy, source, stop):
            if stop.wait(2):
                cancelled.set()
        with patch.object(m.diagnostics, "_transport") as transport, patch.object(m, "download", download), \
                patch.object(m.latency, "_request", side_effect=[150, 100, 710]):
            transport.return_value.__enter__.return_value = (None, None, None, "/")
            with self.assertRaises(m.Pause):
                m.guarded("test", dict(source="test", loaded_ms=[]), self.stop)
            self.assertTrue(cancelled.is_set())

    def test_http_validation_and_limits(self):
        with patch.object(m.diagnostics, "_transport") as transport:
            conn = MagicMock()
            conn.remaining.return_value = 8
            transport.return_value.__enter__.return_value = (conn, None, None, "/test")
            response = conn.getresponse.return_value.__enter__.return_value
            headers = {"Content-Length":str(m.LIMIT)}
            response.getheader.side_effect = headers.get
            response.status = 200
            response.read1.side_effect = lambda n: b"x"*n
            self.assertIn("error", m.download("test", "Vultr 东京", self.stop))
            response.read1.assert_not_called()
            self.assertEqual(m.download("test", "Cloudflare", self.stop)["bytes"], m.LIMIT)
            self.assertNotIn("Range", conn.request.call_args.kwargs["headers"])
            response.status = 206
            self.assertIn("error", m.download("test", "OVHcloud 新加坡", self.stop))
            headers["Content-Range"] = f"bytes 0-{m.LIMIT-1}/104857600"
            self.assertTrue(m.download("test", "OVHcloud 新加坡", self.stop)["complete"])
            self.assertEqual(conn.request.call_args.kwargs["headers"]["Range"], f"bytes=0-{m.LIMIT-1}")
            response.read1.side_effect = [b"tiny", b""]
            self.assertIn("error", m.download("test", "OVHcloud 新加坡", self.stop))

    def test_web_cancel_and_redacted_status(self):
        service = m.Service()
        payload = dict(yaml="proxies: [{name: test, type: ss, server: 8.8.8.8, port: 443, password: hidden}]",
                       expected_ip="8.8.8.8")
        with self.assertRaises(ValueError):
            service.start(dict(payload, rounds=True))
        def wait_for_stop(node, expected, rounds, stop, publish):
            stop.wait(3)
            publish({"status": "已取消。"})
        with patch.object(m, "compare", wait_for_stop):
            try:
                job = service.start(payload)
                self.assertTrue(job["running"])
                with self.assertRaises(m.api.BusyError):
                    service.start(payload)
                with self.assertRaises(m.api.JobNotFound):
                    service.cancel("unknown")
                service.cancel(job["task"])
            finally:
                service.close()
        result = service.status()
        self.assertFalse(result["running"])
        self.assertNotIn("hidden", str(result))
        self.assertNotIn("8.8.8.8", str(result))
        self.assertEqual(result["status"], "已取消。")
