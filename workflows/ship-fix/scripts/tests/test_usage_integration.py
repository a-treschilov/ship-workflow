"""Installed CLI and Explorer recover saved usage after host logs disappear."""

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from http.server import ThreadingHTTPServer
from urllib.parse import urlencode
from urllib.request import urlopen


PACKAGE = Path(__file__).resolve().parents[4]
VIEW = PACKAGE / "workflows/ship-fix/scripts/ship_view.py"
spec = importlib.util.spec_from_file_location("usage_integration_view", VIEW)
view = importlib.util.module_from_spec(spec)
spec.loader.exec_module(view)


class UsageIntegrationTests(unittest.TestCase):
    def test_codex_interrupt_saves_orchestrator_between_phases(self):
        with tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"]) as directory:
            root = Path(directory).resolve()
            project = root / "project"
            project.mkdir()
            package = project / ".agents/workflows/ship-fix"
            shutil.copytree(PACKAGE / "workflows/ship-fix", package, ignore=shutil.ignore_patterns("tests", "__pycache__"))
            shutil.copytree(PACKAGE / "skills/ship-analyze", project / ".agents/skills/ship-analyze")
            logs = root / "logs"
            logs.mkdir()
            env = dict(os.environ, SHIP_ANALYZE_TRANSCRIPTS=str(logs), SHIP_ANALYZE_CODEX_TRANSCRIPTS=str(logs),
                       CODEX_SESSION_ID="session-1", CODEX_THREAD_ID="", SHIP_ROOT=str(project))
            helper = package / "scripts/ship_state.py"
            run = project / "plans/.fix-runs/run-1"
            for arguments in (("init-run", "--run-dir", run, "--workflow", "fix", "--repo", "api",
                               "--description", "Fixture", "--session-id", "session-1"),
                              ("usage-session", "--run-dir", run, "--event", "enter", "--host", "codex")):
                result = subprocess.run(["python3", "-I", "-B", str(helper), *map(str, arguments)], cwd=project,
                                        env=env, capture_output=True, text=True)
                self.assertEqual(0, result.returncode, result.stderr)
            moment = datetime.now(timezone.utc).isoformat()
            usage = {"input_tokens": 14, "cached_input_tokens": 4, "cache_write_input_tokens": 2,
                     "output_tokens": 5, "total_tokens": 19}
            entries = [{"type": "session_meta", "payload": {"id": "session-1", "session_id": "session-1",
                        "thread_source": "user", "cwd": str(project)}},
                       {"type": "turn_context", "timestamp": moment, "payload": {"model": "gpt-6.2-sol"}},
                       {"type": "event_msg", "timestamp": moment, "payload": {"type": "token_count",
                        "info": {"last_token_usage": usage, "total_token_usage": {"total_tokens": 19}}}}]
            (logs / "rollout-session-1.jsonl").write_text("\n".join(json.dumps(item) for item in entries) + "\n")
            payload = {"hook_event_name": "Interrupt", "cwd": str(project), "session_id": "session-1"}
            result = subprocess.run(["python3", "-I", "-B", str(package / "hooks/codex_usage.py")], cwd=project,
                                    env=env, input=json.dumps(payload), capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            shutil.rmtree(logs)
            analyzer = project / ".agents/skills/ship-analyze/analyze.py"
            result = subprocess.run(["python3", "-I", "-B", str(analyzer), "--workspace", str(project),
                                     "--workflow", "fix", "--run", "run-1"], cwd=project, env=env,
                                    capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            telemetry = json.loads(result.stdout)["telemetry"]
            self.assertEqual((1, ["gpt-6.2-sol"], 5), (telemetry["ocx"]["orchestrator"]["requests"],
                             telemetry["ocx"]["orchestrator"]["models"], telemetry["ocx"]["orchestrator"]["output_tokens"]))
            cost = telemetry["ocx"]["orchestrator"]["cost"]
            self.assertAlmostEqual((8 * 2 + 4 * .1 + 2 * 2.5 + 5 * 10) / 1_000_000, cost["known_usd"])
            self.assertEqual("bounded-observation", telemetry["window"]["kind"])
            (project / ".agents/skills/ship-analyze/pricing.py").unlink()
            without_cost = subprocess.run(["python3", "-I", "-B", str(analyzer), "--workspace", str(project),
                                           "--workflow", "fix", "--run", "run-1", "--no-cost"],
                                          cwd=project, env=env, capture_output=True, text=True)
            self.assertEqual(0, without_cost.returncode, without_cost.stderr)
            result = json.loads(without_cost.stdout)["telemetry"]
            self.assertIsNone(result["cost"])
            self.assertNotIn("cost", result["ocx"]["orchestrator"])

    def test_installed_lifecycle_survives_log_removal_for_both_hosts(self):
        for host in ("claude", "codex"):
            with self.subTest(host=host), tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"]) as directory:
                root = Path(directory).resolve()
                project = root / "project"
                project.mkdir()
                scripts = project / ".agents/workflows/ship-fix"
                shutil.copytree(PACKAGE / "workflows/ship-fix", scripts, ignore=shutil.ignore_patterns("tests", "__pycache__"))
                shutil.copytree(PACKAGE / "skills/ship-analyze", project / ".agents/skills/ship-analyze")
                prices = {"input_tokens": 1, "cache_read_input_tokens": 2,
                          "cache_creation_input_tokens": 3, "output_tokens": 4}
                (project / ".agents/model-pricing.json").write_text(json.dumps({"agent-model": prices}))
                logs = root / "logs"
                logs.mkdir()
                env = dict(os.environ, SHIP_ANALYZE_TRANSCRIPTS=str(logs), SHIP_ANALYZE_CODEX_TRANSCRIPTS=str(logs),
                           CODEX_SESSION_ID="session-1", CODEX_THREAD_ID="", SHIP_ROOT=str(project))
                helper = scripts / "scripts/ship_state.py"
                def cli(*arguments):
                    result = subprocess.run(["python3", "-I", "-B", str(helper), *map(str, arguments)],
                                            cwd=project, env=env, capture_output=True, text=True)
                    self.assertEqual(0, result.returncode, result.stderr)
                    return result
                run = project / "plans/.fix-runs/run-1"
                cli("init-run", "--run-dir", run, "--workflow", "fix", "--repo", "api",
                    "--description", "Fixture", "--session-id", "session-1")
                check = {"kind": "static", "verification": "fixture"}
                contract = {"schema_version": 2, "workflow": "fix", "run_id": "run-1", "repos": ["api"],
                    "repo_paths": {"api": str(project)}, "author_rotation": "capsule",
                    "criteria": [{"id": "fix.ac-1", "kind": "empirical", "mandatory": True, "repos": ["api"],
                                  "requirement": "fixture", "source": "brief", "verification": "fixture",
                                  "environment": "fixture", "data_scope": "fixture"}],
                    "required_gates": {"api": [{**check, "id": "gate.fixture"}]},
                    "pre_review_checks": {"api": [{**check, "id": "early.fixture"}]},
                    "preflight_checks": {"api": [{**check, "id": "env.fixture"}]},
                    "required_passes": {"api": ["logic"]}, "prerequisites": [], "cross_repo_contracts": [],
                    "acceptance": {"original_scenario": "fixture", "expected_behavior": "fixture",
                                   "non_goals": "fixture", "mode": "improvement", "criterion_ids": ["fix.ac-1"]}}
                contract_path = run / "contract.json"
                contract_path.write_text(json.dumps(contract))
                cli("validate-run", "--contract", contract_path, "--attempt-id", "setup")
                start = datetime.now(timezone.utc)
                middle = start
                end = start + timedelta(seconds=1)
                timestamp = lambda moment: moment.isoformat()
                start_file, end_file = run / "telemetry/agent-start.json", run / "telemetry/agent-end.json"
                cli("phase", "--contract", contract_path, "--repo", "api", "--phase-id", "agent",
                    "--phase", "review", "--event", "phase-start", "--at", timestamp(start), "--out", start_file)
                if host == "claude":
                    def message(identifier, model, output):
                        return {"type": "assistant", "timestamp": timestamp(middle), "message": {
                            "id": identifier, "model": model, "usage": {"input_tokens": 10,
                            "output_tokens": output, "cache_read_input_tokens": 4, "cache_creation_input_tokens": 2}}}
                    agent_log = logs / "session-1/subagents/agent-author.jsonl"
                    agent_log.parent.mkdir(parents=True)
                    agent_log.write_text(json.dumps(message("agent-request", "agent-model", 3)) + "\n")
                    (logs / "session-1.jsonl").write_text(json.dumps(message("root-request", "root-model", 5)) + "\n")
                    agent_id = "author"
                else:
                    def rollout(name, parent, agent_path, model, output):
                        rows = [{"type": "session_meta", "payload": {"id": name, "session_id": "session-1",
                            "parent_thread_id": parent, "agent_path": agent_path, "cwd": str(project),
                            "thread_source": "subagent" if parent else "user"}},
                            {"type": "turn_context", "timestamp": timestamp(start), "payload": {"model": model}},
                            {"type": "event_msg", "timestamp": timestamp(middle), "payload": {"type": "token_count",
                                "info": {"last_token_usage": {"input_tokens": 14, "cached_input_tokens": 4,
                                    "cache_write_input_tokens": 2, "output_tokens": output, "total_tokens": 14 + output},
                                    "total_token_usage": {"total_tokens": 14 + output}, "model_context_window": 100}}}]
                        (logs / f"rollout-{name}.jsonl").write_text("\n".join(json.dumps(row) for row in rows) + "\n")
                    rollout("session-1", None, None, "root-model", 5)
                    rollout("child-1", "session-1", "/root/author", "agent-model", 3)
                    agent_id = "child-1"
                marker = "SHIP_USAGE=" + json.dumps({"run_dir": str(run), "phase_id": "agent"})
                payload = {"hook_event_name": "PostToolUse", "cwd": str(project), "session_id": "session-1",
                           "tool_name": "Agent" if host == "claude" else "spawn_agent", "tool_use_id": "call-1",
                           "tool_input": {"prompt" if host == "claude" else "message": marker},
                           "tool_response": {"agentId" if host == "claude" else "agent_id": agent_id}}
                hook = scripts / "hooks" / (host + "_usage.py")
                result = subprocess.run(["python3", "-I", "-B", str(hook)], cwd=project, env=env,
                                        input=json.dumps(payload), capture_output=True, text=True)
                self.assertEqual(0, result.returncode, result.stderr)
                interim = json.loads((run / "usage.json").read_text())
                self.assertTrue(any(item.get("kind") == "phase_measurement" and item.get("phase_id") == "agent"
                                    and item.get("requests") == 1 and item.get("usage_complete") is False
                                    for item in interim["observations"].values()))
                parked = root / "parked-logs"
                logs.rename(parked)
                analyzer = project / ".agents/skills/ship-analyze/analyze.py"
                open_report = subprocess.run(["python3", "-I", "-B", str(analyzer), "--workspace", str(project),
                                              "--workflow", "fix", "--run", "run-1"], env=env,
                                             capture_output=True, text=True)
                self.assertEqual(0, open_report.returncode, open_report.stderr)
                open_phase = next(p for p in json.loads(open_report.stdout)["phases"] if p["phase_id"] == "agent")
                self.assertEqual((1, ["agent-model"], 3, False),
                                 (open_phase["requests"], open_phase["models"],
                                  open_phase["usage"]["output_tokens"], open_phase["usage_complete"]))
                parked.rename(logs)
                stopped = {"hook_event_name": "SubagentStop", "cwd": str(project), "session_id": "session-1",
                           "agent_id": agent_id, "turn_id": "turn-1" if host == "codex" else None}
                result = subprocess.run(["python3", "-I", "-B", str(hook)], cwd=project, env=env,
                                        input=json.dumps(stopped), capture_output=True, text=True)
                self.assertEqual(0, result.returncode, result.stderr)
                interim = json.loads((run / "usage.json").read_text())
                self.assertTrue(any(item.get("kind") == "agent_result" and item.get("agent_id") == agent_id
                                    for item in interim["observations"].values()))
                cli("phase", "--contract", contract_path, "--repo", "api", "--phase-id", "agent",
                    "--phase", "review", "--event", "phase-end", "--status", "blocked", "--end-reason", "unknown",
                    "--agent-id", agent_id, "--at", timestamp(end), "--out", end_file)
                self.assertTrue((run / "usage.json").is_file())
                artifact = json.loads((run / "usage.json").read_text())
                saved = next(item for item in artifact["observations"].values()
                             if item.get("kind") == "phase_measurement" and item.get("phase_id") == "agent"
                             and item.get("end_at") == timestamp(end))
                live_result = subprocess.run(["python3", "-I", "-B", str(analyzer), "--workspace", str(project),
                                              "--workflow", "fix", "--run", "run-1"], env=env,
                                             capture_output=True, text=True)
                self.assertEqual(0, live_result.returncode, live_result.stderr)
                live_phase = next(p for p in json.loads(live_result.stdout)["phases"] if p["phase_id"] == "agent")
                expected_cost = ((10 if host == "claude" else 8) + 4 * 2 + 2 * 3 + 3 * 4) / 1_000_000
                self.assertEqual(1, live_phase["cost"]["priced_requests"])
                self.assertAlmostEqual(expected_cost, live_phase["cost"]["estimated_usd"])
                shutil.rmtree(logs)
                before = {p.relative_to(run): (p.read_bytes(), p.stat().st_mtime_ns) for p in run.rglob("*") if p.is_file()}
                result = subprocess.run(["python3", "-I", "-B", str(analyzer), "--workspace", str(project),
                                         "--workflow", "fix", "--run", "run-1"], env=env, capture_output=True, text=True)
                self.assertEqual(0, result.returncode, result.stderr)
                report = json.loads(result.stdout)
                phase = next(p for p in report["phases"] if p["phase_id"] == "agent")
                self.assertEqual(live_phase["cost"], phase["cost"])
                self.assertEqual(("blocked", ["agent-model"], 1, 10, 3),
                                 (phase["status"], phase["models"], phase["requests"],
                                  phase["usage"]["input_tokens"], phase["usage"]["output_tokens"]))
                self.assertEqual((4, 2), (phase["usage"]["cache_read_input_tokens"],
                                          phase["usage"]["cache_creation_input_tokens"]))
                self.assertTrue(phase["usage_complete"])
                self.assertIn("saved:", phase["usage_source"])
                self.assertEqual(timestamp(start), phase["start_at"])
                self.assertEqual(timestamp(end), phase["end_at"])
                orchestrator = report["telemetry"]["ocx"]["orchestrator"]
                self.assertEqual((1, ["root-model"], 10, 4, 2, 5, True),
                                 (orchestrator["requests"], orchestrator["models"], orchestrator["fresh_input_tokens"],
                                  orchestrator["cache_read_input_tokens"], orchestrator["cache_creation_input_tokens"],
                                  orchestrator["output_tokens"], orchestrator["complete"]))
                if host == "codex":
                    self.assertEqual((14, 100), (orchestrator["roots"][0]["context"]["input_tokens"],
                                                 orchestrator["roots"][0]["context"]["window_tokens"]))
                self.assertEqual(timestamp(end), report["telemetry"]["window"]["end"])
                self.assertEqual(json.loads((run / "run.json").read_text())["started_at"],
                                 report["telemetry"]["window"]["start"])
                self.assertEqual(saved["usage"], phase["usage"])
                self.assertEqual(saved["requests"], phase["requests"])
                self.assertEqual(saved["models"], phase["models"])
                self.assertEqual(saved["usage_complete"], phase["usage_complete"])
                compact = subprocess.run(["python3", "-I", "-B", str(analyzer), "--workspace", str(project),
                                          "--workflow", "fix", "--run", "run-1", "--format", "compact"],
                                         env=env, capture_output=True, text=True)
                self.assertEqual(0, compact.returncode, compact.stderr)
                self.assertIn("agent-model", compact.stdout)
                self.assertIn("saved:", compact.stdout)
                explorer = view.Viewer(project)
                server = ThreadingHTTPServer(("127.0.0.1", 0), view.handler(explorer))
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                with patch.dict(os.environ, env):
                    try:
                        base = f"http://127.0.0.1:{server.server_port}"
                        params = {"workflow": "fix", "id": "run-1"}
                        snapshot = json.load(urlopen(base + "/api/run?" + urlencode(params)))
                        params["signature"] = snapshot["signature"]
                        for _ in range(200):
                            data = json.load(urlopen(base + "/api/analysis?" + urlencode(params)))
                            if not data.get("running"):
                                break
                            time.sleep(0.05)
                        self.assertFalse(data.get("running"))
                        self.assertIsNone(data["error"])
                        self.assertEqual(phase, next(p for p in data["data"]["phases"] if p["phase_id"] == "agent"))
                    finally:
                        server.shutdown()
                        server.server_close()
                        thread.join()
                self.assertEqual(before, {p.relative_to(run): (p.read_bytes(), p.stat().st_mtime_ns)
                                          for p in run.rglob("*") if p.is_file()})


if __name__ == "__main__":
    unittest.main()
