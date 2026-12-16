"""Layered-check API regressions; all external transports and runtimes are mocked."""

from __future__ import annotations

import csv
import io
import json
import unittest
from unittest.mock import patch

from clash_health import api, core, runtime
from clash_health.core import HealthError, ProbeResult
from tests.test_web import ManagerFixture, YAML, payload


class FeatureValidationTests(ManagerFixture, unittest.TestCase):
    def test_default_rules_and_profiles_are_independent_copies(self):
        defaults = api.defaults()
        self.assertEqual(len(defaults["urls"]), 4)
        self.assertEqual(defaults["expected_texts"], core.DEFAULT_EXPECTED_TEXTS)
        self.assertEqual(defaults["profile"], "standard")
        self.assertEqual({key: value["duration_minutes"] for key, value in defaults["profiles"].items()},
                         {"quick": 10, "standard": 30, "long": 120})
        self.assertEqual(set(defaults["diagnostic_labels"]), set(api.DEFAULT_DIAGNOSTICS))
        defaults["profiles"]["standard"]["duration_minutes"] = 1
        defaults["diagnostics"]["udp"] = True
        self.assertEqual(api.defaults()["profiles"]["standard"]["duration_minutes"], 30)
        self.assertFalse(api.defaults()["diagnostics"]["udp"])

    def test_profiles_supply_defaults_and_explicit_values_override(self):
        for profile, duration in (("quick", 10), ("standard", 30), ("long", 120)):
            value = payload(profile=profile)
            value.pop("duration_minutes")
            self.assertEqual(api._validate(value)["duration_seconds"], duration * 60)
            value["duration_minutes"] = 7
            self.assertEqual(api._validate(value)["duration_seconds"], 420)
        for profile in (None, "unknown", 1, []):
            with self.subTest(profile=profile), self.assertRaises(api.ValidationError):
                api._validate(payload(profile=profile))

    def test_content_rules_default_override_and_per_target_disable(self):
        urls = list(core.DEFAULT_URLS)
        options = api._validate(payload(urls=urls))
        self.assertEqual(options["expected_texts"], core.DEFAULT_EXPECTED_TEXTS)
        options = api._validate(payload(urls=urls, expected_texts={urls[1]: None, urls[2]: "custom"}))
        self.assertNotIn(urls[1], options["expected_texts"])
        self.assertEqual(options["expected_texts"][urls[2]], "custom")
        self.assertEqual(options["expected_texts"][urls[3]], "success")
        with self.assertRaises(api.ValidationError):
            api._validate(payload(expected_texts={"https://other.test": None}))

    def test_diagnostics_require_known_boolean_fields(self):
        options = api._validate(payload(diagnostics={"udp": True}))
        self.assertTrue(options["diagnostics"]["udp"])
        self.assertFalse(options["diagnostics"]["ipv6"])
        for value in (None, [], True, {"udp": 1}, {"udp": "false"},
                      {"udp": None}, {"unknown": False}):
            with self.subTest(value=value), self.assertRaises(api.ValidationError):
                api._validate(payload(diagnostics=value))

    def test_enhanced_settings_reject_wrong_types_and_unbounded_load(self):
        self.assertEqual(api._validate(payload())["diagnostic_settings"]["repeats"], 3)
        for settings in ([], None, {"unknown": 1}, {"repeats": True}, {"repeats": 1},
                         {"download_mib": 129}, {"load_concurrency": 9}, {"udp_interval": 0},
                         {"connection_seconds": 121}, {"sample_seconds": 2}):
            with self.subTest(settings=settings), self.assertRaises(api.ValidationError):
                api._validate(payload(diagnostic_settings=settings))


