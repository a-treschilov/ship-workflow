"""Preserve protected Git-invisible work before an author may write."""

import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from test_git_worktree_inventory import GitWorktreeInventoryTests
from lifecycle_context import workflow

path = Path(__file__).resolve().parents[2] / "lib/git_protected_baselines.py"
spec = importlib.util.spec_from_file_location("ship_test_git_protected_baselines", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class GitProtectedBaselinesTests(GitWorktreeInventoryTests):
    def test_protected_fifo_is_recorded_without_opening_it(self):
        fifo = self.repo / "runtime.fifo"
        os.mkfifo(fifo)
        value = {**self.c, "_contract_path": str(self.contract)}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        original_open = workflow.state.capture_open
        def guarded(path, *args, **kwargs):
            if Path(path) == fifo.resolve():
                raise AssertionError("FIFO was opened")
            return original_open(path, *args, **kwargs)
        with patch.object(workflow.state, "capture_open", side_effect=guarded):
            source = module.inventory.capture(self.repo, self.run, value, "api", workflow=workflow)
            reference = module.prepare_or_reuse(self.contract, value, "api", "phase-1", source, ["runtime.fifo"],
                                                 workflow=workflow, journal=journal)
            record = module.verify(reference, self.contract, value, "api", "phase-1", source, ["runtime.fifo"],
                                   workflow=workflow)
        self.assertEqual("special", record["states"]["runtime.fifo"]["kind"])
        self.assertFalse((Path(record["baseline_dir"]) / "runtime.fifo").exists())

    def test_protected_symlink_is_preserved_without_reading_its_target(self):
        target = self.root / "private-target.txt"
        target.write_text("private\n")
        link = self.repo / "ignored.txt"
        link.symlink_to(target)
        value = {**self.c, "_contract_path": str(self.contract)}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        original_open = workflow.state.capture_open
        def guarded(path, *args, **kwargs):
            if Path(path) == target:
                raise AssertionError("Symlink target was opened")
            return original_open(path, *args, **kwargs)
        with patch.object(workflow.state, "capture_open", side_effect=guarded):
            source = module.inventory.capture(self.repo, self.run, value, "api", workflow=workflow)
            reference = module.prepare_or_reuse(self.contract, value, "api", "phase-1", source, ["ignored.txt"],
                                                 workflow=workflow, journal=journal)
            record = module.verify(reference, self.contract, value, "api", "phase-1", source, ["ignored.txt"], workflow=workflow)
        backup = Path(record["baseline_dir"]) / "ignored.txt"
        self.assertTrue(backup.is_symlink())
        self.assertEqual(str(target), str(backup.readlink()))

    def test_missing_protected_path_is_recorded_without_creating_source(self):
        value = {**self.c, "_contract_path": str(self.contract)}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        source = module.inventory.capture(self.repo, self.run, value, "api", workflow=workflow)
        reference = module.prepare_or_reuse(self.contract, value, "api", "phase-1", source, ["missing/file.txt"],
                                             workflow=workflow, journal=journal)
        record = module.verify(reference, self.contract, value, "api", "phase-1", source, ["missing/file.txt"],
                               workflow=workflow)
        self.assertEqual({"kind": "missing"}, record["states"]["missing/file.txt"])
        self.assertFalse((self.repo / "missing").exists())
        self.assertFalse((Path(record["baseline_dir"]) / "missing/file.txt").exists())

    def test_preserves_protected_bytes_and_rejects_tampering(self):
        protected = self.repo / "ignored.txt"
        protected.write_text("user content after initialization\n")
        value = {**self.c, "_contract_path": str(self.contract)}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        source = module.inventory.capture(self.repo, self.run, value, "api", workflow=workflow)
        with self.assertRaisesRegex(ValueError, "Invalid Git inventory"):
            module.prepare_or_reuse(self.contract, value, "api", "phase-1", {**source, "fingerprint": "tampered"},
                                    ["ignored.txt"], workflow=workflow, journal=journal)
        reference = module.prepare_or_reuse(self.contract, value, "api", "phase-1", source, ["ignored.txt"],
                                             workflow=workflow, journal=journal)
        record = module.verify(reference, self.contract, value, "api", "phase-1", source, ["ignored.txt"], workflow=workflow)
        backup = Path(record["baseline_dir"]) / "ignored.txt"
        self.assertEqual("user content after initialization\n", backup.read_text())
        self.assertEqual(reference, module.prepare_or_reuse(self.contract, value, "api", "phase-1", source,
                         ["ignored.txt"], workflow=workflow, journal=journal))
        protected.write_text("author change\n")
        self.assertEqual("user content after initialization\n", backup.read_text())
        module.verify(reference, self.contract, value, "api", "phase-1", source, ["ignored.txt"], workflow=workflow)
        with self.assertRaisesRegex(ValueError, "source changed"):
            module.prepare_or_reuse(self.contract, value, "api", "phase-1", source, ["ignored.txt"],
                                    workflow=workflow, journal=journal)
        backup.write_text("tampered\n")
        with self.assertRaisesRegex(ValueError, "baseline content changed"):
            module.verify(reference, self.contract, value, "api", "phase-1", source, ["ignored.txt"], workflow=workflow)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(GitProtectedBaselinesTests(name) for name in
        ("test_preserves_protected_bytes_and_rejects_tampering", "test_missing_protected_path_is_recorded_without_creating_source",
         "test_protected_symlink_is_preserved_without_reading_its_target", "test_protected_fifo_is_recorded_without_opening_it"))
