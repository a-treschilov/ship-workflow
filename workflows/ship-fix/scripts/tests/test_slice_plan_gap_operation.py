"""Operation proof requires the actual original author and the assessed prompt."""

from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_operation.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_plan_gap_operation", path)
proof = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proof)


class SlicePlanGapOperationTests(unittest.TestCase):
    def test_full_inventory_refuses_hidden_unregistered_changes(self):
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.guarded_sha.return_value = "contract-sha"
        workflow.state.MISSING = {"kind": "missing"}
        names = workflow.source_names.return_value
        names.keys.side_effect = lambda paths: set(paths)
        names.spellings.side_effect = lambda paths: {path: {path} for path in paths}
        before = {"files": {"a.txt": "old", "outside.txt": "old"}}
        after = {"files": {"a.txt": "new", "outside.txt": "old"}}
        names.changed.side_effect = lambda first, second, missing: {
            name for name in set(first["files"]) | set(second["files"])
            if first["files"].get(name, missing) != second["files"].get(name, missing)}
        workflow.in_scope.side_effect = lambda path, scope, _names: path in scope
        scope = Mock()
        scope.verify_observation.side_effect = lambda observation, *args, **kwargs: before if observation["tag"] == "start" else after
        start = {"slice_integration_inventory": {"tag": "start"}, "repair_source": {"manifest": {}}}
        end = {"slice_plan_gap_end_inventory": {"kind": "non-git", "observation": {"tag": "end", "registered": ["a.txt"]}},
               "repair_source": {"manifest": {}}}
        with patch.object(proof, "load", return_value=scope):
            result = proof.verify_full_sources("/run/contract.json", {}, "api", "a", "phase", "checkpoint-sha",
                                               start, end, {}, ["a.txt"], ["a.txt"], workflow=workflow)
            self.assertEqual(["a.txt"], result["changed"])
            after["files"]["outside.txt"] = "changed"
            with self.assertRaisesRegex(ValueError, "unregistered or unauthorized"):
                proof.verify_full_sources("/run/contract.json", {}, "api", "a", "phase", "checkpoint-sha",
                                          start, end, {}, ["a.txt"], ["a.txt"], workflow=workflow)

    def test_scoped_sources_reject_unregistered_and_out_of_scope_edits(self):
        now = datetime.now(timezone.utc)
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.guarded_sha.side_effect = lambda path, _value: "manifest-sha" if path == "/run/source" else "contract-sha"
        workflow.timestamp.side_effect = lambda value: value
        workflow.state.MISSING = {"kind": "missing"}
        workflow.state.digest.side_effect = lambda value: "digest-" + str(sorted(value["files"].items()))
        names = workflow.source_names.return_value
        names.files.side_effect = lambda files: files
        names.keys.side_effect = lambda paths: set(paths)
        names.spellings.side_effect = lambda paths: {path: {path} for path in paths}
        names.changed.side_effect = lambda first, second, missing: {
            name for name in set(first["files"]) | set(second["files"])
            if first["files"].get(name, missing) != second["files"].get(name, missing)}
        workflow.in_scope.side_effect = lambda path, scope, _names: path in scope
        def snapshot(files):
            body = {"repo_path": "/repo", "head": "head", "files": files}
            return {**body, "fingerprint": workflow.state.digest(body)}
        initial = snapshot({"a.txt": "old", "other.txt": "same"})
        final = snapshot({"a.txt": "new", "other.txt": "same"})
        workflow.manifest.return_value = initial
        checkpoint = {"start_manifest": "/run/source", "start_manifest_sha256": "manifest-sha"}
        start = {"at": now, "repair_source": {"manifest": initial, "contract_sha256": "contract-sha", "observed_at": now}}
        end = {"at": now, "repair_source": {"manifest": final, "contract_sha256": "contract-sha", "observed_at": now}}
        args = ("/run/contract.json", {}, "api", checkpoint, start, end, final)
        self.assertEqual(["a.txt"], proof.verify_scoped_sources(*args, ["a.txt"], ["a.txt"], workflow=workflow))
        with self.assertRaisesRegex(ValueError, "unregistered"):
            proof.verify_scoped_sources(*args, [], ["a.txt"], workflow=workflow)
        with self.assertRaisesRegex(ValueError, "outside its approved scope"):
            proof.verify_scoped_sources(*args, ["a.txt"], ["other.txt"], workflow=workflow)
        with self.assertRaisesRegex(ValueError, "checkpoint or final state"):
            proof.verify_scoped_sources(*args[:-1], snapshot({"other.txt": "same"}), ["a.txt"], ["a.txt"], workflow=workflow)

    def test_requires_real_resumed_author_and_bound_prompt(self):
        now = datetime.now(timezone.utc)
        identifier = "auto-slice-plan-gap-" + "a" * 64
        value = {"run_id": "r", "workflow": "fix"}
        checkpoint = {"previous_state_path": "/run/a", "previous_state_sha256": "a-sha", "author_agent_id": "author-a",
                      "start_manifest": "/run/start", "start_manifest_sha256": "source-sha",
                      "authorization_path": "/run/auth", "authorization_sha256": "auth-sha",
                      "reservation_path": "/run/reserved", "reservation_sha256": "reservation-sha",
                      "at": now - timedelta(minutes=2)}
        auth = {"assessment_path": "/run/gap"}
        identity = {"run_id": "r", "workflow": "fix", "repo": "api", "slice_id": "a", "phase_id": identifier,
                    "phase": "review-fix", "action": "integration-fix", "previous_state_path": "/run/a",
                    "previous_state_sha256": "a-sha", "integration_checkpoint_path": "/run/checkpoint",
                    "integration_checkpoint_sha256": "checkpoint-sha", "agent_id": "author-a", "round": 1}
        observation = {"path": "/run/checkpoint", "sha256": "checkpoint-sha", "author_agent_id": "author-a",
                       "previous_state_path": "/run/a", "previous_state_sha256": "a-sha",
                       "start_manifest": "/run/start", "start_manifest_sha256": "source-sha",
                       "authorization_path": "/run/auth", "authorization_sha256": "auth-sha",
                       "reservation_path": "/run/reserved", "reservation_sha256": "reservation-sha"}
        start = {**identity, "event": "phase-start", "slice_integration_source": observation,
                 "at": now - timedelta(minutes=1)}
        end = {**identity, "event": "phase-end", "status": "passed", "start_sha256": "start-sha",
               "slice_integration_source": observation, "at": now}
        task_path = "/run/tasks/" + identifier + ".json"
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.guarded_load.side_effect = lambda path, _value: (
            {"latest_review_round": 1} if str(path) == "/run/a" else {})
        workflow.guarded_sha.side_effect = lambda path, _value: "checkpoint-sha" if str(path) == "/run/checkpoint" else "start-sha"
        workflow.timestamp.side_effect = lambda value: value
        workflow.agent_operation_seals.return_value = ["/run/operations/evidence"]
        workflow.history.return_value = [(1, Path("/run/slice"), {"implementation_phase_id": "initial"})]
        agent, dispatch, response = Mock(), Mock(), Mock()
        current = {"role": "implementer", "host": "codex", "role_sha256": "role-sha",
                   "session_id": "author-a", "prompt": "bound\nadditional context"}
        original = {"role": "implementer", "host": "codex", "role_sha256": "role-sha"}
        agent.load_task.side_effect = lambda directory, name, **kwargs: current if name == identifier else original
        agent.inspect.return_value = {"status": "result", "agent": {"status": "completed", "session_id": "author-a",
                                                                        "result": "handoff"}}
        dispatch.bound_prompt.return_value = "bound\n"
        response.decode.return_value = {"status": "done"}
        modules = {"agent_operation": agent, "slice_plan_gap_dispatch": dispatch, "agent_slice_gate_result": response}
        with patch.object(proof, "load", side_effect=lambda name: modules[name]):
            result = proof.verify("/run/contract.json", value, "api", "a", "/run/checkpoint", "checkpoint-sha",
                                  checkpoint, auth, start, end, task_path, workflow=workflow)
            self.assertEqual("done", result["handoff"]["status"])
            agent.validate_dispatch.assert_called_once()
            agent.inspect.return_value["agent"]["session_id"] = "different-author"
            with self.assertRaisesRegex(ValueError, "author result is unavailable"):
                proof.verify("/run/contract.json", value, "api", "a", "/run/checkpoint", "checkpoint-sha",
                             checkpoint, auth, start, end, task_path, workflow=workflow)
            agent.inspect.return_value["agent"]["session_id"] = "author-a"
            current["prompt"] = "unrelated work"
            with self.assertRaisesRegex(ValueError, "original author or assessment"):
                proof.verify("/run/contract.json", value, "api", "a", "/run/checkpoint", "checkpoint-sha",
                             checkpoint, auth, start, end, task_path, workflow=workflow)


if __name__ == "__main__":
    unittest.main()
