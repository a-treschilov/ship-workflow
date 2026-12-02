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


class TelemetryOcxTests(TelemetryFixture, unittest.TestCase):
    def test_complete_ocx_is_canonical_and_keeps_disagreement(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.routed()])
        self.write_ocx([self.ocx_row()])
        result = self.analyze()
        phase = result["phases"][0]
        self.assertEqual(17, phase["usage"]["input_tokens"])
        self.assertEqual(9, result["usage"]["output_tokens"])
        self.assertEqual(["actual-model"], phase["models"])
        self.assertEqual("ocx exact requestId join", phase["usage_source"])
        self.assertTrue(phase["usage_complete"])
        self.assertFalse(phase["ocx"]["vs_transcript"]["output_tokens_equal"])
        self.assertEqual(2, phase["transcript"]["usage"]["output_tokens"])

    def test_source_disagreement_survives_removal_of_both_logs(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.routed()])
        root_log = self.project / "session-1.jsonl"
        root_log.write_text(json.dumps(self.routed("ocx-b")) + "\n")
        self.write_ocx([self.ocx_row(), self.ocx_row("ocx-b")])
        meta = json.loads((self.run / "run.json").read_text())
        meta["usage_schema_version"] = 1
        self.save(self.run / "run.json", meta)
        capture_spec = importlib.util.spec_from_file_location("capture_disagreement", HERE.parents[1] / "ship_usage_capture.py")
        capture = importlib.util.module_from_spec(capture_spec)
        capture_spec.loader.exec_module(capture)
        original_load = capture.load_module
        def load_fixture(name, path):
            return telemetry if name == "ship_usage_analyzer" else original_load(name, path)
        with patch.object(capture, "load_module", side_effect=load_fixture), patch.dict(
                os.environ, {"SHIP_ANALYZE_TRANSCRIPTS": str(self.project)}):
            capture.capture_locked(self.run)
        self.transcript.unlink()
        root_log.unlink()
        telemetry.OCX_LOG.unlink()
        result = self.analyze()
        phase = result["phases"][0]
        self.assertEqual(9, phase["usage"]["output_tokens"])
        self.assertEqual({"transcript": 2, "ocx": 9}, phase["source_comparison"]["disagreements"]["output_tokens"])
        self.assertEqual({"transcript": ["model-a"], "ocx": ["actual-model"]},
                         phase["source_comparison"]["disagreements"]["models"])
        self.assertEqual([phase["source_comparison"]], phase["source_comparisons"])
        self.assertEqual({"transcript": 2, "ocx": 9},
                         result["ocx"]["orchestrator"]["source_comparison"]["disagreements"]["output_tokens"])
        self.assertEqual([result["ocx"]["orchestrator"]["source_comparison"]],
                         result["ocx"]["orchestrator"]["source_comparisons"])

    def test_missing_ocx_expected_row_nulls_and_falls_back(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.routed(), self.routed("ocx-b")])
        self.write_ocx([self.ocx_row()])
        phase = self.analyze()["phases"][0]
        self.assertEqual("deduplicated transcript messages", phase["usage_source"])
        self.assertEqual(["ocx-b"], phase["ocx"]["missing_request_ids"])
        self.assertIsNone(phase["ocx"]["output_tokens"])
        self.assertEqual(9, phase["ocx"]["known_subtotal"]["output_tokens"])
        self.assertTrue(phase["usage_complete"])
        self.assertTrue(phase["usage_reasons"])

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

    def test_partial_ocx_keeps_exact_output_without_mixing_sources(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.routed(usage={"input_tokens": 10, "output_tokens": 2})])
        self.write_ocx([self.ocx_row(usage={"inputTokens": 40, "outputTokens": 9})])
        phase = self.analyze()["phases"][0]
        self.assertEqual(9, phase["usage"]["output_tokens"])
        self.assertIsNone(phase["usage"]["input_tokens"])
        self.assertFalse(phase["usage_complete"])
        self.assertEqual(["actual-model"], phase["models"])

    def test_boundary_ownership_is_independent_of_job_order(self):
        self.phase("z", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.phase("a", "review-fix", "2026-10-12T00:01:00Z", "2026-10-12T00:02:00Z")
        self.write_messages([self.routed(moment="2026-10-12T00:01:00Z")])
        result = self.analyze()
        self.assertEqual(1, result["coverage"]["ambiguous"]["requests"])
        self.assertEqual([0, 0], [p["requests"] for p in result["phases"]])
        self.assertTrue(all(not p["correlation_complete"] for p in result["phases"]))
        self.assertIsNone(result["usage"]["output_tokens"])
        jobs = [(p, self.transcript, telemetry.at(p["start_at"]), telemetry.at(p["end_at"])) for p in result["phases"]]
        telemetry.ocx_join(self.project, ["session-1"], list(reversed(jobs)),
                           telemetry.at("2026-10-12T00:00:00Z"), telemetry.at("2026-10-12T00:02:00Z"))
        self.assertEqual([0, 0], [p["requests"] for p in result["phases"]])

    def test_buckets_are_window_scoped_not_transcript_totals(self):
        self.phase("i", "implement", "2026-10-12T00:00:10Z", "2026-10-12T00:00:40Z")
        self.save(self.run / "completion.json", {"run_id": "run-1", "status": "completed", "at": "2026-10-12T00:01:00Z"})
        self.write_messages([self.routed("ocx-a", "2026-10-11T23:59:59Z"), self.routed("ocx-b"),
                             self.routed("ocx-c", "2026-10-12T00:00:50Z"),
                             self.routed("ocx-d", "2026-10-12T00:02:00Z"), self.routed("ocx-e", None)])
        self.write_ocx([self.ocx_row(i) for i in ("ocx-a", "ocx-b", "ocx-c", "ocx-d", "ocx-e")])
        result = self.analyze()
        self.assertEqual({"in_phase": 1, "in_run_outside_phases": 1, "outside_run": 2, "unknown_time": 1, "ambiguous": 0},
                         {k: v["requests"] for k, v in result["coverage"].items()})
        agent = next(iter(result["ocx"]["agents"].values()))
        self.assertEqual(5, agent["transcript_wide_total"]["requests"])
        self.assertEqual(2, agent["in_run"]["requests"])
        self.assertEqual(1, agent["outside_recorded_phases"]["requests"])
        self.assertFalse(result["run_accounting_complete"])

    def test_only_recognized_cli_inputs_are_excluded(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.message("one", "2026-10-12T00:00:30Z")])
        start = telemetry.read(self.run / "telemetry/i-start.json")
        start.pop("schema_version")
        self.save(self.run / "telemetry/in-i-start.json", start)
        self.save(self.run / "telemetry/in-i-end.json", {**start, "event": "phase-end"})
        result = self.analyze()
        self.assertEqual(1, len(result["phases"]))
        self.assertTrue(result["completeness"]["events"]["complete"])
        self.save(self.run / "telemetry/in-bad-start.json", {"phase_id": "in-bad", "schema_version": 2})
        result = self.analyze()
        self.assertEqual(2, len(result["phases"]))
        self.assertFalse(result["completeness"]["events"]["complete"])
        (self.run / "telemetry/broken-start.json").write_text("{bad")
        self.assertTrue(any("Malformed" in w for w in self.analyze()["warnings"]))

    def test_seal_failure_is_independent_of_tokens_and_history(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.routed()])
        self.write_ocx([self.ocx_row()])
        artifact = self.root / "handoff.txt"
        artifact.write_text("original")
        seals = {str(artifact): hashlib.sha256(artifact.read_bytes()).hexdigest(), str(self.root / "missing"): "0" * 64}
        self.save(self.run / "api/state-1.json", {"status": "verified", "artifact_hashes": seals})
        self.save(self.run / "completion.json", {"run_id": "run-1", "status": "completed", "at": "2026-10-12T00:01:00Z", "artifact_hashes": seals})
        artifact.write_text("changed")
        result = self.analyze()
        self.assertTrue(result["completeness"]["usage"]["complete"])
        self.assertTrue(result["accounting_complete"])
        self.assertEqual(9, result["usage"]["output_tokens"])
        self.assertFalse(result["run_completed"])
        self.assertTrue(result["repo_status"]["api"]["recorded_goals_verified"])
        self.assertFalse(result["repo_status"]["api"]["goals_verified"])
        audit = result["integrity"]["completion"]
        self.assertEqual(2, audit["reference_count"])
        self.assertEqual(str(artifact), audit["hash_mismatch"][0]["path"])
        self.assertNotEqual(audit["hash_mismatch"][0]["expected_sha256"], audit["hash_mismatch"][0]["actual_sha256"])
        self.assertEqual(1, len(audit["missing"]))
        self.assertEqual("completed", result["recorded_completion"]["status"])

    def test_empty_or_outside_only_transcript_never_proves_zero(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        for messages in ([], [self.message("outside", "2026-10-12T00:02:00Z")]):
            for available in (False, True):
                with self.subTest(messages=len(messages), ocx=available):
                    self.write_messages(messages)
                    if available:
                        self.write_ocx([])
                    else:
                        telemetry.OCX_LOG.unlink(missing_ok=True)
                    result = self.analyze()
                    phase = result["phases"][0]
                    self.assertFalse(phase["usage_complete"])
                    self.assertFalse(phase["accounting_complete"])
                    self.assertFalse(result["accounting_complete"])
                    self.assertTrue(all(v is None for v in phase["usage"].values()))
                    self.assertTrue(all(v is None for v in result["usage"].values()))
                    self.assertTrue(any("absence" in r for r in phase["usage_reasons"]))

    def test_conflicting_ocx_rows_cannot_certify_exact_join(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.routed()])
        first, second = self.ocx_row(), self.ocx_row(model="different-model")
        for rows in ([first, second, first], [second, first, second]):
            with self.subTest(order=[r["model"] for r in rows]):
                self.write_ocx(rows)
                phase = self.analyze()["phases"][0]
                self.assertFalse(phase["ocx"]["complete"])
                self.assertEqual("deduplicated transcript messages", phase["usage_source"])
                self.assertEqual(2, phase["usage"]["output_tokens"])

    def test_negative_transcript_counters_are_not_hidden_by_valid_replay(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        good = self.message("same", "2026-10-12T00:00:30Z")
        bad = self.message("same", "2026-10-12T00:00:30Z", {"output_tokens": -1})
        for messages in ([good, bad], [bad, good]):
            self.write_messages(messages)
            phase = self.analyze()["phases"][0]
            self.assertFalse(phase["usage_complete"])
            self.assertIsNone(phase["usage"]["output_tokens"])
            self.assertEqual(1, phase["requests"])

    def test_seal_audit_malformed_and_unreadable_are_distinct(self):
        directory = self.root / "cannot-read-directory-as-file"
        directory.mkdir()
        audit = telemetry.seal_audit({str(directory): "0" * 64, "relative": "not-a-hash"})
        self.assertFalse(audit["intact"])
        self.assertEqual(1, len(audit["unreadable"]))
        self.assertEqual(1, len(audit["malformed"]))
        self.assertEqual([], audit["missing"])
        self.assertEqual([], audit["hash_mismatch"])
        self.assertFalse(telemetry.seal_audit([])["intact"])

    def test_same_session_unrelated_agent_is_not_run_work(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.routed()])
        unrelated = self.transcript.with_name("agent-unrelated.jsonl")
        unrelated.write_text(json.dumps(self.routed("ocx-b")))
        self.write_ocx([self.ocx_row(), self.ocx_row("ocx-b")])
        result = self.analyze()
        self.assertEqual(1, result["coverage"]["in_phase"]["requests"])
        self.assertEqual(0, result["coverage"]["in_run_outside_phases"]["requests"])
        self.assertEqual(9, result["usage"]["output_tokens"])
        self.assertNotIn("session-1/unrelated", result["ocx"]["agents"])
        self.assertEqual(1, result["ocx"]["uncorrelated_agents_in_window"]["session-1/unrelated"]["requests"])

    def test_conflicting_stray_request_owners_are_ambiguous(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.routed()])
        self.transcript.with_name("agent-unrelated.jsonl").write_text(json.dumps(self.routed("ocx-b")))
        (self.project / "other.jsonl").write_text(json.dumps(self.routed("ocx-b")))
        self.write_ocx([self.ocx_row(), self.ocx_row("ocx-b")])
        result = self.analyze()
        self.assertEqual(["ocx-b"], result["coverage"]["ambiguous"]["request_ids"])
        self.assertFalse(result["ocx"]["uncorrelated_agents_in_window"])
        self.assertFalse(result["ocx"]["other_sessions_in_window"])
        self.assertEqual(0, result["ocx"]["unattributed_in_window"]["requests"])

    def test_phase_envelopes_cannot_override_run_start_or_end(self):
        for boundary, first, last, outside in (
                ("start", "2026-10-11T23:59:00Z", "2026-10-12T00:01:00Z", "2026-10-11T23:59:30Z"),
                ("end", "2026-10-12T00:00:00Z", "2026-10-12T00:02:00Z", "2026-10-12T00:01:30Z")):
            with self.subTest(boundary=boundary):
                self.phase("i", "implement", first, last)
                self.save(self.run / "completion.json", {"run_id": "run-1", "status": "completed", "at": "2026-10-12T00:01:00Z"})
                self.write_messages([self.routed(), self.routed("ocx-b", outside)])
                self.write_ocx([self.ocx_row(), self.ocx_row("ocx-b")])
                result = self.analyze()
                self.assertEqual(1, result["coverage"]["outside_run"]["requests"])
                self.assertEqual(1, result["coverage"]["in_phase"]["requests"])
                self.assertEqual(9, result["usage"]["output_tokens"])
                self.assertFalse(result["completeness"]["events"]["complete"])
                self.assertFalse(result["phases"][0]["accounting_complete"])
                self.assertFalse(result["accounting_complete"])
                self.assertTrue(any("boundaries" in w for w in result["warnings"]))


if __name__ == "__main__":
    unittest.main()
