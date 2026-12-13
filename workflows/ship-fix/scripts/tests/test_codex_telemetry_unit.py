"""Codex token-baseline and reset decisions in memory."""

import unittest

from codex_telemetry_fixtures import CodexUsageFixture
from telemetry_fixtures import telemetry


class CodexTelemetryUnitTests(CodexUsageFixture, unittest.TestCase):
    def test_codex_baseline_fallback_when_parent_missing(self):
        moment = telemetry.at("2026-10-12T00:00:00Z")
        thread = {"parent_thread_id": "missing", "history_mode": "legacy", "forked_from_id": "missing",
                  "start": moment,
                  "token_events": [
                      (moment, self.usage(100, 0, 0, 10, 110), {"total_tokens": 110}),
                      (moment, self.usage(200, 0, 0, 10, 210), {"total_tokens": 320}),
                      (telemetry.at("2026-10-12T00:00:20Z"), self.usage(50, 10, 0, 5, 55), {"total_tokens": 375})]}
        baseline, reason = telemetry.codex_thread_baseline(thread, {})
        self.assertEqual(320, baseline)
        self.assertIsNone(reason)
        stream = telemetry.codex_thread_stream(thread, baseline)
        self.assertEqual(1, len(stream["real"]))
        self.assertTrue(stream["crosscheck"]["equal"])

    def test_codex_baseline_unknown_without_data(self):
        moment = telemetry.at("2026-10-12T00:00:00Z")
        thread = {"parent_thread_id": "missing", "history_mode": "legacy", "forked_from_id": "missing",
                  "start": moment, "token_events": []}
        baseline, reason = telemetry.codex_thread_baseline(thread, {})
        self.assertIsNone(baseline)
        self.assertIn("No parent rollout", reason)

    def test_codex_reset_splits_segments(self):
        thread = {"parent_thread_id": None, "history_mode": "paginated", "forked_from_id": None,
                  "start": telemetry.at("2026-10-12T00:00:00Z"),
                  "token_events": [
                      (telemetry.at("2026-10-12T00:00:10Z"), self.usage(100, 0, 0, 10, 110), {"total_tokens": 110}),
                      (telemetry.at("2026-10-12T00:00:20Z"), self.usage(140, 0, 0, 10, 150), {"total_tokens": 260}),
                      (telemetry.at("2026-10-12T00:00:30Z"), self.usage(80, 0, 0, 5, 85), {"total_tokens": 85}),
                      (telemetry.at("2026-10-12T00:00:40Z"), self.usage(115, 0, 0, 5, 120), {"total_tokens": 205})]}
        stream = telemetry.codex_thread_stream(thread, 0)
        self.assertTrue(stream["crosscheck"]["equal"])
        self.assertEqual(4, len(stream["real"]))
        self.assertEqual(465, stream["crosscheck"]["per_request_total"])
        self.assertEqual(465, stream["crosscheck"]["cumulative_delta"])
