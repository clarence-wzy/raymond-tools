import copy
import unittest

from clash_health.assessment import assess


def report():
    return {"results": [{"ok": True, "elapsed_ms": 100} for _ in range(90)],
            "per_target": [{"url": f"https://{name}.test", "sample_count": 30, "success_count": 30} for name in ("a", "b", "c")],
            "meta": {"observed_seconds": 600}, "request_metrics": {"p95_ms": 100},
            "round_metrics": {"outage_count": 0}, "diagnostics": [],
            "path": {"trusted": True, "checks": [{"ok": True}]}, "scheduling": {"missed_slots": 0}}


class AssessmentTests(unittest.TestCase):
    def test_good_baseline_does_not_claim_unmeasured_bandwidth(self):
        value = assess(report(), "completed")
        self.assertEqual(value["level"], "good")
        self.assertEqual(value["confidence"], "观察较充分")
        for row in value["dimensions"]:
            if row["key"] in {"throughput", "upload", "udp", "load"}:
                self.assertEqual(row["level"], "unknown")

    def test_partial_site_failure_is_not_hidden_by_zero_overall_outages(self):
        value = report()
        value["results"][0]["ok"] = False
        value["per_target"][0]["success_count"] = 1
        self.assertEqual(assess(value, "completed")["level"], "poor")

    def test_incomplete_untrusted_or_short_runs_never_recommend(self):
        for state in ("running", "failed", "cancelled"):
            with self.subTest(state=state):
                self.assertNotEqual(assess(report(), state)["level"], "good")
        for field in ("duration", "gap", "trust", "prior_exit_failure"):
            value = report()
            if field == "duration":
                value["meta"]["observed_seconds"] = 20
            elif field == "gap":
                value["scheduling"]["missed_slots"] = 1
            elif field == "trust":
                value["path"]["trusted"] = False
            else:
                value["path"]["checks"].append({"ok": False})
            with self.subTest(field=field):
                self.assertNotEqual(assess(value, "completed")["level"], "good")

    def test_failed_or_short_transfer_samples_cannot_get_good_grade(self):
        for status, short in (("failed", False), ("passed", True)):
            value = report()
            value["diagnostics"] = [{"name": "throughput", "status": status,
                                     "metrics": {"median_mbps": 100, "samples": [
                                         {"status": "passed", "mbps": 100, "short_sample": short}] * 3}}]
            result = assess(value, "completed")
            download = next(row for row in result["dimensions"] if row["key"] == "throughput")
            self.assertNotEqual(download["level"], "good")
            if status == "failed":
                self.assertNotEqual(result["level"], "good")

    def test_rules_are_independent_and_no_samples_cannot_pass(self):
        value = assess(report(), "completed")
        value["rules"]["response_ms"][0] = -1
        self.assertEqual(assess(report(), "completed")["rules"]["response_ms"][0], 800)
        empty = report()
        empty.update({"results": [], "per_target": [], "request_metrics": {}})
        self.assertNotEqual(assess(empty, "completed")["level"], "good")

    def test_multiple_paths_on_one_host_do_not_imply_diverse_coverage(self):
        value = report()
        for index, target in enumerate(value["per_target"]):
            target["url"] = f"https://one.test/{index}"
        self.assertEqual(assess(value, "completed")["confidence"], "观察有限")


if __name__ == "__main__":
    unittest.main()
