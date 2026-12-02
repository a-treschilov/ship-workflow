"""Synthetic transcript/run accounting fixtures, no real agent calls."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from telemetry_fixtures import HERE, INSTALLED, SKILLS, WORKSPACE, TelemetryFixture, telemetry


class TelemetryPhaseTests(TelemetryFixture, unittest.TestCase):
    def test_run_local_seal_rejects_symlink_through_root_alias(self):
        private = self.root / "private.log"
        private.write_bytes(b"outside run")
        link = self.run / "linked.log"
        link.symlink_to(private)
        expected = hashlib.sha256(b"outside run").hexdigest()
        audit = telemetry.seal_audit({str(link): expected}, self.run.resolve())
        self.assertFalse(audit["intact"])
        self.assertEqual(str(link), audit["unreadable"][0]["path"])

    def test_non_object_artifacts_do_not_abort_analysis(self):
        self.save(self.run / "completion.json", [1])
        self.save(self.run / "api/state-1.json", [1])
        result = self.analyze()
        self.assertFalse(result["run_completed"])
        self.assertIsNone(result["repo_status"]["api"]["status"])

    def test_phase_start_is_read_once_for_validation_and_hash(self):
        self.phase("p", "setup", "2026-10-12T00:00:00Z", "2026-10-12T00:00:01Z")
        start = self.run / "telemetry/p-start.json"
        original_read = telemetry.read_run

        def remove_start(path, run_dir):
            value = original_read(path, run_dir)
            if path == (self.run / "telemetry/p-end.json").resolve():
                start.unlink(missing_ok=True)
            return value

        with patch.object(telemetry, "read_run", side_effect=remove_start):
            result = self.analyze()
        self.assertTrue(result["phases"][0]["event_valid"])

    def test_repository_and_slice_accounting_keeps_scopes_distinct(self):
        self.phase("a", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", slice_id="part")
        self.phase("b", "review", "2026-10-12T00:02:00Z", "2026-10-12T00:03:00Z")
        self.phase("c", "implement", "2026-10-12T00:04:00Z", "2026-10-12T00:05:00Z", repo="web", slice_id="part")
        self.phase("d", "checker", "2026-10-12T00:06:00Z", "2026-10-12T00:07:00Z", repo=None)
        self.write_messages([self.message(name, f"2026-10-12T00:0{minute}:30Z")
                             for name, minute in [("a", 0), ("b", 2), ("c", 4), ("d", 6)]])
        self.save(self.root / ".agents/model-pricing.json", {"model-a": {
            "input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 1,
            "cache_creation_input_tokens": 1}})
        result = telemetry.analyze(self.run, self.project, workspace=self.root)
        repos = {item["repo"]: item for item in result["repositories"]}
        slices = {(item["repo"], item["slice_id"]): item for item in result["slices"]}
        self.assertEqual({"api", "web"}, set(repos))
        self.assertEqual({("api", "part"), ("web", "part")}, set(slices))
        self.assertEqual(20, repos["api"]["usage"]["input_tokens"])
        self.assertEqual(10, slices[("api", "part")]["usage"]["input_tokens"])
        self.assertEqual(10, repos["web"]["usage"]["input_tokens"])
        self.assertEqual(40, result["usage"]["input_tokens"])
        phases = {item["phase_id"]: item for item in result["phases"]}
        self.assertAlmostEqual(phases["a"]["cost"]["estimated_usd"] + phases["b"]["cost"]["estimated_usd"],
                               repos["api"]["cost"]["estimated_usd"])
        self.assertAlmostEqual(phases["a"]["cost"]["estimated_usd"], slices[("api", "part")]["cost"]["estimated_usd"])
        self.assertAlmostEqual(sum(item["cost"]["estimated_usd"] for item in phases.values()),
                               result["cost"]["estimated_usd"])

    def test_resumed_fixes_and_other_run_not_counted(self):
        self.phase("implement-1", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.phase("fix-1", "review-fix", "2026-10-12T00:02:00Z", "2026-10-12T00:03:00Z")
        self.phase("gate-fix-1", "gate-fix", "2026-10-12T00:04:00Z", "2026-10-12T00:05:00Z")
        self.write_messages([self.message("i", "2026-10-12T00:00:30Z"),
                             self.message("f", "2026-10-12T00:02:30Z"),
                             self.message("g", "2026-10-12T00:04:30Z"),
                             self.message("other-run", "2026-10-12T00:06:30Z")])
        result = self.analyze()
        self.assertTrue(result["accounting_complete"])
        self.assertEqual(30, result["usage"]["input_tokens"])
        self.assertEqual([1, 1, 1], [p["requests"] for p in result["phases"]])
        self.assertEqual(180, result["timing"]["agent_service_seconds"])
        self.assertIsNone(result["timing"]["elapsed_seconds"])
        self.assertEqual(300, result["timing"]["observation_seconds"])
        self.assertEqual("bounded-observation", result["window"]["kind"])
        self.assertEqual(120, result["timing"]["unclassified_seconds"])

    def test_observation_window_includes_later_state(self):
        self.phase("implement-1", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.save(self.run / "api/state-1.json", {"at": "2026-10-12T00:02:00Z", "status": "blocked"})
        result = self.analyze()
        self.assertEqual("2026-10-12T00:02:00+00:00", result["window"]["end"])
        self.assertEqual(60, result["phases"][0]["duration_seconds"])
        self.assertEqual(120, result["timing"]["observation_seconds"])

    def test_incomplete_or_missing_telemetry(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z")
        result = self.analyze()
        self.assertFalse(result["accounting_complete"])
        self.assertIsNone(result["phases"][0]["duration_seconds"])
        self.assertTrue(result["warnings"])

    def test_wait_and_gate_time_and_overlap(self):
        self.phase("g", "gates", "2026-10-12T00:00:00Z", "2026-10-12T00:02:00Z", agent=None)
        self.phase("w", "checkpoint-wait", "2026-10-12T00:01:00Z", "2026-10-12T00:03:00Z", agent=None)
        result = self.analyze()
        self.assertEqual(120, result["timing"]["gate_seconds"])
        self.assertEqual(120, result["timing"]["user_wait_seconds"])
        self.assertEqual(60, result["timing"]["overlap_seconds"])
        self.assertEqual(180, result["timing"]["covered_seconds"])
        self.assertIsNone(result["usage"]["input_tokens"])

    def test_tool_correlation_metadata_avoids_description_guess(self):
        self.phase("r", "review", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent=None, tool_use_id="nested-tool")
        self.save(self.transcript.with_suffix(".meta.json"), {"toolUseId": "nested-tool", "agentType": "reviewer"})
        self.write_messages([self.message("r", "2026-10-12T00:00:30Z")])
        self.assertEqual("author", self.analyze()["phases"][0]["agent_id"])

    def test_malformed_or_orphan_event_not_certified(self):
        self.save(self.run / "telemetry/orphan-end.json", {"event": "phase-end"})
        self.save(self.run / "telemetry/bad-start.json", {"phase_id": "../unsafe"})
        result = self.analyze()
        self.assertFalse(result["accounting_complete"])
        self.assertTrue(any("Orphan" in w for w in result["warnings"]))

    def test_completion_file_without_seals_not_success(self):
        self.save(self.run / "completion.json", {"run_id": "run-1", "status": "completed"})
        result = self.analyze()
        self.assertFalse(result["run_completed"])
        self.assertTrue(any("certificate" in w for w in result["warnings"]))

    def test_start_hash_mismatch_does_not_certify_phase(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.message("one", "2026-10-12T00:00:30Z")])
        start_path = self.run / "telemetry/i-start.json"
        record = telemetry.read(start_path)
        record["at"] = "2026-10-12T00:00:01Z"
        self.save(start_path, record)
        result = self.analyze()
        self.assertFalse(result["accounting_complete"])
        self.assertIsNone(result["phases"][0]["duration_seconds"])


if __name__ == "__main__":
    unittest.main()
