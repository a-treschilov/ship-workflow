"""An interrupted no-edit author need not fabricate a first-touch journal."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock

path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_journal.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_plan_gap_journal", path)
journal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(journal)


class SlicePlanGapJournalTests(unittest.TestCase):
    def test_absent_journal_is_historical_even_if_a_later_attempt_creates_one(self):
        value = {"run_id": "r"}
        task = {"contract": "/run/contract.json", "repo": "api", "slice_id": "a", "slice_author_phase_id": "phase",
                "slice_plan_gap": True, "repo_path": "/repo", "touched": "/run/touched", "baseline_dir": "/run/baselines"}
        initial = {"repo_path": "/repo", "files": {}}
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.guarded_load.side_effect = lambda path, _value: task if str(path) == "/run/tasks/phase.json" else {"source": initial}
        workflow.guarded_sha.side_effect = lambda path, _value: "inventory-sha" if str(path) == "/run/inventory" else "sha"
        workflow.guarded_resolve.side_effect = lambda path, _value: Path(path)
        workflow.state.touched_scope.read.return_value = None
        workflow.scope_input.return_value = []
        names = workflow.source_names.return_value
        names.files.side_effect = lambda files: files
        names.keys.side_effect = lambda items: set(items)
        workflow.history.return_value = [(1, Path("/run/api/state"), {"status": "initialized",
            "non_git_inventory_path": "/run/inventory", "non_git_inventory_sha256": "inventory-sha",
            "artifact_hashes": {"/run/inventory": "inventory-sha"}})]
        saved = journal.snapshot("/run/contract.json", value, "api", "a", "phase", "/run/tasks/phase.json", workflow=workflow)
        self.assertTrue(saved["journal_absent"])
        workflow.state.touched_scope.read.return_value = {"initial": set(), "confirmed": {"a.txt"}, "prepared": {"a.txt": {}},
                                                           "directory": Path("/run/journal")}
        self.assertEqual(saved, journal.verify("/run/contract.json", value, "api", "a", "phase", "/run/tasks/phase.json",
                                                saved, workflow=workflow))
        workflow.state.touched_scope.read.return_value = None
        workflow.scope_input.return_value = ["unregistered.txt"]
        with self.assertRaisesRegex(ValueError, "no first-touch journal"):
            journal.snapshot("/run/contract.json", value, "api", "a", "phase", "/run/tasks/phase.json", workflow=workflow)


if __name__ == "__main__":
    unittest.main()
