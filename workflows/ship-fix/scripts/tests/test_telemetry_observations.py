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


class TelemetryObservationsTests(TelemetryFixture, unittest.TestCase):
    def test_slicer_dispatch_accounts_for_agent_usage(self):
        self.phase("slicer-proposal-one", "slicer", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.message("proposal", "2026-10-12T00:00:30Z")])
        result = self.analyze()
        self.assertTrue(result["accounting_complete"])
        self.assertEqual(result["usage"]["input_tokens"], 10)
        self.assertEqual(result["timing"]["agent_service_seconds"], 60)

    def test_setup_phase_is_reported_without_inventing_agent_usage(self):
        self.phase('setup-one', 'setup', '2026-10-12T00:00:00Z', '2026-10-12T00:00:01Z', repo=None)
        result = telemetry.analyze(self.run, self.project)
        phase = next(item for item in result['phases'] if item['phase_id'] == 'setup-one')
        self.assertTrue(phase['event_valid'])
        self.assertEqual('passed', phase['status'])
        self.assertIsNone(phase['usage']['input_tokens'])

    def test_claude_phase_in_resumed_session_uses_its_own_transcript(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   session_id="session-2")
        self.transcript = self.project / "session-2/subagents/agent-author.jsonl"
        self.write_messages([self.message("resumed", "2026-10-12T00:00:30Z")])
        phase = self.analyze()["phases"][0]
        self.assertEqual(1, phase["requests"])
        self.assertEqual(10, phase["usage"]["input_tokens"])

    def test_claude_orchestrator_respects_recorded_session_boundaries(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        (self.project / "session-1.jsonl").write_text("\n".join(json.dumps(self.message(name, moment)) for name, moment in (
            ("before", "2026-10-12T00:00:10Z"), ("inside", "2026-10-12T00:00:20Z"),
            ("after", "2026-10-12T00:00:50Z"))) + "\n")
        store_spec = importlib.util.spec_from_file_location("usage_store_boundaries", HERE.parents[1] / "ship_usage_store.py")
        store = importlib.util.module_from_spec(store_spec)
        store_spec.loader.exec_module(store)
        store.merge_locked(self.run, "run-1", [
            {"kind": "session", "event": "enter", "session_id": "session-1", "at": "2026-10-12T00:00:15Z"},
            {"kind": "session", "event": "leave", "session_id": "session-1", "at": "2026-10-12T00:00:45Z"}])
        result = self.analyze()
        self.assertEqual(1, result["ocx"]["orchestrator"]["requests"])
        self.assertEqual(2, result["coverage"]["outside_run"]["requests"])

    def test_missing_claude_session_keeps_known_orchestrator_count_partial(self):
        meta = json.loads((self.run / "run.json").read_text())
        meta.update(usage_schema_version=1, session_ids=["session-1", "session-2"])
        self.save(self.run / "run.json", meta)
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", session_id="session-1")
        (self.project / "session-1.jsonl").write_text(json.dumps(self.message("root", "2026-10-12T00:00:20Z")) + "\n")
        result = self.analyze()
        orchestrator = result["ocx"]["orchestrator"]
        self.assertIsNone(orchestrator["requests"])
        self.assertEqual(1, orchestrator["known_requests"])
        self.assertFalse(orchestrator["complete"])
        self.assertTrue(any("session-2" in reason for reason in orchestrator["reasons"]))

    def test_resume_in_new_session_excludes_other_session_work(self):
        self.phase("first", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", session_id="session-1")
        self.phase("second", "review", "2026-10-12T00:02:00Z", "2026-10-12T00:03:00Z", session_id="session-2")
        self.write_messages([self.message("agent-1", "2026-10-12T00:00:30Z")])
        second_agent = self.project / "session-2/subagents/agent-author.jsonl"
        second_agent.parent.mkdir(parents=True)
        second_agent.write_text(json.dumps(self.message("agent-2", "2026-10-12T00:02:30Z")) + "\n")
        for session, rows in {
            "session-1": [("root-1", "2026-10-12T00:00:30Z"), ("other-1", "2026-10-12T00:02:30Z")],
            "session-2": [("other-2", "2026-10-12T00:00:30Z"), ("root-2", "2026-10-12T00:02:30Z")],
        }.items():
            (self.project / f"{session}.jsonl").write_text("\n".join(json.dumps(self.message(*row)) for row in rows) + "\n")
        store_spec = importlib.util.spec_from_file_location("usage_store_resume", HERE.parents[1] / "ship_usage_store.py")
        store = importlib.util.module_from_spec(store_spec)
        store_spec.loader.exec_module(store)
        store.merge_locked(self.run, "run-1", [
            {"kind": "session", "event": "enter", "session_id": "session-1", "at": "2026-10-12T00:00:00Z"},
            {"kind": "session", "event": "leave", "session_id": "session-1", "at": "2026-10-12T00:01:00Z"},
            {"kind": "session", "event": "enter", "session_id": "session-2", "at": "2026-10-12T00:02:00Z"},
            {"kind": "session", "event": "leave", "session_id": "session-2", "at": "2026-10-12T00:03:00Z"}])
        result = self.analyze()
        self.assertEqual([1, 1], [phase["requests"] for phase in result["phases"]])
        self.assertEqual(2, result["ocx"]["orchestrator"]["requests"])
        self.assertEqual(2, result["coverage"]["outside_run"]["requests"])

    def test_streaming_replay_dedup_not_cumulative_totals(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        first = self.message("same", "2026-10-12T00:00:20Z", {"input_tokens": 10, "output_tokens": 1})
        final = self.message("same", "2026-10-12T00:00:30Z")
        self.write_messages([first, final, final, {"type": "user", "toolUseResult": {"totalTokens": 999999}}])
        result = self.analyze()
        self.assertEqual(1, result["phases"][0]["requests"])
        self.assertEqual(2, result["usage"]["output_tokens"])
        self.assertEqual(10, result["usage"]["input_tokens"])

    def test_models_are_instance_phase_specific(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.phase("f", "review-fix", "2026-10-12T00:02:00Z", "2026-10-12T00:03:00Z")
        self.write_messages([self.message("i", "2026-10-12T00:00:30Z", model="model-a"),
                             self.message("f1", "2026-10-12T00:02:10Z", model="model-b"),
                             self.message("f2", "2026-10-12T00:02:30Z", model="model-c")])
        result = self.analyze()
        self.assertEqual(["model-a"], result["phases"][0]["models"])
        self.assertEqual(["model-b", "model-c"], result["phases"][1]["models"])

    def test_missing_usage_is_null_not_zero(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.message("i", "2026-10-12T00:00:30Z", {"input_tokens": 10})])
        result = self.analyze()
        self.assertFalse(result["accounting_complete"])
        self.assertIsNone(result["usage"]["output_tokens"])
        self.assertIsNone(result["usage"]["cache_read_input_tokens"])

    def test_partial_transcript_counters_keep_known_subtotals(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.message("one", "2026-10-12T00:00:10Z", {"output_tokens": 3}),
                             self.message("two", "2026-10-12T00:00:20Z", {"input_tokens": 10})])
        phase = self.analyze()["phases"][0]
        self.assertIsNone(phase["usage"]["output_tokens"])
        self.assertEqual({"tokens": 3, "known_requests": 1, "observed_requests": 2},
                         phase["known_subtotals"]["output_tokens"])

    def test_capture_exports_only_normalized_request_observations(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        message = self.message("one", "2026-10-12T00:00:10Z")
        message["message"]["content"] = "private response"
        self.write_messages([message, message])
        observations = []
        telemetry.analyze(self.run, self.project, observations=observations)
        self.assertEqual(1, len(observations))
        self.assertEqual("one", observations[0]["request_id"])
        self.assertEqual(10, observations[0]["usage"]["input_tokens"])
        self.assertNotIn("private response", json.dumps(observations))

    def test_capture_restores_phase_after_transcript_removal(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.message("one", "2026-10-12T00:00:10Z")])
        root_transcript = self.project / "session-1.jsonl"
        root_transcript.write_text(json.dumps(self.message("root", "2026-10-12T00:00:20Z")) + "\n")
        meta = json.loads((self.run / "run.json").read_text())
        meta["usage_schema_version"] = 1
        self.save(self.run / "run.json", meta)
        capture_path = HERE.parents[1] / "ship_usage_capture.py"
        capture_spec = importlib.util.spec_from_file_location("capture_fixture", capture_path)
        capture = importlib.util.module_from_spec(capture_spec)
        capture_spec.loader.exec_module(capture)
        with patch.dict(os.environ, {"SHIP_ANALYZE_TRANSCRIPTS": str(self.project)}):
            self.assertTrue(capture.capture_locked(self.run))
        before = (self.run / "usage.json").read_bytes()
        self.write_messages([self.message("one", "2026-10-12T00:00:10Z"),
                             self.message("two", "2026-10-12T00:00:30Z")])
        expanded = self.analyze()["phases"][0]
        self.assertEqual(2, expanded["requests"])
        self.assertEqual(20, expanded["usage"]["input_tokens"])
        self.assertIn("saved + local", expanded["usage_source"])
        altered = self.message("one", "2026-10-12T00:00:10Z")
        altered["message"]["usage"]["input_tokens"] = 99
        self.write_messages([altered])
        mismatch = self.analyze()["phases"][0]
        self.assertEqual(10, mismatch["usage"]["input_tokens"])
        self.assertTrue(mismatch["usage_disagreement"])
        self.transcript.unlink()
        root_transcript.unlink()
        result = self.analyze()
        self.assertEqual(10, result["phases"][0]["usage"]["input_tokens"])
        self.assertEqual(["model-a"], result["phases"][0]["models"])
        self.assertTrue(result["phases"][0]["usage_complete"])
        self.assertEqual(1, result["ocx"]["orchestrator"]["requests"])
        self.assertEqual(10, result["ocx"]["orchestrator"]["fresh_input_tokens"])
        self.assertEqual(before, (self.run / "usage.json").read_bytes())

    def test_partial_correlation_keeps_identified_request_after_rotation(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.message("known", "2026-10-12T00:00:10Z")])
        with self.transcript.open("a") as handle:
            handle.write("\n{malformed\n")
        meta = json.loads((self.run / "run.json").read_text())
        meta["usage_schema_version"] = 1
        self.save(self.run / "run.json", meta)
        capture_spec = importlib.util.spec_from_file_location("capture_partial", HERE.parents[1] / "ship_usage_capture.py")
        capture = importlib.util.module_from_spec(capture_spec)
        capture_spec.loader.exec_module(capture)
        with patch.dict(os.environ, {"SHIP_ANALYZE_TRANSCRIPTS": str(self.project)}):
            capture.capture_locked(self.run)
        self.transcript.unlink()
        phase = self.analyze()["phases"][0]
        self.assertEqual(1, phase["requests"])
        self.assertEqual(10, phase["usage"]["input_tokens"])
        self.assertFalse(phase["correlation_complete"])
        self.assertFalse(phase["usage_complete"])
        self.assertTrue(any("Malformed" in reason for reason in phase["usage_reasons"]))

    def test_saved_requests_merge_after_rotation_without_double_counting(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        meta = json.loads((self.run / "run.json").read_text())
        meta["usage_schema_version"] = 1
        self.save(self.run / "run.json", meta)
        capture_spec = importlib.util.spec_from_file_location("capture_rotation", HERE.parents[1] / "ship_usage_capture.py")
        capture = importlib.util.module_from_spec(capture_spec)
        capture_spec.loader.exec_module(capture)
        with patch.dict(os.environ, {"SHIP_ANALYZE_TRANSCRIPTS": str(self.project)}):
            self.write_messages([self.message("one", "2026-10-12T00:00:10Z")])
            capture.capture_locked(self.run)
            self.write_messages([self.message("two", "2026-10-12T00:00:20Z")])
            capture.capture_locked(self.run)
            capture.capture_locked(self.run)
        self.transcript.unlink()
        result = self.analyze()
        phase = result["phases"][0]
        self.assertEqual(2, phase["requests"])
        self.assertEqual(20, phase["usage"]["input_tokens"])
        self.assertEqual(2, result["coverage"]["in_phase"]["requests"])
        self.assertFalse(phase["usage_complete"])
        self.assertIn("No complete snapshot covers all retained requests", phase["usage_reasons"])

    def test_parallel_agents_same_role_recover_independently(self):
        self.phase("review-1", "review", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="author")
        self.phase("review-2", "review", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="other")
        self.write_messages([self.message("one", "2026-10-12T00:00:10Z", model="model-a")])
        second = self.transcript.with_name("agent-other.jsonl")
        second.write_text(json.dumps(self.message("two", "2026-10-12T00:00:20Z", model="model-b")) + "\n")
        meta = json.loads((self.run / "run.json").read_text())
        meta["usage_schema_version"] = 1
        self.save(self.run / "run.json", meta)
        capture_spec = importlib.util.spec_from_file_location("capture_parallel", HERE.parents[1] / "ship_usage_capture.py")
        capture = importlib.util.module_from_spec(capture_spec)
        capture_spec.loader.exec_module(capture)
        with patch.dict(os.environ, {"SHIP_ANALYZE_TRANSCRIPTS": str(self.project)}):
            capture.capture_locked(self.run)
        self.transcript.unlink()
        second.unlink()
        result = self.analyze()
        self.assertEqual([["model-a"], ["model-b"]], [phase["models"] for phase in result["phases"]])
        self.assertEqual([1, 1], [phase["requests"] for phase in result["phases"]])
        self.assertEqual(20, result["usage"]["input_tokens"])
        self.assertEqual(2, result["coverage"]["in_phase"]["requests"])

    def test_saved_requests_with_conflicting_phase_owners_are_excluded(self):
        base = {"kind": "request", "host": "claude", "scope": "phase", "phase_id": "one",
                "request_id": "same", "at": "2026-10-12T00:00:10Z", "models": ["model-a"],
                "usage": {"input_tokens": 10}, "source": "deduplicated transcript messages"}
        phase = {"phase_id": "one", "start_at": "2026-10-12T00:00:00Z", "end_at": "2026-10-12T00:01:00Z"}
        merged, reasons = telemetry.merged_phase_requests([base, {**base, "phase_id": "two"}], phase)
        self.assertIsNone(merged)
        self.assertIn("Request attributed to multiple phases: same", reasons)

    def test_capture_skips_excluded_transcript_directory(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.message("one", "2026-10-12T00:00:10Z")])
        meta = json.loads((self.run / "run.json").read_text())
        meta["usage_schema_version"] = 1
        self.save(self.run / "run.json", meta)
        capture_spec = importlib.util.spec_from_file_location("capture_exclusion", HERE.parents[1] / "ship_usage_capture.py")
        capture = importlib.util.module_from_spec(capture_spec)
        capture_spec.loader.exec_module(capture)
        with patch.dict(os.environ, {"SHIP_ANALYZE_TRANSCRIPTS": str(self.project)}):
            capture.capture_locked(self.run, ((str(self.root.resolve()), ("project",)),))
        data = json.loads((self.run / "usage.json").read_text())
        self.assertTrue(any("Claude transcript directory intersects read_excludes" in reason
                            for item in data["observations"].values() if item.get("kind") == "capture_limitation"
                            for reason in item["reasons"]))
        self.assertFalse(any(item.get("request_id") == "one" for item in data["observations"].values()))

    def test_usage_capture_does_not_follow_run_metadata_symlink(self):
        metadata = self.run / "run.json"
        external = self.root / "external-metadata.json"
        external.write_text(json.dumps({"run_id": "run-1", "usage_schema_version": 1,
                                        "workflow": "fix", "repos": ["api"]}))
        metadata.unlink()
        metadata.symlink_to(external)
        capture_spec = importlib.util.spec_from_file_location("capture_linked_metadata", HERE.parents[1] / "ship_usage_capture.py")
        capture = importlib.util.module_from_spec(capture_spec)
        capture_spec.loader.exec_module(capture)
        self.assertFalse(capture.capture_locked(self.run))
        self.assertFalse((self.run / "usage.json").exists())

    def test_open_phase_capture_is_bounded_and_partial(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z")
        self.write_messages([self.message("one", "2026-10-12T00:00:10Z")])
        observations = []
        result = telemetry.analyze(self.run, self.project, observations=observations,
                                   observation_until=telemetry.at("2026-10-12T00:00:20Z"))
        phase = result["phases"][0]
        self.assertEqual(10, phase["usage"]["input_tokens"])
        self.assertEqual(1, phase["requests"])
        self.assertFalse(phase["usage_complete"])
        self.assertIn("Phase is still open", phase["usage_reasons"])
        self.assertEqual("one", observations[0]["request_id"])

    def test_saved_binding_correlates_phase_without_mutating_boundaries(self):
        self.phase("r", "review", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent=None, session_id="session-1")
        self.save(self.transcript.with_suffix(".meta.json"), {"toolUseId": "tool-1"})
        self.write_messages([self.message("request", "2026-10-12T00:00:30Z")])
        store_spec = importlib.util.spec_from_file_location("usage_store_fixture", HERE.parents[1] / "ship_usage_store.py")
        store = importlib.util.module_from_spec(store_spec)
        store_spec.loader.exec_module(store)
        store.merge_locked(self.run, "run-1", [{"kind": "phase_binding", "phase_id": "r",
                                               "session_id": "session-1", "tool_use_id": "tool-1",
                                               "configured_model": "configured-model"}])
        before = (self.run / "telemetry/r-end.json").read_bytes()
        phase = self.analyze()["phases"][0]
        self.assertEqual("author", phase["agent_id"])
        self.assertEqual("configured-model", phase["configured_model"])
        self.assertEqual(["model-a"], phase["models"])
        self.assertEqual(before, (self.run / "telemetry/r-end.json").read_bytes())

    def test_two_runs_same_session_have_disjoint_accounting(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.message("one", "2026-10-12T00:00:30Z"),
                             self.message("two", "2026-10-12T00:02:30Z")])
        first = self.analyze()
        self.run = self.root / "run-2"
        self.save(self.run / "contract.json", {"schema_version": 2, "workflow": "fix", "repos": ["api"]})
        self.save(self.run / "run.json", {"run_id": "run-2", "session_id": "session-1",
                                         "started_at": "2026-10-12T00:02:00Z"})
        self.phase("f", "gate-fix", "2026-10-12T00:02:00Z", "2026-10-12T00:03:00Z")
        second = self.analyze()
        self.assertEqual(10, first["usage"]["input_tokens"])
        self.assertEqual(10, second["usage"]["input_tokens"])
        self.assertEqual(1, second["phases"][0]["requests"])

    def test_malformed_transcript_never_claims_complete_accounting(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.write_messages([self.message("one", "2026-10-12T00:00:30Z")])
        with self.transcript.open("a") as handle:
            handle.write("\n{truncated\n")
        result = self.analyze()
        self.assertFalse(result["accounting_complete"])
        self.assertFalse(result["run_accounting_complete"])

    def test_phase_with_different_boundary_sessions_is_not_certified(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", session_id="session-1")
        end = self.run / "telemetry/i-end.json"
        data = json.loads(end.read_text())
        data["session_id"] = "session-2"
        end.write_text(json.dumps(data))
        self.write_messages([self.message("one", "2026-10-12T00:00:30Z")])
        phase = self.analyze()["phases"][0]
        self.assertFalse(phase["event_valid"])
        self.assertFalse(phase["accounting_complete"])


if __name__ == "__main__":
    unittest.main()
