"""Cross-layer probe contracts; all processes and Internet requests are mocked."""

from __future__ import annotations

import csv
import io
import json
import unittest
from urllib.parse import urlsplit

from clash_health import api, core
from clash_health.core import ProbeResult
from tests import test_web as fixtures


class ProbeContractTests(fixtures.ManagerFixture, unittest.TestCase):
    def test_default_targets_cover_four_hosts_and_match_api(self):
        urls = api.defaults()["urls"]
        self.assertEqual(urls, list(core.DEFAULT_URLS))
        self.assertGreaterEqual(len(urls), 4)
        self.assertEqual(len({urlsplit(url).hostname for url in urls}), len(urls))
        self.assertTrue(all(urlsplit(url).scheme == "https" for url in urls))

    def test_content_expectations_are_applied_only_to_matching_target(self):
        target, unchecked = "https://example.test/check", "https://other.test/check"
        received = []

        def probe(url, proxy, timeout, expected_text=None):
            received.append((url, expected_text))
            return fixtures.fake_probe(url, proxy, timeout)

        options = self.short_options(
            urls=[target, unchecked], expected_texts={target: "required-response-marker"})
        with self.environment(options=options, probe=probe):
            result = self.wait_for_terminal(self.manager.start(fixtures.payload())["id"])
        self.assertEqual(result["state"], "completed")
        self.assertIn((target, "required-response-marker"), received)
        self.assertIn((unchecked, None), received)
        self.assertTrue(all(expected == ("required-response-marker" if url == target else None)
                            for url, expected in received))
        self.assertNotIn("required-response-marker", json.dumps(result))

    def test_failure_category_and_phase_values_survive_snapshot_and_exports(self):
        phases = {"proxy_connect": 1.2, "tls": 2.3,
                  "response_headers": 3.4, "response_body": 4.5}

        def probe(url, proxy, timeout):
            return ProbeResult(api._timestamp(), url, proxy, False, 200, 12.5, 9,
                               "[content] 响应内容未包含预期文本。", "content", dict(phases))

        with self.environment(probe=probe):
            job_id = self.manager.start(fixtures.payload())["id"]
            snapshot = self.wait_for_terminal(job_id)
        self.assertEqual(snapshot["state"], "completed")
        self.assertEqual(snapshot["report"]["results"][0]["phase_ms"], phases)
        self.assertEqual(snapshot["report"]["results"][0]["error_category"], "content")

        body, _, _ = self.manager.export(job_id, "json")
        exported = json.loads(body)
        self.assertEqual(exported["results"][0]["phase_ms"], phases)
        self.assertEqual(exported["results"][0]["error_category"], "content")

        body, _, _ = self.manager.export(job_id, "csv")
        rows = list(csv.DictReader(io.StringIO(body.decode("utf-8-sig"))))
        probes = [row for row in rows if row["record_type"] == "probe"]
        self.assertTrue(probes)
        self.assertEqual(json.loads(probes[0]["phase_ms"]), phases)
        self.assertEqual(probes[0]["error_category"], "content")


if __name__ == "__main__":
    unittest.main()
