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
    def test_failed_check_journal_uses_sealed_original_author_scope(self):
        contract = Path("/run/contract.json")
        original = {"contract": str(contract), "repo": "api", "slice_id": "a", "repo_path": "/repo",
                    "touched": "/run/touched", "baseline_dir": "/run/baselines", "write_scope": ["a.txt", "b.txt"]}
        repair = {**original, "slice_failed_check": True, "write_scope": ["a.txt"]}
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.history.return_value = [(1, Path("/run/state"), {"implementation_task_path": "/run/original.json",
                                         "artifact_hashes": {"/run/original.json": "sealed"}})]
        workflow.guarded_sha.return_value = "sealed"
        workflow.guarded_load.return_value = original
        self.assertEqual(["a.txt", "b.txt"], journal.journal_scope(contract, {}, "api", "a", repair, workflow=workflow))
        workflow.guarded_sha.return_value = "changed"
        with self.assertRaisesRegex(ValueError, "Original slice task changed"):
            journal.journal_scope(contract, {}, "api", "a", repair, workflow=workflow)
        workflow.guarded_sha.return_value = "sealed"
        with self.assertRaisesRegex(ValueError, "Original slice journal differs"):
            journal.journal_scope(contract, {}, "api", "a", {**repair, "touched": "/run/other"}, workflow=workflow)

    def test_failed_check_snapshot_retains_previously_prepared_paths(self):
        value = {"run_id": "r"}
        original = {"contract": "/run/contract.json", "repo": "api", "slice_id": "a", "repo_path": "/repo",
                    "touched": "/run/touched", "baseline_dir": "/run/baselines", "write_scope": ["a.txt", "b.txt"]}
        task = {**original, "slice_failed_check": True, "slice_author_phase_id": "phase", "write_scope": ["a.txt"]}
        initial = {"repo_path": "/repo", "files": {"a.txt": "a0", "b.txt": "b0"}}
        records = {name: {"path": name, "state": state} for name, state in initial["files"].items()}
        saved_journal = {"initial": set(), "confirmed": set(records),
                         "prepared": {name: {"baseline": record} for name, record in records.items()},
                         "directory": Path("/run/journal")}
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.guarded_load.side_effect = lambda path, _: {"/run/tasks/phase.json": task,
            "/run/original.json": original, "/run/inventory": {"source": initial}}[str(path)]
        workflow.guarded_sha.return_value = "sealed"
        workflow.guarded_resolve.side_effect = lambda path, _: Path(path)
        workflow.state.touched_scope.read.return_value = saved_journal
        workflow.state.touched_scope.binding_path.return_value = Path("/run/journal-binding")
        workflow.state.baseline_record.side_effect = lambda root, baseline, path, **_: records[path]
        workflow.state.safe_path.side_effect = lambda baseline, path, **_: baseline / path
        workflow.state.file_state.side_effect = lambda path, **_: records[path.name]["state"]
        workflow.state.baseline_marker_directory.return_value = Path("/run/markers")
        workflow.state.digest.side_effect = lambda name: name
        workflow.scope_input.return_value = sorted(records)
        workflow.in_scope.side_effect = lambda path, scope, names: path in scope
        names = workflow.source_names.return_value
        names.files.side_effect = lambda files: files
        names.keys.side_effect = lambda paths: set(paths)
        names.key.side_effect = lambda path: path
        genesis = {"status": "initialized", "non_git_inventory_path": "/run/inventory",
                   "non_git_inventory_sha256": "sealed", "artifact_hashes": {"/run/inventory": "sealed"}}
        author = {"implementation_task_path": "/run/original.json", "artifact_hashes": {"/run/original.json": "sealed"}}
        workflow.history.side_effect = lambda path, _: [(1, Path("/run/state"), author if "/slices/" in str(path) else genesis)]
        saved = journal.snapshot("/run/contract.json", value, "api", "a", "phase", "/run/tasks/phase.json", workflow=workflow)
        self.assertEqual({"a.txt", "b.txt"}, set(saved["prepared"]))
        self.assertEqual(saved, journal.verify("/run/contract.json", value, "api", "a", "phase",
                                               "/run/tasks/phase.json", saved, workflow=workflow))

    def test_absent_journal_is_historical_even_if_a_later_attempt_creates_one(self):
        value = {"run_id": "r"}
        task = {"contract": "/run/contract.json", "repo": "api", "slice_id": "a", "slice_author_phase_id": "phase",
                "slice_plan_gap": True, "repo_path": "/repo", "touched": "/run/touched", "baseline_dir": "/run/baselines",
                "write_scope": ["a.txt"]}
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
