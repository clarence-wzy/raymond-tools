import csv
import io
import json
import threading
import time
import unittest
from unittest.mock import patch

from clash_health import api
from clash_health.core import HealthError, ProbeResult
from tests.test_web import ManagerFixture, fake_probe, payload


class ScheduleTests(unittest.TestCase):
    def test_fixed_slots_skip_delays_without_a_burst(self):
        self.assertEqual(api.next_slot(0, 2, 10), (10, 0))
        self.assertEqual(api.next_slot(0, 10, 10), (10, 0))
        self.assertEqual(api.next_slot(0, 10.1, 10), (20, 1))
        self.assertEqual(api.next_slot(0, 25, 10), (30, 2))
        self.assertEqual(api.slot_count(60, 60, 10), 0)
        self.assertEqual(api.slot_count(60, 65, 10), 1)


class SamplingTests(ManagerFixture, unittest.TestCase):
    def test_targets_really_run_in_parallel(self):
        barrier = threading.Barrier(3, timeout=1)

        def probe(url, proxy, timeout):
            barrier.wait()
            return fake_probe(url, proxy, timeout)

        options = self.short_options(duration_seconds=.025, interval=.1,
                                     urls=[f"https://{name}.test" for name in ("a", "b", "c")])
        with self.environment(options=options, probe=probe):
            value = self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertEqual(value["state"], "completed")
        self.assertEqual(value["completed"], 3)
        self.assertTrue(all(row["ok"] for row in value["report"]["results"]))

    def test_core_dying_during_probe_keeps_failure_and_event(self):
        died = threading.Event()

        def probe(url, proxy, timeout):
            died.set()
            return ProbeResult(api._timestamp(), url, proxy, False, None, 20, 0, "connection closed", "proxy_connect")

        def alive():
            if died.is_set():
                raise HealthError("隔离 Mihomo 已退出。")
            return True

        with self.environment(probe=probe) as (runtime, _, _):
            runtime.ensure_alive.side_effect = alive
            job_id = self.manager.start(payload())["id"]
            value = self.wait_for_terminal(job_id)
        self.assertEqual(value["state"], "failed")
        self.assertEqual(value["completed"], 1)
        self.assertFalse(value["report"]["results"][0]["ok"])
        self.assertEqual(value["report"]["request_metrics"]["success_rate"], 0)
        self.assertTrue(value["report"]["runtime_events"])
        self.assertNotEqual(value["report"]["assessment"]["level"], "good")
        records = list(csv.DictReader(io.StringIO(self.manager.export(job_id, "csv")[0].decode("utf-8-sig"))))
        self.assertTrue(any(row["record_type"] == "runtime_event" for row in records))

    def test_request_percentiles_match_report_and_round_values_remain(self):
        def probe(url, proxy, timeout):
            return ProbeResult(api._timestamp(), url, proxy, True, 200, 10 if "a.test" in url else 1000, 1)
        options = self.short_options(duration_seconds=.02, interval=.1, urls=["https://a.test", "https://b.test"])
        with self.environment(options=options, probe=probe):
            job_id = self.manager.start(payload())["id"]
            value = self.wait_for_terminal(job_id)
        report = value["report"]
        self.assertEqual(report["stability"]["p95_ms"], report["request_metrics"]["p95_ms"])
        self.assertNotEqual(report["stability"]["p95_ms"], report["round_metrics"]["p95_ms"])
        self.assertIn("assessment", json.loads(self.manager.export(job_id, "json")[0]))

    def test_end_of_observation_does_not_shorten_request_timeout(self):
        with self.environment(options=self.short_options(duration_seconds=.01, timeout=3)) as (_, probe, _):
            self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertTrue(probe.called)
        self.assertTrue(all(call.args[2] == 3 for call in probe.call_args_list))

    def test_periodic_udp_retained_separately_from_baseline(self):
        row = {"name": "udp", "status": "passed", "metrics": {"queries": 3, "success": 3}}
        options = self.short_options(duration_seconds=.07, diagnostics={**api.DEFAULT_DIAGNOSTICS, "udp": True})
        options["diagnostic_settings"]["udp_interval"] = .015
        with self.environment(options=options), patch.object(api, "run_diagnostics", return_value=[]), \
             patch("clash_health.performance.udp_series", return_value=row.copy()) as udp:
            value = self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertEqual(value["state"], "completed")
        self.assertTrue(udp.called)
        self.assertTrue(any(item["phase"] == "periodic" for item in value["report"]["diagnostics"]))
        self.assertEqual(value["completed"], value["report"]["request_metrics"]["sample_count"])

    def test_missed_slots_do_not_include_time_after_deadline(self):
        def slow(url, proxy, timeout):
            time.sleep(.04)
            return fake_probe(url, proxy, timeout)
        with self.environment(options=self.short_options(duration_seconds=.015, interval=.01), probe=slow):
            value = self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertEqual(value["report"]["scheduling"]["scheduled_slots"], 2)
        self.assertEqual(value["report"]["scheduling"]["missed_slots"], 1)
        self.assertEqual(value["report"]["round_metrics"]["sample_count"], 1)


if __name__ == "__main__":
    unittest.main()
