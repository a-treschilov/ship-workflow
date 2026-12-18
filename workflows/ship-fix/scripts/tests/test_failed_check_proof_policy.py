"""Inherited exclusions remain in force for nested failed-check proof reads."""

import hashlib
import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from lifecycle_context import workflow


source = Path(__file__).resolve().parents[2] / "lib" / "slice_failed_check_proof.py"
spec = importlib.util.spec_from_file_location("ship_test_failed_check_proof_policy", source)
proof = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proof)


class FailedCheckProofPolicyTests(unittest.TestCase):
    def test_journal_preserves_inherited_exclusions_before_nested_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            contract = root / "contract.json"
            contract.write_text("{}")
            operations = root / "operations"
            operations.mkdir()
            allowed = operations / "allowed.json"
            allowed.write_text('{"answer": 42}')
            denied = operations / "private.json"
            denied.write_text('{"secret": true}')
            lock = operations / "probe.lock"
            lock.touch()
            value = {"_read_policy": ((str(root), ("operations/private.json", "operations/probe.lock")),)}
            base = SimpleNamespace(validate_identifier=Mock(), inspect=Mock(), open_regular=workflow.state.capture_open)
            runtime = proof.GuardedRuntime(SimpleNamespace(), workflow, contract, value)
            journal = proof.GuardedJournal(base, workflow, runtime, value)
            body, digest = journal.read(allowed)
            self.assertEqual({"answer": 42}, body)
            self.assertEqual(hashlib.sha256(allowed.read_bytes()).hexdigest(), digest)
            with patch.object(base, "open_regular", wraps=base.open_regular) as read:
                with self.assertRaises(ValueError):
                    journal.read(denied)
                read.assert_not_called()
            for operation in (lambda: journal.file_sha256(denied), lambda: journal.open_regular(denied),
                              lambda: journal.inspect(operations, "probe")):
                with self.subTest(operation=operation), self.assertRaises(ValueError):
                    operation()
            base.inspect.assert_not_called()

    def test_runtime_rejects_another_contract(self):
        runtime = proof.GuardedRuntime(SimpleNamespace(), workflow, Path("/run/contract.json"), {})
        with self.assertRaisesRegex(ValueError, "another contract"):
            runtime.guard("/other/contract.json", [])

    def test_journal_rejects_symlink_with_empty_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            target, link = root / "target.json", root / "link.json"
            target.write_text("{}")
            link.symlink_to(target)
            runtime = proof.GuardedRuntime(SimpleNamespace(), workflow, root / "contract.json", {})
            journal = proof.GuardedJournal(SimpleNamespace(open_regular=workflow.state.capture_open), workflow, runtime, {})
            for operation in (lambda: journal.read(link), lambda: journal.file_sha256(link),
                              lambda: journal.open_regular(link).__enter__()):
                with self.subTest(operation=operation), self.assertRaises(OSError):
                    operation()

    def test_guarded_module_uses_injected_probe_and_rejects_excluded_helper(self):
        library = source.parent
        runtime = proof.GuardedRuntime(SimpleNamespace(), workflow, Path("/run/contract.json"), {})
        journal = proof.GuardedJournal(SimpleNamespace(open_regular=workflow.state.capture_open), workflow, runtime, {})
        probe = proof.guarded_module("recovery_probe", journal=journal)
        ledger = proof.guarded_module("recovery_ledger", journal=journal, injected={"_injected_probe": probe})
        self.assertIs(probe, ledger.probe)
        value = {"_read_policy": ((str(library), ("slice_failed_check_result.py",)),)}
        runtime = proof.GuardedRuntime(SimpleNamespace(), workflow, Path("/run/contract.json"), value)
        journal = proof.GuardedJournal(SimpleNamespace(open_regular=workflow.state.capture_open), workflow, runtime, value)
        with patch.object(journal.base, "open_regular", wraps=journal.base.open_regular) as opened:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                proof.guarded_module("slice_failed_check_result", journal=journal)
            opened.assert_not_called()

    def test_recovery_history_refuses_exclusions_before_loading_adapters(self):
        value = {"_read_policy": (("/repo", ("private",)),)}
        with patch.object(proof, "guarded_module") as loader:
            with self.assertRaisesRegex(ValueError, "cannot yet audit inherited read exclusions"):
                proof.recovery_ledger(value, workflow=workflow, journal=object())
            loader.assert_not_called()

    def test_proof_refuses_inherited_exclusions_before_contract_validation(self):
        attribution = SimpleNamespace(workflow=workflow, phase=object())
        with patch.object(workflow, "contract") as validate:
            with self.assertRaisesRegex(ValueError, "cannot yet audit read_excludes safely"):
                proof.verify("/run/contract.json", "repo", "/evidence", "hash", attribution=attribution,
                             inherited_policy=(("/repo", ("private",)),))
            validate.assert_not_called()

    def test_guarded_module_does_not_follow_a_helper_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "target.py").write_text("raise AssertionError('must not execute')")
            (root / "helper.py").symlink_to(root / "target.py")
            runtime = proof.GuardedRuntime(SimpleNamespace(), workflow, root / "contract.json", {})
            journal = proof.GuardedJournal(SimpleNamespace(open_regular=workflow.state.capture_open), workflow, runtime, {})
            with patch.object(proof, "__file__", str(root / "proof.py")), self.assertRaises(OSError):
                proof.guarded_module("helper", journal=journal)


if __name__ == "__main__":
    unittest.main()
