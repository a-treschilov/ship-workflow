"""In-memory telemetry attribution and counter validation."""

import unittest

from telemetry_fixtures import TelemetryFixture, telemetry


class TelemetryUnitTests(unittest.TestCase):
    ocx_row = TelemetryFixture.ocx_row

    def test_saved_requests_with_conflicting_phase_owners_are_excluded(self):
        base = {"kind": "request", "host": "claude", "scope": "phase", "phase_id": "one",
                "request_id": "same", "at": "2026-10-12T00:00:10Z", "models": ["model-a"],
                "usage": {"input_tokens": 10}, "source": "deduplicated transcript messages"}
        phase = {"phase_id": "one", "start_at": "2026-10-12T00:00:00Z", "end_at": "2026-10-12T00:01:00Z"}
        merged, reasons = telemetry.merged_phase_requests([base, {**base, "phase_id": "two"}], phase)
        self.assertIsNone(merged)
        self.assertIn("Request attributed to multiple phases: same", reasons)

    def test_strict_ocx_counters_and_expected_ids(self):
        cases = [{"inputTokens": 40, "outputTokens": 9},
                 {"inputTokens": -1, "outputTokens": 9, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0},
                 {"inputTokens": 1, "outputTokens": 9, "cacheReadInputTokens": 20, "cacheCreationInputTokens": 0},
                 {"inputTokens": True, "outputTokens": 9, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0},
                 {"inputTokens": 40, "outputTokens": 9, "cacheReadInputTokens": "20", "cacheCreationInputTokens": 0}]
        for usage in cases:
            with self.subTest(usage=usage):
                sums = telemetry.ocx_sums([self.ocx_row(usage=usage)], {"ocx-a"})
                self.assertFalse(sums["complete"])
                self.assertIsNone(sums["fresh_input_tokens"])
                self.assertEqual(9, sums["output_tokens"])
        sums = telemetry.ocx_sums([self.ocx_row(usageStatus="unreported")], {"ocx-a"})
        self.assertFalse(sums["complete"])
        self.assertIsNone(sums["output_tokens"])
        self.assertEqual({"actual-model": 1}, sums["models"])
        self.assertTrue(telemetry.ocx_sums([], set())["complete"])
        self.assertFalse(telemetry.ocx_sums([], {"ocx-a"})["complete"])