class FeatureLifecycleTests(ManagerFixture, unittest.TestCase):
    @staticmethod
    def diagnostic(status="passed"):
        return {"name": "udp", "status": status, "error": None,
                "elapsed_ms": 14.5, "endpoint": "1.1.1.1:53",
                "metrics": {"rtt_ms": 14.5}, "limitations": "one observation"}

    def test_diagnostics_are_separate_from_basic_statistics_and_csv(self):
        options = self.short_options(diagnostics={**api.DEFAULT_DIAGNOSTICS, "udp": True})
        diagnostic = self.diagnostic()
        with self.environment(options=options) as (_, probes, _), \
                patch.object(api, "run_diagnostics", return_value=[diagnostic]) as diagnostics:
            result = self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["report"]["diagnostics"], [diagnostic])
        self.assertEqual(result["completed"], probes.call_count)
        self.assertEqual(result["report"]["stability"]["sample_count"], probes.call_count)
        diagnostics.assert_called_once()
        self.assertEqual(diagnostics.call_args.args[2], options["diagnostics"])
        job_id = next(reversed(self.manager._jobs))
        body = self.manager.export(job_id, "csv")[0].decode("utf-8-sig")
        records = list(csv.DictReader(io.StringIO(body)))
        record = next(row for row in records if row["record_type"] == "diagnostic")
        self.assertEqual(record["diagnostic"], "udp")
        self.assertEqual(json.loads(record["diagnostic_result"])["metrics"], diagnostic["metrics"])

    def test_cancellation_preserves_completed_diagnostics_without_starting_rounds(self):
        options = self.short_options(diagnostics={**api.DEFAULT_DIAGNOSTICS, "udp": True})

        def cancel_after_probe(proxy, timeout, enabled, stop, settings=None):
            stop.set()
            return [self.diagnostic()]

        with self.environment(options=options) as (_, probes, _), \
                patch.object(api, "run_diagnostics", side_effect=cancel_after_probe):
            result = self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(len(result["report"]["diagnostics"]), 1)
        probes.assert_not_called()
        self.assertEqual(result["completed"], 0)

    def test_runtime_failure_after_diagnostics_keeps_observation_and_stops(self):
        options = self.short_options(diagnostics={**api.DEFAULT_DIAGNOSTICS, "udp": True})
        with self.environment(options=options) as (process, probes, _), \
                patch.object(api, "run_diagnostics", return_value=[self.diagnostic()]):
            process.ensure_alive.side_effect = [True, True, True, HealthError("runtime exited")]
            result = self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertEqual(result["state"], "failed")
        self.assertEqual(len(result["report"]["diagnostics"]), 1)
        probes.assert_not_called()

    def test_content_coverage_and_phase_csv_do_not_expose_user_text(self):
        url = "https://example.test/check"
        private_text = "PRIVATE_CONTENT_RULE_MUST_NOT_SURVIVE"
        options = self.short_options(expected_texts={url: private_text})

        def checked_probe(target, proxy, timeout, expected):
            self.assertEqual(expected, private_text)
            return ProbeResult(api._timestamp(), target, proxy, True, 200, 12.5, 3,
                               phase_ms={"proxy_connect": 1, "tls": 2,
                                         "response_headers": 3, "response_body": 4})

        with self.environment(options=options, probe=checked_probe):
            job_id = self.manager.start(payload())["id"]
            result = self.wait_for_terminal(job_id)
        report = result["report"]
        self.assertEqual(report["meta"]["targets"], [url])
        self.assertEqual(report["meta"]["content_checks"], [{"url": url, "enabled": True}])
        self.assertEqual(report["content_checks"][0]["status"], "passed")
        self.assertNotIn(private_text, json.dumps(result))
        self.assertNotIn(private_text, json.dumps(self.manager._jobs[job_id], default=str))
        for fmt in ("json", "csv"):
            self.assertNotIn(private_text, self.manager.export(job_id, fmt)[0].decode("utf-8-sig"))
        records = list(csv.DictReader(io.StringIO(self.manager.export(job_id, "csv")[0].decode("utf-8-sig"))))
        probe = next(row for row in records if row["record_type"] == "probe")
        self.assertEqual(probe["response_headers_ms"], "3")
        self.assertEqual(probe["response_body_ms"], "4")

    def test_ipv6_runtime_option_is_enabled_only_when_requested(self):
        options = self.short_options(diagnostics={**api.DEFAULT_DIAGNOSTICS, "ipv6": True})
        with self.environment(options=options), patch.object(api, "run_diagnostics", return_value=[]), \
                patch.object(api, "IsolatedMihomo", wraps=api.IsolatedMihomo) as constructor:
            result = self.wait_for_terminal(self.manager.start(payload())["id"])
        self.assertEqual(result["state"], "completed")
        self.assertTrue(constructor.call_args.kwargs["enable_ipv6"])


class CoreFeatureTests(unittest.TestCase):
    def test_legacy_cli_default_targets_use_content_rules(self):
        url = core.DEFAULT_URLS[2]
        with patch("clash_health.stability.strict_probe") as probe:
            core.probe_once(url, "http://127.0.0.1:7890", 1)
        probe.assert_called_once_with(url, "http://127.0.0.1:7890", 1, "Success")

    def test_runtime_ipv6_config_is_explicit_and_default_remains_disabled(self):
        node = runtime.parse_selected_node(YAML, "TOKYO")
        for enabled in (False, True):
            instance = runtime.IsolatedMihomo(node, enable_ipv6=enabled)
            try:
                config = instance._config(12345, 12346, "test-secret")
                self.assertEqual(config["ipv6"], enabled)
                self.assertEqual(config["dns"]["ipv6"], enabled)
            finally:
                instance.close()


if __name__ == "__main__":
    unittest.main()
