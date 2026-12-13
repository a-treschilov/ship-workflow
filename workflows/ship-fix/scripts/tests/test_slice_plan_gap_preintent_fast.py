"""Check failed plan-gap dispatch at its boundary with independent run directories."""

import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch


def require(condition, message):
    if not condition:
        raise ValueError(message)


def load(name):
    path = Path(__file__).resolve().parents[2] / "lib" / (name + ".py")
    spec = importlib.util.spec_from_file_location("test_fast_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dispatch = load("slice_plan_gap_dispatch")
preintent = load("slice_plan_gap_preintent")
retry = load("slice_plan_gap_retry")


class SlicePlanGapPreintentBoundaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"])
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.contract = self.root / "contract.json"
        self.operations = self.root / "operations"
        self.operations.mkdir()
        self.source = self.root / "b.txt"
        self.source.write_text("user work\n")
        self.digest = "a" * 64
        self.identifier = retry.identifier(self.digest, 0)
        self.diagnostic = self.operations / (self.identifier + "-worker-stderr")
        self.diagnostic.write_text("worker failed before intent")
        self.workflow = Mock()
        self.workflow.require.side_effect = require
        self.workflow.guarded_resolve.return_value = self.root
        self.workflow.contract.return_value = {"autonomy": {"technical_retries": 0}}
        self.workflow.guarded_sha.return_value = self.digest
        self.workflow.guarded_names.side_effect = lambda directory, value: os.listdir(directory)
        self.workflow.guarded_load.return_value = {"author_agent_id": "author-a"}
        self.phase = Mock()
        self.journal = Mock()
        self.implementation = SimpleNamespace(workflow=self.workflow, phase=self.phase, journal=self.journal)
        self.reservation = Mock()
        self.reservation.pending.return_value = {"authorization": {"write_scopes": {"a": ["a.txt"]},
                                                                     "previous_state_sha256": self.digest}}
        self.checkpoint = Mock()
        self.modules = {"autonomous_implementation": self.implementation, "slice_plan_gap_retry": retry,
                        "slice_plan_gap_checkpoint": self.checkpoint, "slice_plan_gap_reservation": self.reservation,
                        "slice_plan_gap_preintent": preintent}

    def advance(self):
        with patch.object(dispatch, "load", side_effect=lambda name: self.modules[name]):
            return dispatch.advance(self.root, self.contract, "api", "a", "codex", self.root / "codex",
                                    verify_models=False)

    def test_changed_full_source_is_preserved_and_retry_is_not_started(self):
        self.workflow.guarded_exists.side_effect = lambda path, value: (
            "plan-gap-checkpoints" in str(path) or Path(path) in {self.operations, self.diagnostic})
        self.phase.artifact_exists.return_value = True
        self.phase.agent_operation.inspect.return_value = {"status": "absent"}
        self.journal.open_regular.side_effect = lambda path: open(path, "rb")
        self.journal.autonomous_deadline.return_value = None
        self.journal.acquire_repository_locks.return_value = []
        self.phase.agent_operation.load_task.return_value = {"locks": []}
        self.journal.read.return_value = ({"slice_integration_inventory": {"source": "before"}}, "sha")
        self.workflow.capture_non_git_inventory.side_effect = lambda value, repo: {"source": self.source.read_text()}
        self.workflow.state.same_source.side_effect = lambda before, after, excludes: before == after
        scope = Mock()
        scope.verify_observation.return_value = {"source": "before"}
        with patch.object(preintent, "load", return_value=scope), \
             patch.object(preintent.retirement, "record", side_effect=lambda *args, **kwargs: args[4]()):
            result = self.advance()
        self.assertEqual("blocked", result["status"], result)
        self.assertIn("full source changed", result["reason"])
        self.assertEqual("user work\n", self.source.read_text())
        self.phase.start.assert_not_called()
        self.assertFalse(list(self.operations.glob(self.identifier + "-retry-*-task.json")))

    def test_exhausted_budget_does_not_launch_retry(self):
        self.workflow.guarded_exists.side_effect = lambda path, value: (
            "plan-gap-checkpoints" in str(path) or str(path).endswith("-slice-gap-retired.json"))
        with patch.object(preintent, "validate") as validate, \
             patch.object(retry, "validate_chain", side_effect=lambda *args, **kwargs: retry.budget(["technical"], 0, 0)):
            result = self.advance()
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual(self.identifier, result["phase_id"])
        self.assertIn("budget exceeded", result["reason"])
        validate.assert_called_once()
        self.phase.start.assert_not_called()
        self.assertFalse(list(self.operations.glob(self.identifier + "-retry-*-task.json")))


if __name__ == "__main__":
    unittest.main()
