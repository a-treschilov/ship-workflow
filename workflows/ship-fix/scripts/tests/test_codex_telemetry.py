"""Synthetic transcript/run accounting fixtures, no real agent calls."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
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

    def test_wait_timeout_counts_next_real_request_once(self):
        at = telemetry.at
        def wait(identifier, timed_out):
            return [
                {"timestamp": "2026-10-12T00:00:10Z", "type": "response_item",
                 "payload": {"type": "function_call", "name": "wait_agent", "call_id": identifier}},
                {"timestamp": "2026-10-12T00:00:11Z", "type": "response_item",
                 "payload": {"type": "function_call_output", "call_id": identifier,
                             "output": json.dumps({"timed_out": timed_out})}},
            ]
        token = {"timestamp": "2026-10-12T00:00:12Z", "type": "event_msg",
                 "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 23}}}}
        items = [*wait("one", True), *wait("two", True), token, token,
                 *wait("three", False), {**token, "timestamp": "2026-10-12T00:00:20Z"}]
        path = self.catalog / "wait.jsonl"
        path.write_text("\n".join(json.dumps(item) for item in items) + "\n")
        stream = {"real": [(0, None, None, None), (2, None, None, None)], "reasons": []}
        result = telemetry._codex.requests_after_wait_timeout(
            {"path": path, "thread_id": "root"}, stream,
            at("2026-10-12T00:00:00Z"), at("2026-10-12T00:01:00Z"), {},
            records=telemetry.records, at=at, in_session_window=telemetry.in_session_window)
        self.assertEqual(1, result)
        changed_index = [(at("2026-10-12T00:00:12Z"), None, {"total_tokens": 46})]
        self.assertIsNone(telemetry._codex.requests_after_wait_timeout(
            {"path": path, "thread_id": "root", "token_events": changed_index}, stream,
            at("2026-10-12T00:00:00Z"), at("2026-10-12T00:01:00Z"), {},
            records=telemetry.records, at=at, in_session_window=telemetry.in_session_window))
        missing_time = list(items)
        missing_time[1] = {**missing_time[1], "timestamp": None}
        path.write_text("\n".join(json.dumps(item) for item in missing_time) + "\n")
        self.assertIsNone(telemetry._codex.requests_after_wait_timeout(
            {"path": path, "thread_id": "root"}, stream,
            at("2026-10-12T00:00:00Z"), at("2026-10-12T00:01:00Z"), {},
            records=telemetry.records, at=at, in_session_window=telemetry.in_session_window))
        path.unlink()
        self.assertIsNone(telemetry._codex.requests_after_wait_timeout(
            {"path": path, "thread_id": "root"}, stream,
            at("2026-10-12T00:00:00Z"), at("2026-10-12T00:01:00Z"), {},
            records=telemetry.records, at=at, in_session_window=telemetry.in_session_window))

    def test_wait_timeout_is_reported_for_the_correlated_root(self):
        self.phase("i", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="child-1", session_id="root-1")
        self.rollout("root-1", cwd=str(WORKSPACE))
        self.rollout("child-1", agent_path="/root/author", parent="root-1")
        path = self.catalog / "rollout-root-1.jsonl"
        items = [
            {"timestamp": "2026-10-12T00:00:10Z", "type": "response_item",
             "payload": {"type": "function_call", "name": "wait_agent", "call_id": "wait-1"}},
            {"timestamp": "2026-10-12T00:00:11Z", "type": "response_item",
             "payload": {"type": "function_call_output", "call_id": "wait-1",
                         "output": json.dumps({"timed_out": True})}},
            {"timestamp": "2026-10-12T00:00:12Z", "type": "event_msg",
             "payload": {"type": "token_count", "info": {"last_token_usage": self.usage(),
                         "total_token_usage": {"total_tokens": 23}}}},
        ]
        with path.open("a") as handle:
            for item in items:
                handle.write(json.dumps(item) + "\n")
        result = self.analyze()
        self.assertEqual(1, result["ocx"]["requests_after_wait_timeout"]["requests"])
        self.assertEqual(1, result["orchestration_efficiency"]["closed_agent_phases"])

    def test_codex_session_override_limits_metrics_to_selected_root(self):
        self.phase("a", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="child-1", session_id="root-1")
        self.phase("b", "review", "2026-10-12T00:01:01Z", "2026-10-12T00:02:00Z",
                   agent="child-2", session_id="root-2")
        self.rollout("root-1", cwd=str(WORKSPACE), events=[
            ("2026-10-12T00:00:20Z", self.usage(), {"total_tokens": 23})])
        self.rollout("root-2", cwd=str(WORKSPACE), events=[
            ("2026-10-12T00:01:20Z", self.usage(), {"total_tokens": 23})])
        self.rollout("child-1", agent_path="/root/one", parent="root-1")
        self.rollout("child-2", agent_path="/root/two", parent="root-2")
        result = telemetry.analyze(self.run, self.project, session_override="root-2", workspace=WORKSPACE)
        orchestrator = result["ocx"]["orchestrator"]
        self.assertEqual(["root-2"], [root["thread_id"] for root in orchestrator["roots"]])
        self.assertEqual(1, orchestrator["requests"])
        self.assertEqual(1, result["orchestration_efficiency"]["closed_agent_phases"])
        phases = {phase["phase_id"]: phase for phase in result["phases"]}
        self.assertFalse(phases["a"]["correlation_complete"])
        self.assertEqual(["Phase belongs to a different session"], phases["a"]["usage_reasons"])

        missing = telemetry.analyze(self.run, self.project, session_override="missing", workspace=WORKSPACE)
        self.assertIsNone(missing["ocx"].get("orchestrator"))
        self.assertIsNone(missing["ocx"]["requests_after_wait_timeout"]["requests"])
        self.assertIn("root transcript", missing["ocx"]["requests_after_wait_timeout"]["reason"])

    def test_codex_session_override_through_analyzer_cli(self):
        workspace = (self.root / "workspace").resolve()
        run = workspace / "plans/.fix-runs/run-1"
        run.parent.mkdir(parents=True)
        self.run.rename(run)
        self.run = run
        self.phase("a", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="child-1", session_id="root-1")
        self.phase("b", "review", "2026-10-12T00:01:01Z", "2026-10-12T00:02:00Z",
                   agent="child-2", session_id="selected-alias")
        self.rollout("root-1", cwd=str(workspace), events=[
            ("2026-10-12T00:00:20Z", self.usage(), {"total_tokens": 23})])
        self.rollout("root-2", cwd=str(workspace), session_id="selected-alias", events=[
            ("2026-10-12T00:01:20Z", self.usage(), {"total_tokens": 23})])
        self.rollout("child-1", agent_path="/root/one", parent="root-1")
        self.rollout("child-2", agent_path="/root/two", parent="root-2")
        command = [sys.executable, "-I", "-B", str(SKILLS / "ship-analyze/analyze.py"),
                   "--workspace", str(workspace), "--workflow", "fix", "--run", "run-1", "--session"]
        env = {**os.environ, "SHIP_ANALYZE_TRANSCRIPTS": str(self.project)}
        result = subprocess.run([*command, "root-2"], capture_output=True, text=True, env=env)
        self.assertEqual(0, result.returncode, result.stderr)
        data = json.loads(result.stdout)["telemetry"]
        self.assertEqual(["root-2"], [root["thread_id"] for root in data["ocx"]["orchestrator"]["roots"]])
        self.assertEqual(1, data["orchestration_efficiency"]["closed_agent_phases"])

        alias = subprocess.run([*command, "selected-"], capture_output=True, text=True, env=env)
        self.assertEqual(0, alias.returncode, alias.stderr)
        self.assertEqual(["root-2"], [root["thread_id"] for root in
                         json.loads(alias.stdout)["telemetry"]["ocx"]["orchestrator"]["roots"]])
        ambiguous = subprocess.run([*command, "root-"], capture_output=True, text=True, env=env)
        self.assertNotEqual(0, ambiguous.returncode)
        self.assertIn("ambiguous session", ambiguous.stderr)
        self.phase("c", "review", "2026-10-12T00:02:01Z", "2026-10-12T00:03:00Z",
                   agent="claude-agent", session_id="claude-1")
        (self.project / "claude-1.jsonl").write_text(json.dumps({
            "type": "assistant", "timestamp": "2026-10-12T00:02:20Z",
            "message": {"id": "request-1", "model": "model-a", "usage": {
                "input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": 4,
                "cache_creation_input_tokens": 0}}}) + "\n")
        claude = subprocess.run([*command, "claude-1"], capture_output=True, text=True, env=env)
        self.assertEqual(0, claude.returncode, claude.stderr)
        data = json.loads(claude.stdout)["telemetry"]
        self.assertEqual(1, data["ocx"]["orchestrator"]["requests"])
        self.assertEqual(1, data["orchestration_efficiency"]["closed_agent_phases"])

    def test_codex_session_override_refuses_ambiguous_root_alias(self):
        self.phase("a", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="child-1", session_id="shared-session")
        for root in ("root-1", "root-2"):
            self.rollout(root, cwd=str(WORKSPACE), session_id="shared-session", events=[
                ("2026-10-12T00:00:20Z", self.usage(), {"total_tokens": 23})])
        result = telemetry.analyze(self.run, self.project, session_override="shared-session", workspace=WORKSPACE)
        self.assertIsNone(result["ocx"]["orchestrator"])
        self.assertIsNone(result["ocx"]["requests_after_wait_timeout"]["requests"])
        self.assertIsNone(result["orchestration_efficiency"]["closed_agent_phases"])
        self.assertTrue(any("Ambiguous Codex root match" in note for note in result["ocx"]["notes"]))

    def test_codex_session_override_handles_malformed_session_metadata(self):
        self.phase("a", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:01:00Z",
                   agent="child-1", session_id="root-1")
        self.rollout("root-1", cwd=str(WORKSPACE), session_id=["malformed"], events=[
            ("2026-10-12T00:00:20Z", self.usage(), {"total_tokens": 23})])
        result = telemetry.analyze(self.run, self.project, session_override="root-1", workspace=WORKSPACE)
        self.assertEqual(1, result["ocx"]["orchestrator"]["requests"])
        self.assertEqual(1, result["orchestration_efficiency"]["closed_agent_phases"])

    def test_orchestrator_cost_per_phase_uses_only_valid_closed_boundaries(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        self.save(workspace / ".agents/model-pricing.json", {
            "model-a": {"input_tokens": 1, "cache_read_input_tokens": 2,
                        "cache_creation_input_tokens": 3, "output_tokens": 4}})
        self.phase("one", "implement", "2026-10-12T00:00:00Z", "2026-10-12T00:00:30Z",
                   agent="child-1", session_id="root-1")
        self.phase("two", "review", "2026-10-12T00:00:31Z", "2026-10-12T00:01:00Z",
                   agent="child-2", session_id="root-1")
        end_path = self.run / "telemetry/two-end.json"
        end = json.loads(end_path.read_text())
        end["start_sha256"] = "0" * 64
        self.save(end_path, end)
        self.rollout("root-1", cwd=str(workspace), events=[
            ("2026-10-12T00:00:20Z", self.usage(), {"total_tokens": 23})])
        self.rollout("child-1", agent_path="/root/author", parent="root-1")
        result = telemetry.analyze(self.run, self.project, workspace=workspace)
        efficiency = result["orchestration_efficiency"]
        self.assertEqual(1, efficiency["closed_agent_phases"])
        self.assertAlmostEqual((15 + 5 * 2 + 3 * 4) / 1_000_000,
                               efficiency["orchestrator_usd_per_closed_agent_phase"])

        (workspace / ".agents/model-pricing.json").unlink()
        result = telemetry.analyze(self.run, self.project, workspace=workspace)
        self.assertIsNone(result["orchestration_efficiency"]["orchestrator_usd_per_closed_agent_phase"])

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
