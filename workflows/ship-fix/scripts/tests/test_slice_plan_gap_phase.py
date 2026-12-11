"""A plan-gap phase can only resume the bound slice author."""

from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_phase.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_plan_gap_phase", path)
phase = importlib.util.module_from_spec(spec)
spec.loader.exec_module(phase)


class SlicePlanGapPhaseTests(unittest.TestCase):
    def test_phase_end_cannot_claim_a_different_author(self):
        now = datetime.now(timezone.utc)
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.contract.return_value = {"run_id": "r"}
        workflow.guarded_sha.return_value = "start-sha"
        workflow.timestamp.side_effect = lambda value: value
        start = {"run_id": "r", "workflow": "fix", "repo": "api", "slice_id": "a", "phase_id": "phase",
                 "phase": "review-fix", "action": "integration-fix", "round": 1,
                 "previous_state_path": "/run/a", "previous_state_sha256": "a-sha",
                 "integration_checkpoint_path": "/run/checkpoint", "integration_checkpoint_sha256": "checkpoint-sha",
                 "at": now - timedelta(minutes=1), "slice_integration_source": {"path": "/run/checkpoint"}}
        workflow.guarded_load.return_value = start
        end = {**start, "event": "phase-end", "start_sha256": "start-sha", "status": "passed", "agent_id": "author-a", "at": now}
        with patch.object(phase, "validate_active", return_value={"checkpoint": {"author_agent_id": "author-a"}, "unregistered": []}):
            self.assertEqual(start["slice_integration_source"], phase.validate_end("/run/contract.json", end, workflow=workflow))
            end["agent_id"] = "other"
            with self.assertRaisesRegex(ValueError, "end differs from its start"):
                phase.validate_end("/run/contract.json", end, workflow=workflow)
            end["agent_id"] = "author-a"
        with patch.object(phase, "validate_active", return_value={"checkpoint": {"author_agent_id": "author-a"},
                                                                   "unregistered": ["new.txt"]}):
            with self.assertRaisesRegex(ValueError, "cannot contain unregistered edits"):
                phase.validate_end("/run/contract.json", end, workflow=workflow)
            end["status"] = "blocked"
            reconciliation = Mock()
            with patch.object(phase, "load", return_value=reconciliation):
                phase.validate_end("/run/contract.json", end, workflow=workflow)
            reconciliation.verify_partial.assert_called_once()

    def test_active_phase_requires_real_task_and_only_prepared_paths(self):
        now = datetime.now(timezone.utc)
        value = {"run_id": "r", "workflow": "fix"}
        checkpoint = {"author_agent_id": "author-a", "previous_state_path": "/run/a", "previous_state_sha256": "a-sha",
                      "start_manifest": "/run/source", "start_manifest_sha256": "source-sha",
                      "authorization_path": "/run/auth", "authorization_sha256": "auth-sha",
                      "reservation_path": "/run/reserved", "reservation_sha256": "reserved-sha", "at": now - timedelta(minutes=1)}
        task = {"repo": "api", "slice_id": "a", "repo_path": "/repo", "touched": "/run/touched",
                "baseline_dir": "/run/baselines", "slice_author_phase_id": "phase",
                "integration_checkpoint_path": "/run/checkpoint", "integration_checkpoint_sha256": "checkpoint-sha"}
        observation = {"path": "/run/checkpoint", "sha256": "checkpoint-sha", **{key: checkpoint[key] for key in (
            "author_agent_id", "previous_state_path", "previous_state_sha256", "start_manifest", "start_manifest_sha256",
            "authorization_path", "authorization_sha256", "reservation_path", "reservation_sha256")}}
        start = {"event": "phase-start", "phase_id": "phase", "phase": "review-fix", "action": "integration-fix",
                 "run_id": "r", "workflow": "fix", "at": now, "round": 1,
                 "repo": "api", "slice_id": "a", "agent_id": "author-a", "previous_state_path": "/run/a",
                 "previous_state_sha256": "a-sha", "integration_checkpoint_path": "/run/checkpoint",
                 "integration_checkpoint_sha256": "checkpoint-sha", "slice_integration_source": observation}
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.contract.return_value = value
        workflow.guarded_sha.return_value = "checkpoint-sha"
        workflow.guarded_resolve.side_effect = lambda path, _value: Path(path)
        workflow.guarded_load.side_effect = lambda path, _value: (
            task if str(path) == "/run/tasks/phase.json" else checkpoint if str(path) == "/run/checkpoint"
            else {"status": "accepted", "latest_review_round": 1, "at": now - timedelta(minutes=2)}
            if str(path) == "/run/a" else start)
        workflow.timestamp.side_effect = lambda value: value
        workflow.state.touched_scope.read.return_value = {"prepared": {"a.txt": {}}, "confirmed": {"a.txt"}}
        auth, dispatch, checkpoints, pending, retry = Mock(), Mock(), Mock(), Mock(), Mock()
        auth.verify_historical.return_value = {"write_scopes": {"a": ["a.txt"]}}
        dispatch.task_for.return_value = task
        checkpoints.derive.return_value = dict(checkpoint)
        pending.observe.return_value = []
        retry.attempt_number.return_value = 0
        modules = {"slice_plan_gap_authorization": auth, "slice_plan_gap_dispatch": dispatch,
                   "slice_plan_gap_checkpoint": checkpoints, "slice_plan_gap_pending": pending,
                   "slice_plan_gap_retry": retry}
        with patch.object(phase, "load", side_effect=lambda name: modules[name]):
            result = phase.validate_active("/run/contract.json", "/run/tasks/phase.json", workflow=workflow)
            self.assertEqual(["a.txt"], result["prepared"])
            self.assertEqual(["a.txt"], checkpoints.derive.call_args.kwargs["pending_paths"])
            start["agent_id"] = "other"
            with self.assertRaisesRegex(ValueError, "no matching author phase"):
                phase.validate_active("/run/contract.json", "/run/tasks/phase.json", workflow=workflow)

    def test_phase_requires_original_author_and_matching_checkpoint(self):
        now = datetime.now(timezone.utc)
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.contract.return_value = {"telemetry_policy": {"agent_slice_implementation_required": True,
                                                                "agent_plan_gap_required": True}}
        workflow.guarded_load.return_value = {"status": "accepted", "latest_review_round": 2,
                                               "at": now - timedelta(minutes=2)}
        workflow.timestamp.side_effect = lambda value: value
        bound = {"mode": "repair", "author_agent_id": "author-a", "previous_state_path": "/run/a",
                 "previous_state_sha256": "a-sha", "start_manifest": "/run/start",
                 "start_manifest_sha256": "start-sha", "reservation_path": "/run/reserved",
                 "reservation_sha256": "reserved-sha", "authorization_path": "/run/auth",
                 "authorization_sha256": "auth-sha", "at": now - timedelta(minutes=1)}
        record = {"repo": "api", "slice_id": "a", "integration_checkpoint_path": "/run/checkpoint",
                  "integration_checkpoint_sha256": "checkpoint-sha", "event": "phase-start", "phase": "review-fix",
                  "action": "integration-fix", "previous_state_path": "/run/a", "previous_state_sha256": "a-sha",
                  "agent_id": "author-a", "round": 2, "at": now}
        module = Mock()
        module.verify_current.return_value = bound
        retry = Mock()
        retry.attempt_number.return_value = 0
        with patch.object(phase, "load", side_effect=lambda name: retry if name == "slice_plan_gap_retry" else module):
            result = phase.validate_start("/run/contract.json", record, workflow=workflow)
            self.assertEqual("author-a", result["author_agent_id"])
            module.verify_current.assert_called_once()
            record["agent_id"] = "another-author"
            with self.assertRaisesRegex(ValueError, "differs from its checkpoint"):
                phase.validate_start("/run/contract.json", record, workflow=workflow)


if __name__ == "__main__":
    unittest.main()
