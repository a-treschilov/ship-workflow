"""Synthetic transcript/run accounting fixtures, no real agent calls."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve()
INSTALLED = HERE.parents[4].name == ".agents"
WORKSPACE = HERE.parents[5] if INSTALLED else HERE.parents[4]
SKILLS = WORKSPACE / (".agents/skills" if INSTALLED else "skills")
spec = importlib.util.spec_from_file_location("telemetry", SKILLS / "ship-analyze/telemetry.py")
telemetry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(telemetry)


class TelemetryTests(unittest.TestCase):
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

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"], prefix="telemetry-fixture-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        ocx_patch = patch.object(telemetry, "OCX_LOG", self.root / "usage.jsonl")
        ocx_patch.start()
        self.addCleanup(ocx_patch.stop)
        self.project = self.root / "project"
        self.project.mkdir()
        self.run = self.root / "run-1"
        self.run.mkdir()
        self.save(self.run / "contract.json", {"schema_version": 2, "workflow": "fix", "repos": ["api"]})
        self.save(self.run / "run.json", {"run_id": "run-1", "workflow": "fix", "session_id": "session-1",
                                          "started_at": "2026-10-12T00:00:00Z"})
        self.transcript = self.project / "session-1/subagents/agent-author.jsonl"

    def save(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
        return path

    def phase(self, identifier, phase, start, end=None, agent="author", **kwargs):
        data = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "phase_id": identifier,
                "phase": phase, "repo": "api", "event": "phase-start", "at": start, "agent_id": agent, **kwargs}
        path = self.save(self.run / f"telemetry/{identifier}-start.json", data)
        if end:
            self.save(self.run / f"telemetry/{identifier}-end.json", {
                **data, "event": "phase-end", "at": end, "status": "passed",
                "start_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})

    def message(self, identifier, moment, usage=None, model="model-a"):
        return {"type": "assistant", "timestamp": moment,
                "message": {"id": identifier, "model": model, "usage": usage if usage is not None else {
                    "input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": 20,
                    "cache_creation_input_tokens": 3}}}

    def write_messages(self, messages):
        self.transcript.parent.mkdir(parents=True, exist_ok=True)
        self.transcript.write_text("\n".join(json.dumps(x) for x in messages))

    def analyze(self):
        return telemetry.analyze(self.run, self.project)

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

    def test_claude_phase_in_resumed_session_uses_its_own_transcript(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   session_id="session-2")
        self.transcript = self.project / "session-2/subagents/agent-author.jsonl"
        self.write_messages([self.message("resumed", "2026-10-12T00:00:30Z")])
        phase = self.analyze()["phases"][0]
        self.assertEqual(1, phase["requests"])
        self.assertEqual(10, phase["usage"]["input_tokens"])

    def test_observation_window_includes_later_state(self):
        self.phase("implement-1", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z")
        self.save(self.run / "api/state-1.json", {"at": "2026-10-12T00:02:00Z", "status": "blocked"})
        result = self.analyze()
        self.assertEqual("2026-10-12T00:02:00+00:00", result["window"]["end"])
        self.assertEqual(60, result["phases"][0]["duration_seconds"])
        self.assertEqual(120, result["timing"]["observation_seconds"])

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

    def test_incomplete_or_missing_telemetry(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z")
        result = self.analyze()
        self.assertFalse(result["accounting_complete"])
        self.assertIsNone(result["phases"][0]["duration_seconds"])
        self.assertTrue(result["warnings"])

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

    def ocx_row(self, identifier="ocx-a", **changes):
        return {"requestId": identifier, "timestamp": int(telemetry.at("2026-10-12T00:00:30Z").timestamp() * 1000),
                "model": "actual-model", "usageStatus": "reported", "usage": {
                    "inputTokens": 40, "outputTokens": 9, "cacheReadInputTokens": 20,
                    "cacheCreationInputTokens": 3}, **changes}

    def write_ocx(self, rows):
        telemetry.OCX_LOG.write_text("\n".join(json.dumps(r) for r in rows))

    def routed(self, identifier="ocx-a", moment="2026-10-12T00:00:30Z", usage=None):
        return {**self.message(identifier, moment, usage), "requestId": identifier}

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


class CodexTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"], prefix="codex-telemetry-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.catalog = self.root / "catalog"
        self.catalog.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        self.run = self.root / "run-1"
        self.run.mkdir()
        self.save(self.run / "contract.json", {"schema_version": 2, "workflow": "fix", "repos": ["api"]})
        self.save(self.run / "run.json", {"run_id": "run-1", "workflow": "fix", "session_id": "",
                                          "started_at": "2026-10-12T00:00:00Z"})
        self.env_patch = patch.dict(os.environ, {"SHIP_ANALYZE_CODEX_TRANSCRIPTS": str(self.catalog)})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def save(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
        return path

    def phase(self, identifier, phase, start, end, agent, session_id=None):
        data = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "phase_id": identifier,
                "phase": phase, "repo": "api", "event": "phase-start", "at": start, "agent_id": agent}
        if session_id is not None:
            data["session_id"] = session_id
        path = self.save(self.run / f"telemetry/{identifier}-start.json", data)
        self.save(self.run / f"telemetry/{identifier}-end.json", {
            **data, "event": "phase-end", "at": end, "status": "passed",
            "start_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})

    def usage(self, input_tokens=20, cached=5, write=0, output=3, total=None):
        if total is None:
            total = input_tokens + output
        return {"input_tokens": input_tokens, "cached_input_tokens": cached,
                "cache_write_input_tokens": write, "output_tokens": output, "total_tokens": total}

    def rollout(self, thread_id, *, cwd=None, session_id=None, agent_path=None, parent=None,
                events=(), model="model-a", turn_contexts=None, ts0="2026-10-12T00:00:00Z",
                history_mode=None, forked_from_id=None):
        payload = {"id": thread_id, "session_id": session_id or thread_id, "parent_thread_id": parent,
                   "forked_from_id": forked_from_id, "history_mode": history_mode,
                   "agent_path": agent_path, "cwd": cwd,
                   "thread_source": "subagent" if agent_path else "user"}
        lines = [json.dumps({"timestamp": ts0, "type": "session_meta", "payload": payload})]
        contexts = turn_contexts if turn_contexts is not None else ([(ts0, model)] if model else [])
        for moment, name in contexts:
            lines.append(json.dumps({"timestamp": moment, "type": "turn_context",
                                     "payload": {"turn_id": "turn-" + thread_id, "model": name}}))
        for moment, last, total in events:
            lines.append(json.dumps({"timestamp": moment, "type": "event_msg",
                                     "payload": {"type": "token_count", "info": {
                                         "last_token_usage": last, "total_token_usage": total}}}))
        (self.catalog / f"rollout-{thread_id}.jsonl").write_text(chr(10).join(lines) + chr(10))
        return thread_id

    def analyze(self):
        return telemetry.analyze(self.run, self.project)

    def test_capture_does_not_read_excluded_codex_rollouts(self):
        workspace = self.root / "workspace"
        run = workspace / "plans/.fix-runs/run-1"
        run.parent.mkdir(parents=True)
        self.run.rename(run)
        self.run = run
        meta = json.loads((run / "run.json").read_text())
        meta.update(session_id="root-1", usage_schema_version=1)
        self.save(run / "run.json", meta)
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="/root/author", session_id="root-1")
        self.rollout("root-1", cwd=str(workspace))
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:30Z", self.usage(), {"total_tokens": 23})])
        self.assertEqual(1, telemetry.analyze(run, self.project, workspace=workspace)["phases"][0]["requests"])

        capture_spec = importlib.util.spec_from_file_location("capture_excluded_codex", HERE.parents[1] / "ship_usage_capture.py")
        capture = importlib.util.module_from_spec(capture_spec)
        capture_spec.loader.exec_module(capture)
        original_open = Path.open

        def guarded_open(path, *args, **kwargs):
            if path.is_relative_to(self.catalog):
                raise AssertionError("Excluded Codex rollout was opened")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", guarded_open):
            capture.capture_locked(run, ((str(self.root.resolve()), ("catalog",)),))
        data = json.loads((run / "usage.json").read_text())
        self.assertTrue(any("Codex archived directory intersects read_excludes" in reason
                            for item in data["observations"].values() if item.get("kind") == "capture_limitation"
                            for reason in item["reasons"]))
        self.assertFalse(any(item.get("kind") == "request" and item.get("host") == "codex"
                             for item in data["observations"].values()))

    def test_codex_context_snapshot_uses_window_and_request_input(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE), history_mode="paginated")
        path = self.catalog / "rollout-root-1.jsonl"
        with path.open("a") as handle:
            handle.write(json.dumps({"timestamp": "2026-10-12T00:00:30Z", "type": "event_msg",
                                     "payload": {"type": "token_count", "info": {
                                         "last_token_usage": self.usage(20, 5, 0, 3, 23),
                                         "total_token_usage": {"total_tokens": 23},
                                         "model_context_window": 100}}}) + "\n")
        self.rollout("child-1", agent_path="/root/author", parent="root-1")
        root = self.analyze()["ocx"]["orchestrator"]["roots"][0]
        self.assertEqual(20, root["context"]["input_tokens"])
        self.assertEqual(100, root["context"]["window_tokens"])

    def test_codex_exact_agent_path_match(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE), history_mode="paginated")
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     history_mode="paginated", forked_from_id="root-1",
                     events=[("2026-10-12T00:00:30Z", self.usage(20, 5, 1, 3, 23), {"total_tokens": 23})])
        phase = self.analyze()["phases"][0]
        self.assertTrue(phase["correlation_complete"])
        self.assertTrue(phase["usage_complete"])
        self.assertEqual(15, phase["usage"]["input_tokens"])
        self.assertEqual(3, phase["usage"]["output_tokens"])
        self.assertEqual(5, phase["usage"]["cache_read_input_tokens"])
        self.assertEqual(1, phase["usage"]["cache_creation_input_tokens"])
        self.assertEqual("codex per-request usage (token_count last_usage; fork-baseline; window attribution)",
                         phase["usage_source"])
        self.assertTrue(self.analyze()["accounting_complete"])

    def test_codex_dispatch_child_thread_id_matches_proven_root(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="child-1", session_id="root-1")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:30Z", self.usage(), {"total_tokens": 23})])
        phase = self.analyze()["phases"][0]
        self.assertTrue(phase["correlation_complete"])
        self.assertEqual(1, phase["requests"])
        observations = []
        telemetry.analyze(self.run, self.project, observations=observations)
        self.assertEqual("child-1#2026-10-12T00:00:30+00:00#23", observations[0]["request_id"])
        self.assertEqual("model-a", observations[0]["models"][0])

    def test_codex_orchestrator_respects_recorded_session_boundaries(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="child-1", session_id="root-1")
        self.rollout("root-1", cwd=str(WORKSPACE), events=[
            ("2026-10-12T00:00:10Z", self.usage(), {"total_tokens": 23}),
            ("2026-10-12T00:00:20Z", self.usage(), {"total_tokens": 46}),
            ("2026-10-12T00:00:50Z", self.usage(), {"total_tokens": 69})])
        self.rollout("child-1", agent_path="/root/author", parent="root-1")
        store_spec = importlib.util.spec_from_file_location("usage_store_codex_boundaries", HERE.parents[1] / "ship_usage_store.py")
        store = importlib.util.module_from_spec(store_spec)
        store_spec.loader.exec_module(store)
        store.merge_locked(self.run, "run-1", [
            {"kind": "session", "event": "enter", "session_id": "root-1", "at": "2026-10-12T00:00:15Z"},
            {"kind": "session", "event": "leave", "session_id": "root-1", "at": "2026-10-12T00:00:45Z"}])
        result = self.analyze()
        self.assertEqual(1, result["ocx"]["orchestrator"]["requests"])
        self.assertEqual(2, result["coverage"]["other_sessions"]["requests"])

    def test_missing_codex_session_keeps_known_orchestrator_count_partial(self):
        meta = json.loads((self.run / "run.json").read_text())
        meta.update(usage_schema_version=1, session_ids=["root-1", "root-2"])
        self.save(self.run / "run.json", meta)
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="child-1", session_id="root-1")
        self.rollout("root-1", cwd=str(WORKSPACE), events=[
            ("2026-10-12T00:00:20Z", self.usage(), {"total_tokens": 23})])
        self.rollout("child-1", agent_path="/root/author", parent="root-1")
        orchestrator = self.analyze()["ocx"]["orchestrator"]
        self.assertIsNone(orchestrator["requests"])
        self.assertEqual(1, orchestrator["known_requests"])
        self.assertFalse(orchestrator["complete"])
        self.assertTrue(any("root-2" in reason for reason in orchestrator["reasons"]))

    def test_resume_from_claude_to_codex_uses_both_host_sources(self):
        workspace = (self.root / "mixed-workspace").resolve()
        new_run = workspace / "plans/.fix-runs/run-1"
        new_run.parent.mkdir(parents=True)
        self.run.rename(new_run)
        self.run = new_run
        meta = json.loads((self.run / "run.json").read_text())
        meta.update(session_id="claude-1", usage_schema_version=1)
        self.save(self.run / "run.json", meta)
        self.phase("first", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="author", session_id="claude-1")
        self.phase("second", "review", "2026-10-12T00:02:00Z", "2026-10-12T00:03:00Z",
                   agent="child-1", session_id="root-1")
        def claude_message(identifier, moment):
            return {"type": "assistant", "timestamp": moment, "message": {"id": identifier, "model": "claude-model",
                    "usage": {"input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": 4,
                              "cache_creation_input_tokens": 0}}}
        agent_log = self.project / "claude-1/subagents/agent-author.jsonl"
        agent_log.parent.mkdir(parents=True)
        agent_log.write_text(json.dumps(claude_message("claude-agent", "2026-10-12T00:00:30Z")) + "\n")
        (self.project / "claude-1.jsonl").write_text(json.dumps(claude_message("claude-root", "2026-10-12T00:00:20Z")) + "\n")
        self.rollout("root-1", cwd=str(workspace), events=[("2026-10-12T00:02:20Z", self.usage(), {"total_tokens": 23})])
        self.rollout("child-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:02:30Z", self.usage(), {"total_tokens": 23})])
        store_spec = importlib.util.spec_from_file_location("usage_store_mixed", HERE.parents[1] / "ship_usage_store.py")
        store = importlib.util.module_from_spec(store_spec)
        store_spec.loader.exec_module(store)
        store.merge_locked(self.run, "run-1", [
            {"kind": "phase_binding", "host": "claude", "phase_id": "first", "session_id": "claude-1"},
            {"kind": "phase_binding", "host": "codex", "phase_id": "second", "session_id": "root-1"}])
        observations = []
        result = telemetry.analyze(self.run, self.project, workspace=workspace, observations=observations)
        self.assertEqual([["claude-model"], ["model-a"]], [phase["models"] for phase in result["phases"]])
        self.assertEqual([1, 1], [phase["requests"] for phase in result["phases"]])
        self.assertEqual(25, result["usage"]["input_tokens"])
        self.assertEqual(2, result["ocx"]["orchestrator"]["requests"])
        self.assertEqual({"claude", "codex"}, {item["host"] for item in observations})
        overridden = telemetry.analyze(self.run, self.project, session_override="claude-1", workspace=workspace)
        self.assertEqual(1, overridden["phases"][0]["requests"])
        self.assertIsNone(overridden["phases"][1]["requests"])
        capture_spec = importlib.util.spec_from_file_location("capture_mixed", HERE.parents[1] / "ship_usage_capture.py")
        capture = importlib.util.module_from_spec(capture_spec)
        capture_spec.loader.exec_module(capture)
        with patch.dict(os.environ, {"SHIP_ANALYZE_TRANSCRIPTS": str(self.project)}):
            capture.capture_locked(self.run)
        agent_log.unlink()
        (self.project / "claude-1.jsonl").unlink()
        for path in self.catalog.glob("*.jsonl"):
            path.unlink()
        restored = telemetry.analyze(self.run, self.project, workspace=workspace)
        self.assertEqual([["claude-model"], ["model-a"]], [phase["models"] for phase in restored["phases"]])
        self.assertEqual(25, restored["usage"]["input_tokens"])
        self.assertEqual(2, restored["ocx"]["orchestrator"]["requests"])

    def test_codex_saved_mixed_models_keep_partial_counters_after_rotation(self):
        workspace = (self.root / "workspace").resolve()
        new_run = workspace / "plans/.fix-runs/run-1"
        new_run.parent.mkdir(parents=True)
        self.run.rename(new_run)
        self.run = new_run
        meta = json.loads((self.run / "run.json").read_text())
        meta.update(session_id="root-1", usage_schema_version=1)
        self.save(self.run / "run.json", meta)
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="child-1", session_id="root-1")
        self.rollout("root-1", cwd=str(workspace))
        second = self.usage(input_tokens=30, cached=5, output=4)
        del second["cache_write_input_tokens"]
        self.rollout("child-1", agent_path="/root/author", parent="root-1",
                     turn_contexts=[("2026-10-12T00:00:00Z", "model-a"), ("2026-10-12T00:00:20Z", "model-b")],
                     events=[("2026-10-12T00:00:10Z", self.usage(), {"total_tokens": 23}),
                             ("2026-10-12T00:00:30Z", second, {"total_tokens": 57})])
        live = telemetry.analyze(self.run, self.project, workspace=workspace)["phases"][0]
        self.assertEqual(["model-a", "model-b"], [part["model"] for part in live["model_breakdown"]])
        self.assertEqual(1, live["known_subtotals"]["cache_creation_input_tokens"]["known_requests"])
        capture_spec = importlib.util.spec_from_file_location("capture_codex", HERE.parents[1] / "ship_usage_capture.py")
        capture = importlib.util.module_from_spec(capture_spec)
        capture_spec.loader.exec_module(capture)
        capture.capture_locked(self.run)
        for path in self.catalog.glob("*.jsonl"):
            path.unlink()
        phase = telemetry.analyze(self.run, self.project, workspace=workspace)["phases"][0]
        self.assertEqual(["model-a", "model-b"], phase["models"])
        self.assertEqual(2, phase["requests"])
        self.assertEqual(40, phase["usage"]["input_tokens"])
        self.assertIsNone(phase["usage"]["cache_creation_input_tokens"])
        self.assertFalse(phase["usage_complete"])
        self.assertEqual({"tokens": 0, "known_requests": 1, "observed_requests": 2},
                         phase["known_subtotals"]["cache_creation_input_tokens"])
        self.assertEqual(["model-a", "model-b"], [part["model"] for part in phase["model_breakdown"]])

    def test_codex_paginated_baseline_zero(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE), history_mode="paginated")
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     history_mode="paginated",
                     events=[("2026-10-12T00:00:20Z", self.usage(50, 10, 0, 5, 55), {"total_tokens": 55}),
                             ("2026-10-12T00:00:40Z", self.usage(80, 20, 0, 5, 85), {"total_tokens": 140})])
        phase = self.analyze()["phases"][0]
        self.assertTrue(phase["usage_complete"])
        self.assertEqual(100, phase["usage"]["input_tokens"])
        self.assertEqual(10, phase["usage"]["output_tokens"])
        self.assertEqual(30, phase["usage"]["cache_read_input_tokens"])
        self.assertEqual(2, phase["requests"])
        self.assertEqual(0, phase["ocx"]["baseline"])

    def test_codex_legacy_fork_excludes_replay(self):
        self.phase("i", "implement", "2026-10-12T00:00:05Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE), history_mode="legacy",
                     events=[("2026-10-11T23:59:00Z", self.usage(100, 0, 0, 10, 110), {"total_tokens": 110}),
                             ("2026-10-11T23:59:30Z", self.usage(200, 0, 0, 10, 210), {"total_tokens": 320})])
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     history_mode="legacy", forked_from_id="root-1", ts0="2026-10-12T00:00:00Z",
                     events=[("2026-10-12T00:00:00Z", self.usage(100, 0, 0, 10, 110), {"total_tokens": 110}),
                             ("2026-10-12T00:00:00Z", self.usage(200, 0, 0, 10, 210), {"total_tokens": 320}),
                             ("2026-10-12T00:00:20Z", self.usage(50, 10, 0, 5, 55), {"total_tokens": 375}),
                             ("2026-10-12T00:00:40Z", self.usage(80, 20, 0, 5, 85), {"total_tokens": 460})])
        phase = self.analyze()["phases"][0]
        self.assertTrue(phase["usage_complete"])
        self.assertEqual(100, phase["usage"]["input_tokens"])
        self.assertEqual(10, phase["usage"]["output_tokens"])
        self.assertEqual(30, phase["usage"]["cache_read_input_tokens"])
        self.assertEqual(2, phase["requests"])
        self.assertEqual(320, phase["ocx"]["baseline"])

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

    def test_codex_shared_thread_splits_by_window(self):
        self.phase("a", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:00:30Z", agent="/root/author")
        self.phase("b", "review", "2026-10-12T00:00:31Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:10Z", self.usage(50, 10, 0, 5, 55), {"total_tokens": 55}),
                             ("2026-10-12T00:00:40Z", self.usage(80, 20, 0, 5, 85), {"total_tokens": 140})])
        result = self.analyze()
        phases = {p["phase_id"]: p for p in result["phases"]}
        self.assertEqual(40, phases["a"]["usage"]["input_tokens"])
        self.assertEqual(60, phases["b"]["usage"]["input_tokens"])
        self.assertEqual(1, phases["a"]["requests"])
        self.assertEqual(1, phases["b"]["requests"])
        self.assertTrue(phases["a"]["usage_complete"])
        self.assertTrue(phases["b"]["usage_complete"])

    def test_codex_parallel_sessions_do_not_enter_run_coverage(self):
        self.phase("a", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author", session_id="root-1")
        self.rollout("root-1", cwd=str(WORKSPACE), events=[("2026-10-12T00:00:20Z", self.usage(), {"total_tokens": 23})])
        self.rollout("child-1", agent_path="/root/author", parent="root-1", events=[("2026-10-12T00:00:30Z", self.usage(), {"total_tokens": 23})])
        self.rollout("other", cwd="/other", events=[("2026-10-12T00:00:30Z", self.usage(), {"total_tokens": 23})])
        self.rollout("other-child", agent_path="/root/reviewer", parent="other", events=[("2026-10-12T00:00:40Z", self.usage(), {"total_tokens": 23})])
        coverage = self.analyze()["coverage"]
        self.assertEqual(1, coverage["in_phase"]["requests"])
        self.assertEqual(1, coverage["in_run_outside_phases"]["requests"])
        self.assertEqual(2, coverage["other_sessions"]["requests"])
        ids = [identifier for bucket in coverage.values() for identifier in bucket["request_ids"]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_codex_overlapping_windows_ambiguous(self):
        self.phase("a", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:00:30Z", agent="/root/author")
        self.phase("b", "review", "2026-10-12T00:00:20Z", "2026-10-12T00:00:50Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:25Z", self.usage(50, 10, 0, 5, 55), {"total_tokens": 55}),
                             ("2026-10-12T00:00:45Z", self.usage(80, 20, 0, 5, 85), {"total_tokens": 140})])
        result = self.analyze()
        phases = {p["phase_id"]: p for p in result["phases"]}
        self.assertEqual(1, result["coverage"]["ambiguous"]["requests"])
        self.assertEqual(0, phases["a"]["requests"])
        self.assertIsNone(phases["a"]["usage"]["input_tokens"])
        self.assertEqual(1, phases["b"]["requests"])
        self.assertEqual(60, phases["b"]["usage"]["input_tokens"])

    def test_codex_inherited_models_ignored(self):
        self.phase("i", "implement", "2026-10-12T00:00:30Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     ts0="2026-10-12T00:00:00Z",
                     turn_contexts=[("2026-10-12T00:00:00Z", "inherited-a"),
                                    ("2026-10-12T00:00:01Z", "inherited-b"),
                                    ("2026-10-12T00:00:05Z", "real-model")],
                     events=[("2026-10-12T00:00:40Z", self.usage(50, 10, 0, 5, 55), {"total_tokens": 55})])
        phase = self.analyze()["phases"][0]
        self.assertEqual(["real-model"], phase["models"])
        self.assertTrue(phase["usage_complete"])
        self.assertFalse(any("Multiple models" in reason for reason in phase["usage_reasons"]))

    def test_codex_mixed_phase_has_verified_model_breakdown(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", agent_path="/root/author", parent="root-1",
                     turn_contexts=[("2026-10-12T00:00:00Z", "model-a"), ("2026-10-12T00:00:35Z", "model-b")],
                     events=[("2026-10-12T00:00:30Z", self.usage(20, 5, 0, 3, 23), {"total_tokens": 23}),
                             ("2026-10-12T00:00:40Z", self.usage(30, 10, 0, 4, 34), {"total_tokens": 57})])
        phase = self.analyze()["phases"][0]
        self.assertEqual(["model-a", "model-b"], [part["model"] for part in phase["model_breakdown"]])
        self.assertEqual([15, 20], [part["usage"]["input_tokens"] for part in phase["model_breakdown"]])
        self.assertEqual([0, 0], [part["usage"]["cache_creation_input_tokens"] for part in phase["model_breakdown"]])

    def test_mixed_model_cost_uses_overrides_and_deduplicates_replayed_requests(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        rates = {
            "model-a": {"input_tokens": 1, "cache_read_input_tokens": 2,
                        "cache_creation_input_tokens": 3, "output_tokens": 4},
            "model-b": {"input_tokens": 5, "cache_read_input_tokens": 6,
                        "cache_creation_input_tokens": 7, "output_tokens": 8},
        }
        self.save(workspace / ".agents/model-pricing.json", rates)
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author")
        start_path = self.run / "telemetry/i-start.json"
        start = json.loads(start_path.read_text())
        start["slice_id"] = "part"
        self.save(start_path, start)
        end_path = self.run / "telemetry/i-end.json"
        end = json.loads(end_path.read_text())
        end.update(slice_id="part", start_sha256=hashlib.sha256(start_path.read_bytes()).hexdigest())
        self.save(end_path, end)
        self.rollout("root-1", cwd=str(workspace))
        first = self.usage(20, 5, 0, 3, 23)
        second = self.usage(30, 10, 0, 4, 34)
        self.rollout("child-1", agent_path="/root/author", parent="root-1",
                     turn_contexts=[("2026-10-12T00:00:00Z", "model-a"), ("2026-10-12T00:00:35Z", "model-b")],
                     events=[("2026-10-12T00:00:30Z", first, {"total_tokens": 23}),
                             ("2026-10-12T00:00:31Z", first, {"total_tokens": 23}),
                             ("2026-10-12T00:00:40Z", second, {"total_tokens": 57})])
        result = telemetry.analyze(self.run, self.project, workspace=workspace)
        phase = result["phases"][0]
        expected = [(15 * 1 + 5 * 2 + 3 * 4) / 1_000_000,
                    (20 * 5 + 10 * 6 + 4 * 8) / 1_000_000]
        self.assertEqual(2, phase["cost"]["priced_requests"])
        self.assertAlmostEqual(sum(expected), phase["cost"]["estimated_usd"])
        self.assertAlmostEqual(sum(expected), result["repositories"][0]["cost"]["estimated_usd"])
        self.assertAlmostEqual(sum(expected), result["slices"][0]["cost"]["estimated_usd"])
        for part, amount in zip(phase["model_breakdown"], expected):
            self.assertAlmostEqual(amount, part["cost"]["estimated_usd"])

    def test_codex_phase_without_events_is_null(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1", events=[])
        phase = self.analyze()["phases"][0]
        self.assertTrue(phase["correlation_complete"])
        self.assertFalse(phase["usage_complete"])
        self.assertTrue(all(value is None for value in phase["usage"].values()))
        self.assertTrue(any("absence" in reason for reason in phase["usage_reasons"]))

    def test_codex_unmatched_phase_warns_once(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.phase("x", "review", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/missing")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:30Z", self.usage(20, 5, 0, 3, 23), {"total_tokens": 23})])
        warnings = [w for w in self.analyze()["warnings"] if "Usage unavailable" in w]
        self.assertEqual(["Usage unavailable or ambiguous: x"], warnings)

    def test_codex_duplicate_agent_path_ambiguous(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:30Z", self.usage(), {"total_tokens": 23})])
        self.rollout("child-2", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:40Z", self.usage(), {"total_tokens": 23})])
        phase = self.analyze()["phases"][0]
        self.assertFalse(phase["correlation_complete"])
        self.assertTrue(all(value is None for value in phase["usage"].values()))
        self.assertTrue(any("Ambiguous" in reason for reason in phase["usage_reasons"]))

    def test_codex_plateau_not_double_counted(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:20Z", self.usage(20, 5, 0, 3, 23), {"total_tokens": 23}),
                             ("2026-10-12T00:00:30Z", self.usage(20, 5, 0, 3, 23), {"total_tokens": 23})])
        phase = self.analyze()["phases"][0]
        self.assertEqual(1, phase["requests"])
        self.assertTrue(phase["usage_complete"])
        self.assertEqual(15, phase["usage"]["input_tokens"])

    def test_codex_cumulative_mismatch_fails_usage(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:20Z", self.usage(20, 5, 0, 3, 23), {"total_tokens": 23}),
                             ("2026-10-12T00:00:40Z", self.usage(20, 5, 0, 3, 999), {"total_tokens": 46})])
        phase = self.analyze()["phases"][0]
        self.assertTrue(phase["correlation_complete"])
        self.assertFalse(phase["usage_complete"])
        self.assertTrue(any("Cumulative delta" in reason or "Per-request total" in reason
                            for reason in phase["usage_reasons"]))

    def test_codex_missing_usage_null_not_zero(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:30Z", {"input_tokens": 10}, {"total_tokens": 23})])
        phase = self.analyze()["phases"][0]
        self.assertTrue(phase["correlation_complete"])
        self.assertFalse(phase["usage_complete"])
        self.assertIsNone(phase["usage"]["input_tokens"])
        self.assertIsNone(phase["usage"]["output_tokens"])
        self.assertIsNone(phase["usage"]["cache_read_input_tokens"])
        self.assertIsNone(phase["usage"]["cache_creation_input_tokens"])

    def test_codex_input_cached_semantics(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:30Z",
                              self.usage(input_tokens=5, cached=20, write=3, output=2, total=7),
                              {"total_tokens": 7})])
        phase = self.analyze()["phases"][0]
        self.assertIsNone(phase["usage"]["input_tokens"])
        self.assertEqual(20, phase["usage"]["cache_read_input_tokens"])
        self.assertEqual(3, phase["usage"]["cache_creation_input_tokens"])
        self.assertTrue(any("exceeds" in reason for reason in phase["usage_reasons"]))
        valid, _, _, _, _ = telemetry.codex_usage_sums(
            [("valid", None, self.usage(input_tokens=5, cached=5))], ["model-a"])
        self.assertEqual(0, valid["input_tokens"])

    def test_codex_two_roots_phase_sessions_attributed(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="/root/author", session_id="root-1")
        self.phase("r", "review", "2026-10-12T00:02:00Z", "2026-10-12T00:03:00Z",
                   agent="/root/reviewer", session_id="root-2")
        self.rollout("root-1", cwd=str(WORKSPACE),
                     events=[("2026-10-12T00:00:05Z", self.usage(5, 0, 0, 1, 6), {"total_tokens": 6})])
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:30Z", self.usage(20, 5, 0, 3, 23), {"total_tokens": 23})])
        self.rollout("root-2", cwd=str(WORKSPACE),
                     events=[("2026-10-12T00:02:05Z", self.usage(5, 0, 0, 1, 6), {"total_tokens": 6})])
        self.rollout("child-2", session_id="root-2", agent_path="/root/reviewer", parent="root-2",
                     events=[("2026-10-12T00:02:30Z", self.usage(30, 10, 0, 4, 34), {"total_tokens": 34})])
        result = self.analyze()
        phases = {p["phase_id"]: p for p in result["phases"]}
        self.assertTrue(phases["i"]["correlation_complete"])
        self.assertTrue(phases["i"]["usage_complete"])
        self.assertTrue(phases["r"]["correlation_complete"])
        self.assertTrue(phases["r"]["usage_complete"])
        self.assertEqual(15, phases["i"]["usage"]["input_tokens"])
        self.assertEqual(20, phases["r"]["usage"]["input_tokens"])
        self.assertEqual(2, result["coverage"]["in_phase"]["requests"])
        self.assertIsInstance(result["ocx"]["orchestrator"], dict)
        self.assertEqual(2, result["ocx"]["orchestrator"]["requests"])
        self.assertFalse(any("No Codex orchestrator identified" in reason
                             for phase in result["phases"] for reason in phase.get("usage_reasons", [])))
        self.assertFalse(any("Usage unavailable or ambiguous" in warning for warning in result["warnings"]))

    def test_codex_unknown_phase_session_falls_back_to_all_roots(self):
        self.phase("p", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="/root/author", session_id="root-missing")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:30Z", self.usage(20, 5, 0, 3, 23), {"total_tokens": 23})])
        result = self.analyze()
        phase = result["phases"][0]
        self.assertTrue(phase["correlation_complete"], phase["usage_reasons"])
        self.assertTrue(phase["usage_complete"], phase["usage_reasons"])
        self.assertEqual(15, phase["usage"]["input_tokens"])
        self.assertTrue(any("matches no Codex root" in note for note in result["ocx"]["notes"]))

    def test_new_run_does_not_bind_missing_session_to_another_root(self):
        meta = json.loads((self.run / "run.json").read_text())
        meta["usage_schema_version"] = 1
        self.save(self.run / "run.json", meta)
        self.phase("p", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="/root/author", session_id="root-missing")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:30Z", self.usage(), {"total_tokens": 23})])
        phase = self.analyze()["phases"][0]
        self.assertFalse(phase["correlation_complete"])
        self.assertIsNone(phase["usage"]["input_tokens"])
        self.assertTrue(any("No Codex root matches" in reason for reason in phase["usage_reasons"]))

    def test_new_run_refuses_one_tool_call_for_two_phases(self):
        meta = json.loads((self.run / "run.json").read_text())
        meta["usage_schema_version"] = 1
        self.save(self.run / "run.json", meta)
        self.phase("first", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent=None, session_id="root-1")
        self.phase("second", "review", "2026-10-12T00:02:00Z", "2026-10-12T00:03:00Z",
                   agent=None, session_id="root-1")
        for identifier in ("first", "second"):
            end = self.run / f"telemetry/{identifier}-end.json"
            record = json.loads(end.read_text())
            record["tool_use_id"] = "call-1"
            end.write_text(json.dumps(record))
        self.rollout("root-1", cwd=str(WORKSPACE))
        root_log = self.catalog / "rollout-root-1.jsonl"
        with root_log.open("a") as handle:
            handle.write(json.dumps({"type": "response_item", "payload": {"type": "function_call",
                                    "name": "spawn_agent", "call_id": "call-1"}}) + "\n")
            handle.write(json.dumps({"type": "response_item", "payload": {"type": "function_call_output",
                                    "call_id": "call-1", "output": json.dumps({"task_name": "/root/author"})}}) + "\n")
        self.rollout("child-1", agent_path="/root/author", parent="root-1", events=[
            ("2026-10-12T00:00:30Z", self.usage(), {"total_tokens": 23}),
            ("2026-10-12T00:02:30Z", self.usage(), {"total_tokens": 46})])
        result = self.analyze()
        for phase in result["phases"]:
            self.assertFalse(phase["correlation_complete"])
            self.assertIn("Tool call is bound to multiple phases", phase["usage_reasons"])
        self.assertEqual(0, result["coverage"]["in_phase"]["requests"])

    def test_codex_empty_phase_session_falls_back_to_unique_agent_path(self):
        self.save(self.run / "run.json", {"run_id": "run-1", "workflow": "fix", "session_id": "",
                                          "started_at": "2026-10-12T00:00:00Z"})
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="/root/author", session_id="")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:30Z", self.usage(20, 5, 0, 3, 23), {"total_tokens": 23})])
        phase = self.analyze()["phases"][0]
        self.assertTrue(phase["correlation_complete"])
        self.assertTrue(phase["usage_complete"])
        self.assertEqual(15, phase["usage"]["input_tokens"])

    def test_codex_rotation_old_phases_recover_from_old_root(self):
        self.phase("old", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="/root/app_review")
        self.phase("new", "review", "2026-10-12T00:02:00Z", "2026-10-12T00:03:00Z",
                   agent="/root/app_review_fix", session_id="root-2")
        self.rollout("root-1", cwd=str(WORKSPACE), model="model-a",
                     events=[("2026-10-12T00:00:05Z", self.usage(5, 0, 0, 1, 6), {"total_tokens": 6})])
        self.rollout("child-old", session_id="root-1", agent_path="/root/app_review", parent="root-1",
                     events=[("2026-10-12T00:00:30Z", self.usage(20, 5, 0, 3, 23), {"total_tokens": 23})])
        self.rollout("root-2", cwd=str(WORKSPACE), model="model-b",
                     events=[("2026-10-12T00:02:05Z", self.usage(5, 0, 0, 1, 6), {"total_tokens": 6})])
        self.rollout("child-new", session_id="root-2", agent_path="/root/app_review_fix", parent="root-2",
                     events=[("2026-10-12T00:02:30Z", self.usage(40, 10, 0, 4, 44), {"total_tokens": 44})])
        result = self.analyze()
        phases = {p["phase_id"]: p for p in result["phases"]}
        self.assertTrue(phases["old"]["correlation_complete"], phases["old"]["usage_reasons"])
        self.assertTrue(phases["new"]["correlation_complete"], phases["new"]["usage_reasons"])
        self.assertEqual(15, phases["old"]["usage"]["input_tokens"])
        self.assertEqual(30, phases["new"]["usage"]["input_tokens"])
        orchestrator = result["ocx"]["orchestrator"]
        self.assertTrue(orchestrator["complete"], orchestrator["reasons"])
        self.assertEqual(["root-1", "root-2"], sorted(root["thread_id"] for root in orchestrator["roots"]))
        self.assertEqual(["model-a", "model-b"], orchestrator["models"])
        self.assertEqual(2, result["coverage"]["in_phase"]["requests"])
        self.assertIn("child-old#0", result["coverage"]["in_phase"]["request_ids"])
        self.assertNotIn("child-old#0", result["coverage"]["in_run_outside_phases"]["request_ids"])

    def test_codex_missing_session_agent_in_two_roots_is_ambiguous(self):
        self.phase("p", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:10Z", self.usage(), {"total_tokens": 23})])
        self.rollout("root-2", cwd=str(WORKSPACE))
        self.rollout("child-2", session_id="root-2", agent_path="/root/author", parent="root-2",
                     events=[("2026-10-12T00:00:20Z", self.usage(), {"total_tokens": 23})])
        phase = self.analyze()["phases"][0]
        self.assertFalse(phase["correlation_complete"])
        self.assertTrue(all(value is None for value in phase["usage"].values()))
        self.assertTrue(any("Ambiguous" in reason for reason in phase["usage_reasons"]))

    def test_codex_multi_model_orchestrator_stays_complete(self):
        self.phase("p", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z", agent="/root/author")
        self.rollout("root-1", cwd=str(WORKSPACE),
                     turn_contexts=[("2026-10-12T00:00:00Z", "model-a"), ("2026-10-12T00:00:15Z", "model-b")],
                     events=[("2026-10-12T00:00:10Z", self.usage(10, 0, 0, 1, 11), {"total_tokens": 11}),
                             ("2026-10-12T00:00:20Z", self.usage(20, 0, 0, 2, 22), {"total_tokens": 33})])
        self.rollout("child-1", session_id="root-1", agent_path="/root/author", parent="root-1",
                     events=[("2026-10-12T00:00:30Z", self.usage(5, 0, 0, 1, 6), {"total_tokens": 6})])
        orchestrator = self.analyze()["ocx"]["orchestrator"]
        self.assertTrue(orchestrator["complete"], orchestrator["reasons"])
        self.assertEqual(["model-a", "model-b"], orchestrator["models"])


if __name__ == "__main__":
    unittest.main()
