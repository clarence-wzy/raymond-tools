"""Use fake time and probes. Never touch the user's live monitor."""
import csv
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from clash_health import api, monitor as m, monitor_report as reports, monitor_web as web


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stop = threading.Event()
        root = patch.object(reports, "ROOT", self.root)
        root.start()
        self.addCleanup(root.stop)

    def test_budget_is_rolling_not_calendar(self):
        row, speed = m.plan([], 0, 0, m.LIGHT+m.DOWNLOAD, False)
        self.assertTrue(speed)
        denied, speed = m.plan([row], 86399, 288, m.LIGHT, False)
        self.assertFalse(speed)
        self.assertEqual(denied["reserved"], 0)
        self.assertEqual(m.plan([row], 86400, 288, m.LIGHT, False)[0]["reserved"], m.LIGHT)
        self.assertFalse(m.plan([], 0, 0, m.MIB, False)[1])

    def test_speed_stops_on_guard(self):
        self.assertFalse(m.plan([dict(reserved=m.LIGHT, guard=True, epoch=0)], 7200, 24, 160*m.MIB, False)[1])
        self.assertFalse(m.plan([], 0, 0, 160*m.MIB, True)[1])
        self.assertFalse(m.plan([], 0, 23, 160*m.MIB, False)[1])

    def test_delay_aborts_download(self):
        row = m.plan([], 0, 0, 4*m.MIB, False)[0]
        def stall(proxy, cancel):
            self.assertTrue(cancel.wait(2))
        with patch.object(m.diagnostics, "_transport") as ctx, patch.object(m, "read_download", stall), \
                patch.object(m.latency, "_request", side_effect=[240, 100, 1010]):
            ctx.return_value.__enter__.return_value = (None, None, None, None)
            m.guarded_download("test", row, self.stop)
        self.assertTrue(row["guard"])
        self.assertIsNone(row["mbps"])

    def test_daily_report_resume_after_sleep_and_no_bursts(self):
        now = [1797350100.0]  # 23:55 Beijing
        def probe(node, expected, row, stop, ws, speed):
            row.update(verified=True, tcp=80, https=[120, None, 240, 360], udp=[1, 2, 450], ws=True)
            row["events"].append("<test>")
            now[0] += 1010 if row["slot"] == 0 else 3600
        with patch.object(m.time, "time", side_effect=lambda:now[0]), patch.object(m, "sample", probe):
            folder = m.run({}, "1.1.1.1", 1, 160, False, self.stop)
        data = web.load(folder.name)
        self.assertEqual(data["missed"], 10)
        self.assertEqual([r["slot"] for r in data["rows"]], [0,3])
        self.assertEqual(data["status"], "已完成")
        self.assertEqual(len(list(folder.glob("2026-*.html"))), 2)
        html = (folder/"report.html").read_text()
        self.assertNotIn("<test>", html)
        self.assertIn("&lt;test&gt;", html)
        self.assertIn("<svg", html)
        self.assertIn(folder.name, (self.root/"index.html").read_text())
        self.assertIn("monitor.css", web.page(["monitor",folder.name,"report.html"]))
        with (folder/"samples.csv").open(encoding="utf-8-sig") as stream:
            entries = list(csv.reader(stream))
        self.assertEqual(len(entries), 3)
        self.assertTrue(all(len(v) == len(entries[0]) for v in entries))

    def test_exit_mismatch_stops_without_persisting_path(self):
        with patch.object(api, "IsolatedMihomo") as runtime, patch.object(api, "request_exit_ip", return_value="8.8.8.8"), \
                patch.object(api, "strict_probe") as http:
            folder = m.run({"password":"do-not-save"}, "1.1.1.1", 24, 160, False, self.stop)
        http.assert_not_called()
        runtime.return_value.close.assert_called_once()
        self.assertIn("停止", web.load(folder.name)["status"])
        for file in folder.iterdir():
            for v in ("1.1.1.1", "8.8.8.8", "do-not-save"):
                self.assertNotIn(v, file.read_text())

    def test_exit_unavailable_skips_download(self):
        row = m.plan([], 0, 0, 4*m.MIB, False)[0]
        with patch.object(api,"IsolatedMihomo"), patch.object(api,"request_exit_ip",side_effect=api.HealthError("private")), \
                patch.object(m,"guarded_download") as trigger:
            m.sample({},'1.1.1.1',row,self.stop,True,True)
        trigger.assert_not_called()
        self.assertNotIn("private", str(row))
        self.assertFalse(row["verified"])

    def test_reject_duplicate_and_path_traversal(self):
        with m.exclusive(self.root), self.assertRaises(api.BusyError):
            m.run({}, "1.1.1.1", 1, 1, True, self.stop)
        for name in ("../../etc","../20260101-010203-abcdef",".","",None):
            with self.assertRaises(api.JobNotFound):
                web.load(name)

    def test_web_start_stop(self):
        payload = dict(yaml="proxies: [{name: Test, type: ss, server: 8.8.8.8, port: 443, password: private}]",
                       hours=24, budget=160, expected_ip="8.8.8.8")
        gate = threading.Event()
        def sample(node, ip, row, stop, ws, download):
            gate.wait(2)
        service = web.Service()
        with patch.object(api,"find_mihomo",return_value="mock"), patch.object(m,"sample",sample):
            try:
                job_id = service.start(payload)["id"]
                self.assertEqual(web.status()["id"], job_id)
                with self.assertRaises(api.BusyError):
                    service.start(payload)
                with self.assertRaises(api.JobNotFound):
                    service.cancel("wrong")
                service.cancel(job_id)
                gate.set()
                service.thread.join(3)
                self.assertFalse(service.thread.is_alive())
                self.assertEqual(web.load(job_id)["status"], "已停止")
                self.assertFalse(web.status())
            finally:
                gate.set()
                service.close()

    def test_stats_exclude_missing(self):
        self.assertEqual(reports.metrics([])["http"], "0/0")
        self.assertIsNone(reports.metrics([])["p99"])
        row = m.plan([], 0, 0, m.LIGHT, True)[0]
        row.update(https=[None,100,200,300], tcp=40)
        data = reports.metrics([row, dict(row, slot=1,tcp=70),dict(row, slot=5,tcp=250)])
        self.assertEqual(data["p50"], 200)
        self.assertEqual(data["p99"], 300)
        self.assertEqual(data["jitter"], 30)
        self.assertEqual(data["http"], "9/12")
