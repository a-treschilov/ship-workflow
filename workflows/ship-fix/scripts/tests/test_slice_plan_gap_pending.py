"""Unregistered work is observed only from an actual bound author operation."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_pending.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_plan_gap_pending", path)
pending = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pending)


class SlicePlanGapPendingTests(unittest.TestCase):
    def test_git_pending_work_requires_preserved_genesis(self):
        value = {"slice_schedules": {"api": {"path": "/run/schedule"}}}
        task = {"integration_checkpoint_path": "/run/checkpoint", "integration_checkpoint_sha256": "checkpoint-sha"}
        start = {"agent_id": "author-a", "slice_integration_source": {
            "path": "/run/checkpoint", "sha256": "checkpoint-sha", "author_agent_id": "author-a"},
            "slice_git_integration_inventory": {"registered": ["old.txt"]}}
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.state.MISSING = {"kind": "missing"}
        workflow.guarded_load.side_effect = lambda path, _value: {"paths": ["new.txt"]} if str(path) == "/run/baselines" else {}
        workflow.history.return_value = [(1, Path("/run/api/state"), {"status": "initialized"})]
        workflow.checked_slice_schedule.return_value = ({"slices": []}, {})
        names = workflow.source_names.return_value
        names.changed.return_value = {"old.txt", "new.txt"}
        names.keys.side_effect = lambda paths: set(paths)
        agent, scope, git = Mock(), Mock(), Mock()
        agent.load_task.return_value = {"role": "implementer", "session_id": "author-a"}
        agent.inspect.return_value = {"status": "result", "agent": {"session_id": "author-a"}}
        git.genesis.return_value = {"source": {"files": {}}, "excludes": [], "baselines": {"path": "/run/baselines"}}
        git.verify_observation.return_value = {"files": {}}
        git.capture.return_value = {"files": {}}
        git.reconciled_paths.return_value = ["new.txt"]
        modules = {"agent_operation": agent, "slice_repo_scope_reconciliation": scope, "git_slice_inventory": git}
        with patch.object(pending, "load", side_effect=lambda name: modules[name]):
            result = pending.observe("/run/contract.json", value, "api", "a", "phase", start, task, {}, [], workflow=workflow)
        self.assertEqual(["new.txt"], result)
        self.assertEqual(["new.txt"], git.reconciled_paths.call_args.kwargs["preserved"])

    def test_only_new_unregistered_paths_are_given_to_unique_owner_reconciliation(self):
        value = {"slice_schedules": {"api": {"path": "/run/schedule"}}}
        task = {"integration_checkpoint_path": "/run/checkpoint", "integration_checkpoint_sha256": "checkpoint-sha"}
        start = {"agent_id": "author-a", "slice_integration_source": {
            "path": "/run/checkpoint", "sha256": "checkpoint-sha", "author_agent_id": "author-a"},
            "slice_integration_inventory": {"registered": ["old.txt"]}}
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.state.MISSING = {"kind": "missing"}
        workflow.guarded_sha.return_value = "initial-sha"
        workflow.guarded_load.side_effect = lambda path, _value: (
            {"source": {"files": {}}} if str(path) == "/run/initial" else {})
        workflow.history.return_value = [(1, Path("/run/api/state"), {"status": "initialized",
            "non_git_inventory_path": "/run/initial", "non_git_inventory_sha256": "initial-sha",
            "artifact_hashes": {"/run/initial": "initial-sha"}})]
        workflow.checked_slice_schedule.return_value = ({"slices": []}, {})
        workflow.capture_non_git_inventory.return_value = {"files": {}}
        names = workflow.source_names.return_value
        names.changed.return_value = {"old.txt", "prepared.txt", "new.txt"}
        names.keys.side_effect = lambda paths: set(paths)
        agent, scope = Mock(), Mock()
        agent.load_task.return_value = {"role": "implementer", "session_id": "author-a"}
        agent.inspect.return_value = {"status": "running"}
        scope.verify_observation.return_value = {"files": {}}
        scope.reconcile.return_value = ["new.txt"]
        modules = {"agent_operation": agent, "slice_repo_scope_reconciliation": scope}
        with patch.object(pending, "load", side_effect=lambda name: modules[name]):
            result = pending.observe("/run/contract.json", value, "api", "a", "phase", start, task, {},
                                     ["prepared.txt"], workflow=workflow)
            self.assertEqual(["new.txt"], result)
            self.assertEqual(["new.txt"], scope.reconcile.call_args.args[2])
            agent.inspect.return_value = {"status": "result", "agent": {"session_id": "other"}}
            with self.assertRaisesRegex(ValueError, "observed another author"):
                pending.observe("/run/contract.json", value, "api", "a", "phase", start, task, {},
                                ["prepared.txt"], workflow=workflow)
            agent.inspect.return_value = {"status": "absent"}
            with self.assertRaisesRegex(ValueError, "no observed author"):
                pending.observe("/run/contract.json", value, "api", "a", "phase", start, task, {},
                                ["prepared.txt"], workflow=workflow)


if __name__ == "__main__":
    unittest.main()
